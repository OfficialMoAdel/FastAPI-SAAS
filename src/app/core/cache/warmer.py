"""Cache Warmer for managing cache warming operations.

Provides a registry-based system for registering and executing cache warmers
with error handling and statistics tracking.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.db.database import local_session
from src.app.core.logger import get_logger
from src.app.core.tenancy.cache import TENANT_CACHE_TTL as _TENANT_CACHE_TTL
from src.app.core.tenancy.models import require_tenant_model
from src.app.core.tenancy.resolver import slug_cache_key, tenant_cache_data_from_model

logger = get_logger(__name__)

DEFAULT_TIMEOUT = 30.0

# Cache TTLs (in seconds)
# B4: tenant entries use the canonical 300s TTL (see core/tenancy/cache.py)
# so a warm entry cannot outlive a concurrent deactivation's re-cache by an
# hour.
TENANT_CACHE_TTL = _TENANT_CACHE_TTL


@dataclass
class CacheWarmingResult:
    """Results from cache warming operation."""

    tenants_cached: int = 0
    duration_ms: float = 0.0
    errors: list[str] | None = None


class CacheWarmer:
    """Registry-based cache warming system.

    Manages a collection of cache warmers with safe execution,
    error isolation, and comprehensive result tracking.
    """

    def __init__(self) -> None:
        self._warmers: dict[str, Callable[[AsyncSession], Awaitable[int]]] = {}

    def register(
        self, name: str
    ) -> Callable[[Callable[[AsyncSession], Awaitable[int]]], Callable[[AsyncSession], Awaitable[int]]]:
        """Decorator to register a cache warmer."""

        def decorator(func: Callable[[AsyncSession], Awaitable[int]]) -> Callable[[AsyncSession], Awaitable[int]]:
            if name in self._warmers:
                logger.warning("Overwriting existing warmer:", name=name)
            self._warmers[name] = func
            logger.debug("Registered cache warmer:", name=name)
            return func

        return decorator

    async def warm_all(
        self,
        session: AsyncSession | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> CacheWarmingResult:
        """Warm all registered caches.

        A single AsyncSession cannot serve concurrent operations, so when a
        caller-provided session is given the warmers run sequentially on it.
        When no session is provided, warmers run concurrently (P3-5
        Optimization), each with its own session.
        """
        start_time = time.time()
        result = CacheWarmingResult()
        errors: list[str] = []

        logger.info("cache_warming_started", start_time=start_time, warmers=len(self._warmers))

        async def _run_single_warmer(
            name: str, warmer_fn: Any, warmer_session: AsyncSession | None
        ) -> tuple[str, int | None, str | None]:
            warmer_start = time.time()
            try:
                if warmer_session is not None:
                    # The caller owns this session, so a failed warmer must not
                    # leave it in PendingRollbackError for the NEXT warmer.
                    # A SAVEPOINT unwinds only this warmer's work and keeps the
                    # session usable: a bare ``rollback()`` would also discard
                    # whatever the caller staged outside the warmer, and doing
                    # nothing let the second warmer fail for an unrelated
                    # reason — one real error reported twice, the second
                    # misattributed.
                    async with warmer_session.begin_nested():
                        cached_count = await asyncio.wait_for(warmer_fn(warmer_session), timeout=timeout)
                else:
                    from src.app.core.db.database import async_session_maker

                    async with async_session_maker() as owned_session:
                        cached_count = await asyncio.wait_for(warmer_fn(owned_session), timeout=timeout)

                warmer_duration = time.time() - warmer_start
                logger.info(
                    "warmer_success",
                    warmer=name,
                    items=cached_count,
                    duration=warmer_duration,
                )
                return name, cached_count, None

            except TimeoutError:
                warmer_duration = time.time() - warmer_start
                error_msg = f"{name}: Timeout after {timeout}s"
                logger.error(
                    "warmer_timeout",
                    warmer=name,
                    duration=warmer_duration,
                    error=error_msg,
                )
                return name, None, error_msg
            except Exception as e:
                warmer_duration = time.time() - warmer_start
                error_msg = f"{name}: {str(e)}"
                logger.error(
                    "warmer_error",
                    warmer=name,
                    duration=warmer_duration,
                    error=error_msg,
                    exc_info=True,
                )
                return name, None, error_msg

        # Run warmers sequentially on the caller's session (an AsyncSession must
        # not be shared across concurrent operations), or concurrently with
        # per-warmer sessions when none was provided.
        if session is not None:
            outcomes = [await _run_single_warmer(name, fn, session) for name, fn in self._warmers.items()]
        else:
            outcomes = await asyncio.gather(*(_run_single_warmer(name, fn, None) for name, fn in self._warmers.items()))

        for name, count, err in outcomes:
            if err is not None:
                errors.append(err)
            elif count is not None:
                if name == "tenant":
                    result.tenants_cached = count

        result.errors = errors if errors else None
        total_duration = time.time() - start_time
        result.duration_ms = total_duration * 1000

        logger.info(
            "cache_warming_finished",
            total_duration=total_duration,
            tenants=result.tenants_cached,
            errors=len(errors) if errors else 0,
        )

        return result

    async def warm_specific(
        self,
        name: str,
        session: AsyncSession,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> CacheWarmingResult:
        """Warm a specific cache."""
        result = CacheWarmingResult()
        errors: list[str] = []

        if name not in self._warmers:
            error_msg = f"Unknown cache warmer: {name}"
            logger.error("cache_warmer_unknown", warmer=name, error=error_msg)
            return CacheWarmingResult(errors=[error_msg])

        warmer_fn = self._warmers[name]
        start_time = time.time()

        try:
            # Same savepoint contract as ``_run_single_warmer``: the session is
            # caller-owned, so a failed warmer must not poison it. A savepoint
            # rolls back only the warmer's own statements.
            async with session.begin_nested():
                cached_count: int = await asyncio.wait_for(warmer_fn(session), timeout=timeout)
            duration = time.time() - start_time
            logger.info(
                "warmer_success",
                warmer=name,
                items=cached_count,
                duration=duration,
            )

            if name == "tenant":
                result.tenants_cached = cached_count

        except TimeoutError:
            duration = time.time() - start_time
            error_msg = f"{name}: Timeout after {timeout}s"
            logger.error(
                "warmer_timeout",
                warmer=name,
                duration=duration,
                error=error_msg,
            )
            errors.append(error_msg)
        except Exception as e:
            duration = time.time() - start_time
            error_msg = f"{name}: {str(e)}"
            logger.error(
                "warmer_error",
                warmer=name,
                duration=duration,
                error=error_msg,
                exc_info=True,
            )
            errors.append(error_msg)

        result.errors = errors if errors else None
        result.duration_ms = duration * 1000

        return result

    def list_warmers(self) -> list[str]:
        """Get list of registered warmer names."""
        return list(self._warmers.keys())

    def has_warmer(self, name: str) -> bool:
        """Check if a warmer is registered."""
        return name in self._warmers


warmer = CacheWarmer()


# Specific warming functions


@warmer.register("tenant")
async def warm_tenant_cache(session: AsyncSession) -> int:
    """Preload all active tenant slugs into Redis cache."""
    from src.app.core.redis_provider import get_redis

    redis_client = get_redis()

    if redis_client is None:
        logger.warning("Redis client not available, skipping tenant cache warming")
        return 0

    import orjson

    # Row type from the application seam; see core.tenancy.models.
    tenant_model = require_tenant_model()
    # P2-1 (20.4) + P2 (R1-21): Push LIMIT + deterministic ORDER BY into SQL
    # instead of loading the entire tenants table into memory before slicing.
    warm_cap = 1000
    stmt = select(tenant_model).where(tenant_model.is_active.is_(True)).order_by(tenant_model.id).limit(warm_cap + 1)
    result = await session.execute(stmt)
    tenants = list(result.scalars().all())
    if len(tenants) > warm_cap:
        logger.warning(
            "Warmer tenant fetch capped",
            fetched=len(tenants),
            cap=warm_cap,
            truncated=True,
        )
        tenants = tenants[:warm_cap]

    cached_count = 0
    try:
        async with redis_client.pipeline() as pipe:
            for tenant in tenants:
                cache_key = slug_cache_key(tenant.slug)
                # R5-E: the orjson bytes payload field set must match the
                # canonical resolver fill exactly
                # (tenancy/resolver.py::tenant_cache_data_from_model). No
                # consumer reads the extra counters/flags from this key —
                # storage counters are authoritative in the DB and feature
                # flags use their own cache — so carrying them only served
                # stale snapshots.
                cache_data = orjson.dumps(tenant_cache_data_from_model(tenant))
                pipe.setex(cache_key, TENANT_CACHE_TTL, cache_data)
            await pipe.execute()
        cached_count = len(tenants)
        logger.info("cache_warming_completed", tenants_cached=cached_count)
    except Exception as e:
        logger.error("Cache warming failed", error=e)
        return 0

    return cached_count


async def warm_caches() -> CacheWarmingResult:
    """Warm all caches on application startup."""
    try:
        async with local_session() as session:
            return await warmer.warm_all(session)
    except Exception as e:
        error_msg = f"Cache warming failed: {e}"
        logger.error("Cache warming failed", error=str(e))
        return CacheWarmingResult(errors=[error_msg])


__all__ = [
    "CacheWarmer",
    "warmer",
    "CacheWarmingResult",
    "warm_tenant_cache",
    "warm_caches",
]
