"""Relational persistence, concurrency, and invalidation contracts for tenant feature flags (P3.2.3).

``Tenant.feature_flags`` JSONB was retired in Phase 3; tenant-level flag mutations
(``update_tenant_flag``, ``delete_tenant_flag``, ``bulk_update_tenant_flags``) now
write directly to ``feature_flags`` + ``feature_flag_overrides`` under the same
singleflight lock and decision-key eviction contract as readers.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.core.cache import build_tenant_key
from src.app.core.db.database import Base
from src.app.core.tenancy.context import TenantContext
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.modules._base import ModelNotFoundError
from src.app.modules.feature_flags import service as ff_service
from src.app.modules.feature_flags.service import FeatureFlagService
from src.app.modules.tenants.models import Tenant


class FakeCache:
    """Redis-shaped dict cache with working get/set/delete."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.deletes: list[tuple[str, ...]] = []

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, ttl: int | None = None) -> None:
        self.data[key] = value

    async def delete(self, *keys: str) -> int:
        self.deletes.append(keys)
        for key in keys:
            self.data.pop(key, None)
        return len(keys)

    @property
    def client(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _isolate():
    ff_service._flag_cache_locks.clear()
    yield
    ff_service._flag_cache_locks.clear()


@pytest.fixture
def cache() -> FakeCache:
    return FakeCache()


@pytest.fixture
def wired(cache: FakeCache):
    with patch.object(ff_service, "cache_client", cache):
        yield cache


@pytest.fixture
async def ff_session():
    """In-memory async SQLite session with Tenant row and bound tenant context."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        tenant = Tenant(name="Flag Org", slug="flag-org", is_active=True)
        session.add(tenant)
        await session.commit()
        await session.refresh(tenant)

        yield session, tenant

    await engine.dispose()


async def _turns(n: int = 6) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


class TestRelationalTenantFlagWrites:
    @pytest.mark.asyncio
    async def test_single_update_read_and_delete_roundtrip(self, wired: FakeCache, ff_session) -> None:
        session, tenant = ff_session
        tenant_id = tenant.id
        svc = FeatureFlagService(db=session)

        with bound_tenant(TenantContext.from_model(tenant)):
            await svc.update_tenant_flag(tenant_id, "dark_mode", True)
            assert await svc.get_tenant_flags(tenant_id) == {"dark_mode": True}
            assert await svc.is_enabled(tenant_id, "dark_mode") is True

            await svc.update_tenant_flag(tenant_id, "dark_mode", False)
            assert await svc.get_tenant_flags(tenant_id) == {"dark_mode": False}
            assert await svc.is_enabled(tenant_id, "dark_mode") is False

            await svc.delete_tenant_flag(tenant_id, "dark_mode")
            assert await svc.get_tenant_flags(tenant_id) == {}

            with pytest.raises(ModelNotFoundError):
                await svc.delete_tenant_flag(tenant_id, "dark_mode")

    @pytest.mark.asyncio
    async def test_concurrent_updates_and_bulk_both_survive(self, wired: FakeCache, ff_session) -> None:
        session, tenant = ff_session
        tenant_id = tenant.id
        svc = FeatureFlagService(db=session)

        await svc.update_tenant_flag(tenant_id, "existing", True)
        await asyncio.gather(
            svc.update_tenant_flag(tenant_id, "alpha", True),
            svc.update_tenant_flag(tenant_id, "beta", "v2"),
            svc.bulk_update_tenant_flags(tenant_id, {"bulk_a": 1, "bulk_b": 2}),
        )

        wired.data.clear()
        flags = await svc.get_tenant_flags(tenant_id)
        assert flags == {"existing": True, "alpha": True, "beta": "v2", "bulk_a": 1, "bulk_b": 2}

    @pytest.mark.asyncio
    async def test_concurrent_update_and_delete_both_survive(self, wired: FakeCache, ff_session) -> None:
        session, tenant = ff_session
        tenant_id = tenant.id
        svc = FeatureFlagService(db=session)

        await svc.bulk_update_tenant_flags(tenant_id, {"old": True, "keep": True})
        await asyncio.gather(
            svc.update_tenant_flag(tenant_id, "new", True),
            svc.delete_tenant_flag(tenant_id, "old"),
        )

        wired.data.clear()
        assert await svc.get_tenant_flags(tenant_id) == {"keep": True, "new": True}


class TestStaleRepopulation:
    @pytest.mark.asyncio
    async def test_reader_cannot_repopulate_a_key_after_a_write_evicts_it(
        self, wired: FakeCache, ff_session
    ) -> None:
        """Singleflight lock on ``features`` serializes reader load vs. writer commit+evict."""
        session, tenant = ff_session
        tenant_id = tenant.id
        svc = FeatureFlagService(db=session)
        await svc.update_tenant_flag(tenant_id, "before", True)
        wired.data.clear()
        wired.deletes.clear()

        read_paused = asyncio.Event()
        resume_read = asyncio.Event()
        orig_execute_scoped = ff_service.execute_scoped
        paused_once = False

        async def _pausing_execute_scoped(stmt, **kwargs):
            nonlocal paused_once
            result = await orig_execute_scoped(stmt, **kwargs)
            scope = kwargs.get("scope")
            if not paused_once and getattr(scope, "reason", "") == "feature_flags:get_tenant_flags":
                paused_once = True
                read_paused.set()
                await resume_read.wait()
            return result

        cache_key = build_tenant_key("features", tenant_id)
        with patch.object(ff_service, "execute_scoped", side_effect=_pausing_execute_scoped):
            reader = asyncio.create_task(svc.get_tenant_flags(tenant_id))
            await read_paused.wait()
            assert cache_key not in wired.data

            writer = asyncio.create_task(svc.update_tenant_flag(tenant_id, "after", True))
            await _turns()
            assert wired.deletes == [], "writer must wait for reader holding singleflight lock"

            resume_read.set()
            await asyncio.gather(reader, writer)

        assert cache_key not in wired.data, f"a stale pre-commit map was cached: {wired.data}"
        assert await svc.get_tenant_flags(tenant_id) == {"before": True, "after": True}


class TestBulkInvalidationCoversEveryDecisionShape:
    @pytest.mark.asyncio
    async def test_bulk_evicts_the_typed_value_keys(self, wired: FakeCache, ff_session) -> None:
        session, tenant = ff_session
        tenant_id = tenant.id
        svc = FeatureFlagService(db=session)

        await svc.bulk_update_tenant_flags(tenant_id, {"dark_mode": True, "theme": "dark"})

        assert len(wired.deletes) == 1, "bulk invalidation must be ONE round trip"
        evicted = set(wired.deletes[0])
        expected_shapes = (
            "features",
            "feature:dark_mode",
            "feature_value:dark_mode",
            "feature:theme",
            "feature_value:theme",
        )
        assert evicted == {build_tenant_key(suffix, tenant_id) for suffix in expected_shapes}

    @pytest.mark.asyncio
    async def test_single_flag_and_bulk_agree_on_the_key_shapes(self, wired: FakeCache, ff_session) -> None:
        session, tenant = ff_session
        tenant_id = tenant.id
        svc = FeatureFlagService(db=session)

        await svc.update_tenant_flag(tenant_id, "a", False)
        await svc.bulk_update_tenant_flags(tenant_id, {"a": False})

        single, bulk = wired.deletes
        shapes = ("features", "feature:a", "feature_value:a")
        assert set(single) == {build_tenant_key(suffix, tenant_id) for suffix in shapes}
        assert set(bulk) == set(single), "the two invalidation paths drifted apart"


class TestCacheDownPosture:
    @pytest.mark.asyncio
    async def test_a_failing_invalidation_warns_and_returns(self, ff_session) -> None:
        """The DB commit must not be undone by a dead Redis."""
        session, tenant = ff_session
        tenant_id = tenant.id
        svc = FeatureFlagService(db=session)

        async def boom(*args, **kwargs):
            raise RuntimeError("redis down")

        svc_cache = MagicMock()
        svc_cache.get = AsyncMock(side_effect=boom)
        svc_cache.set = AsyncMock(side_effect=boom)
        svc_cache.delete = AsyncMock(side_effect=boom)
        with patch.object(ff_service, "cache_client", svc_cache):
            updated = await svc.update_tenant_flag(tenant_id, "a", True)

        assert updated == {"a": True}
        with patch.object(ff_service, "cache_client", FakeCache()):
            assert await svc.get_tenant_flags(tenant_id) == {"a": True}
