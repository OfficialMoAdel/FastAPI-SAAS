"""FastAPI dependency providing the shared Redis cache client.

The client is owned and initialized at startup by ``core.setup``; this module
is the DI seam that hands it to request handlers. It reads the client through
the owning module's namespace at call time so runtime reassignment
(startup/shutdown, test patches of ``utils.cache.client``) is always observed.
"""

from collections.abc import AsyncGenerator

from redis.asyncio import Redis

from src.app.core.exceptions.cache_exceptions import MissingClientError


async def async_get_redis() -> AsyncGenerator[Redis]:
    """Get the shared Redis client from the pool.

    Note: The shared client is initialized at startup and reuses
    the connection pool for all requests, avoiding per-request overhead.

    Yields
    ------
    Redis
        The shared Redis client instance.

    Raises
    ------
    MissingClientError
        If the Redis client has not been initialized.
    """
    # Resolved at call time to avoid an import cycle with core.utils.cache
    # while still observing runtime reassignments and test patches on `.client`.
    import src.app.core.utils.cache as _cache

    if _cache.client is None:
        raise MissingClientError("Redis client not initialized")
    yield _cache.client
