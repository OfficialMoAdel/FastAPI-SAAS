"""Tenant cache index — set-based O(|S|) invalidation with prefix sharding."""

import inspect
from typing import Any

from redis.exceptions import RedisError

from src.app.core.utils import cache as _state
from src.app.core.utils.cache.index_policy import index_ttl


def _matches_prefix(cache_key: str, prefix: str) -> bool:
    """Does a FULL cache key contain the business prefix ``prefix``?

    Index members are complete keys built by ``decorator._build_cache_key``:

    - ``public:{version}:{prefix}:{id}``
    - ``tenant:{tid}:{version}:{prefix}:{id}``
    - ``tenant:{tid}:user:{uid}:{version}:{prefix}:{id}``

    The prefix position varies with the key shape, and the prefix itself may
    contain colons (``user_post_cache:{username}``), so slicing at a fixed
    segment cannot work. Wrapping both sides in ``:`` and testing containment
    matches the prefix only at segment boundaries, at any depth.

    NOT the live implementation. The S-14 global-index fallback now runs inside
    the ``cache_tenant_prefix_drain`` Lua script (``lua_manager.py``), which
    matches with ``string.find(':' .. member .. ':', ':' .. prefix .. ':', 1,
    true)`` — the same colon-boundary rule, executed atomically with the drain.
    The LUA SCRIPT IS AUTHORITATIVE; this Python form has no production caller
    (only ``tests/unit/core/cache/test_cache_index.py``) and is kept as the
    readable, unit-tested statement of the rule. An edit to the matching rule
    must land in the Lua script, and this helper must follow it — never the
    other way round, or the two matchers drift with the untested one winning.
    """
    if not prefix:
        return False
    return f":{prefix}:" in f":{cache_key}:"


_GLOBAL_DRAIN_CHUNK_SIZE = 200


def _decode_redis_members(raw_members: object) -> list[str]:
    """Decode bytes/str items returned by Redis SMEMBERS into sorted unique strings."""
    if not raw_members or not isinstance(raw_members, set | list | tuple):
        return []
    return [
        m.decode("utf-8", errors="replace") if isinstance(m, bytes) else str(m)
        for m in raw_members
    ]


async def _drain_tenant_global_pipelined(client: Any, tenant_id: int | str) -> int:
    """Drain all tracked keys for ``tenant_id`` with bounded pipelined UNLINK/SREM (P1-1 20.3).

    Replaces the former Lua ``SCAN`` + nested ``SREM`` loop (``cache_tenant_global_drain``),
    which blocked single-threaded Redis, truncated at 1000 SCAN iterations, and violated
    Redis Cluster key-declaration rules.

    Pruning captured members via ``SREM`` (rather than blindly deleting the index sets)
    preserves keys added by a concurrent writer during the drain. Empty sets are
    automatically reclaimed by Redis, and empty shard names are pruned from
    ``tenant_shards:{tid}``.
    """
    redis_client = client
    global_index_key = _state._tenant_index_key(tenant_id)
    shards_index_key = _tenant_shards_index_key(tenant_id)

    raw_members = await redis_client.smembers(global_index_key)
    members = _decode_redis_members(raw_members)
    if not members:
        return 0

    raw_shards = await redis_client.smembers(shards_index_key)
    tracked_shards = _decode_redis_members(raw_shards)

    # P2 (R1-06): If the shard registry is empty (e.g. legacy prefix shards from
    # an earlier release before tenant_shards:{tid} existed), fall back to a
    # bounded SCAN of tenant_index:{tid}:* so orphaned shards are still pruned.
    if not tracked_shards and hasattr(redis_client, "scan"):
        cursor: int | str = 0
        discovered: set[str] = set()
        for _ in range(20):
            cursor, batch = await redis_client.scan(
                cursor=cursor,
                match=f"tenant_index:{tenant_id}:*",
                count=500,
            )
            discovered.update(_decode_redis_members(batch))
            if cursor == 0 or cursor == "0":
                break
        tracked_shards = sorted(discovered)

    tracked_shard_set = set(tracked_shards)
    tenant_key_prefix = f"tenant:{tenant_id}:"
    shard_key_prefix = f"tenant_index:{tenant_id}:"

    deleted_total = 0
    for start in range(0, len(members), _GLOBAL_DRAIN_CHUNK_SIZE):
        chunk = members[start : start + _GLOBAL_DRAIN_CHUNK_SIZE]
        # P2 (R1-50): Partition chunk members by their owning shard instead of
        # issuing O(|members| * |shards|) full-chunk SREMs against every shard.
        shard_buckets: dict[str, list[str]] = {}
        unmatched_members: list[str] = []
        if tracked_shards:
            for member in chunk:
                matched_shard: str | None = None
                # Wave 2 P2-14 (R1-59): Only fast-path simple 4-segment keys
                # (`tenant:{tid}:{prefix}:{id}`). Multi-segment keys such as
                # `tenant:{tid}:user:{uid}:{ver}:{prefix}:{id}` live under
                # `{prefix}`, not `user`, so route them to unmatched_members.
                if member.startswith(tenant_key_prefix) and member.count(":") == 3:
                    rest = member[len(tenant_key_prefix) :]
                    prefix = rest.split(":", 1)[0]
                    candidate = f"{shard_key_prefix}{prefix}"
                    if candidate in tracked_shard_set:
                        matched_shard = candidate
                if matched_shard is not None:
                    shard_buckets.setdefault(matched_shard, []).append(member)
                else:
                    unmatched_members.append(member)

        async with redis_client.pipeline(transaction=False) as pipe:
            if hasattr(pipe, "unlink"):
                pipe.unlink(*chunk)
            else:
                pipe.delete(*chunk)
            pipe.srem(global_index_key, *chunk)
            for shard_key, shard_members in shard_buckets.items():
                pipe.srem(shard_key, *shard_members)
            if unmatched_members:
                for shard_key in tracked_shards:
                    pipe.srem(shard_key, *unmatched_members)
            results = await pipe.execute()
        if isinstance(results, list) and results and isinstance(results[0], int):
            deleted_total += results[0]
        else:
            deleted_total += len(chunk)

    if tracked_shards:
        async with redis_client.pipeline(transaction=False) as card_pipe:
            for shard_key in tracked_shards:
                card_pipe.scard(shard_key)
            card_results = await card_pipe.execute()
        if isinstance(card_results, list) and len(card_results) == len(tracked_shards):
            empty_shards = [
                shard
                for shard, count in zip(tracked_shards, card_results, strict=True)
                if isinstance(count, int) and count == 0
            ]
            if empty_shards:
                await redis_client.srem(shards_index_key, *empty_shards)

    return deleted_total


async def invalidate_tenant_cache(tenant_id: int | str, prefix: str | None = None) -> int:
    """Invalidate all cache entries for a tenant using set-based indexing.

    This uses a Redis Set to track all keys for a tenant, enabling O(|S|)
    invalidation where S is the number of keys for that tenant, instead
    of O(K) where K is total keys in Redis.

    Optimized to use prefix-sharded indexes for O(1) subset invalidation.

    Args:
        tenant_id: Tenant identifier
        prefix: Optional prefix to limit invalidation scope

    Returns
    -------
        Number of keys deleted
    """
    client = _state.client
    if client is None:
        return 0

    # P1-1: Hierarchical Tenant Index Sharding
    # Prefix drains use the bounded `cache_tenant_prefix_drain` Lua script;
    # full-tenant drains (P1-1 20.3) use tracked shard sets (`tenant_shards:{tid}`)
    # with bounded pipelined UNLINK/SREM outside Lua so Redis is never blocked by
    # server-side SCAN loops.
    if prefix:
        index_key = _state._tenant_prefix_index_key(tenant_id, prefix)
        global_index_key = _state._tenant_index_key(tenant_id)
        deleted = await _state.get_lua_manager().execute(
            client,
            "cache_tenant_prefix_drain",
            [index_key, global_index_key],
            [prefix],
        )
        return int(deleted or 0)

    return await _drain_tenant_global_pipelined(client, tenant_id)


def _tenant_index_key(tenant_id: int | str) -> str:
    """Get the Redis Set key that indexes all cache keys for a tenant.

    Args:
        tenant_id: Tenant identifier

    Returns
    -------
        Index set key like 'tenant_index:123'
    """
    return f"tenant_index:{tenant_id}"


def _tenant_prefix_index_key(tenant_id: int | str, prefix: str) -> str:
    """Get the Redis Set key that indexes tenant cache keys for a specific prefix.

    Args:
        tenant_id: Tenant identifier
        prefix: Cache key prefix

    Returns
    -------
        Index set key like 'tenant_index:123:user'
    """
    return f"tenant_index:{tenant_id}:{prefix}"


def _tenant_shards_index_key(tenant_id: int | str) -> str:
    """Get the Redis Set key tracking active prefix-shard names for ``tenant_id`` (P1-1 20.3)."""
    return f"tenant_shards:{tenant_id}"


# P2-B: index sets default to a bounded expiry — a missing ttl must never
# leave a non-expiring index set behind (unbounded growth). Pass ttl=0/None
# explicitly to opt out for a caller-managed lifecycle.
#
# This is a DATA-key TTL, not an index TTL. ``index_ttl`` doubles it, so the
# default keeps an index set alive for 2h while the data it describes lives 1h —
# the rule ``cache/index_policy.py`` states and every other writer follows. The
# constant used to be 7200 and was passed straight to ``EXPIRE``, so the same
# number meant "index TTL" here and "data TTL" in ``set_tenant_cache``; the
# effective index lifetime is unchanged by stating it the other way round.
_DEFAULT_DATA_TTL = 3600


async def add_to_tenant_index(
    tenant_id: int | str,
    cache_key: str,
    ttl: int | None = _DEFAULT_DATA_TTL,
    *,
    prefix: str | None = None,
) -> bool:
    """Add a cache key to the tenant's index set.

    Should be called whenever a tenant-scoped key is written to cache.
    Adds to both the global tenant index and the prefix-sharded index.

    Args:
        tenant_id: Tenant identifier
        cache_key: The cache key to add to the index
        ttl: Time-to-live of the DATA key this entry describes, in seconds. The
            index sets are given ``index_ttl(ttl)`` (2x) so they always outlive
            the data: an index that expires first makes still-live keys
            unreachable, which is the stale-read hole P1-9 closed. Pass 0/None
            to opt out of the expiry for a caller-managed lifecycle.
            (Default: 1h of data -> 2h of index.)
        prefix: Business prefix used to choose the shard. Pass this for keys
            built by the cache decorator (which may be user-scoped). The legacy
            positional fallback only understands ``tenant:{tid}:{prefix}:...``
            keys and exists for callers that have not migrated.

    Returns
    -------
        True if added successfully, False if Redis unavailable
    """
    client = _state.client
    if client is None:
        return False

    index_key = _tenant_index_key(tenant_id)

    if prefix is None:
        # Legacy key format: tenant:{id}:{prefix}:...
        parts = cache_key.split(":", 3)
        if len(parts) >= 3 and parts[0] == "tenant":
            prefix = parts[2]

    prefix_index_key = _tenant_prefix_index_key(tenant_id, prefix) if prefix else None
    # P1-9: an index must outlive the data key. This writer previously used the
    # exact data TTL, which recreated the stale-read hole the other writers
    # avoid.
    index_expiry = index_ttl(ttl) if ttl else None

    async with client.pipeline(transaction=False) as pipe:
        pipe.sadd(index_key, cache_key)
        if index_expiry:
            pipe.expire(index_key, index_expiry)

        if prefix_index_key:
            shards_key = _tenant_shards_index_key(tenant_id)
            pipe.sadd(prefix_index_key, cache_key)
            pipe.sadd(shards_key, prefix_index_key)
            if index_expiry:
                pipe.expire(prefix_index_key, index_expiry)
                pipe.expire(shards_key, index_expiry)

        await pipe.execute()

    return True


async def remove_from_tenant_index(
    tenant_id: int | str,
    cache_key: str,
    *,
    prefix: str | None = None,
) -> bool:
    """Remove a cache key from the tenant's index set.

    Should be called when a specific tenant key is deleted.
    Removes from both global and sharded indexes.

    Args:
        tenant_id: Tenant identifier
        cache_key: The cache key to remove from the index
        prefix: Business prefix used to choose the shard. Pass this for keys
            built by the cache decorator (which may be user-scoped). The legacy
            positional fallback only understands ``tenant:{tid}:{prefix}:...``
            keys and exists for callers that have not migrated.

    Returns
    -------
        True if removed successfully, False if Redis unavailable
    """
    client = _state.client
    if client is None:
        return False

    index_key = _tenant_index_key(tenant_id)

    if prefix is None:
        parts = cache_key.split(":", 3)
        if len(parts) >= 3 and parts[0] == "tenant":
            prefix = parts[2]

    prefix_index_key = _tenant_prefix_index_key(tenant_id, prefix) if prefix else None

    async with client.pipeline(transaction=False) as pipe:
        pipe.srem(index_key, cache_key)
        if prefix_index_key:
            pipe.srem(prefix_index_key, cache_key)
        await pipe.execute()

    return True


async def set_tenant_cache(
    tenant_id: int | str,
    prefix: str,
    key_parts: tuple[str | int, ...],
    value: str,
    ttl: int = 3600,
) -> bool:
    """Set a tenant-scoped cache value with automatic index tracking.

    This is the preferred way to set tenant cache values as it automatically
    maintains the tenant key index for efficient invalidation.

    Args:
        tenant_id: Tenant identifier
        prefix: Cache key prefix (e.g., 'user', 'permissions')
        key_parts: Additional key parts
        value: Serialized value to cache
        ttl: Time-to-live in seconds (default: 1 hour)

    Returns
    -------
        True if set successfully, False if Redis unavailable
    """
    client = _state.client
    if client is None:
        return False

    cache_key = _state.tenant_cache_key(tenant_id, prefix, *key_parts)
    index_expiry = index_ttl(ttl)
    global_index_key = _tenant_index_key(tenant_id)

    # Use pipeline for atomic set + index add
    async with client.pipeline(transaction=False) as pipe:
        pipe.setex(cache_key, ttl, value)
        pipe.sadd(global_index_key, cache_key)
        pipe.expire(global_index_key, index_expiry)

        # Also add to prefix-sharded index and shard registry (P1-1 20.3)
        sharded_index_key = _tenant_prefix_index_key(tenant_id, prefix)
        shards_key = _tenant_shards_index_key(tenant_id)
        pipe.sadd(sharded_index_key, cache_key)
        pipe.expire(sharded_index_key, index_expiry)
        pipe.sadd(shards_key, sharded_index_key)
        pipe.expire(shards_key, index_expiry)
        await pipe.execute()

    return True


async def get_tenant_cache(
    tenant_id: int | str,
    prefix: str,
    *key_parts: str | int,
) -> str | None:
    """Get a tenant-scoped cache value.

    Args:
        tenant_id: Tenant identifier
        prefix: Cache key prefix
        *key_parts: Additional key parts

    Returns
    -------
        Cached value or None if not found
    """
    client = _state.client
    if client is None:
        return None

    cache_key = _state.tenant_cache_key(tenant_id, prefix, *key_parts)
    result: str | None = await client.get(cache_key)  # type: ignore[assignment]
    return result


async def delete_tenant_cache(
    tenant_id: int | str,
    prefix: str,
    *key_parts: str | int,
) -> bool:
    """Delete a specific tenant-scoped cache value.

    Also removes the key from the tenant index.

    Args:
        tenant_id: Tenant identifier
        prefix: Cache key prefix
        *key_parts: Additional key parts

    Returns
    -------
        True if deleted, False if Redis unavailable
    """
    client = _state.client
    if client is None:
        return False

    cache_key = _state.tenant_cache_key(tenant_id, prefix, *key_parts)
    prefix_index_key = _tenant_prefix_index_key(tenant_id, prefix)

    # Use pipeline for atomic delete + index remove
    async with client.pipeline(transaction=False) as pipe:
        pipe.delete(cache_key)
        pipe.srem(_tenant_index_key(tenant_id), cache_key)
        pipe.srem(prefix_index_key, cache_key)
        await pipe.execute()

    return True


async def _batch_read_ttls(client: Any, keys: list[str]) -> list[int | None]:
    """Read Redis TTLs for ``keys`` in one pipeline RTT, falling back to per-key TTL on minimal mocks."""
    if not keys:
        return []
    pipe_factory = getattr(client, "pipeline", None)
    if callable(pipe_factory):
        try:
            pipe_obj = pipe_factory(transaction=False)
            if inspect.isawaitable(pipe_obj):
                pipe_obj = await pipe_obj
            if callable(getattr(pipe_obj, "ttl", None)):
                async with pipe_obj as ttl_pipe:
                    for key in keys:
                        ttl_pipe.ttl(key)
                    results = await ttl_pipe.execute()
                if isinstance(results, list | tuple) and len(results) == len(keys):
                    return [
                        val if isinstance(val, int) and not isinstance(val, bool) else None
                        for val in results
                    ]
        except (RedisError, OSError, RuntimeError, ValueError, TypeError):
            pass

    ttl_fn = getattr(client, "ttl", None)
    if not callable(ttl_fn):
        return [None] * len(keys)
    out: list[int | None] = []
    for key in keys:
        try:
            raw = await ttl_fn(key)
            out.append(raw if isinstance(raw, int) and not isinstance(raw, bool) else None)
        except (RedisError, OSError, RuntimeError, ValueError, TypeError):
            out.append(None)
    return out


async def migrate_tenant_cache_index(tenant_id: int | str | None = None) -> dict[str, int]:
    """Migrate existing tenant cache keys to the set-based index.

    This scans for existing tenant:* keys and adds them to the appropriate
    index sets. Run this once during deployment to populate indexes for
    existing cached data.

    Args:
        tenant_id: Optional specific tenant to migrate. If None, migrates all.

    Returns
    -------
        Dict with migration stats: {'tenants_migrated': N, 'keys_indexed': M}
    """
    client = _state.client
    if client is None:
        return {"tenants_migrated": 0, "keys_indexed": 0}

    pattern = f"tenant:{tenant_id}:*" if tenant_id else "tenant:*"
    tenants_seen: set[str] = set()
    keys_indexed = 0
    cursor = 0
    iterations = 0
    default_migration_expiry = index_ttl(_DEFAULT_DATA_TTL)

    while True:
        iterations += 1
        if iterations > _state.MAX_SCAN_ITERATIONS:
            # Prevent infinite loops if scan keeps returning cursor
            _state.stampede_logger.warning(
                "SCAN iteration limit reached in migrate_tenant_cache_index",
                extra={"pattern": pattern, "iterations": _state.MAX_SCAN_ITERATIONS},
            )
            break

        cursor, keys = await client.scan(cursor, match=pattern, count=100)
        if keys:
            # P1 FIX (code-review): keys are bytes when decode_responses=False;
            # str.split on bytes raises TypeError and mixed-type sadd corrupts
            # the index. Decode first. Pipeline acquisition handles both the
            # real client (sync factory returning an async-CM) and test
            # doubles (AsyncMock whose call returns a coroutine).
            # Wave 2 P2-14 (R1-17 / R1-29) + P2-10: Deduplicate EXPIRE per touched index/shard
            # set per batch and batch-read key & target-set TTLs in pipelines (never shortening
            # an existing longer-lived index set).
            touched_expiries: dict[str, int] = {}
            parsed_rows: list[tuple[str, str, str, str]] = []
            for key in keys:
                key_str = key.decode("utf-8", errors="replace") if isinstance(key, bytes) else str(key)
                # Extract tenant_id from key (format: tenant:123:prefix:...)
                parts = key_str.split(":", 2)
                if len(parts) >= 3:
                    tid = parts[1]
                    tenants_seen.add(tid)
                    index_key = f"tenant_index:{tid}"

                    rest = parts[2]
                    rest_parts = rest.split(":", 1)
                    prefix = rest_parts[0]

                    shard_key = f"tenant_index:{tid}:{prefix}"
                    shards_key = _tenant_shards_index_key(tid)
                    parsed_rows.append((key_str, index_key, shard_key, shards_key))

            key_ttls = await _batch_read_ttls(client, [row[0] for row in parsed_rows])
            decoded_entries: list[tuple[str, str, str, str, int]] = []
            for (key_str, index_key, shard_key, shards_key), raw_ttl in zip(parsed_rows, key_ttls, strict=True):
                key_expiry = (
                    max(default_migration_expiry, index_ttl(raw_ttl))
                    if raw_ttl is not None and raw_ttl > 0
                    else default_migration_expiry
                )
                decoded_entries.append((key_str, index_key, shard_key, shards_key, key_expiry))
                for target_set in (index_key, shard_key, shards_key):
                    prev = touched_expiries.get(target_set, 0)
                    if key_expiry > prev:
                        touched_expiries[target_set] = key_expiry

            if touched_expiries:
                target_keys = list(touched_expiries.keys())
                existing_ttls = await _batch_read_ttls(client, target_keys)
                for target_set, existing_ttl in zip(target_keys, existing_ttls, strict=True):
                    if existing_ttl is not None and existing_ttl > touched_expiries[target_set]:
                        touched_expiries[target_set] = existing_ttl

            pipe_obj = client.pipeline(transaction=False)
            if inspect.isawaitable(pipe_obj):
                pipe_obj = await pipe_obj
            async with pipe_obj as pipe:
                for key_str, index_key, shard_key, shards_key, _exp in decoded_entries:
                    pipe.sadd(index_key, key_str)
                    pipe.sadd(shard_key, key_str)
                    pipe.sadd(shards_key, shard_key)
                    keys_indexed += 1
                for target_set, final_ttl in touched_expiries.items():
                    pipe.expire(target_set, final_ttl)
                await pipe.execute()
        if cursor == 0:
            break

    return {"tenants_migrated": len(tenants_seen), "keys_indexed": keys_indexed}


async def get_tenant_index_size(tenant_id: int | str) -> int:
    """Get the number of cached keys for a tenant.

    Useful for monitoring and debugging.

    Args:
        tenant_id: Tenant identifier

    Returns
    -------
        Number of keys in the tenant's index
    """
    client = _state.client
    if client is None:
        return 0

    index_key = _tenant_index_key(tenant_id)
    count: int = await client.scard(index_key)  # type: ignore[misc, assignment]
    return count
