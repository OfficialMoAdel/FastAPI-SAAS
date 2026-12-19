"""Redis cache utilities — tenant-scoped keys, tenant index, pattern invalidation (P3.2.2).

The legacy ``@cache`` route decorator (``decorator.py``) was removed in Phase 3;
service-level caching uses ``src.app.core.cache.read_through`` / ``cache_client``.
"""

import asyncio
import random
import re
from collections.abc import AsyncGenerator
from typing import Any

from redis.asyncio import ConnectionPool, Redis

from src.app.core.config import settings
from src.app.core.exceptions.cache_exceptions import (
    CacheIdentificationInferenceError,
    InvalidRequestError,
    MissingClientError,
)
from src.app.core.json_utils import json_dumps, json_loads
from src.app.core.logger import get_logger
from src.app.core.monitoring.r1_unified_metrics import record_xfetch_latency
from src.app.core.utils.lua_manager import get_lua_manager

# Global set to hold strong references to background tasks (prevents GC of running tasks)
_background_tasks: set[Any] = set()

# Shared Redis connection pool / client; initialized by core.setup at startup.
pool: ConnectionPool | None = None
client: Redis | None = None

MAX_SCAN_ITERATIONS = 1000

logger = get_logger(__name__)

# Structlog logger for stampede (name preserved from the monolith)
stampede_logger: Any = get_logger("src.app.core.utils.cache.stampede")

from uuid import UUID  # noqa: E402

# DI provider relocated to core/cache/dependencies.py; re-exported here
# for backward compatibility with existing import sites.
from src.app.core.cache.dependencies import async_get_redis  # noqa: E402,F401
from src.app.core.tenancy.context import get_current_tenant  # noqa: E402

from .keys import build_tenant_key, tenant_cache_key, tenant_cache_pattern  # noqa: E402,F401
from .patterns import (  # noqa: E402,F401
    _pattern_index_key,
    invalidate_by_pattern,
    register_key_patterns,
    set_cache_with_patterns,
)
from .tenant_index import (  # noqa: E402,F401
    _tenant_index_key,
    _tenant_prefix_index_key,
    add_to_tenant_index,
    delete_tenant_cache,
    get_tenant_cache,
    get_tenant_index_size,
    invalidate_tenant_cache,
    migrate_tenant_cache_index,
    remove_from_tenant_index,
    set_tenant_cache,
)

