"""Feature flags service with BaseService pattern (P3.2.3: relational single source of truth).

The decision module for feature flags. It owns registry/override precedence,
typed and boolean parsing, per-key singleflight, and cache invalidation.
Legacy ``Tenant.feature_flags`` JSONB storage was retired in Phase 3; all
tenant-level flags live in the RLS-protected ``feature_flag_overrides`` table.

Precedence, highest wins: tenant override
(``FeatureFlagOverride.custom_value``) -> registry default
(``FeatureFlag.default_value``) -> the caller's ``default``.
"""

import asyncio
from collections.abc import Awaitable, Sequence
from contextlib import AsyncExitStack
from typing import Any, TypeVar, cast

T = TypeVar("T")
from uuid import UUID

from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from src.app.core.cache import build_tenant_key
from src.app.core.cache.client import (
    cache_client,  # P2: ONE Redis access surface (adapter resolves the client at call time)
)
from src.app.core.cache.warmer import warmer
from src.app.core.db.scoped import execute_scoped
from src.app.core.json_utils import json_dumps, json_loads
from src.app.core.logger import get_logger
from src.app.core.redis_provider import get_redis  # warmer pipeline only (see warm_feature_flags)
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.core.utils.user_utils import get_user_attr
from src.app.modules._base import BaseService, ModelNotFoundError
from src.app.modules.feature_flags.crud import crud_feature_flag_overrides, crud_feature_flags
from src.app.modules.feature_flags.models import FeatureFlag, FeatureFlagOverride
from src.app.modules.feature_flags.schemas import (
    FeatureFlagCreate,
    FeatureFlagOverrideCreate,
    FeatureFlagOverrideUpdate,
    FeatureFlagRead,
    FeatureFlagUpdate,
)
from src.app.shared.exceptions import DuplicateError

logger = get_logger(__name__)

CACHE_TTL = 300  # 5 minutes
# Process-local invalidation epoch (P1-6 + P2 R1-24): closes same-worker
# read-vs-invalidation races on cache backfills. Cross-worker staleness is
# bounded by CACHE_TTL (300s) and direct Redis deletions on writes.
_flag_invalidation_epoch: int = 0


def parse_flag_bool(value: Any) -> bool:
    """Accept only boolean values, integer 1, and case-insensitive true/1 text.

    False/0 and unsupported typed values evaluate to False, never truthiness.
    Redis bytes use the same contract without decoding arbitrary content.
    """
    if isinstance(value, str | bytes):
        return value.lower() in ("true", "1", b"true", b"1")
    return value is True or (type(value) is int and value == 1)


def _override_effective_value(override: FeatureFlagOverride | dict[str, Any] | None) -> tuple[bool, Any]:
    """Resolve a tenant override into ``(supplied, value)``.

    Shared by the typed path (``get_flag_value``) and the boolean path
    (``is_enabled``), which differed only in what they did with the leaf. The
    ``custom_value`` dict shape — ``value`` preferred over ``enabled`` — is
    walked here once, so the two paths cannot disagree about which key wins.

    ``(False, None)`` means no override supplied a value and the registry
    default applies.
    """
    if override is None:
        return False, None
    custom_value = get_user_attr(override, "custom_value")
    if custom_value is None:
        return False, None
    if isinstance(custom_value, dict):
        if "value" in custom_value:
            return True, custom_value["value"]
        if "enabled" in custom_value:
            return True, custom_value["enabled"]
    return True, custom_value


# P2.19 FIX: per-key singleflight locks for the manual feature-flag caches.
# On a cold key under burst traffic, N concurrent requests would each miss
# the cache and hit the DB (classic cache stampede). These locks serialize
# the cache-miss path so only one coroutine per key loads from the DB; the
# others wait and then read the freshly-written cache value.
_flag_cache_locks: dict[str, asyncio.Lock] = {}

# F37: bound the singleflight lock table (cardinality = tenants x flags).
# Evicting a live lock only loses batching for one miss, never correctness
# (the next contender creates a fresh lock), so FIFO eviction is safe.
_FLAG_LOCK_CAP = 4096


def _get_or_create_flag_lock(key: str) -> asyncio.Lock:
    """Return (or create with bounded FIFO eviction) the per-key singleflight lock."""
    lock = _flag_cache_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        if len(_flag_cache_locks) >= _FLAG_LOCK_CAP:
            for old in list(_flag_cache_locks)[: _FLAG_LOCK_CAP // 10]:
                _flag_cache_locks.pop(old, None)
        _flag_cache_locks[key] = lock
    return lock


async def _with_flag_lock[T](key: str, coro: Awaitable[T]) -> T:
    """Run `coro` under a per-key lock (singleflight)."""
    async with _get_or_create_flag_lock(key):
        return await coro


def _decision_lock_keys(tenant_id: UUID, feature_names: Sequence[str]) -> list[str]:
    """Return every singleflight lock key a tenant flag/override mutation can invalidate (P2-7)."""
    keys = [build_tenant_key("features", tenant_id)]
    for name in feature_names:
        keys.append(build_tenant_key(f"feature:{name}", tenant_id))
        keys.append(build_tenant_key(f"feature_value:{name}", tenant_id))
    return keys


async def _with_flag_locks[T](keys: Sequence[str], coro: Awaitable[T]) -> T:
    """Acquire multiple per-key singleflight locks iteratively in deterministic sorted order (Wave 2 P2-16)."""
    ordered = sorted(set(keys))
    if not ordered:
        return await coro
    async with AsyncExitStack() as stack:
        for key in ordered:
            await stack.enter_async_context(_get_or_create_flag_lock(key))
        return await coro


def reset_feature_flag_locks() -> None:
    """Drop the per-key singleflight locks (test isolation).

    D9: an ``asyncio.Lock`` is bound to the event loop that first awaits
    it, so a function-scoped test loop raises "bound to a different event
    loop" when a lock created in an earlier test is reused. Production has
    one loop per process, so this is a test-only hook.
    """
    _flag_cache_locks.clear()


_FEATURE_FLAG_INIT_FIELDS: frozenset[str] = frozenset(
    {"id", "key", "description", "default_value", "value_type", "flag_metadata", "is_system"}
)
_FEATURE_FLAG_POST_INIT_FIELDS: tuple[str, ...] = ("uuid", "created_at", "updated_at")


def _hydrate_feature_flag(data: dict[str, Any]) -> FeatureFlag:
    """Build a detached ``FeatureFlag`` from a full DB/cache row dict (P0.5).

    ``FeatureFlag`` inherits ``MappedAsDataclass`` with ``uuid``,
    ``created_at``, and ``updated_at`` declared ``init=False``. Passing the
    full dict from FastCRUD or Redis straight into ``FeatureFlag(**data)``
    raises ``TypeError`` at runtime. Populate initable fields through the
    constructor and hydrate ``init=False`` columns via ``set_committed_value``.
    """
    init_kwargs = {k: v for k, v in data.items() if k in _FEATURE_FLAG_INIT_FIELDS}
    flag = FeatureFlag(**init_kwargs)
    for attr in _FEATURE_FLAG_POST_INIT_FIELDS:
        if attr in data:
            set_committed_value(flag, attr, data[attr])
    return flag


class FeatureFlagService(BaseService[FeatureFlag]):
    """Service for managing feature flags using BaseService pattern."""

    def __init__(self, db: AsyncSession):
        super().__init__(model=FeatureFlag, db=db, select_schema=FeatureFlagRead)
        self.crud = crud_feature_flags
        self.override_crud = crud_feature_flag_overrides

    # =========================================================================
    # Core Flag Operations
    # =========================================================================

    async def get_flag_by_key(self, key: str) -> FeatureFlag:
        """
        Get a feature flag by its unique key.

        Args:
            key: Unique feature flag key

        Returns:
            FeatureFlag entity

        Raises:
            ModelNotFoundError: If flag doesn't exist
        """
        result = await self.crud.get(db=self.db, key=key)
        if not result:
            raise ModelNotFoundError("FeatureFlag", key)
        flag: FeatureFlag = result  # type: ignore[assignment]
        return flag

    async def get_flag_by_key_or_none(self, key: str) -> FeatureFlag | None:
        """Get a feature flag by key, returns None if not found.
        First checks the global feature flag cache warmed by the application.
        """
        # P2: routed through cache_client — the adapter resolves the shared
        # client at call time and no-ops when Redis is down, so the explicit
        # None-guard is gone. Q-M3 warning semantics preserved below.
        try:
            cache_key = f"feature_flag:{key}"
            cached = await cache_client.get(cache_key)
            if cached:
                data = json_loads(cached)
                # Return an actual FeatureFlag model to satisfy type checker,
                # but it's detached from session (P0.5: safe init=False hydration).
                return _hydrate_feature_flag(data)
        except Exception as e:
            # Q-M3: cache read failure is production-relevant (serves stale
            # defaults while degraded) — warn, don't hide at debug.
            logger.warning("Feature flag cache get failed", key=key, error=str(e))

        # P2 (R1-56): Snapshot epoch before DB read so a concurrent update/delete
        # invalidation cannot be overwritten by a stale registry backfill.
        epoch_before = _flag_invalidation_epoch
        result = await self.crud.get(db=self.db, key=key)
        if result is None:
            return None
        flag: FeatureFlag = result  # type: ignore[assignment]
        # P1-6 (21.1): Write DB miss back to Redis with CACHE_TTL so global
        # feature_flag:{key} cache stays warm beyond 5 minutes after boot.
        if _flag_invalidation_epoch == epoch_before:
            from redis.exceptions import RedisError

            try:
                flag_data = {
                    "id": get_user_attr(flag, "id"),
                    "key": get_user_attr(flag, "key"),
                    "description": get_user_attr(flag, "description"),
                    "default_value": get_user_attr(flag, "default_value"),
                    "value_type": get_user_attr(flag, "value_type"),
                    "flag_metadata": get_user_attr(flag, "flag_metadata") or {},
                    "is_system": get_user_attr(flag, "is_system", False),
                }
                await cache_client.set(f"feature_flag:{key}", json_dumps(flag_data, as_str=True), ttl=CACHE_TTL)
                # Wave 2 P2-16 (R1-20): Re-check invalidation epoch after yielding
                # to cache_client.set() so a concurrent update/delete cannot be
                # shadowed by a stale backfill.
                if _flag_invalidation_epoch != epoch_before:
                    await cache_client.delete(f"feature_flag:{key}")
            except (RedisError, OSError, TimeoutError, ValueError, TypeError) as e:
                logger.warning("Feature flag cache backfill failed", key=key, error=str(e))
        return flag

    async def create_flag(self, data: FeatureFlagCreate) -> FeatureFlag:
        """
        Create a new feature flag.

        Args:
            data: Feature flag creation data

        Returns:
            Created FeatureFlag entity
        """
        # C-4/B8 + P1-6 (21.3) + P2 (R1-25): Convert only unique-key IntegrityError
        # violations into 409 DuplicateError; re-raise other integrity errors (NOT NULL/CHECK/FK).
        try:
            await self.create(**data.model_dump())
        except IntegrityError as exc:
            await self.db.rollback()
            orig = getattr(exc, "orig", exc)
            pgcode = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
            # Wave 2 P2-16 (R1-61): Match against DB driver error (`orig`) ONLY —
            # `str(exc)` embeds SQL & bound parameters, so a user key like
            # "unique_flag" on a NOT NULL error could misclassify as 409.
            # Inspect constraint_name / column markers (`(key)=` vs `(uuid)=`)
            # so a legitimate flag key containing "uuid" (e.g. "uuid_support")
            # is not misclassified as a 500 on fallback branches.
            constraint_name = str(getattr(orig, "constraint_name", "") or "").lower()
            err_text = str(orig).lower()
            key_markers = ("idx_feature_flag_key", "feature_flags_key_key", "uq_feature_flags_key")
            uuid_markers = (
                "uq_feature_flags_uuid",
                "feature_flags_uuid_key",
                "idx_feature_flag_uuid",
                "idx_feature_flags_uuid",
                "(uuid)=",
                "feature_flags.uuid",
            )
            is_uuid_dup = any(m in constraint_name for m in uuid_markers) or any(
                m in err_text for m in uuid_markers
            )
            is_key_detail = "(key)=" in err_text or "feature_flags.key" in err_text
            is_key_dup = (
                constraint_name in key_markers
                or any(m in err_text for m in key_markers)
                or (pgcode == "23505" and (is_key_detail or not is_uuid_dup))
                or (
                    ("unique" in err_text or "duplicate" in err_text)
                    and "feature_flags" in err_text
                    and "key" in err_text
                    and (is_key_detail or not is_uuid_dup)
                )
            )
            if is_key_dup:
                raise DuplicateError("key", data.key) from exc
            raise
        result = await self.crud.get(db=self.db, key=data.key)
        if result is None:
            raise ModelNotFoundError("FeatureFlag", data.key)
        # C-4 / P0.5: dict-shaped results hydrated safely (skipping init=False
        # columns on constructor, populating via set_committed_value).
        if isinstance(result, dict):
            return _hydrate_feature_flag(result)
        return result  # type: ignore[return-value]

    async def update_flag(self, flag_id: int, data: FeatureFlagUpdate) -> FeatureFlag:
        """
        Update an existing feature flag.

        Args:
            flag_id: ID of the flag to update
            data: Update data

        Returns:
            Updated FeatureFlag entity

        Raises:
            ModelNotFoundError: If flag doesn't exist
        """
        # C-4/B8: FastCRUD.update returns None unless return_columns is
        # passed (verified against fastcrud 0.20.1 execution.py) — the
        # old `if not flag: raise` therefore 404'd every real update.
        # Re-read the row after the write to source both the not-found
        # decision and the returned entity.
        # crud.update directly: this method re-reads below for the ORM entity
        # (its return contract), so the typed BaseService path would re-read twice.
        await self.crud.update(db=self.db, object=data.model_dump(exclude_unset=True), id=flag_id)
        flag = await self.crud.get(db=self.db, id=flag_id)
        if flag is None:
            raise ModelNotFoundError("FeatureFlag", flag_id)

        flag_key = flag.key if not isinstance(flag, dict) else flag.get("key")
        if flag_key:
            try:
                await cache_client.delete(f"feature_flag:{flag_key}")
                # F1: registry mutations must purge per-tenant decisions
                # fleet-wide — tenant:*:feature:{key} / :features /
                # :feature_value:{key} survive 300s otherwise.
                await self._purge_registry_caches(flag_key)
            except Exception as e:
                # Q-M3: failed invalidation leaves stale flag values until TTL
                # — warn with the flag key so operators can flush manually.
                logger.warning("Feature flag cache invalidation failed", flag_key=flag_key, error=str(e))

        # C-4 / P0.5: dict-shaped results hydrated safely (skipping init=False
        # columns on constructor, populating via set_committed_value).
        if isinstance(flag, dict):
            return _hydrate_feature_flag(flag)
        return flag  # type: ignore[return-value]

    async def delete_flag(self, flag_id: int) -> None:
        """
        Delete a feature flag.

        P1-6 (21.2): Delete from PostgreSQL FIRST, then invalidate Redis caches
        so concurrent readers cannot repopulate the deleted flag before commit
        and a failed DB delete never drops live cache entries.
        """
        result = await self.crud.get(db=self.db, id=flag_id)
        flag_key = (result.key if not isinstance(result, dict) else result.get("key")) if result else None
        await self.delete(flag_id)
        if flag_key:
            try:
                await cache_client.delete(f"feature_flag:{flag_key}")
                await self._purge_registry_caches(flag_key)
            except Exception as e:
                logger.warning("Feature flag cache invalidation failed", flag_key=flag_key, error=str(e))

    # =========================================================================
    # Override Operations
    # =========================================================================

    async def get_override(self, feature_flag_id: int, tenant_id: UUID) -> FeatureFlagOverride | None:
        """Get a feature flag override for a tenant."""
        result = await self.override_crud.get(db=self.db, feature_flag_id=feature_flag_id, tenant_id=tenant_id)
        if result is None:
            return None
        override: FeatureFlagOverride = result  # type: ignore[assignment]
        return override

    async def create_override(self, data: FeatureFlagOverrideCreate) -> FeatureFlagOverride:
        """Create a feature flag override."""
        result = await self.override_crud.create(db=self.db, object=data.model_dump())
        override: FeatureFlagOverride = result  # type: ignore[assignment]

        # Invalidate cache
        ff_id = override.get("feature_flag_id") if isinstance(override, dict) else override.feature_flag_id
        t_id = override.get("tenant_id") if isinstance(override, dict) else override.tenant_id

        if ff_id and t_id:
            flag = await self.db.get(FeatureFlag, ff_id)
            if flag and flag.key:
                await _with_flag_locks(
                    _decision_lock_keys(t_id, [flag.key]),
                    self._invalidate_cache(t_id, flag.key),
                )

        return override

    async def update_override(self, override_id: int, data: FeatureFlagOverrideUpdate) -> FeatureFlagOverride | None:
        """Update a feature flag override.

        Tenant isolation is enforced by TenantAwareCRUD.update, which auto-injects
        the current tenant_id into the WHERE clause so a caller can only mutate
        their own tenant's override (IDOR-safe).
        """
        # Re-read to source the entity, exactly as update_flag does above.
        # Without it the write lands but the cache invalidation below is
        # unreachable. update() returns the row only when asked for
        # return_columns (P1-4 changed it to forward FastCRUD's return rather
        # than discard it), so a re-read is the portable way to source the
        # entity regardless of schema.
        await self.override_crud.update(db=self.db, id=override_id, object=data.model_dump(exclude_unset=True))
        result = await self.override_crud.get(db=self.db, id=override_id)
        if result is None:
            return None
        override: FeatureFlagOverride = result  # type: ignore[assignment]

        # Invalidate cache
        ff_id = override.get("feature_flag_id") if isinstance(override, dict) else override.feature_flag_id
        t_id = override.get("tenant_id") if isinstance(override, dict) else override.tenant_id

        if ff_id and t_id:
            flag = await self.db.get(FeatureFlag, ff_id)
            if flag and flag.key:
                await _with_flag_locks(
                    _decision_lock_keys(t_id, [flag.key]),
                    self._invalidate_cache(t_id, flag.key),
                )

        return override

    async def delete_override(self, override_id: int) -> None:
        """Delete a feature flag override (P1-6 21.2: invalidate AFTER DB deletion)."""
        override = await self.override_crud.get(db=self.db, id=override_id)
        ff_id = None
        t_id = None
        if override:
            ff_id = override.get("feature_flag_id") if isinstance(override, dict) else override.feature_flag_id
            t_id = override.get("tenant_id") if isinstance(override, dict) else override.tenant_id

        await self.override_crud.delete(db=self.db, id=override_id)

        if ff_id and t_id:
            flag = await self.db.get(FeatureFlag, ff_id)
            if flag and flag.key:
                await _with_flag_locks(
                    _decision_lock_keys(t_id, [flag.key]),
                    self._invalidate_cache(t_id, flag.key),
                )

    # =========================================================================
    # Tenant Feature Flags (Relational Override Store — P3.2.3)
    # =========================================================================

    @staticmethod
    def _infer_value_type(value: Any) -> str:
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, int | float):
            return "number"
        if isinstance(value, str):
            return "string"
        return "json"

    async def _ensure_flag_id(self, feature_name: str, value: Any) -> int:
        """Resolve or create a registry ``FeatureFlag`` row for ``feature_name``."""
        from src.app.shared.exceptions import ValidationError

        normalized_name = feature_name.strip()
        if not normalized_name or len(normalized_name) > 100:
            raise ValidationError("Feature flag key must be between 1 and 100 characters.")

        existing_id = (
            await self.db.execute(select(FeatureFlag.id).where(FeatureFlag.key == normalized_name))
        ).scalar_one_or_none()
        if existing_id is not None:
            return int(existing_id)

        try:
            async with self.db.begin_nested():
                res = await self.db.execute(
                    insert(FeatureFlag)
                    .values(
                        key=normalized_name,
                        description=None,
                        default_value=False,
                        value_type=self._infer_value_type(value),
                        flag_metadata={},
                        is_system=False,
                    )
                    .returning(FeatureFlag.id)
                )
                return int(res.scalar_one())
        except IntegrityError as exc:
            race_id = (
                await self.db.execute(select(FeatureFlag.id).where(FeatureFlag.key == normalized_name))
            ).scalar_one_or_none()
            if race_id is None:
                raise ModelNotFoundError("FeatureFlag", normalized_name) from exc
            return int(race_id)

    async def _upsert_tenant_override(self, tenant_id: UUID, feature_name: str, value: Any) -> None:
        """Upsert a tenant's ``FeatureFlagOverride`` row for ``feature_name``."""
        flag_id = await self._ensure_flag_id(feature_name, value)
        stmt = (
            select(FeatureFlagOverride)
            .where(
                FeatureFlagOverride.tenant_id == tenant_id,
                FeatureFlagOverride.feature_flag_id == flag_id,
            )
            .with_for_update()
        )
        res = await execute_scoped(
            stmt,
            db=self.db,
            model=FeatureFlagOverride,
            scope=ExplicitTenant(tenant_id=tenant_id, reason="feature_flags:upsert_override"),
        )
        override = res.scalar_one_or_none()
        if override is not None:
            override.custom_value = {"value": value}
        else:
            try:
                async with self.db.begin_nested():
                    await self.db.execute(
                        insert(FeatureFlagOverride).values(
                            tenant_id=tenant_id,
                            feature_flag_id=flag_id,
                            custom_value={"value": value},
                            reason=None,
                        )
                    )
            except IntegrityError:
                conflict = (
                    await execute_scoped(
                        stmt,
                        db=self.db,
                        model=FeatureFlagOverride,
                        scope=ExplicitTenant(tenant_id=tenant_id, reason="feature_flags:upsert_override"),
                    )
                ).scalar_one_or_none()
                if conflict is not None:
                    conflict.custom_value = {"value": value}

    async def get_tenant_flags(self, tenant_id: UUID) -> dict[str, Any]:
        """Get all overridden feature flags for a tenant from ``feature_flag_overrides``."""
        cache_key = build_tenant_key("features", tenant_id)

        try:
            cached_value = await cache_client.get(cache_key)
            if cached_value:
                return cast("dict[str, Any]", json_loads(cached_value))
        except Exception as e:
            logger.warning("Feature flag tenant cache get failed", cache_key=cache_key, error=str(e))

        async def _load() -> dict[str, Any]:
            try:
                cached_value = await cache_client.get(cache_key)
                if cached_value:
                    return cast("dict[str, Any]", json_loads(cached_value))
            except Exception as e:
                logger.warning("Tenant feature flags cache get failed", cache_key=cache_key, error=str(e))

            # P2 (R1-72): Snapshot invalidation epoch before DB read so a concurrent
            # override mutation cannot be overwritten by a stale tenant map fill.
            epoch_before = _flag_invalidation_epoch
            stmt = (
                select(FeatureFlag.key, FeatureFlagOverride.custom_value)
                .join(FeatureFlag, FeatureFlag.id == FeatureFlagOverride.feature_flag_id)
                .where(FeatureFlagOverride.tenant_id == tenant_id)
            )
            result = await execute_scoped(
                stmt,
                db=self.db,
                model=FeatureFlagOverride,
                scope=ExplicitTenant(tenant_id=tenant_id, reason="feature_flags:get_tenant_flags"),
            )
            flags: dict[str, Any] = {}
            rows: Sequence[Any] = result.all()
            for row in rows:
                key, custom_value = row[0], row[1]
                supplied, eff_val = _override_effective_value({"custom_value": custom_value})
                if supplied:
                    flags[str(key)] = eff_val

            if _flag_invalidation_epoch == epoch_before:
                try:
                    await cache_client.set(cache_key, json_dumps(flags, as_str=True), ttl=CACHE_TTL)
                    if _flag_invalidation_epoch != epoch_before:
                        await cache_client.delete(cache_key)
                except Exception as e:
                    logger.warning("Tenant feature flags cache write failed", cache_key=cache_key, error=str(e))
            return flags

        return await _with_flag_lock(cache_key, _load())

    async def get_flag_value(self, tenant_id: UUID, feature_name: str, default: Any = None) -> Any:
        """Get the typed value of a feature flag for a tenant.

        Resolution order (P3.2.3): tenant override (``FeatureFlagOverride.custom_value``)
        → registry default (``FeatureFlag.default_value``) → caller ``default``.
        """
        cache_key = build_tenant_key(f"feature_value:{feature_name}", tenant_id)

        try:
            cached = await cache_client.get(cache_key)
            if cached is not None:
                return json_loads(cached)
        except Exception as e:
            logger.warning("Feature flag value cache get failed", cache_key=cache_key, error=str(e))

        async def _load() -> Any:
            try:
                cached = await cache_client.get(cache_key)
                if cached is not None:
                    return json_loads(cached)
            except Exception as e:
                logger.warning("Feature flag value cache get failed", cache_key=cache_key, error=str(e))

            epoch_before = _flag_invalidation_epoch
            value, cacheable = await self._resolve_flag_value(tenant_id, feature_name, default)

            if cacheable and _flag_invalidation_epoch == epoch_before:
                try:
                    await cache_client.set(cache_key, json_dumps(value, as_str=True), ttl=CACHE_TTL)
                    if _flag_invalidation_epoch != epoch_before:
                        await cache_client.delete(cache_key)
                except Exception as e:
                    logger.warning("Feature flag value cache write failed", cache_key=cache_key, error=str(e))
            return value

        return await _with_flag_lock(cache_key, _load())

    async def _resolve_flag_value(self, tenant_id: UUID, feature_name: str, default: Any = None) -> tuple[Any, bool]:
        """Uncached 2-tier precedence resolution (P3.2.3: override → registry → default)."""
        flag = await self.get_flag_by_key_or_none(feature_name)
        if flag is not None:
            flag_id = int(get_user_attr(flag, "id", 0))
            supplied, value = _override_effective_value(await self.get_override(flag_id, tenant_id))
            if supplied:
                return value, True
            return get_user_attr(flag, "default_value", False), True
        return default, False

    async def is_enabled(self, tenant_id: UUID, feature_name: str, default: bool = False) -> bool:
        """Check if a feature is enabled for a tenant (override → registry → default)."""
        cache_key = build_tenant_key(f"feature:{feature_name}", tenant_id)

        try:
            cached_value = await cache_client.get(cache_key)
            if cached_value is not None:
                return parse_flag_bool(cached_value)
        except Exception as e:
            logger.warning("Feature flag tenant cache get failed", cache_key=cache_key, error=str(e))

        async def _load() -> bool:
            try:
                cached_value = await cache_client.get(cache_key)
                if cached_value is not None:
                    return parse_flag_bool(cached_value)
            except Exception as e:
                logger.warning("Feature flag enabled-state cache get failed", cache_key=cache_key, error=str(e))

            epoch_before = _flag_invalidation_epoch
            enabled = default
            cacheable = False

            flag = await self.get_flag_by_key_or_none(feature_name)
            if flag:
                cacheable = True
                flag_id = int(get_user_attr(flag, "id", 0))
                flag_default = parse_flag_bool(get_user_attr(flag, "default_value", False))

                override = await self.get_override(flag_id, tenant_id)
                supplied, value = _override_effective_value(override)
                if supplied:
                    enabled = parse_flag_bool(value)
                else:
                    enabled = flag_default

            if cacheable and _flag_invalidation_epoch == epoch_before:
                try:
                    await cache_client.set(cache_key, str(enabled).lower(), ttl=CACHE_TTL)
                    if _flag_invalidation_epoch != epoch_before:
                        await cache_client.delete(cache_key)
                except Exception as e:
                    logger.warning("Feature flag enabled-state cache write failed", cache_key=cache_key, error=str(e))
            return enabled

        return await _with_flag_lock(cache_key, _load())

    async def update_tenant_flag(self, tenant_id: UUID, feature_name: str, value: Any) -> dict[str, Any]:
        """Set or update a single tenant feature flag via ``feature_flag_overrides`` (P3.2.3)."""

        async def _run() -> None:
            await self._upsert_tenant_override(tenant_id, feature_name, value)
            await self.db.commit()
            await self._invalidate_decision_keys(tenant_id, [feature_name])

        await _with_flag_locks(_decision_lock_keys(tenant_id, [feature_name]), _run())
        return {feature_name: value}

    async def delete_tenant_flag(self, tenant_id: UUID, flag_name: str) -> None:
        """Remove a tenant feature flag override (P3.2.3)."""

        async def _run() -> None:
            flag_id = (
                await self.db.execute(select(FeatureFlag.id).where(FeatureFlag.key == flag_name))
            ).scalar_one_or_none()
            if flag_id is None:
                raise ModelNotFoundError("FeatureFlag", flag_name)

            stmt = (
                select(FeatureFlagOverride)
                .where(
                    FeatureFlagOverride.tenant_id == tenant_id,
                    FeatureFlagOverride.feature_flag_id == int(flag_id),
                )
                .with_for_update()
            )
            res = await execute_scoped(
                stmt,
                db=self.db,
                model=FeatureFlagOverride,
                scope=ExplicitTenant(tenant_id=tenant_id, reason="feature_flags:delete_override"),
            )
            override = res.scalar_one_or_none()
            if override is None:
                raise ModelNotFoundError("FeatureFlag", flag_name)

            await self.db.delete(override)
            await self.db.commit()
            await self._invalidate_decision_keys(tenant_id, [flag_name])

        await _with_flag_locks(_decision_lock_keys(tenant_id, [flag_name]), _run())

    async def bulk_update_tenant_flags(self, tenant_id: UUID, flags: dict[str, Any]) -> dict[str, Any]:
        """Bulk upsert multiple tenant feature flag overrides in one transaction (P3.2.3)."""

        async def _run() -> None:
            for feature_name, value in flags.items():
                await self._upsert_tenant_override(tenant_id, feature_name, value)
            await self.db.commit()
            await self._invalidate_decision_keys(tenant_id, list(flags))

        await _with_flag_locks(_decision_lock_keys(tenant_id, list(flags)), _run())
        return dict(flags)

    # =========================================================================
    # Private Helpers
    # =========================================================================

    async def _invalidate_decision_keys(self, tenant_id: UUID, feature_names: Sequence[str]) -> None:
        """Evict every decision key a tenant-JSONB write can leave stale."""
        global _flag_invalidation_epoch
        _flag_invalidation_epoch += 1
        try:
            keys = _decision_lock_keys(tenant_id, feature_names)
            await cache_client.delete(*keys)
        except Exception as e:
            # Q-M3: failed invalidation leaves stale tenant flags until TTL —
            # warn with tenant + flag identifiers so operators can flush.
            logger.warning(
                "Tenant feature flag cache invalidation failed",
                tenant_id=str(tenant_id),
                feature_name=feature_names[0] if len(feature_names) == 1 else None,
                count=len(feature_names),
                error=str(e),
            )

    async def _invalidate_cache(self, tenant_id: UUID, feature_name: str | None = None) -> None:
        """Invalidate cache for tenant feature flags."""
        await self._invalidate_decision_keys(tenant_id, [feature_name] if feature_name else [])

    async def purge_registry_caches(self, flag_key: str) -> None:
        """Public seam to purge one registry flag's per-tenant decisions fleet-wide (P0-6)."""
        await self._purge_registry_caches(flag_key)

    async def _purge_registry_caches(self, flag_key: str) -> None:
        """Purge one registry row's per-tenant decisions fleet-wide (F1)."""
        global _flag_invalidation_epoch
        _flag_invalidation_epoch += 1
        client = cache_client.client
        if client is None:
            return
        try:
            keys_to_purge: list[str] = []
            for pattern in (
                f"tenant:*:feature:{flag_key}",
                f"tenant:*:feature_value:{flag_key}",
                "tenant:*:features",
            ):
                cursor = 0
                while True:
                    cursor, keys = await client.scan(cursor, match=pattern, count=500)
                    keys_to_purge.extend(keys)
                    if cursor == 0:
                        break
            if keys_to_purge:
                # P2-4 (21.4): Issue pipelined per-key UNLINK in bounded batches
                # instead of a single multi-key DEL for Redis Cluster slot safety.
                batch_size = 200
                for start in range(0, len(keys_to_purge), batch_size):
                    batch = keys_to_purge[start : start + batch_size]
                    async with client.pipeline(transaction=False) as pipe:
                        use_unlink = hasattr(pipe, "unlink")
                        for key in batch:
                            if use_unlink:
                                pipe.unlink(key)
                            else:
                                pipe.delete(key)
                        await pipe.execute()
        except Exception as e:
            logger.warning(
                "Feature flag registry purge failed",
                flag_key=flag_key,
                error=str(e),
            )


# ============================================================================
# Cache Warming
# ============================================================================


@warmer.register("feature_flags")
async def warm_feature_flags(session: AsyncSession) -> int:
    """Warm feature flags cache.

    Fetches all feature flags and stores them in Redis cache.
    Low-cardinality, high-read data perfect for caching.

    Args:
        session: Database session

    Returns:
        Number of flags cached
    """
    from sqlalchemy import select

    from src.app.modules.feature_flags.models import FeatureFlag

    query = select(FeatureFlag)
    result = await session.execute(query)
    flags = result.scalars().all()

    cached_count = 0
    # Pipeline bulk write keeps the raw client on purpose: tests patch the
    # provider seam, and the pipeline API has no adapter equivalent.
    redis_client = get_redis()
    if redis_client and flags:
        try:
            pipe = redis_client.pipeline()
            for flag in flags:
                cache_key = f"feature_flag:{flag.key}"
                # F28: warm every constructor-accepted column, not a subset.
                # Server-generated fields (uuid/created_at/updated_at) and
                # relationships are init=False, so a warmed dict can never
                # carry them — readers get a detached registry row and must
                # only use registry fields (key/id/default_value/value_type/
                # flag_metadata/is_system/description).
                flag_data = {
                    "id": flag.id,
                    "key": flag.key,
                    "description": flag.description,
                    "default_value": flag.default_value,
                    "value_type": flag.value_type,
                    "flag_metadata": flag.flag_metadata or {},
                    "is_system": flag.is_system,
                }
                pipe.setex(cache_key, CACHE_TTL, json_dumps(flag_data, as_str=True))
            await pipe.execute()
            cached_count = len(flags)

            logger.info("Warmed cache for feature flags", cached_count=cached_count)
        except Exception as e:
            logger.error("Failed to warm feature flags cache", error=e)
            return 0

    return cached_count
