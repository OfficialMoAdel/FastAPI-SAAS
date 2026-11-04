# cache

## Overview
Component package containing __init__.py, client.py, dependencies.py, invalidation_channel.py, invalidation_exhaustion.py, l1.py, read_through.py, warmer.py.

## Interface
- client.py:CacheClient
- client.py:RedisCacheAdapter
- dependencies.py:async_get_redis
- invalidation_channel.py:InvalidationChannel
- invalidation_exhaustion.py:ExhaustionMarker
- invalidation_exhaustion.py:InvalidationPolicy
- invalidation_exhaustion.py:invalidate_with_exhaustion
- l1.py:_Sentinel
- l1.py:KeyCodec
- l1.py:RawKeyCodec
- l1.py:PrefixedKeyCodec
- l1.py:IntKeyCodec
- l1.py:PairKeyCodec
- l1.py:L1Cache
- l1.py:register_l1_channel
- l1.py:registered_l1_channels
- l1.py:start_all_l1_listeners
- l1.py:stop_all_l1_listeners
- l1.py:import_l1_core_owner_modules
- read_through.py:ReadThroughPolicy
- read_through.py:read_through
- read_through.py:_publish
- read_through.py:_wait_for_peer
- read_through.py:_random_uniform
- read_through.py:_record
- warmer.py:CacheWarmingResult
- warmer.py:CacheWarmer
- warmer.py:warm_tenant_cache
- warmer.py:warm_caches

## Invariants
- client.py:_DEFAULT_TTL = 300
- dependencies.py: raise MissingClientError("Redis client not initialized")
- invalidation_exhaustion.py:INVALIDATION_ATTEMPTS
- invalidation_exhaustion.py: raise ValueError("InvalidationPolicy.family must be a non-empty name")
- invalidation_exhaustion.py: raise ValueError("InvalidationPolicy.exhausted_message must name what stays stale")
- invalidation_exhaustion.py: raise ValueError(f"family {policy.family!r} declares a poison-key marker but no write_marker was given")
- l1.py:BROADCAST_TOKEN
- l1.py:BROADCAST
- l1.py:IGNORE
- l1.py:_CHANNELS
- l1.py: raise ValueError(f"L1Cache {name!r} requires at least one cache")
- read_through.py: raise ValueError(
- read_through.py: raise ValueError("give_up_seconds must be >= 0")
- warmer.py:DEFAULT_TIMEOUT = 30.0
- warmer.py:TENANT_CACHE_TTL = _TENANT_CACHE_TTL

## Side Effects
- dependencies.py: imports redis - Redis access
- warmer.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- invalidation_channel.py: uses publish( - publishes events/messages

## Verification
- Run: `uv run pytest`
