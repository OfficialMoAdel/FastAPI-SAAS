"""Tenant resolution seam — the ONE read-through path for slug resolution.

Canonical owner of tenant resolution (architecture-review A2): L1
(in-process ``TTLCache``) → L2 (Redis) → L3 (database), slug validation,
cache key/TTL rules, and the cache-dict ↔ :class:`TenantContext`
conversion. Both the request path (``src.app.middleware.tenant``) and the
admin/write path (``TenantService``, startup warmer) call into this module
instead of running their own read-through.

Ownership split with :mod:`src.app.core.tenancy.cache`:

- ``cache.py`` owns the L1 *store* (caches, locks, invalidation channel).
- This module owns the *resolution policy* over that store (key building,
  TTLs, negative caching, DB fallback, parsed-object memo).

Backward compatibility: ``src.app.middleware.tenant`` re-exports the L1
store names and keeps ``TenantMiddleware._get_tenant_by_slug`` as a thin
delegating method, so existing test/script importers and
``mock.patch("src.app.middleware.tenant....")`` sites keep working.
"""

from __future__ import annotations

import re
import uuid
from typing import Any, cast

from sqlalchemy import select

from src.app.core.db.database import local_session
from src.app.core.json_utils import json_dumps, json_loads
from src.app.core.logger import get_logger
from src.app.core.redis_provider import get_redis
from src.app.core.tenancy.cache import (
    _L1_TENANT_CACHE,
    _L1_TENANT_NEGATIVE,
    _L1_TENANT_PARSED,
    TENANT_CACHE_TTL,
    _get_tenant_lock,
    invalidate_tenant_l1,
    publish_tenant_l1_invalidation,
)
from src.app.core.tenancy.context import TenantContext, TenantLike
from src.app.core.tenancy.models import require_tenant_model

logger = get_logger(__name__)

# Sentinel distinguishing "no override passed" from an explicit ``None``
# (caller forces L2 off, e.g. tests patching the middleware's get_redis).
_UNSET: Any = object()

# P4: slug validation — same rule the middleware enforced inline.
_SLUG_RE = re.compile(r"^[a-z0-9\-]+$")
MAX_SLUG_LENGTH = 64

# P0.2: Reserved internal sentinels must never resolve as routable HTTP tenants.
# The seeded 'system' tenant (UUID(int=0)) exists solely for FK integrity on
# system-level audit logs and collides with NO_TENANT / SYSTEM_TENANT_ID.
RESERVED_TENANT_SLUGS: frozenset[str] = frozenset({"system"})
RESERVED_TENANT_IDS: frozenset[uuid.UUID] = frozenset({uuid.UUID(int=0)})


def is_reserved_tenant(slug: str | None = None, tenant_id: Any = None) -> bool:
    """Return True if *slug* or *tenant_id* refers to a reserved internal sentinel."""
    if slug is not None and normalize_slug(slug) in RESERVED_TENANT_SLUGS:
        return True
    if tenant_id is not None:
        try:
            uid = tenant_id if isinstance(tenant_id, uuid.UUID) else uuid.UUID(str(tenant_id))
            if uid in RESERVED_TENANT_IDS:
                return True
        except (ValueError, TypeError, AttributeError):
            pass
    return False


def is_valid_slug(slug: Any) -> bool:
    """Return True when ``slug`` is a well-formed tenant slug (P2 R1-12)."""
    if not isinstance(slug, str) or not slug or len(slug) > MAX_SLUG_LENGTH:
        return False
    return _SLUG_RE.match(slug) is not None


def normalize_slug(slug: Any) -> str:
    """Normalize a raw header value for case-insensitive lookup (P2 R1-12)."""
    if not isinstance(slug, str):
        return ""
    return slug.strip().lower()


def slug_cache_key(slug: str) -> str:
    """Return the canonical L2 key for a tenant slug."""
    return f"tenant:slug:{normalize_slug(slug)}"


def negative_cache_key(slug: str) -> str:
    """Return the canonical L2 negative-cache key for a tenant slug."""
    return f"tenant:negative:{normalize_slug(slug)}"


def tenant_cache_data_from_model(tenant: TenantLike) -> dict[str, Any]:
    """Build the minimal cache payload for a tenant row.

    Field set matches the startup warmer exactly (id/slug/name/is_active)
    — no counters or flags, which have their own authoritative stores.
    """
    return {
        "id": str(tenant.id),
        "slug": tenant.slug,
        "name": tenant.name,
        "is_active": tenant.is_active,
    }


def tenant_context_from_cache_data(slug: str, data: dict[str, Any]) -> TenantContext:
    """Reconstruct a :class:`TenantContext` from a cached dict.

    Sync (zero awaits) + frozen parsed-object memo: ``TenantContext`` is
    frozen+slots so sharing one instance across requests is safe and skips
    the ``uuid.UUID`` re-parse on repeat L1 hits. Every
    ``_L1_TENANT_CACHE`` write pairs with a parsed pop, and
    :func:`invalidate_tenant_l1` drops both, so the memo tracks the dict.
    """
    parsed = _L1_TENANT_PARSED.get(slug)
    if parsed is None:
        tenant_id = data["id"]
        if isinstance(tenant_id, str):
            tenant_id = uuid.UUID(tenant_id)
        parsed = TenantContext(
            tenant_id=tenant_id,
            tenant_slug=data["slug"],
            tenant_name=data.get("name", ""),
            is_active=data["is_active"],
        )
        # P2-1 (3.3): Never memoize reserved sentinel payloads in _L1_TENANT_PARSED.
        if not is_reserved_tenant(slug=parsed.tenant_slug, tenant_id=parsed.tenant_id):
            _L1_TENANT_PARSED[slug] = parsed
    return parsed


def _reject_if_reserved(context: TenantContext | None) -> TenantContext | None:
    """Return None when a resolved TenantContext belongs to a reserved sentinel."""
    if context is None or is_reserved_tenant(slug=context.tenant_slug, tenant_id=context.tenant_id):
        return None
    return context


async def _purge_reserved_tenant_caches(slug: str, cache_key: str, client: Any) -> None:
    """Drop local and L2 cache entries when a DB row resolves to a reserved tenant (Wave 2 P2-2)."""
    _L1_TENANT_CACHE.pop(slug, None)
    _L1_TENANT_PARSED.pop(slug, None)
    if client and hasattr(client, "delete"):
        from redis.exceptions import RedisError

        try:
            await client.delete(cache_key)
        except (RedisError, OSError, RuntimeError, TypeError, ValueError) as e:
            logger.warning("tenant_l2_reserved_cleanup_failed", error=str(e))


def _parse_l1_entry(slug: str, data: dict[str, Any]) -> TenantContext | None:
    """Parse a cached tenant payload, dropping the entry when it cannot be parsed.

    A corrupt L1 entry (an id that is not a UUID, a missing key) must not
    turn EVERY request for that slug into a 500 until the TTL ages the entry
    out. The entry is dropped HERE — at the point of detection — so the
    lookup falls through to L2/L3 and the next write repairs the cache.

    Args:
        slug: The slug the entry is cached under.
        data: The cached payload.

    Returns:
        The parsed context, or None when the payload was corrupt. A corrupt
        entry has already been removed from the L1 cache (and from the parsed
        memo) by the time None is returned.
    """
    try:
        return _reject_if_reserved(tenant_context_from_cache_data(slug, data))
    except Exception as e:  # noqa: BLE001 - a corrupt entry must not break resolution
        logger.warning("tenant_l1_cache_entry_corrupt", slug=slug, error=str(e))
        invalidate_tenant_l1(slug)
        return None


async def resolve_tenant_by_slug(
    slug: str,
    *,
    session_factory: Any | None = None,
    redis_client: Any = _UNSET,
) -> TenantContext | None:
    """Resolve a tenant slug through L1 → L2 → DB (returns ``TenantContext``).

    Args:
        slug: Normalized tenant slug (already lower-cased/stripped by the
            caller; re-normalized defensively via key helpers).
        session_factory: DB session factory for the L3 fallback. Defaults
            to this module's :data:`local_session` at call time (so patches
            of ``src.app.core.tenancy.resolver.local_session`` apply); the
            middleware passes its own module-global ``local_session`` so
            patches of ``src.app.middleware.tenant.local_session`` keep
            working.
        redis_client: L2 client override. ``_UNSET`` (default) acquires via
            :func:`get_redis` at call time; an explicit ``None`` forces the
            L2 off. The middleware passes its own module-global
            ``get_redis()`` result so patches of
            ``src.app.middleware.tenant.get_redis`` (and, through it,
            ``utils.cache.client``) keep working.

    Returns:
        The resolved :class:`TenantContext`, or ``None`` for an invalid,
        unknown, or negatively-cached slug.
    """
    slug = normalize_slug(slug)
    if not is_valid_slug(slug):
        return None
    if is_reserved_tenant(slug=slug):
        logger.warning("tenant_resolution_reserved_slug_rejected", slug=slug)
        return None

    # L1: in-memory caches. D.6: the negative marker lives in its OWN cache, so
    # a slug scanner can no longer evict real tenants from the positive one.
    if slug in _L1_TENANT_NEGATIVE:
        # Negative entry: the tenant is known to be missing, so the database is
        # not consulted for it.
        return None
    if slug in _L1_TENANT_CACHE:
        cached_data = _L1_TENANT_CACHE[slug]
        context = _parse_l1_entry(slug, cached_data)
        if context is not None:
            return context
        # The entry was corrupt and has been dropped — fall through to L2/L3
        # instead of failing every request for this slug until the TTL
        # ages the bad entry out.

    # L2/L3 under the per-slug stampede lock.
    async with _get_tenant_lock(slug) as lock:
        async with lock:
            if slug in _L1_TENANT_NEGATIVE:
                return None
            if slug in _L1_TENANT_CACHE:
                data = _L1_TENANT_CACHE[slug]
                context = _parse_l1_entry(slug, data)
                if context is not None:
                    return context
                # The entry was corrupt and has been dropped — fall through
                # to L2/L3 (the same self-healing path as the first read).

            cache_key = slug_cache_key(slug)

            client = get_redis() if redis_client is _UNSET else redis_client
            if client:
                try:
                    neg_key = negative_cache_key(slug)
                    # P7: negative marker + cached tenant in ONE pipeline RTT.
                    pipe = client.pipeline(transaction=False)
                    pipe.exists(neg_key)
                    pipe.get(cache_key)
                    neg_exists, cached = await pipe.execute()
                    if neg_exists:
                        _L1_TENANT_NEGATIVE[slug] = True
                        _L1_TENANT_CACHE.pop(slug, None)
                        _L1_TENANT_PARSED.pop(slug, None)
                        return None
                    if cached:
                        data = json_loads(cached)
                        if not isinstance(data, dict):
                            raise ValueError("Corrupt tenant cache payload: expected dict")
                        # P2-1 (3.3): Drop any stale parsed memo BEFORE validating the
                        # fresh L2 payload so dict-expiry refills never return a stale
                        # TenantContext, and validate/reject reserved tenants BEFORE
                        # populating _L1_TENANT_CACHE or _L1_TENANT_PARSED.
                        _L1_TENANT_PARSED.pop(slug, None)
                        context = _reject_if_reserved(tenant_context_from_cache_data(slug, data))
                        if context is None:
                            # P1 (R1-01): Delete the poisoned L2 entry so the lookup
                            # self-heals via DB instead of repeating L2 hits for 300s
                            # (never write a negative marker for a real tenant slug).
                            logger.warning("tenant_l2_cache_reserved_payload_purged", slug=slug)
                            if hasattr(client, "delete"):
                                await client.delete(cache_key)
                        else:
                            _L1_TENANT_CACHE[slug] = data
                            return context
                except Exception as e:  # noqa: BLE001 - L2 miss falls to DB
                    logger.warning("tenant_l2_cache_read_failed", error=str(e))

            # L3: database fallback.
            # P0.3: ``tenants`` is NOT in TENANT_TABLES (migration 08) and has
            # no RLS policy, so wrapping this lookup in ``bypass_rls()`` checked
            # out a second DB connection and flooded rls_audit_log for zero
            # security benefit. Assert a clean unscoped RLS context before and
            # after the query instead.
            factory = session_factory if session_factory is not None else local_session
            async with factory() as session:
                from src.app.core.db.rls import clear_rls_context

                # Row type from the application seam; see core.tenancy.models.
                tenant_model = require_tenant_model()
                stmt = select(tenant_model).where(tenant_model.slug == slug)
                conn = await session.connection()
                await clear_rls_context(conn)
                result = await session.execute(stmt)
                tenant = result.scalar_one_or_none()

                # SECURITY: clear RLS context before returning conn to pool.
                try:
                    conn = await session.connection()
                    await clear_rls_context(conn)
                except Exception as e:  # noqa: BLE001 - cleanup best-effort
                    logger.warning("tenant_rls_context_clear_failed", error=str(e))

                # Wave 2 P2-2 (R1-64): Reject reserved DB rows BEFORE populating
                # _L1_TENANT_CACHE or L2 Redis so purging a reserved entry
                # actually converges instead of immediately re-caching it.
                resolved_ctx = (
                    _reject_if_reserved(TenantContext.from_model(cast("TenantLike", tenant)))
                    if tenant is not None
                    else None
                )
                if tenant is not None and resolved_ctx is None:
                    await _purge_reserved_tenant_caches(slug, cache_key, client)
                    return None

                cache_data: dict[str, Any] | None = None
                if tenant:
                    cache_data = tenant_cache_data_from_model(tenant)

                try:
                    if cache_data is not None:
                        _L1_TENANT_CACHE[slug] = cache_data
                        _L1_TENANT_NEGATIVE.pop(slug, None)
                    else:
                        # D.6: the marker goes to its own cache; the positive
                        # entry is dropped so a stale payload cannot shadow it.
                        _L1_TENANT_NEGATIVE[slug] = True
                        _L1_TENANT_CACHE.pop(slug, None)
                    _L1_TENANT_PARSED.pop(slug, None)
                except Exception as e:  # noqa: BLE001 - cache write best-effort
                    logger.warning("tenant_l1_cache_write_failed", error=str(e))

                if client:
                    try:
                        if cache_data:
                            # B4: canonical 300s TTL — a 3600s entry could
                            # overwrite a concurrent deactivation's
                            # re-cached is_active=False for a full hour.
                            await client.setex(cache_key, TENANT_CACHE_TTL, json_dumps(cache_data))
                            await client.delete(negative_cache_key(slug))
                        else:
                            from src.app.core.config import settings

                            await client.setex(
                                negative_cache_key(slug),
                                settings.redis_cache.TENANT_NEGATIVE_CACHE_TTL,
                                "1",
                            )
                    except Exception as e:  # noqa: BLE001 - cache write best-effort
                        logger.warning("tenant_l2_cache_write_failed", error=str(e))

                return resolved_ctx


__all__ = [
    "MAX_SLUG_LENGTH",
    "RESERVED_TENANT_IDS",
    "RESERVED_TENANT_SLUGS",
    "TENANT_CACHE_TTL",
    "invalidate_tenant_l1",
    "is_reserved_tenant",
    "is_valid_slug",
    "negative_cache_key",
    "normalize_slug",
    "publish_tenant_l1_invalidation",
    "resolve_tenant_by_slug",
    "slug_cache_key",
    "tenant_cache_data_from_model",
    "tenant_context_from_cache_data",
]
