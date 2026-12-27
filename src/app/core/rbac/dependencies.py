"""
RBAC Permission Dependency for FastAPI.

Provides permission checking via requires_permission() factory.
Uses bitmask integers for O(1) permission lookups with minimal Redis memory.

Bitmask Strategy:
- Each permission maps to a bit position (0-63)
- User's permissions stored as single integer in Redis
- Permission check: (user_mask & permission_bit) != 0
- Multiple role masks combined with OR
"""

import asyncio
import time
from collections.abc import Callable
from typing import Any
from uuid import UUID

from cachetools import TTLCache
from fastapi import Depends, Request
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.cache.l1 import L1Cache, PairKeyCodec
from src.app.core.db.scoped import execute_scoped
from src.app.core.logger import get_logger
from src.app.core.rbac.bitmask import PermissionBitmask
from src.app.core.rbac.models import require_permission_graph
from src.app.core.rbac.permissions import Permission as PermissionEnum
from src.app.core.rbac.superuser_tenant import enforce_superuser_tenant_rule
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.shared.exceptions import ForbiddenError as ForbiddenException
from src.app.shared.exceptions import ServiceUnavailableError
from src.app.shared.exceptions import UnauthorizedError as UnauthorizedException

logger = get_logger(__name__)

# Cache TTL for user permissions (5 minutes)
PERMISSIONS_CACHE_TTL = 300

# C3: safety bound on the 4-table permission join. It is NOT an invariant —
# the join is bounded only so a pathological row count cannot pull an
# unbounded result set into memory. Reaching it means the user's permission
# set may be incomplete, so the bound is enforced LOUDLY (see
# ``get_user_permissions``) instead of silently truncating the mask.
_PERMISSION_ROW_LIMIT = 1000

# P1-7: singleflight registry for bitmask recomputation. Concurrent cache
# misses on the same (tenant, user) key share one 4-table join instead of
# each firing their own; the winner alone performs the DB query + setex.
_in_flight_bitmask: dict[str, asyncio.Task[int]] = {}
_bitmask_lock = asyncio.Lock()

# R1-OPT: process-local bitmask L1 (short TTL by design). Same staleness
# argument as the auth-info L1: Redis DELETE on role change is the synchronous
# happy path, so 30s bounds only the cross-process pub/sub gap — not the
# 300s Redis TTL. Keyed on (user_id, tenant_id); the permission version hash
# is a process-constant (_PERMISSION_VERSION_HASH), so deploys (new process =
# empty L1) are the only version transitions and need no key component.
_BITMASK_L1_TTL = 30.0
_BITMASK_L1_MAXSIZE = 2048
_BITMASK_L1_INVALIDATION_CHANNEL = "perms:bitmask:l1_invalidate"
_bitmask_epoch: int = 0
_last_fallback_gen_ns: int = 0


def _next_monotonic_gen_value() -> str:
    """Return a strictly increasing integer-string generation token for WRONGTYPE recovery.

    Valid as a Redis 64-bit signed integer so subsequent ``INCR`` calls succeed,
    and guaranteed never to collide with ``None`` or prior small counter values (``"1"``).
    """
    global _last_fallback_gen_ns
    now_ns = time.time_ns()
    if now_ns <= _last_fallback_gen_ns:
        now_ns = _last_fallback_gen_ns + 1
    _last_fallback_gen_ns = now_ns
    return str(now_ns)


class _EpochTrackingTTLCache(TTLCache[tuple[int, str], int]):
    """TTLCache that bumps ``_bitmask_epoch`` on every pop/clear (local OR Pub/Sub).

    P1-2 (17.2): Ensures any in-flight L1 or Redis bitmask fill that started
    before an invalidation (local or broadcast) detects the epoch advance and
    skips writing back stale permissions.
    """

    def pop(self, *args: Any, **kwargs: Any) -> Any:
        global _bitmask_epoch
        _bitmask_epoch += 1
        return super().pop(*args, **kwargs)

    def clear(self) -> None:
        global _bitmask_epoch
        _bitmask_epoch += 1
        super().clear()


_bitmask_l1: TTLCache[tuple[int, str], int] = _EpochTrackingTTLCache(
    maxsize=_BITMASK_L1_MAXSIZE, ttl=_BITMASK_L1_TTL
)


def _bitmask_l1_key(user_id: int, tenant_id: int | UUID) -> tuple[int, str]:
    return (int(user_id), str(tenant_id))


def _get_bitmask_gen_key(user_id: int, tenant_id: int | UUID) -> str:
    """Per-(tenant, user) Redis generation counter preventing stale L2 write-back (P1-2 17.2)."""
    return f"perms:bitmask:gen:{tenant_id}:{user_id}"


def _decode_bitmask_gen(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="ignore")
    if isinstance(raw, str | int):
        return str(raw)
    return None


# The seam owns the grammar. PairKeyCodec is the fail-SAFE codec: an unparseable
# payload broadcasts, because it must not leave a revoked permission cached.
# "" broadcasts too, matching the original handler. The codec also preserves a
# subtle asymmetry — a bare digit like "5" parses to the key (5, "") and matches
# nothing, rather than clearing the cache.
_bitmask_l1_seam = L1Cache(
    name="bitmask_l1",
    channel=_BITMASK_L1_INVALIDATION_CHANNEL,
    codec=PairKeyCodec(empty_is_broadcast=True),
    caches=[_bitmask_l1],
    logger_name="bitmask_l1",
)

async def _publish_bitmask_l1_invalidation(user_id: int, tenant_id: int | UUID) -> None:
    await _bitmask_l1_seam.publish(f"{int(user_id)}:{tenant_id}")


async def get_user_permissions(
    user_id: int,
    tenant_id: int | UUID,
    db: AsyncSession,
) -> set[str]:
    """
    Fetch all permission slugs for a user within a specific tenant.
    Queries UserRole -> Role -> RolePermission -> Permission.
    """
    # Row types from the application seam; see core/rbac/models.py.
    graph = require_permission_graph()
    # DISTINCT, not a plain projection: the join emits one row per
    # (role, permission) PAIR, so a user holding two roles that both grant
    # ``users:read`` yields that slug twice. Without DISTINCT the row count
    # is a function of how many roles the user holds, not of how many
    # permissions they have — and the safety bound below would then fire on
    # a user with many narrowly-scoped roles long before it could fire on a
    # user with an implausibly large permission set. With DISTINCT, one row
    # is one DISTINCT permission, which is what the bound is about.
    stmt = (
        select(graph.permission.slug)
        .join(graph.role_permission, graph.role_permission.permission_id == graph.permission.id)
        .join(graph.role, graph.role.id == graph.role_permission.role_id)
        .join(graph.user_role, graph.user_role.role_id == graph.role.id)
        .where(graph.user_role.user_id == user_id)
        .distinct()
        .limit(_PERMISSION_ROW_LIMIT)
    )
    result = await execute_scoped(
        stmt,
        db=db,
        model=graph.user_role,
        scope=ExplicitTenant(tenant_id, reason='legacy-criterion:UserRole'),
    )
    slugs = list(result.scalars().all())
    # C3: the LIMIT above is a safety bound, not an invariant. A truncated
    # result would silently drop permissions from the user's mask — a
    # SECURITY-relevant silent degradation, because the mask is exactly what
    # the permission gate checks. So the bound is LOUD: reaching it means the
    # user's DISTINCT permission set is at least as large as the bound, so
    # the returned set may be INCOMPLETE, and an incomplete mask must never
    # be cached as if it were the user's full permission set.
    #
    # The refusal is a domain error (503 via the central handler), not an
    # HTTP object: core never raises transport-layer exceptions (P1-10), and
    # a worker reaching this seam has no request in scope. It fails LOUD and
    # LOUDLY LOGGED rather than failing quiet with a short mask.
    if len(slugs) >= _PERMISSION_ROW_LIMIT:
        logger.error(
            "permission_row_limit_reached",
            user_id=user_id,
            tenant_id=str(tenant_id),
            limit=_PERMISSION_ROW_LIMIT,
            permission_count=len(slugs),
        )
        raise ServiceUnavailableError(
            f"Permission join reached the {_PERMISSION_ROW_LIMIT}-permission safety bound for "
            f"user {user_id} in tenant {tenant_id}; the permission set may be incomplete."
        )
    return set(slugs)


def _get_bitmask_cache_key(user_id: int, tenant_id: int | UUID) -> str:
    """Get Redis key for bitmask-based permission cache."""
    # Append version hash to invalidate cache when permissions change (e.g. new deployment)
    version = PermissionBitmask.get_permission_version_hash()
    return f"perms:bitmask:{tenant_id}:{user_id}:{version}"


async def get_cached_permissions_bitmask(
    user_id: int,
    tenant_id: int | UUID,
) -> int:
    """
    Get user permissions as bitmask with Redis caching.

    Benefits over Redis Sets:
    - Single integer vs set of 20+ strings (lower memory)
    - Single GET vs SMEMBERS (faster retrieval)
    - Bitwise operations for permission checks (no network round-trip per check)

    Args:
        user_id: The user's ID
        tenant_id: The tenant's ID

    Returns:
        Integer bitmask with bits set for each permission

    C1: there is NO session parameter. The DB fallback runs inside the
    singleflight task, which owns its own short-lived session — see
    ``_compute_and_cache_bitmask``. A caller's request-scoped session must
    never reach that task, because the task is awaited by OTHER requests.
    """
    from src.app.core.redis_provider import get_redis

    l1_key = _bitmask_l1_key(user_id, tenant_id)
    hit = _bitmask_l1.get(l1_key)
    if hit is not None:
        return hit

    redis_client = get_redis()

    cache_key = _get_bitmask_cache_key(user_id, tenant_id)
    if redis_client is not None:
        l1_epoch = _bitmask_epoch
        try:
            cached = await redis_client.get(cache_key)
            if cached is not None:
                # Decode bytes to int
                mask = int(cached.decode() if isinstance(cached, bytes) else cached)
                if _bitmask_epoch == l1_epoch:
                    _bitmask_l1[l1_key] = mask
                return mask
        except Exception as e:
            logger.warning(
                "Failed to read bitmask from cache",
                user_id=user_id,
                tenant_id=tenant_id,
                error=str(e),
            )
            # Redis read failed — skip further Redis probes/writes in the fallback task.
            redis_client = None

    # Query from database — singleflight: concurrent misses on this key
    # share one join; only the winner queries + backfills the cache.
    #
    # C1: the task does NOT receive the caller's ``db``. The singleflight
    # registry is process-global, so the task is awaited by requests OTHER
    # than the one that created it. Handing it the winner's request-scoped
    # session meant a loser's await could resume on a session that was
    # mid-commit, rolled back, or already closed — surfacing as an
    # intermittent 5xx on a permission check. The task opens its OWN
    # short-lived session instead, exactly as ``jwt_service._check_db_fallback``
    # does (see its "SECURITY FIX" note). This helper never receives a
    # caller's session at all; the caller still owns its own session for
    # whatever else it reads.
    async with _bitmask_lock:
        task = _in_flight_bitmask.get(cache_key)
        if task is None or task.done():
            task = asyncio.create_task(_compute_and_cache_bitmask(user_id, tenant_id, redis_client, cache_key))
            _in_flight_bitmask[cache_key] = task

            def _cleanup_in_flight(done_task: asyncio.Task[int], key: str = cache_key) -> None:
                if _in_flight_bitmask.get(key) is done_task:
                    _in_flight_bitmask.pop(key, None)
                if not done_task.cancelled():
                    # Retrieve any exception so orphaned shielded tasks never emit
                    # "Task exception was never retrieved" warnings if all waiters cancelled.
                    done_task.exception()

            task.add_done_callback(_cleanup_in_flight)
    # P2-1 (17.3): Shield the shared singleflight task so one cancelled client
    # cannot abort the DB computation for concurrent peers awaiting the same key.
    return await asyncio.shield(task)


async def _compute_and_cache_bitmask(
    user_id: int,
    tenant_id: int | UUID,
    redis_client: Any,
    cache_key: str,
) -> int:
    """Run the 4-table permission join and backfill the bitmask cache.

    Only the singleflight winner runs this; concurrent waiters await its
    task and receive the identical mask.

    C1: this task opens its OWN short-lived session. It is registered in the
    process-global ``_in_flight_bitmask`` registry and awaited by other
    requests, so it must not run on any one request's session — see the
    comment at the singleflight call site and ``jwt_service.py`` for the
    same defect class already fixed there.
    """
    from src.app.core.db.database import local_session
    from src.app.core.db.rls import rls_context

    l1_key = _bitmask_l1_key(user_id, tenant_id)
    epoch_before = _bitmask_epoch
    gen_key = _get_bitmask_gen_key(user_id, tenant_id)
    gen_before: str | None = None
    gen_before_failed = False
    if redis_client is not None:
        try:
            gen_before = _decode_bitmask_gen(await redis_client.get(gen_key))
        except (RedisError, OSError, ValueError, TypeError):
            gen_before = None
            gen_before_failed = True

    # P1-2 (17.1): Explicitly bind PostgreSQL rls_context on the singleflight
    # session so callers without an ambient tenant (or targeting another tenant)
    # do not read 0 rows under FORCE ROW LEVEL SECURITY and cache mask = 0.
    async with local_session() as session:
        async with rls_context(session, str(tenant_id)):
            permissions = await get_user_permissions(user_id, tenant_id, session)

    # Encode to bitmask
    mask = PermissionBitmask.encode(permissions)

    # P1-2 (17.2): Skip L2/L1 write-back if an invalidation landed while our DB
    # join was in flight (prevents resurrecting revoked permissions for 300s).
    # Also fail closed if the pre-join gen_key read errored (e.g. WRONGTYPE) so
    # a subsequent missing key (None) can never be mistaken for an unchanged state.
    stale = _bitmask_epoch != epoch_before or gen_before_failed
    if not stale and redis_client is not None:
        try:
            gen_after = _decode_bitmask_gen(await redis_client.get(gen_key))
            if gen_after != gen_before:
                stale = True
        except (RedisError, OSError, ValueError, TypeError):
            # Fail closed on post-join generation read errors: skip cache write-back
            # so a corrupt/WRONGTYPE or unreachable gen key can never resurrect stale
            # permissions for 300s (the current request still gets its freshly computed mask).
            stale = True

    if stale:
        logger.debug("bitmask_cache_fill_skipped_stale_epoch", user_id=user_id, tenant_id=str(tenant_id))
        return mask

    # Cache the bitmask
    if redis_client is not None:
        try:
            await redis_client.setex(cache_key, PERMISSIONS_CACHE_TTL, str(mask))
        except Exception as e:
            logger.warning(
                "Failed to cache bitmask",
                user_id=user_id,
                tenant_id=tenant_id,
                error=str(e),
            )
    # Writer-visible immediately: L1 backfill even when Redis is down (re-check epoch after await).
    if _bitmask_epoch == epoch_before:
        _bitmask_l1[l1_key] = mask

    return mask


async def has_permission_cached(
    user_id: int,
    tenant_id: int | UUID,
    permission_slug: str,
) -> bool:
    """
    Check if a user has a specific permission using O(1) bitmask check.

    Uses cached bitmask for pure in-memory bitwise check after initial Redis GET.
    This is more efficient than Redis SISMEMBER as it:
    - Retrieves single integer vs checking membership
    - Enables multiple permission checks without additional network calls
    - Uses less Redis memory (single integer vs set of strings)

    Args:
        user_id: The user's ID
        tenant_id: The tenant's ID
        permission_slug: The permission to check (e.g., "users:read")

    Returns:
        True if user has the permission, False otherwise

    C1: there is NO session parameter, for the same reason as
    ``get_cached_permissions_bitmask`` — the DB fallback belongs to the
    singleflight task, which owns its own session.
    """
    # Get user's permission bitmask (from cache or DB)
    mask = await get_cached_permissions_bitmask(user_id, tenant_id)

    # O(1) bitwise check: (mask & permission_bit) != 0
    return PermissionBitmask.has_permission(mask, permission_slug)


def requires_permission(permission: PermissionEnum | str) -> Callable[..., Any]:
    """
    FastAPI dependency factory that checks if the current user has a specific permission.

    Usage:
        from src.app.core.rbac import Permission, requires_permission

        @router.get("/roles", dependencies=[Depends(requires_permission(Permission.ROLES_READ))])
        async def list_roles():
            ...

    Logic:
        1. Superusers bypass all permission checks
        2. Check Redis cache for user's permissions
        3. If not cached, query DB and cache the result
        4. Raise 403 Forbidden if permission not found
    """
    permission_slug = permission.value if isinstance(permission, PermissionEnum) else permission

    from src.app.core.principal import AuthContext, DenialReason, denial, get_auth_context
    from src.app.core.tenancy.context import resolve_tenant_id

    async def _check_permission(
        request: Request = None,  # type: ignore[assignment]
        auth_context: AuthContext = Depends(get_auth_context),
    ) -> None:
        # Single production path: tests inject a real AuthContext via
        # dependency_overrides (tests/helpers/auth.py). No token fallback,
        # no mock sniffing, no spoofed identities.
        #
        # ``get_auth_context`` comes from ``core.principal``, not
        # ``api.deps``: it is the same dependency object, but core no longer
        # reaches into the api layer to obtain it (H-5).
        current_user = auth_context.user
        tenant_context = auth_context.tenant

        if tenant_context:
            # The principal's own tenant is authoritative — ADR-0006's
            # "context wins" rule. It is read from the resolved principal
            # rather than re-read from the ContextVar because the principal
            # IS the DB-validated result of that resolution.
            tenant_id = tenant_context.id
        else:
            # No tenant on the principal (absent context, or the falsy
            # NO_TENANT sentinel on an exempt path). A ``{tenant_id}`` path
            # param is an EXPLICIT value handed to the ONE resolution seam
            # (ADR-0006) — never a second resolver, and never a reason to
            # import the Tenant model. The path's transport type (``str``) is
            # normalized to the domain type (``UUID``) here, before it crosses
            # the seam, so downstream cache keys and scoped queries keep
            # seeing a UUID exactly as they did before.
            path_tenant: Any = request.path_params.get("tenant_id") if request is not None else None
            if isinstance(path_tenant, str):
                try:
                    path_tenant = UUID(path_tenant)
                except ValueError:
                    pass
            tenant_id = resolve_tenant_id(
                path_tenant,
                entity_name="Permission",
                entity_id=permission_slug,
                fail_closed=False,
            )
        if tenant_id is None:
            # SECURITY FIX: never fall back to a default tenant ID. One
            # no-tenant contract (P3-#14): TenantContextError — the same class
            # ``tenant_dependency`` and ``RequestContext.require_tenant()``
            # raise — so every no-tenant seam speaks one status (403).
            raise denial(DenialReason.TENANT_CONTEXT_MISSING)

        is_superuser = current_user.is_superuser
        user_id_val = current_user.id

        if user_id_val is None:
            raise UnauthorizedException("User ID is required.")
        user_id = int(user_id_val)
        # Enforce tenant isolation before any permission bypass. Superusers may bypass
        # permission checks within their tenant, but they cannot act as another tenant.
        # Applies to every principal — test-injected AuthContexts included, so HTTP
        # tests exercise the same isolation as production.
        # P1: this is now the SHARED rule, so this gate and
        # get_current_superuser cannot drift apart again.
        enforce_superuser_tenant_rule(
            user_tenant_id=current_user.tenant_id,
            request_tenant=tenant_id,
            user_id=user_id,
            gate="requires_permission",
        )

        if is_superuser:
            logger.info(
                "Superuser bypass used",
                user_id=user_id,
                tenant_id=str(tenant_id),
                permission=permission_slug,
            )
            return

        # Check permission using O(1) bitmask (uses pre-fetched bitmask from request.state if available)
        cached_tuple = getattr(request.state, "cached_permissions_bitmask", None) if request is not None else None
        if cached_tuple is not None and cached_tuple[0] == user_id and str(cached_tuple[1]) == str(tenant_id):
            mask = cached_tuple[2]
            has_perm = PermissionBitmask.has_permission(mask, permission_slug)
            if not has_perm:
                # A mask that denies is NOT a denial. The composite auth prefetch
                # (core/security/auth_prefetch.py) reads
                # perms:bitmask:{tenant}:{user}:{version} and yields 0 on a cache
                # MISS rather than consulting the database, so "mask is zero" is
                # indistinguishable from "this user has no permissions" while
                # meaning the opposite -- "nobody has computed this mask yet".
                # Confirm the denial against the DB-backed path before rejecting.
                #
                # Measured (bead FastAPI_saas-nymp): with this fallback absent, a
                # cold bitmask key made every RBAC-gated endpoint fail closed
                # (403 "Permission denied: users:read") for every user in every
                # environment, while the DB-backed call returned True for the
                # same user and a spy recorded zero calls to it. The DB-backed
                # path is itself cached (Redis bitmask plus an in-process L1
                # map), so this only costs a lookup when the prefetch denies --
                # the allow fast path above is unchanged.
                has_perm = await has_permission_cached(user_id, tenant_id, permission_slug)
        else:
            has_perm = await has_permission_cached(user_id, tenant_id, permission_slug)

        # Raise if permission denied
        if not has_perm:
            raise ForbiddenException(f"Permission denied: {permission_slug}")

    return _check_permission


async def invalidate_user_permissions_cache(user_id: int, tenant_id: int | UUID) -> None:
    """
    Invalidate the cached permissions for a user in a specific tenant.
    Clears both Set-based cache and bitmask cache for backward compatibility.
    Call this when user roles are modified.

    P3-4: the L2 delete lands FIRST and the L1 publish FOLLOWS it, matching
    the batch path below (GATE 93vx). The previous shape published first and
    deleted second, which is the inverted order that lets a peer re-read the
    still-present row and re-cache the very mask being invalidated. The
    local drop stays unconditional and synchronous: this process must never
    serve the entry it just invalidated, and pub/sub never echoes to the
    publisher.
    """
    from src.app.core.redis_provider import get_redis

    _bitmask_l1.pop(_bitmask_l1_key(user_id, tenant_id), None)

    redis_client = get_redis()

    if redis_client is None:
        return
    bitmask_cache_key = _get_bitmask_cache_key(user_id, tenant_id)

    try:
        # P1-2 (17.2) + P1 (R1-63): Bump Redis generation counter BEFORE deleting
        # the bitmask so concurrent DB recomputations see gen_after != gen_before
        # and skip write-back. Isolate the counter bump in its own try/except so
        # a WRONGTYPE/transient error on gen_key can never skip the L2 DELETE or
        # the subsequent L1 publish (P3-4 invariant).
        gen_key = _get_bitmask_gen_key(user_id, tenant_id)
        if hasattr(redis_client, "incr"):
            from redis.exceptions import ResponseError

            try:
                await redis_client.incr(gen_key)
                if hasattr(redis_client, "expire"):
                    await redis_client.expire(gen_key, PERMISSIONS_CACHE_TTL * 2)
            except ResponseError as gen_err:
                logger.warning(
                    "Failed to bump bitmask generation counter (WRONGTYPE/command error); repairing gen key",
                    user_id=user_id,
                    tenant_id=tenant_id,
                    error=str(gen_err),
                )
                try:
                    # Redis SET atomically overwrites a key of any type, so avoiding a
                    # preceding DELETE eliminates the absent-key TOCTOU window where a
                    # concurrent fill could observe gen_after == None.
                    if hasattr(redis_client, "set"):
                        await redis_client.set(
                            gen_key,
                            _next_monotonic_gen_value(),
                            ex=PERMISSIONS_CACHE_TTL * 2,
                        )
                    else:
                        await redis_client.delete(gen_key)
                        logger.warning(
                            "Redis client lacks set(); bitmask gen key left absent after WRONGTYPE delete",
                            user_id=user_id,
                            tenant_id=tenant_id,
                        )
                except (RedisError, OSError, RuntimeError, ValueError, TypeError) as repair_err:
                    logger.warning(
                        "Failed to repair bitmask generation counter",
                        user_id=user_id,
                        tenant_id=tenant_id,
                        error=str(repair_err),
                    )
            except (RedisError, OSError, RuntimeError, ValueError, TypeError) as gen_err:
                logger.warning(
                    "Failed to bump bitmask generation counter",
                    user_id=user_id,
                    tenant_id=tenant_id,
                    error=str(gen_err),
                )
        # Delete cache
        await redis_client.delete(bitmask_cache_key)
    except Exception as e:
        # Log cache invalidation failure
        logger.warning(
            "Failed to invalidate permissions cache",
            user_id=user_id,
            tenant_id=tenant_id,
            error=str(e),
        )
        return

    # Only tell the peers after the delete landed: a failed delete leaves them
    # with whatever they had, and since the row was never deleted what they
    # hold is still the truth.
    await _publish_bitmask_l1_invalidation(user_id, tenant_id)


async def invalidate_users_permissions_cache_batch(user_ids: list[int], tenant_id: int | UUID) -> None:
    """
    Invalidate the cached permissions for multiple users in a specific tenant in a single pipeline.
    Call this when a role assigned to many users is modified.
    """
    if not user_ids:
        return

    from src.app.core.redis_provider import get_redis

    # Drop every local L1 entry FIRST, so this process never serves a
    # stale cached mask for any of the users it is invalidating. Pub/sub
    # is cross-process and would not echo back to us, so the local drops
    # have to lead the fan-out below.
    #
    # THE ORDER (GATE 93vx; the owner's decision of 2026-10-20): the L2
    # DELETE lands FIRST and this L1 publish FOLLOWS it. The users path
    # (src/app/modules/users/cache.py::invalidate_user_cache_batch) now
    # uses this same shape, so the two agree.
    #
    # WHY the delete goes first: a publish tells the peers to drop their
    # copy, but the row it is invalidating is still in Redis until the
    # delete lands, so a peer that re-reads in that window re-caches the
    # value that is being removed, and that resurrected value then lives
    # until the L1 TTL.
    #
    # WHAT A FAILED DELETE MEANS: the peers are never told and the local
    # caches were already cleared. No stale value is served anywhere - the
    # row was never deleted, so what the caches hold is still the truth -
    # but the INVALIDATION itself failed, which is the security-relevant
    # outcome and is surfaced by the exception that reaches the caller.
    for user_id in user_ids:
        _bitmask_l1.pop(_bitmask_l1_key(user_id, tenant_id), None)

    redis_client = get_redis()

    if redis_client is None:
        return

    from redis.exceptions import ResponseError

    try:
        try:
            # Invalidate the per-user Redis bitmask keys (plus generation bump) in
            # a single pipeline round-trip (one RTT for all users).
            async with redis_client.pipeline(transaction=False) as pipe:
                for user_id in user_ids:
                    gen_key = _get_bitmask_gen_key(user_id, tenant_id)
                    if hasattr(pipe, "incr"):
                        pipe.incr(gen_key)
                        if hasattr(pipe, "expire"):
                            pipe.expire(gen_key, PERMISSIONS_CACHE_TTL * 2)
                    bitmask_cache_key = _get_bitmask_cache_key(user_id, tenant_id)
                    pipe.delete(bitmask_cache_key)
                await pipe.execute()
        except ResponseError as gen_err:
            # Wave 2 P2-13 (R1-58): A WRONGTYPE/command error on a gen key must not
            # abort L2 bitmask deletes or skip L1 Pub/Sub fan-out — fall back to a
            # delete-only pipeline so L2 invalidation still lands cleanly.
            logger.warning(
                "Failed to batch bump bitmask generation counters; retrying delete-only pipeline",
                user_count=len(user_ids),
                tenant_id=tenant_id,
                error=str(gen_err),
            )
            fallback_gen = _next_monotonic_gen_value()
            async with redis_client.pipeline(transaction=False) as del_pipe:
                for user_id in user_ids:
                    gen_key = _get_bitmask_gen_key(user_id, tenant_id)
                    bitmask_cache_key = _get_bitmask_cache_key(user_id, tenant_id)
                    # Atomic SET overwrites WRONGTYPE keys without a DEL gap and
                    # precedes bitmask deletion to mirror the happy-path order.
                    if hasattr(del_pipe, "set"):
                        del_pipe.set(gen_key, fallback_gen, ex=PERMISSIONS_CACHE_TTL * 2)
                    else:
                        del_pipe.delete(gen_key)
                        logger.warning(
                            "Bitmask WRONGTYPE recovery pipeline lacks set(); gen key left absent",
                            user_id=user_id,
                            tenant_id=tenant_id,
                        )
                    del_pipe.delete(bitmask_cache_key)
                await del_pipe.execute()
    except Exception as e:
        # P2-1 (17.3): Re-raise Redis delete failures to match the documented
        # security contract (callers must know L2 invalidation failed).
        logger.warning(
            "Failed to batch invalidate permissions cache",
            user_count=len(user_ids),
            tenant_id=tenant_id,
            error=str(e),
        )
        raise

    try:
        # Fan the L1 invalidation messages out as a SINGLE publish round-trip
        # (one execute()), while preserving input order so subscribers see the
        # payloads in the same order the caller passed the users. Dropping
        # locally first and publishing afterwards keeps the cross-worker L1
        # invalidation invariant (invalidate.py docstring) and makes the L1
        # seam's per-message wiring a pure fan-out instead of a per-user
        # serialize/publish loop.
        async with redis_client.pipeline(transaction=False) as pipe:
            for user_id in user_ids:
                pipe.publish(
                    _BITMASK_L1_INVALIDATION_CHANNEL,
                    f"{int(user_id)}:{tenant_id}",
                )
            await pipe.execute()
    except Exception as e:
        logger.warning(
            "Failed to publish batch permissions L1 invalidation",
            user_count=len(user_ids),
            tenant_id=tenant_id,
            error=str(e),
        )
