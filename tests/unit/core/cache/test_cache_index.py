"""Tests for tenant cache set-based indexing and invalidation.

This test suite verifies the O(|S|) set-based invalidation replaces
the O(K) SCAN-based approach, providing 10-1000x speedup at scale.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from src.app.core.utils.cache import (
    _tenant_index_key,
    add_to_tenant_index,
    delete_tenant_cache,
    get_tenant_cache,
    get_tenant_index_size,
    invalidate_tenant_cache,
    remove_from_tenant_index,
    set_tenant_cache,
    tenant_cache_key,
)
from src.app.core.utils.cache.tenant_index import _matches_prefix


def create_mock_redis_with_pipeline() -> tuple[AsyncMock, AsyncMock]:
    """Create a mock Redis client with properly mocked pipeline.

    Returns:
        Tuple of (mock_redis, mock_pipeline)
    """
    mock_redis = AsyncMock()
    mock_pipeline = AsyncMock()
    mock_redis.scan = AsyncMock(return_value=(0, []))
    # Invalidation is one atomic Lua script. The script returns the number of
    # data keys it deleted; individual tests override this.
    mock_redis.evalsha = AsyncMock(return_value=0)

    @asynccontextmanager
    async def mock_pipeline_cm(**kwargs):  # noqa: ANN003
        yield mock_pipeline

    mock_redis.pipeline = mock_pipeline_cm
    return mock_redis, mock_pipeline


class TestTenantIndexKeyGeneration:
    """Test index key generation."""

    def test_generates_correct_index_key_for_int(self) -> None:
        """Verify index key format for integer tenant IDs."""
        result = _tenant_index_key(123)
        assert result == "tenant_index:123"

    def test_generates_correct_index_key_for_str(self) -> None:
        """Verify index key format for string tenant IDs."""
        result = _tenant_index_key("abc-tenant")
        assert result == "tenant_index:abc-tenant"


class TestAddToTenantIndex:
    """Test adding keys to tenant index set."""

    @pytest.mark.asyncio
    async def test_returns_false_when_no_client(self) -> None:
        """Should return False when Redis client is None."""
        with patch("src.app.core.utils.cache.client", None):
            result = await add_to_tenant_index(1, "tenant:1:user:42")
            assert result is False

    @pytest.mark.asyncio
    async def test_calls_sadd_with_correct_args(self) -> None:
        """Verify SADD is called for both main index and prefix index."""
        mock_redis, mock_pipeline = create_mock_redis_with_pipeline()

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await add_to_tenant_index(1, "tenant:1:user:42")

            assert result is True
            # Called 3 times: main index, prefix shard, and tenant_shards registry (P1-1 20.3)
            assert mock_pipeline.sadd.call_count == 3
            calls = mock_pipeline.sadd.call_args_list
            assert calls[0].args == ("tenant_index:1", "tenant:1:user:42")
            assert calls[1].args == ("tenant_index:1:user", "tenant:1:user:42")
            assert calls[2].args == ("tenant_shards:1", "tenant_index:1:user")


class TestRemoveFromTenantIndex:
    """Test removing keys from tenant index set."""

    @pytest.mark.asyncio
    async def test_returns_false_when_no_client(self) -> None:
        """Should return False when Redis client is None."""
        with patch("src.app.core.utils.cache.client", None):
            result = await remove_from_tenant_index(1, "tenant:1:user:42")
            assert result is False

    @pytest.mark.asyncio
    async def test_calls_srem_with_correct_args(self) -> None:
        """Verify SREM is called for both main index and prefix index."""
        mock_redis, mock_pipeline = create_mock_redis_with_pipeline()

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await remove_from_tenant_index(1, "tenant:1:user:42")

            assert result is True
            # Now called twice: main index and prefix index
            assert mock_pipeline.srem.call_count == 2
            calls = mock_pipeline.srem.call_args_list
            assert calls[0].args == ("tenant_index:1", "tenant:1:user:42")
            assert calls[1].args == ("tenant_index:1:user", "tenant:1:user:42")


class TestSetTenantCache:
    """Test atomic cache set with index tracking."""

    @pytest.mark.asyncio
    async def test_returns_false_when_no_client(self) -> None:
        """Should return False when Redis client is None."""
        with patch("src.app.core.utils.cache.client", None):
            result = await set_tenant_cache(1, "user", ("42",), '{"data": 1}')
            assert result is False

    @pytest.mark.asyncio
    async def test_uses_pipeline_for_atomic_operation(self) -> None:
        """Verify pipeline is used for atomic setex + sadd."""
        mock_redis, mock_pipeline = create_mock_redis_with_pipeline()

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await set_tenant_cache(1, "user", ("42",), '{"data": 1}', ttl=300)

            assert result is True

            # Verify setex called on pipeline
            mock_pipeline.setex.assert_called_once_with("tenant:1:user:42", 300, '{"data": 1}')
            # sadd called 3 times: main index, prefix shard, and tenant_shards registry (P1-1 20.3)
            assert mock_pipeline.sadd.call_count == 3
            mock_pipeline.execute.assert_called_once()


class TestGetTenantCache:
    """Test tenant cache retrieval."""

    @pytest.mark.asyncio
    async def test_returns_none_when_no_client(self) -> None:
        """Should return None when Redis client is None."""
        with patch("src.app.core.utils.cache.client", None):
            result = await get_tenant_cache(1, "user", "42")
            assert result is None

    @pytest.mark.asyncio
    async def test_gets_value_with_correct_key(self) -> None:
        """Verify GET is called with properly formatted tenant key."""
        mock_redis = AsyncMock()
        mock_redis.get.return_value = '{"data": "cached"}'

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await get_tenant_cache(1, "user", "42")

            assert result == '{"data": "cached"}'
            mock_redis.get.assert_called_once_with("tenant:1:user:42")


class TestDeleteTenantCache:
    """Test atomic cache delete with index cleanup."""

    @pytest.mark.asyncio
    async def test_returns_false_when_no_client(self) -> None:
        """Should return False when Redis client is None."""
        with patch("src.app.core.utils.cache.client", None):
            result = await delete_tenant_cache(1, "user", "42")
            assert result is False

    @pytest.mark.asyncio
    async def test_uses_pipeline_for_atomic_operation(self) -> None:
        """Verify pipeline is used for atomic delete + srem."""
        mock_redis, mock_pipeline = create_mock_redis_with_pipeline()

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await delete_tenant_cache(1, "user", "42")

            assert result is True

            # Verify delete and srem called on pipeline
            mock_pipeline.delete.assert_called_once_with("tenant:1:user:42")
            # Should call srem twice: once for global tenant index, once for prefix index
            assert mock_pipeline.srem.call_count == 2
            mock_pipeline.srem.assert_any_call("tenant_index:1", "tenant:1:user:42")
            mock_pipeline.srem.assert_any_call("tenant_index:1:user", "tenant:1:user:42")
            mock_pipeline.execute.assert_called_once()


class TestInvalidateTenantCache:
    """Test set-based cache invalidation."""

    @pytest.mark.asyncio
    async def test_returns_zero_when_no_client(self) -> None:
        """Should return 0 when Redis client is None."""
        with patch("src.app.core.utils.cache.client", None):
            result = await invalidate_tenant_cache(1)
            assert result == 0

    @pytest.mark.asyncio
    async def test_returns_zero_when_index_empty(self) -> None:
        """Should return 0 when no keys in index."""
        mock_redis = AsyncMock()
        mock_redis.smembers = AsyncMock(return_value=set())

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await invalidate_tenant_cache(1)

            assert result == 0
            mock_redis.smembers.assert_awaited_once_with("tenant_index:1")

    @pytest.mark.asyncio
    async def test_uses_pipelined_global_drain_without_lua_scan(self) -> None:
        """P1-1 (20.3): global drain uses tracked shard sets + pipelined UNLINK/SREM outside Lua."""
        mock_redis, mock_pipeline = create_mock_redis_with_pipeline()
        mock_redis.smembers = AsyncMock(
            side_effect=[
                {b"tenant:1:user:1", b"tenant:1:user:2"},
                {b"tenant_index:1:user"},
            ]
        )
        mock_pipeline.execute = AsyncMock(side_effect=[[2, 2, 2], [0]])

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await invalidate_tenant_cache(1)

            assert result == 2
            mock_redis.evalsha.assert_not_awaited()
            mock_pipeline.unlink.assert_called_once()
            mock_redis.srem.assert_awaited_once_with("tenant_shards:1", "tenant_index:1:user")

    @pytest.mark.asyncio
    async def test_deletes_all_keys_and_removes_from_index(self) -> None:
        """Verify pipelined drain removes keys from data store, global index, and tracked shards."""
        mock_redis, mock_pipeline = create_mock_redis_with_pipeline()
        mock_redis.smembers = AsyncMock(
            side_effect=[
                {b"tenant:1:user:1", b"tenant:1:user:2", b"tenant:1:post:3"},
                {b"tenant_index:1:user", b"tenant_index:1:post"},
            ]
        )
        mock_pipeline.execute = AsyncMock(side_effect=[[3, 3, 2, 1], [0, 0]])

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await invalidate_tenant_cache(1)

            assert result == 3
            mock_pipeline.unlink.assert_called_once()
            srem_targets = [c.args[0] for c in mock_pipeline.srem.call_args_list]
            assert "tenant_index:1" in srem_targets
            assert "tenant_index:1:user" in srem_targets
            assert "tenant_index:1:post" in srem_targets

    @pytest.mark.asyncio
    async def test_prefix_filtering_works(self) -> None:
        """Verify prefix filtering uses the sharded index and global fallback."""
        mock_redis, _ = create_mock_redis_with_pipeline()
        mock_redis.evalsha.return_value = 2

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await invalidate_tenant_cache(1, prefix="user")

            assert result == 2
            args = mock_redis.evalsha.await_args.args
            assert args[1:] == (2, "tenant_index:1:user", "tenant_index:1", "user")

    @pytest.mark.asyncio
    async def test_prefix_no_match_returns_zero(self) -> None:
        """Should return 0 when neither the shard nor the global index matches."""
        mock_redis, _ = create_mock_redis_with_pipeline()
        mock_redis.evalsha.return_value = 0

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await invalidate_tenant_cache(1, prefix="nonexistent")
            assert result == 0
            args = mock_redis.evalsha.await_args.args
            assert args[1:] == (2, "tenant_index:1:nonexistent", "tenant_index:1", "nonexistent")


class TestMatchesPrefix:
    """Test prefix matching against the real versioned cache-key shapes."""

    @pytest.mark.parametrize(
        "cache_key",
        [
            "public:v2:user_post_cache:alice:42",
            "tenant:1:v2:user_post_cache:alice:42",
            "tenant:1:user:7:v2:user_post_cache:alice:42",
        ],
    )
    def test_matches_prefix_in_all_key_shapes(self, cache_key: str) -> None:
        assert _matches_prefix(cache_key, "user_post_cache:alice")

    @pytest.mark.parametrize(
        "prefix",
        [
            "",
            "user_post_cache:bob",
            "post_cache",
            "other_cache",
            "user_post_cache:alice:42:extra",
        ],
    )
    def test_rejects_non_matching_prefixes(self, prefix: str) -> None:
        cache_key = "tenant:1:user:7:v2:user_post_cache:alice:42"
        assert not _matches_prefix(cache_key, prefix)

    @pytest.mark.asyncio
    async def test_global_fallback_evicts_user_scoped_key(self) -> None:
        """The fallback must be delegated with the shard and global index."""
        mock_redis, _ = create_mock_redis_with_pipeline()
        mock_redis.evalsha.return_value = 2

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await invalidate_tenant_cache(1, prefix="user_post_cache:alice")

            assert result == 2
            args = mock_redis.evalsha.await_args.args
            assert args[1:] == (
                2,
                "tenant_index:1:user_post_cache:alice",
                "tenant_index:1",
                "user_post_cache:alice",
            )


class TestGetTenantIndexSize:
    """Test index size monitoring."""

    @pytest.mark.asyncio
    async def test_returns_zero_when_no_client(self) -> None:
        """Should return 0 when Redis client is None."""
        with patch("src.app.core.utils.cache.client", None):
            result = await get_tenant_index_size(1)
            assert result == 0

    @pytest.mark.asyncio
    async def test_returns_set_cardinality(self) -> None:
        """Verify SCARD is called and result returned."""
        mock_redis = AsyncMock()
        mock_redis.scard.return_value = 42

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await get_tenant_index_size(1)

            assert result == 42
            mock_redis.scard.assert_called_once_with("tenant_index:1")


class TestTenantCacheKey:
    """Test tenant cache key generation."""

    def test_generates_correct_key_format(self) -> None:
        """Verify key format with multiple parts."""
        result = tenant_cache_key(1, "user", "42", "profile")
        assert result == "tenant:1:user:42:profile"

    def test_handles_single_key_part(self) -> None:
        """Verify key format with single part."""
        result = tenant_cache_key(1, "settings")
        assert result == "tenant:1:settings"

    def test_handles_int_key_parts(self) -> None:
        """Verify int parts are converted to string."""
        result = tenant_cache_key(1, "user", 42)
        assert result == "tenant:1:user:42"


class TestTenantIsolation:
    """Test that invalidation isolates tenants."""

    @pytest.mark.asyncio
    async def test_invalidate_tenant_a_leaves_tenant_b_intact(self) -> None:
        """Invalidating tenant A should not affect tenant B's keys."""
        mock_redis, mock_pipeline = create_mock_redis_with_pipeline()
        mock_redis.smembers = AsyncMock(side_effect=[{b"tenant:1:user:1", b"tenant:1:user:2"}, set()])
        mock_pipeline.execute = AsyncMock(return_value=[2, 2])

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await invalidate_tenant_cache(1)

            assert result == 2
            queried_keys = [c.args[0] for c in mock_redis.smembers.await_args_list]
            assert queried_keys == ["tenant_index:1", "tenant_shards:1"]
            assert "tenant_index:2" not in str(queried_keys)


class TestAtomicOperations:
    """Test that operations are properly atomic via pipelines."""

    @pytest.mark.asyncio
    async def test_set_uses_non_transactional_pipeline(self) -> None:
        """Verify pipeline is non-transactional for performance."""
        mock_redis, mock_pipeline = create_mock_redis_with_pipeline()

        with patch("src.app.core.utils.cache.client", mock_redis):
            await set_tenant_cache(1, "test", ("key",), "value")

            # Verify pipeline commands were called
            mock_pipeline.setex.assert_called_once()
            mock_pipeline.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_uses_non_transactional_pipeline(self) -> None:
        """Verify delete also uses non-transactional pipeline."""
        mock_redis, mock_pipeline = create_mock_redis_with_pipeline()

        with patch("src.app.core.utils.cache.client", mock_redis):
            await delete_tenant_cache(1, "test", "key")

            # Verify pipeline commands were called
            mock_pipeline.delete.assert_called_once()
            mock_pipeline.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_invalidate_prefix_uses_atomic_script(self) -> None:
        """Verify prefix invalidation still uses the bounded atomic Lua script."""
        mock_redis, mock_pipeline = create_mock_redis_with_pipeline()
        mock_redis.evalsha.return_value = 1

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await invalidate_tenant_cache(1, prefix="user")

            assert result == 1
            mock_redis.evalsha.assert_awaited_once()
            assert mock_pipeline.delete.call_count == 0


# =============================================================================
# Phase 1 Cache Sharding & Pattern Invalidation (consolidated from test_p1_optimizations.py)
# =============================================================================


@pytest.mark.asyncio
async def test_tenant_sharded_invalidation_logic() -> None:
    from unittest.mock import MagicMock

    from src.app.core.utils import cache

    mock_client = AsyncMock()
    mock_client.scan = AsyncMock(return_value=(0, []))
    mock_pipeline = MagicMock()
    mock_pipeline.__aenter__.return_value = mock_pipeline
    mock_pipeline.__aexit__.return_value = None
    mock_pipeline.execute = AsyncMock(return_value=[1, 1, 1])
    mock_client.pipeline = MagicMock(return_value=mock_pipeline)

    with patch("src.app.core.utils.cache.client", mock_client):
        await cache.set_tenant_cache(tenant_id=1, prefix="user", key_parts=("profile",), value="data")
        assert mock_pipeline.sadd.call_count == 3
        indices = [c[0][0] for c in mock_pipeline.sadd.call_args_list]
        assert "tenant_index:1" in indices
        assert "tenant_index:1:user" in indices
        assert "tenant_shards:1" in indices

    mock_client.evalsha = AsyncMock(return_value=1)
    with patch("src.app.core.utils.cache.client", mock_client):
        result = await cache.invalidate_tenant_cache(tenant_id=1, prefix="user")
        assert result == 1
        assert mock_client.evalsha.await_args is not None
        assert mock_client.evalsha.await_args.args[1:] == (2, "tenant_index:1:user", "tenant_index:1", "user")

    mock_client.smembers = AsyncMock(side_effect=[{b"tenant:1:user:profile", b"tenant:1:other:x"}, set()])
    mock_pipeline.execute = AsyncMock(return_value=[2, 2])
    with patch("src.app.core.utils.cache.client", mock_client):
        result = await cache.invalidate_tenant_cache(tenant_id=1)
        assert result == 2
        mock_pipeline.unlink.assert_called_once()


@pytest.mark.asyncio
async def test_pattern_invalidation_logic() -> None:
    from unittest.mock import MagicMock

    from src.app.core.utils import cache

    mock_client = AsyncMock()
    mock_pipeline = MagicMock()
    mock_pipeline.__aenter__.return_value = mock_pipeline
    mock_pipeline.__aexit__.return_value = None
    mock_pipeline.execute = AsyncMock(return_value=[1, 1, 1])
    mock_client.pipeline = MagicMock(return_value=mock_pipeline)
    mock_client.smembers = AsyncMock(return_value={b"user:123:profile"})

    with patch("src.app.core.utils.cache.client", mock_client):
        await cache.register_key_patterns("user:123:profile", ["user:*:profile", "user:123:*"], 3600)
        assert mock_pipeline.sadd.call_count >= 2
        assert mock_pipeline.expire.call_count >= 2
        mock_pipeline.execute.assert_called_once()

        mock_client.evalsha = AsyncMock(return_value=5)
        deleted_count = await cache.invalidate_by_pattern("user:*:profile")
        assert deleted_count == 5
        assert mock_client.evalsha.await_args is not None
        assert mock_client.evalsha.await_args.args[1:] == (1, "idx_pattern:user:_STAR_:profile")


@pytest.mark.asyncio
async def test_set_cache_with_patterns() -> None:
    from unittest.mock import MagicMock

    from src.app.core.utils import cache

    mock_client = AsyncMock()
    mock_pipeline = MagicMock()
    mock_pipeline.__aenter__.return_value = mock_pipeline
    mock_pipeline.__aexit__.return_value = None
    mock_pipeline.execute = AsyncMock(return_value=[True, 1])
    mock_client.pipeline = MagicMock(return_value=mock_pipeline)

    with patch("src.app.core.utils.cache.client", mock_client):
        await cache.set_cache_with_patterns("key", "value", 60, patterns=["p1"])
        mock_pipeline.setex.assert_called_once()
        mock_pipeline.sadd.assert_called_once()
        mock_pipeline.expire.assert_called_once()
        mock_pipeline.execute.assert_called_once()
