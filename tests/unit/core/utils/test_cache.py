"""Tests for src.app.core.utils.cache covering tenant-scoped cache,
read-through protection, pattern invalidation, and helpers.

Legacy ``@cache`` route-decorator tests were removed after Phase 3.2.2 retired
``src/app/core/utils/cache/decorator.py``.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from redis.asyncio import Redis

from src.app.core.cache.read_through import ReadThroughPolicy, read_through
from src.app.core.exceptions.cache_exceptions import MissingClientError
from src.app.core.utils import cache as cache_mod
from src.app.core.utils.cache import (
    _pattern_index_key,
    _tenant_index_key,
    _tenant_prefix_index_key,
    add_to_tenant_index,
    async_get_redis,
    build_tenant_key,
    delete_tenant_cache,
    get_tenant_cache,
    get_tenant_index_size,
    invalidate_by_pattern,
    invalidate_tenant_cache,
    migrate_tenant_cache_index,
    register_key_patterns,
    remove_from_tenant_index,
    set_cache_with_patterns,
    set_tenant_cache,
    tenant_cache_key,
    tenant_cache_pattern,
)


def _make_client() -> MagicMock:
    """Build a MagicMock standing in for a redis.asyncio.Redis client."""
    client = MagicMock(spec=Redis)
    pipe = AsyncMock()
    pipe.execute = AsyncMock(return_value=[1])
    client.pipeline = MagicMock(return_value=AsyncMockCM(pipe))
    client.smembers = AsyncMock(return_value=set())
    client.scan = AsyncMock(return_value=(0, []))
    client.get = AsyncMock(return_value=None)
    client.ttl = AsyncMock(return_value=-1)
    client.set = AsyncMock(return_value=True)
    client.setex = AsyncMock(return_value=True)
    client.delete = AsyncMock(return_value=1)
    client.sadd = AsyncMock(return_value=1)
    client.srem = AsyncMock(return_value=1)
    client.evalsha = AsyncMock(return_value=1)
    client.eval = AsyncMock(return_value=1)
    client.scard = AsyncMock(return_value=0)
    return client


class AsyncMockCM:
    """Async context manager wrapper returning the given object on enter."""

    def __init__(self, obj: Any) -> None:
        self._obj = obj

    async def __aenter__(self) -> Any:
        return self._obj

    async def __aexit__(self, *exc: Any) -> None:
        return None


@pytest.fixture
def client() -> MagicMock:
    return _make_client()


@pytest.fixture(autouse=True)
def patch_client(client: MagicMock) -> AsyncGenerator[None]:
    """Patch the module-level client to a mock for Redis-backed tests."""
    with patch.object(cache_mod, "client", client):
        yield


# ---------------------------------------------------------------------------
# Pure helpers (no Redis)
# ---------------------------------------------------------------------------


def test_build_tenant_key_with_tenant() -> None:
    assert build_tenant_key("user:1", 5) == "tenant:5:user:1"


def test_build_tenant_key_already_scoped() -> None:
    assert build_tenant_key("tenant:5:user:1", 5) == "tenant:5:user:1"


def test_build_tenant_key_no_tenant() -> None:
    assert build_tenant_key("user:1") == "user:1"


def test_tenant_cache_key() -> None:
    assert tenant_cache_key(1, "user", 42) == "tenant:1:user:42"
    assert tenant_cache_key(1, "permissions", "admin") == "tenant:1:permissions:admin"


def test_tenant_cache_pattern_default() -> None:
    assert tenant_cache_pattern(1) == "tenant:1:*"


def test_tenant_cache_pattern_prefix() -> None:
    assert tenant_cache_pattern(1, "user") == "tenant:1:user:*"


def test_tenant_index_key() -> None:
    assert _tenant_index_key(7) == "tenant_index:7"


def test_tenant_prefix_index_key() -> None:
    assert _tenant_prefix_index_key(7, "user") == "tenant_index:7:user"


def test_pattern_index_key() -> None:
    assert _pattern_index_key("user:*:profile") == "idx_pattern:user:_STAR_:profile"


# ---------------------------------------------------------------------------
# Tenant-scoped cache (Redis-backed)
# ---------------------------------------------------------------------------


async def test_invalidate_tenant_cache_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        assert await invalidate_tenant_cache(1) == 0


async def test_invalidate_tenant_cache_empty(client: MagicMock) -> None:
    client.evalsha = AsyncMock(return_value=0)
    assert await invalidate_tenant_cache(1) == 0


async def test_invalidate_tenant_cache_with_prefix(client: MagicMock) -> None:
    client.smembers = AsyncMock(return_value={b"tenant:1:user:42"})
    client.scan = AsyncMock(return_value=(0, []))
    result = await invalidate_tenant_cache(1, prefix="user")
    assert result == 1


async def test_invalidate_tenant_cache_global(client: MagicMock) -> None:
    client.smembers = AsyncMock(return_value={b"tenant:1:user:42"})
    client.scan = AsyncMock(return_value=(0, []))
    result = await invalidate_tenant_cache(1)
    assert result == 1


async def test_invalidate_tenant_cache_global_sharded(client: MagicMock) -> None:
    client.smembers = AsyncMock(return_value={b"tenant:1:user:42"})
    client.scan = AsyncMock(return_value=(0, [b"tenant_index:1:user"]))
    result = await invalidate_tenant_cache(1)
    assert result == 1


async def test_add_to_tenant_index_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        assert await add_to_tenant_index(1, "tenant:1:user:42") is False


async def test_add_to_tenant_index_basic(client: MagicMock) -> None:
    assert await add_to_tenant_index(1, "tenant:1:user:42") is True


async def test_add_to_tenant_index_with_ttl(client: MagicMock) -> None:
    assert await add_to_tenant_index(1, "tenant:1:user:42", ttl=100) is True


async def test_remove_from_tenant_index_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        assert await remove_from_tenant_index(1, "tenant:1:user:42") is False


async def test_remove_from_tenant_index_basic(client: MagicMock) -> None:
    assert await remove_from_tenant_index(1, "tenant:1:user:42") is True


async def test_set_tenant_cache_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        assert await set_tenant_cache(1, "user", (42,), "v") is False


async def test_set_tenant_cache_ok(client: MagicMock) -> None:
    assert await set_tenant_cache(1, "user", (42,), "v") is True


async def test_get_tenant_cache_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        assert await get_tenant_cache(1, "user", 42) is None


async def test_get_tenant_cache_ok(client: MagicMock) -> None:
    client.get = AsyncMock(return_value="value")
    assert await get_tenant_cache(1, "user", 42) == "value"


async def test_delete_tenant_cache_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        assert await delete_tenant_cache(1, "user", 42) is False


async def test_delete_tenant_cache_ok(client: MagicMock) -> None:
    assert await delete_tenant_cache(1, "user", 42) is True


async def test_get_tenant_index_size_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        assert await get_tenant_index_size(1) == 0


async def test_get_tenant_index_size_ok(client: MagicMock) -> None:
    client.scard = AsyncMock(return_value=5)
    assert await get_tenant_index_size(1) == 5


async def test_migrate_tenant_cache_index_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        assert await migrate_tenant_cache_index() == {"tenants_migrated": 0, "keys_indexed": 0}


async def test_migrate_tenant_cache_index_ok(client: MagicMock) -> None:
    client.scan = AsyncMock(return_value=(0, ["tenant:3:user:1"]))
    result = await migrate_tenant_cache_index()
    assert result == {"tenants_migrated": 1, "keys_indexed": 1}


async def test_migrate_tenant_cache_index_iteration_limit(client: MagicMock) -> None:
    client.scan = AsyncMock(return_value=(1, []))
    result = await migrate_tenant_cache_index()
    assert result == {"tenants_migrated": 0, "keys_indexed": 0}


# ---------------------------------------------------------------------------
# Read-through seam
# ---------------------------------------------------------------------------


def _stub_cache(*, client: Any | object = object(), hit: bytes | None = None, get_sequence: list | None = None):
    from src.app.core.json_utils import json_loads

    raw = list(get_sequence) if get_sequence is not None else [hit]

    async def _get_json(key):
        value = raw.pop(0) if len(raw) > 1 else (raw[0] if raw else None)
        if value is None:
            return None
        return json_loads(value) if isinstance(value, bytes | str) else value

    cache = MagicMock()
    cache.client = client
    cache.get_json = AsyncMock(side_effect=_get_json)
    cache.set_nx = AsyncMock(return_value=True)
    cache.set_json = AsyncMock()
    cache.release_lock_if_owned = AsyncMock(return_value=True)
    return cache


async def test_read_through_no_client() -> None:
    fetch = AsyncMock(return_value={"a": 1})
    cache = _stub_cache(client=None)
    assert await read_through(cache, "k", fetch, ttl=100) == {"a": 1}
    fetch.assert_awaited_once()


async def test_read_through_hit() -> None:
    cache = _stub_cache(hit=b'{"a": 1}')
    fetch = AsyncMock()
    assert await read_through(cache, "k", fetch, ttl=100) == {"a": 1}
    fetch.assert_not_awaited()


async def test_read_through_claim_won_fetches_and_publishes() -> None:
    cache = _stub_cache()
    fetch = AsyncMock(return_value={"b": 2})
    result = await read_through(cache, "k", fetch, ttl=100)
    assert result == {"b": 2}
    cache.set_json.assert_awaited_once()
    args, kwargs = cache.set_json.await_args
    assert args[0] == "k" and args[1] == {"b": 2}
    assert kwargs.get("ttl") == 100
    cache.release_lock_if_owned.assert_awaited_once()


async def test_read_through_double_check_hit() -> None:
    cache = _stub_cache(get_sequence=[None, b'{"cached": 1}'])
    fetch = AsyncMock(return_value={"fresh": 2})
    result = await read_through(cache, "k", fetch, ttl=100)
    assert result == {"cached": 1}
    fetch.assert_not_awaited()


async def test_read_through_claim_lost_then_peer_publishes() -> None:
    cache = _stub_cache(get_sequence=[None, None, None, b'{"c": 3}'])
    cache.set_nx = AsyncMock(return_value=False)
    fetch = AsyncMock(return_value={"c": 3})
    with (
        patch("src.app.core.cache.read_through.asyncio.sleep", new=AsyncMock()),
        patch("src.app.core.cache.read_through._random_uniform", return_value=0.0),
    ):
        result = await read_through(
            cache, "k", fetch, ttl=100, policy=ReadThroughPolicy(give_up_seconds=0.5)
        )
    assert result == {"c": 3}
    fetch.assert_not_awaited()


async def test_read_through_claim_lost_budget_spent_computes_anyway() -> None:
    cache = _stub_cache(get_sequence=[None, None, None, None])
    cache.set_nx = AsyncMock(return_value=False)
    fetch = AsyncMock(return_value={"d": 4})
    with (
        patch("src.app.core.cache.read_through.asyncio.sleep", new=AsyncMock()),
        patch("src.app.core.cache.read_through._random_uniform", return_value=0.0),
    ):
        result = await read_through(
            cache, "k", fetch, ttl=100, policy=ReadThroughPolicy(give_up_seconds=0.01)
        )
    assert result == {"d": 4}
    fetch.assert_awaited_once()


# ---------------------------------------------------------------------------
# Pattern-based invalidation
# ---------------------------------------------------------------------------


async def test_register_key_patterns_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        await register_key_patterns("k", ["p:*"], 100)


async def test_register_key_patterns_empty() -> None:
    await register_key_patterns("k", [], 100)


async def test_register_key_patterns_ok(client: MagicMock) -> None:
    await register_key_patterns("k", ["p:*"], 100)


async def test_pattern_index_ttl_is_double_data_ttl() -> None:
    """P1-9: the pattern index must outlive the data key (2x TTL)."""
    pipe = AsyncMock()
    pipe.execute = AsyncMock(return_value=[1])
    fake_client = MagicMock(spec=Redis)
    fake_client.pipeline = MagicMock(return_value=AsyncMockCM(pipe))
    with patch.object(cache_mod, "client", fake_client):
        await register_key_patterns("k", ["p:*"], 100)
        expire_calls = [c.args for c in pipe.expire.call_args_list]
        assert ("idx_pattern:p:_STAR_", 200) in expire_calls

        pipe.expire.reset_mock()
        await set_cache_with_patterns("k2", {"a": 1}, ttl=60, patterns=["q:*"])
        expire_calls = [c.args for c in pipe.expire.call_args_list]
        assert ("idx_pattern:q:_STAR_", 120) in expire_calls


async def test_invalidate_by_pattern_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        assert await invalidate_by_pattern("p:*") == 0


async def test_invalidate_by_pattern_empty(client: MagicMock) -> None:
    client.evalsha = AsyncMock(return_value=0)
    assert await invalidate_by_pattern("p:*") == 0


async def test_invalidate_by_pattern_ok(client: MagicMock) -> None:
    client.evalsha = AsyncMock(return_value=2)
    assert await invalidate_by_pattern("p:*") == 2
    args = client.evalsha.await_args.args
    assert args[1:] == (1, "idx_pattern:p:_STAR_")


async def test_set_cache_with_patterns_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        assert await set_cache_with_patterns("k", {"a": 1}) is False


async def test_set_cache_with_patterns_ok(client: MagicMock) -> None:
    assert await set_cache_with_patterns("k", {"a": 1}, patterns=["p:*"]) is True


# ---------------------------------------------------------------------------
# async_get_redis
# ---------------------------------------------------------------------------


async def test_async_get_redis_no_client() -> None:
    with patch.object(cache_mod, "client", None):
        with pytest.raises(MissingClientError):
            async for _ in async_get_redis():
                pass


async def test_async_get_redis_ok(client: MagicMock) -> None:
    async for c in async_get_redis():
        assert c is client
        break
