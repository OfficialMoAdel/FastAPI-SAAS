"""Service-level caching tests for FeatureFlagService (B7 migration).

Replaces the retired utils-shim caching tests: FeatureFlagService is the
single flag module, so cache behavior is pinned here.
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.app.modules.feature_flags.service import FeatureFlagService, _with_flag_lock


def _service(db):
    return FeatureFlagService(db=db)


@pytest.mark.asyncio
async def test_is_enabled_cached():
    tenant_id = uuid4()
    redis = AsyncMock()
    redis.get = AsyncMock(return_value="true")

    db = AsyncMock()
    service = _service(db)

    with patch("src.app.core.redis_provider.get_redis", return_value=redis):
        result = await service.is_enabled(tenant_id, "test_flag")

    assert result is True
    db.get.assert_not_called()


@pytest.mark.asyncio
async def test_is_enabled_cache_miss_reads_registry_and_caches():
    tenant_id = uuid4()
    redis = AsyncMock()
    redis.get = AsyncMock(return_value=None)
    redis.set = AsyncMock()

    mock_flag = MagicMock(id=7, default_value=True)
    db = AsyncMock()
    service = _service(db)

    with (
        patch("src.app.core.redis_provider.get_redis", return_value=redis),
        patch.object(FeatureFlagService, "get_flag_by_key_or_none", AsyncMock(return_value=mock_flag)),
        patch.object(FeatureFlagService, "get_override", AsyncMock(return_value=None)),
    ):
        result = await service.is_enabled(tenant_id, "test_flag")

    assert result is True
    redis.set.assert_called_once()


@pytest.mark.asyncio
async def test_update_tenant_flag_invalidates_cache():
    tenant_id = uuid4()
    redis = AsyncMock()
    redis.delete = AsyncMock()

    db = AsyncMock()
    db.commit = AsyncMock()

    service = _service(db)

    with (
        patch("src.app.core.redis_provider.get_redis", return_value=redis),
        patch.object(service, "_upsert_tenant_override", AsyncMock()) as upsert_spy,
    ):
        updated = await service.update_tenant_flag(tenant_id, "new_flag", True)

    assert updated == {"new_flag": True}
    upsert_spy.assert_awaited_once_with(tenant_id, "new_flag", True)
    db.commit.assert_awaited_once()
    assert redis.delete.await_count >= 1


class TestSingleflightLockReset:
    """D9: the per-key singleflight locks are bound to the first event loop.

    An ``asyncio.Lock`` is bound to the loop that first awaits it, so a
    function-scoped test loop raises "bound to a different event loop" when
    a lock created in an earlier test is reused. Production has one loop per
    process, so the reset hook is a test-isolation concern.
    """

    @pytest.mark.asyncio
    async def test_the_reset_hook_drops_the_locks(self):
        from src.app.modules.feature_flags.service import _flag_cache_locks, reset_feature_flag_locks

        async def _noop():
            return None

        await _with_flag_lock("tenant:1:flag", _noop())
        assert "tenant:1:flag" in _flag_cache_locks

        reset_feature_flag_locks()

        assert _flag_cache_locks == {}

    @pytest.mark.asyncio
    async def test_a_lock_is_recreated_after_the_reset(self):
        from src.app.modules.feature_flags.service import _flag_cache_locks, reset_feature_flag_locks

        async def _noop():
            return None

        await _with_flag_lock("tenant:2:flag", _noop())
        reset_feature_flag_locks()

        # A fresh lock is created for this loop — no cross-loop reuse.
        await _with_flag_lock("tenant:2:flag", _noop())
        assert "tenant:2:flag" in _flag_cache_locks
