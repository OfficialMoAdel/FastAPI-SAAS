"""Unit tests for cache module.

This file consolidates tests from:
- test_cache_lock.py
- test_core_cache.py
- test_redis_consolidation.py
- test_scan_bounds.py
"""

from contextlib import asynccontextmanager  # noqa: F401
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from redis.asyncio import ConnectionPool

from src.app.core import redis_provider as redis_factory
from src.app.core import setup
from src.app.core.cache.read_through import read_through
from src.app.core.config import settings
from src.app.core.utils import cache as cache_module

# =============================================================================
# Tests from test_cache_lock.py
# =============================================================================


@pytest.mark.asyncio
async def test_read_through_backoff_logic():
    """Verify that the read-through waiter uses exponential backoff.

    The waiter's backoff used to live in ``stampede.get_with_lock``, which was
    retired in favour of ``core/cache/read_through.py`` — the ONE read-through
    implementation. Same schedule is pinned here against the surviving code:
    0.05 -> 0.1 -> 0.2, deterministic (no jitter).
    """

    key = "test:lock:key"

    class LosingCache:
        """A backend where this caller never wins the claim."""

        def __init__(self) -> None:
            self.reads = 0
            self.client = object()  # Redis is present

        async def get_json(self, key):
            self.reads += 1
            # 1. initial miss. The claim was LOST, so the waiter polls: reads
            # 2 and 3 miss and read 4 is the winner's value — exactly three
            # sleeps at 0.05 / 0.1 / 0.2, the schedule being pinned.
            if self.reads >= 4:
                return {"data": "success"}
            return None

        async def set_nx(self, key, value, ttl):
            return False  # the claim is held elsewhere

        async def set_json(self, key, value, ttl=None):
            pass

        async def release_lock_if_owned(self, key, token):
            return False

    fetch_func = AsyncMock()

    with patch("src.app.core.cache.read_through.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        with patch("src.app.core.cache.read_through._random_uniform", return_value=0.0):
            result = await read_through(LosingCache(), key, fetch_func, ttl=60)

            assert result == {"data": "success"}
            fetch_func.assert_not_awaited(), "the waiter was served the winner's value"

            # Verify exponential backoff: 0.05 -> 0.1 -> 0.2
            sleep_times = [call.args[0] for call in mock_sleep.call_args_list]
            assert len(sleep_times) == 3
            assert sleep_times[0] == 0.05
            assert sleep_times[1] == 0.1
            assert sleep_times[2] == 0.2


# =============================================================================
# Tests from test_redis_consolidation.py
# =============================================================================


@pytest.mark.uses_real_redis
@pytest.mark.asyncio
async def test_redis_consolidation_single_pool():
    """Verify that a single pool is used across modules."""
    # Ensure pool is closed first
    await redis_factory.close_redis_pool()

    # Mock ConnectionPool.from_url to return a specific mock object
    mock_pool_instance = MagicMock(spec=ConnectionPool)
    mock_pool_instance.connection_kwargs = {"decode_responses": True}
    # We also need to mock disconnect since close_redis_pool calls it
    mock_pool_instance.disconnect = AsyncMock()

    with patch("src.app.core.redis_provider.ConnectionPool.from_url", return_value=mock_pool_instance) as mock_from_url:
        pool1 = await redis_factory.get_redis_pool()
        pool2 = await redis_factory.get_redis_pool()

        assert pool1 is pool2
        assert mock_from_url.call_count == 1

        # Verify config usage (P0-A 31.1: cache pool uses decode_responses=True)
        mock_from_url.assert_called_with(
            settings.REDIS_CACHE_URL,
            max_connections=settings.REDIS_CACHE_MAX_CONNECTIONS,
            socket_timeout=settings.REDIS_CACHE_SOCKET_TIMEOUT,
            socket_connect_timeout=settings.REDIS_CACHE_SOCKET_CONNECT_TIMEOUT,
            retry_on_timeout=True,
            decode_responses=True,
        )

    # Cleanup
    await redis_factory.close_redis_pool()


@pytest.mark.uses_real_redis
@pytest.mark.asyncio
async def test_setup_uses_shared_pool():
    """Verify setup delegates to the provider's dedicated cache and queue pools (P0-A 31.1/31.2)."""
    # Reset globals to bypass idempotency check
    cache_module.client = None
    cache_module.pool = None
    from src.app.core.utils import queue as queue_module

    queue_module.pool = None

    mock_cache_pool = MagicMock(spec=ConnectionPool)
    mock_queue_pool = MagicMock(spec=ConnectionPool)

    try:
        # P1-#3 + P0-A (31.1/31.2): construction lives in redis_provider with separate cache & queue pools
        with (
            patch("src.app.core.redis_provider.get_redis_pool", new_callable=AsyncMock) as mock_get_pool,
            patch("src.app.core.redis_provider.get_queue_pool", new_callable=AsyncMock) as mock_get_queue_pool,
            patch("src.app.core.redis_provider.Redis") as mock_redis_cls,
            patch("src.app.core.redis_provider.ArqRedis") as mock_arq_cls,
        ):
            mock_get_pool.return_value = mock_cache_pool
            mock_get_queue_pool.return_value = mock_queue_pool

            await setup.create_redis_cache_pool()
            await setup.create_redis_queue_pool()

            # Verify each client binds to its respective pool
            mock_redis_cls.assert_called_with(connection_pool=mock_cache_pool, decode_responses=True)
            # K1: web-side ArqRedis must carry JSON serializers matching the worker
            arq_kwargs = mock_arq_cls.call_args.kwargs
            assert arq_kwargs["connection_pool"] is mock_queue_pool
            assert "job_serializer" in arq_kwargs and "job_deserializer" in arq_kwargs
    finally:
        # Restore globals so mock instances don't leak into other tests
        cache_module.client = None
        cache_module.pool = None
        queue_module.pool = None


@pytest.mark.uses_real_redis
@pytest.mark.asyncio
async def test_no_connection_leaks_under_load():
    """Verify no connection leaks logic (simulated)."""
    await redis_factory.close_redis_pool()

    mock_pool_instance = MagicMock(spec=ConnectionPool)
    mock_pool_instance.disconnect = AsyncMock()

    with patch("src.app.core.redis_provider.ConnectionPool.from_url", return_value=mock_pool_instance) as mock_from_url:
        await redis_factory.get_redis_pool()
        kwargs = mock_from_url.call_args[1]
        assert kwargs["max_connections"] == settings.REDIS_CACHE_MAX_CONNECTIONS

    await redis_factory.close_redis_pool()


# =============================================================================
# Tests from test_scan_bounds.py
# =============================================================================


@pytest.mark.asyncio
async def test_migrate_tenant_cache_index_scan_bounds():
    """Verify migration stops at MAX_ITERATIONS and logs warning."""
    mock_client = AsyncMock()

    # infinite loop of cursors if not bounded
    # We want to check it stops at 1000
    # return cursor 1 (not 0) forever
    mock_client.scan.return_value = (1, ["key"])

    with (
        patch("src.app.core.utils.cache.client", mock_client),
        patch("src.app.core.utils.cache.stampede_logger") as mock_logger,
    ):
        await cache_module.migrate_tenant_cache_index()

        # Should have called scan 1000 times (MAX_ITERATIONS)
        assert mock_client.scan.call_count == 1000

        # Should log warning
        mock_logger.warning.assert_called_with(
            "SCAN iteration limit reached in migrate_tenant_cache_index",
            extra={"pattern": "tenant:*", "iterations": 1000},
        )
