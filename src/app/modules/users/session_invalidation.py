"""Session-invalidation policy and unified execution module.

Encodes the "should this change bump the token version?" decision as a named,
testable policy, and provides a single, unified entry point
(:func:`invalidate_user_sessions`) for session and cache invalidation.

The security invariant this captures:
    Credential-affecting changes (password/email/username change, deletion,
    tier change, role grant/revoke) MUST invalidate existing sessions;
    benign profile edits (name, avatar, transparent hash upgrade) MUST NOT.
"""

import asyncio
from collections.abc import Sequence
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.cache import build_tenant_key
from src.app.core.db.scoped import execute_scoped
from src.app.core.logger import get_logger
from src.app.core.tenancy.context import get_current_tenant
from src.app.modules.users.cache_keys import build_user_invalidation_delete_keys

logger = get_logger(__name__)


class InvalidationReason(StrEnum):
    """Why a user's cache/session state is being invalidated."""

    PROFILE_EDIT = "profile_edit"
    CREDENTIAL_CHANGE = "credential_change"
    DELETION = "deletion"
    TIER_CHANGE = "tier_change"
    DEACTIVATION = "deactivation"


# Reasons that must force re-authentication by bumping token_version.
_BUMP_REASONS: frozenset[InvalidationReason] = frozenset(
    {
        InvalidationReason.CREDENTIAL_CHANGE,
        InvalidationReason.DELETION,
        InvalidationReason.TIER_CHANGE,
        InvalidationReason.DEACTIVATION,
    }
)


def should_bump_token_version(reason: InvalidationReason) -> bool:
    """Return True when the reason requires invalidating active sessions.

    S3 FIX semantics: only security-affecting changes bump. Benign profile
    updates leave sessions intact.
    """
    return reason in _BUMP_REASONS


def build_user_invalidation_keys(
    user_id: int | str,
    username: str | None,
    email: str | None,
    tenant_id: Any = None,
) -> tuple[list[str], list[str]]:
    """Build delete keys and token_version keys for a user.

    The delete keys come from ``cache.build_user_invalidation_delete_keys``,
    which owns the key family; this module used to re-declare the two
    prefixes and hand-spell five key forms, so a prefix or normalisation
    change in the cache module would silently orphan every delete sent from
    here.

    The token_version keys are a different family, written by
    ``core.security.jwt_service``, and stay spelled here.

    Returns:
        tuple of (delete_keys, token_version_keys)
    """
    # The scope is resolved here, once, so both key families agree. Previously
    # the caller resolved it from the ambient context and this module trusted
    # the result; with the key family owned elsewhere that split the lookup
    # across two modules and let the two families disagree.
    if tenant_id is None:
        tenant = get_current_tenant()
        if tenant is not None:
            tenant_id = tenant.tenant_id
    tid_arg = str(tenant_id) if tenant_id else None
    delete_keys = build_user_invalidation_delete_keys(user_id, username, email, tenant_id)

    token_keys: list[str] = []
    if username:
        norm_username = username.lower().strip()
        token_keys.append(build_tenant_key(f"user:{norm_username}:token_version", tid_arg))
    if email:
        norm_email = email.lower().strip()
        token_keys.append(build_tenant_key(f"user:{norm_email}:token_version", tid_arg))

    return delete_keys, token_keys


async def _extract_user_records(
    db: AsyncSession,
    users_list: list[Any],
    tenant_id: Any,
) -> tuple[list[Any], list[Any], bool]:
    """Extract standard dict representation of users from various input forms.

    Returns:
        (extracted_users, affected_ids, is_raw_id)
    """
    from src.app.modules.users.models import User

    first_item = users_list[0]
    is_raw_id = isinstance(first_item, int | str) and not isinstance(first_item, dict)

    if is_raw_id:
        # Keep ids verbatim: no int() cast (UUID-string ids would crash).
        # tenant_id scoping stays optional-by-contract: raw-id callers are
        # role/permission bookkeeping (RBAC service passes self.tenant_id
        # always; see service.py assign/remove paths). criterion itself
        # owns the fail-closed rule — a None tenant_id here means "caller
        # takes responsibility", not a bypass of the seam.
        user_ids = list(users_list)
        stmt = select(
            User.id, User.email, User.username, User.tenant_id, User.token_version
        ).where(User.id.in_(user_ids))
        if tenant_id is not None:
            from src.app.core.db.scoped import execute_scoped
            from src.app.core.tenancy.scope import ExplicitTenant

            result = await execute_scoped(
                stmt,
                db=db,
                model=User,
                scope=ExplicitTenant(tenant_id=tenant_id, reason="legacy-criterion:User"),
            )
        else:
            result = await db.execute(stmt)
        rows: list[Any] = list(result.all())
        if tenant_id is not None:
            found_ids = {getattr(r, "id", None) for r in rows}
            missing_ids = [uid for uid in user_ids if uid not in found_ids]
            if missing_ids:
                # P0-B (26.1): Include Multi-Org members holding an active
                # TenantMembership in ``tenant_id`` whose home User.tenant_id differs.
                from src.app.core.db.rls import bypass_rls
                from src.app.modules.tenants.models import TenantMembership

                member_stmt = (
                    select(User.id, User.email, User.username, User.tenant_id, User.token_version)
                    .join(TenantMembership, TenantMembership.user_id == User.id)
                    .where(
                        User.id.in_(missing_ids),
                        TenantMembership.tenant_id == tenant_id,
                        TenantMembership.status == "active",
                    )
                )
                async with bypass_rls(db, reason="Multi-org session invalidation member lookup"):
                    member_res = await db.execute(member_stmt)
                    rows.extend(member_res.all())
        return rows, user_ids, True

    extracted_users: list[Any] = []
    affected_ids: list[int | str] = []
    for u in users_list:
        extracted_users.append(u)
        uid = u.get("id") if isinstance(u, dict) else getattr(u, "id", None)
        if uid is not None:
            affected_ids.append(uid)
    return extracted_users, affected_ids, False


async def _flush_permissions(affected_ids: list[Any], tenant_id: Any) -> None:
    """Flush RBAC permissions cache for affected users."""
    try:
        from src.app.core.rbac.dependencies import (
            invalidate_user_permissions_cache,
            invalidate_users_permissions_cache_batch,
        )

        resolved_tid = tenant_id
        if len(affected_ids) == 1:
            await invalidate_user_permissions_cache(affected_ids[0], resolved_tid)
        else:
            await invalidate_users_permissions_cache_batch(list(affected_ids), resolved_tid)
    except Exception as e:
        logger.warning("failed_to_flush_user_permissions_cache", error=str(e))


async def _invalidate_caches_delegate(
    db: AsyncSession,
    users_list: list[Any],
    extracted_users: list[Any],
    is_raw_id: bool,
    bump: bool,
    reason: InvalidationReason,
    explicit_token_version: int | None,
    fresh_token_versions: dict[Any, int] | None = None,
) -> None:
    """Delegate cache invalidation to UserService directly without reflection probes.

    1B: ``fresh_token_versions`` maps user id -> post-bump DB value, read by
    the seam after its atomic SQL bump. The single-user path forwards the
    fresh value as ``explicit_token_version`` (caller-supplied explicit wins);
    the batch path forwards the whole map so Redis can never be seeded with a
    stale ``old + 1`` guess.
    """
    from typing import cast

    from src.app.modules.users import UserService

    user_svc = UserService(db)
    if len(users_list) == 1 and not is_raw_id:
        resolved_explicit = explicit_token_version
        if bump and resolved_explicit is None:
            if fresh_token_versions:
                uid = (
                    users_list[0].get("id") if isinstance(users_list[0], dict) else getattr(users_list[0], "id", None)
                )
                resolved_explicit = fresh_token_versions.get(uid)
            if resolved_explicit is None:
                # Loud degraded fallback: the SQL bump already committed, so
                # failing here would leave DB bumped with Redis stale. Derive
                # old+1 from the caller payload as a last resort, but log at
                # error level so the divergence risk is visible in monitoring.
                # Production always resolves via the fresh read above.
                logger.error(
                    "session_invalidation_fresh_version_missed",
                    user_id=users_list[0].get("id")
                    if isinstance(users_list[0], dict)
                    else getattr(users_list[0], "id", None),
                )
                known = _known_token_version(users_list[0])
                if known is not None:
                    resolved_explicit = known + 1
        await user_svc._invalidate_user_cache(
            cast(Any, users_list[0]),
            bump_token_version=bump,
            reason=reason,
            explicit_token_version=resolved_explicit,
        )
    else:
        if bump and explicit_token_version is None and not fresh_token_versions:
            # Same loud-degraded contract as the single-user path above:
            # the SQL bump committed, so the cache layer's old+1 fallback
            # applies — log at error level so the divergence risk is visible.
            logger.error(
                "session_invalidation_fresh_version_missed_batch",
                user_count=len(extracted_users),
            )
        await user_svc._invalidate_user_cache_batch(
            extracted_users,
            bump_token_version=bump,
            reason=reason,
            explicit_token_versions=fresh_token_versions,
        )


def _known_token_version(user: Any) -> int | None:
    """Best-effort read of the caller payload's token_version (degraded fallback only)."""
    if isinstance(user, dict):
        raw: Any = user.get("token_version", 0)
    else:
        raw = getattr(user, "token_version", None)
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    try:
        return int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _parse_returning_versions(result: Any) -> dict[Any, int] | None:
    """Parse UPDATE..RETURNING rows into ``{user_id: fresh token_version}``.

    Returns None when the result yields no fully readable rows (dialect
    without RETURNING support, or a test double) so the caller falls back to
    the legacy re-SELECT. A partially-readable row set is treated the same
    way: correctness over partial optimization.
    """
    try:
        rows = list(result.all())
    except Exception:
        return None
    if not rows:
        return None
    fresh: dict[Any, int] = {}
    for row in rows:
        try:
            fresh[row[0]] = int(row[1])
        except (IndexError, TypeError, ValueError):
            return None
    return fresh


async def _fetch_fresh_token_versions(
    db: AsyncSession,
    affected_ids: list[Any],
    tenant_id: Any,
) -> dict[Any, int]:
    """Read the post-bump token_version for each affected user.

    Best-effort: returns whatever rows are readable (empty on failure so
    test doubles without real rows do not break the seam; the cache layer
    then applies its own explicit-or-raise contract).

    tenant_id scoping is optional-by-contract (same rule as
    :func:`_extract_user_records`): RBAC bookkeeping always passes its
    tenant; a None tenant means the caller takes responsibility.
    """
    from src.app.modules.users.models import User

    try:
        stmt = select(User.id, User.token_version).where(User.id.in_(affected_ids))
        if tenant_id is not None:
            from src.app.core.db.scoped import execute_scoped
            from src.app.core.tenancy.scope import ExplicitTenant

            result = await execute_scoped(
                stmt,
                db=db,
                model=User,
                scope=ExplicitTenant(tenant_id=tenant_id, reason="legacy-criterion:User"),
            )
        else:
            result = await db.execute(stmt)
        rows: Any = result.all()
        fresh: dict[Any, int] = {}
        for row in rows:
            try:
                fresh[row[0]] = int(row[1])
            except (IndexError, TypeError, ValueError):
                uid = getattr(row, "id", None)
                ver = getattr(row, "token_version", None)
                if uid is not None and isinstance(ver, int) and not isinstance(ver, bool):
                    fresh[uid] = ver
        return fresh
    except Exception as e:
        logger.warning("session_invalidation_fresh_version_read_failed", error=str(e))
        return {}


def _partition_member_ids(
    extracted_users: list[Any],
    affected_ids: list[Any],
    tenant_id: Any,
) -> tuple[list[Any], list[Any]]:
    """Split affected user IDs into home-tenant vs Multi-Org external member IDs (P0-B 26.1)."""
    if tenant_id is None:
        return list(affected_ids), []
    local_ids: list[Any] = []
    external_ids: list[Any] = []
    for rec in extracted_users:
        uid = rec.get("id") if isinstance(rec, dict) else getattr(rec, "id", None)
        rec_tid = rec.get("tenant_id") if isinstance(rec, dict) else getattr(rec, "tenant_id", None)
        if uid is None:
            continue
        if rec_tid is None or str(rec_tid) == str(tenant_id):
            local_ids.append(uid)
        else:
            external_ids.append(uid)
    if not local_ids and not external_ids:
        return list(affected_ids), []
    return local_ids, external_ids


async def _bump_token_versions(
    db: AsyncSession,
    extracted_users: list[Any],
    affected_ids: list[Any],
    tenant_id: Any,
) -> dict[Any, int] | None:
    """Atomically increment ``token_version`` for both home-tenant and Multi-Org members."""
    from src.app.modules.users.models import User

    local_ids, external_ids = _partition_member_ids(extracted_users, affected_ids, tenant_id)
    merged_fresh: dict[Any, int] = {}
    all_returning_parsed = True
    total_bumped_rows = 0
    any_rowcount_int = False

    if local_ids:
        update_stmt = (
            sa_update(User)
            .where(User.id.in_(local_ids))
            .values(token_version=User.token_version + 1)
            .returning(User.id, User.token_version)
        )
        if tenant_id is not None:
            from src.app.core.tenancy.scope import ExplicitTenant

            local_res = await execute_scoped(
                update_stmt,
                db=db,
                model=User,
                scope=ExplicitTenant(tenant_id=tenant_id, reason="users:token_version_bump"),
            )
        else:
            local_res = await db.execute(update_stmt)
        rc = getattr(local_res, "rowcount", None)
        if isinstance(rc, int):
            any_rowcount_int = True
            total_bumped_rows += rc
        parsed_local = _parse_returning_versions(local_res)
        if parsed_local is None:
            all_returning_parsed = False
        else:
            merged_fresh.update(parsed_local)

    if external_ids:
        from src.app.core.db.rls import bypass_rls

        ext_stmt = (
            sa_update(User)
            .where(User.id.in_(external_ids))
            .values(token_version=User.token_version + 1)
            .returning(User.id, User.token_version)
        )
        async with bypass_rls(db, reason="Multi-org member token_version bump on workspace mutation"):
            ext_res = await db.execute(ext_stmt)
        rc = getattr(ext_res, "rowcount", None)
        if isinstance(rc, int):
            any_rowcount_int = True
            total_bumped_rows += rc
        parsed_ext = _parse_returning_versions(ext_res)
        if parsed_ext is None:
            all_returning_parsed = False
        else:
            merged_fresh.update(parsed_ext)

    if any_rowcount_int and total_bumped_rows == 0:
        from src.app.shared.exceptions import ModelNotFoundError

        logger.warning("session_invalidation_zero_row_bump", affected_ids=affected_ids)
        raise ModelNotFoundError("User", affected_ids[0] if len(affected_ids) == 1 else affected_ids)

    if all_returning_parsed and merged_fresh:
        return merged_fresh
    # P1-3: Split fallback read so local_ids stay tenant-scoped and external_ids
    # run under audited bypass_rls (never hidden by current tenant GUC).
    merged_fallback: dict[Any, int] = {}
    if local_ids:
        merged_fallback.update(await _fetch_fresh_token_versions(db, local_ids, tenant_id))
    if external_ids:
        from src.app.core.db.rls import bypass_rls

        async with bypass_rls(db, reason="Multi-org member fresh token_version fallback read"):
            merged_fallback.update(await _fetch_fresh_token_versions(db, external_ids, None))
    return merged_fallback


async def _clear_device_sessions_bounded(affected_ids: list[Any], *, concurrency: int = 50) -> None:
    """Clear active device session records in SessionManager with bounded fan-out (Wave 2 P2-22 / R1-71)."""
    from src.app.core.security.session_manager import session_manager

    sem = asyncio.Semaphore(concurrency)

    async def _bounded_invalidate(uid: Any) -> Any:
        async with sem:
            return await session_manager.invalidate_all_sessions(uid)

    results = await asyncio.gather(
        *(_bounded_invalidate(uid) for uid in affected_ids),
        return_exceptions=True,
    )
    for uid, res in zip(affected_ids, results, strict=True):
        if isinstance(res, BaseException) and not isinstance(res, Exception):
            raise res
        if isinstance(res, Exception):
            logger.warning("session_manager_invalidate_all_failed", user_id=uid, error=str(res))


async def invalidate_user_sessions(
    db: AsyncSession,
    users: Any,
    reason: InvalidationReason,
    *,
    tenant_id: Any = None,
    flush_permissions: bool = False,
    commit: bool = True,
    explicit_token_version: int | None = None,
) -> dict[Any, int]:
    """Invalidate all active sessions and cached state for one or more users.

    This is the ONE public seam for session invalidation. Callers state *why*
    (reason) and *who* (users). The module derives:
    - whether token_version should be bumped (reason -> policy)
    - column projection if only user IDs were supplied
    - atomic SQL bump
    - optional database commit
    - unified cache key construction via `build_user_invalidation_keys`
    - Redis deletion and 300s token_version race guard pipeline (via UserService cache delegate)
    - optional RBAC permission cache flush
    """
    if users is None:
        return {}

    if not isinstance(users, list | tuple | set | Sequence) or isinstance(users, str | bytes | dict):
        users_list = [users]
    else:
        users_list = list(users)

    if not users_list:
        return {}

    extracted_users, affected_ids, is_raw_id = await _extract_user_records(db, users_list, tenant_id)
    if not extracted_users:
        # P0-B (26.1): Never silently discard caller-staged DB mutations or skip
        # permission cache flushes when no local/member user rows resolved.
        if commit:
            await db.commit()
        if flush_permissions and affected_ids:
            await _flush_permissions(affected_ids, tenant_id)
        return {}

    # 1. SQL bump if credential/security affecting
    bump = should_bump_token_version(reason)

    fresh_token_versions: dict[Any, int] | None = None
    if bump and affected_ids and explicit_token_version is None:
        fresh_token_versions = await _bump_token_versions(db, extracted_users, affected_ids, tenant_id)

    # 2. Atomic DB commit if requested
    if commit:
        await db.commit()
    # 3. Optional RBAC permissions cache flush
    if flush_permissions and affected_ids:
        await _flush_permissions(affected_ids, tenant_id)

    # 4. Invalidate caches via UserService so test patch targets and metrics are observed
    await _invalidate_caches_delegate(
        db,
        users_list,
        extracted_users,
        is_raw_id,
        bump,
        reason,
        explicit_token_version,
        fresh_token_versions,
    )

    # P1-3: For Multi-Org external members whose home User.tenant_id differs from the
    # workspace tenant_id being mutated, also invalidate cache keys and write
    # token_version race guards under the workspace tenant scope so switched-workspace
    # tokens cannot stay valid for up to 300s.
    if tenant_id is not None:
        workspace_overrides: list[dict[str, Any]] = []
        for rec in extracted_users:
            uid = rec.get("id") if isinstance(rec, dict) else getattr(rec, "id", None)
            rec_tid = rec.get("tenant_id") if isinstance(rec, dict) else getattr(rec, "tenant_id", None)
            if uid is None or rec_tid is None or str(rec_tid) == str(tenant_id):
                continue
            email_val = rec.get("email") if isinstance(rec, dict) else getattr(rec, "email", None)
            username_val = rec.get("username") if isinstance(rec, dict) else getattr(rec, "username", None)
            ver_val = (
                rec.get("token_version", 0) if isinstance(rec, dict) else getattr(rec, "token_version", 0)
            )
            workspace_overrides.append(
                {
                    "id": uid,
                    "email": email_val,
                    "username": username_val,
                    "tenant_id": tenant_id,
                    "token_version": ver_val,
                }
            )
        if workspace_overrides:
            from src.app.modules.users import UserService

            ws_explicit_versions = (
                fresh_token_versions
                if fresh_token_versions is not None
                else (
                    dict.fromkeys([w["id"] for w in workspace_overrides], explicit_token_version)
                    if explicit_token_version is not None
                    else None
                )
            )
            await UserService(db)._invalidate_user_cache_batch(
                workspace_overrides,
                bump_token_version=bump,
                reason=reason,
                explicit_token_versions=ws_explicit_versions,
            )

    # P2 (R1-44) + Wave 2 P2-3 (R1-48) + P1-13: Drop external multi-org member auth
    # cache entries locally and broadcast in a single pipelined Pub/Sub RTT.
    if affected_ids:
        from src.app.core.security.multi_org_auth_cache import (
            publish_multi_org_member_auth_invalidation_batch,
        )

        valid_multi_org_uids: list[int] = []
        for uid in affected_ids:
            if isinstance(uid, bool):
                continue
            try:
                valid_multi_org_uids.append(int(uid))
            except (TypeError, ValueError):
                continue
        if valid_multi_org_uids:
            await publish_multi_org_member_auth_invalidation_batch(valid_multi_org_uids)

    # 5. P1-6 (22.3) + P2 (R1-31) + Wave 2 P2-22 (R1-71): Clear active device
    # session records in SessionManager with bounded concurrency so large role
    # mutations cannot exhaust the Redis connection pool.
    if reason in (
        InvalidationReason.DEACTIVATION,
        InvalidationReason.DELETION,
        InvalidationReason.CREDENTIAL_CHANGE,
    ) and affected_ids:
        await _clear_device_sessions_bounded(affected_ids)

    if fresh_token_versions is not None:
        return dict(fresh_token_versions)
    if explicit_token_version is not None:
        return dict.fromkeys(affected_ids, explicit_token_version)
    return {}

__all__ = [
    "InvalidationReason",
    "build_user_invalidation_keys",
    "invalidate_user_sessions",
    "should_bump_token_version",
]
