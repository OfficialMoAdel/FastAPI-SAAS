"""Canonical core cache infrastructure (P3.2.1).

Single public entry point for tenant-scoped cache keys, Redis cache client,
FastAPI Redis DI provider, read-through caching, L1 pub/sub seams, and cache
warming.
"""

from src.app.core.cache.client import CacheClient, RedisCacheAdapter, cache_client
from src.app.core.cache.dependencies import async_get_redis
from src.app.core.cache.invalidation_channel import InvalidationChannel
from src.app.core.cache.keys import build_tenant_key, tenant_cache_key, tenant_cache_pattern
from src.app.core.cache.l1 import L1Cache
from src.app.core.cache.read_through import ReadThroughPolicy, read_through

__all__ = [
    "CacheClient",
    "InvalidationChannel",
    "L1Cache",
    "ReadThroughPolicy",
    "RedisCacheAdapter",
    "async_get_redis",
    "build_tenant_key",
    "cache_client",
    "read_through",
    "tenant_cache_key",
    "tenant_cache_pattern",
]
