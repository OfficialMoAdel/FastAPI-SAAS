"""GCRA-only RateLimiter facade (P3.1.2: fixed-window engine retired)."""

import math
from typing import Optional

from redis.asyncio import Redis

from src.app.core.logger import get_logger

logger = get_logger(__name__)


class RateLimiter:
    """Thin GCRA-backed singleton facade retained for backward compatibility."""

    _instance: Optional["RateLimiter"] = None

    def __new__(cls) -> "RateLimiter":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    @classmethod
    def get_client(cls) -> Redis:
        from src.app.core.redis_provider import get_redis

        client = get_redis()
        if client is None:
            logger.error("Redis client is not initialized.")
            raise RuntimeError("Redis client is not initialized.")
        return client

    async def check_rate_limit(
        self, key: str, limit: int, period: int, *, fail_closed: bool = False
    ) -> tuple[bool, int]:
        """Check if ``key`` is rate limited using GCRA; returns ``(is_limited, used_count)``."""
        is_limited, remaining, _retry_after, _degraded = await self.check_rate_limit_algorithm_with_status(
            key, limit, period, fail_closed=fail_closed
        )
        used = limit + 1 if is_limited else max(0, limit - remaining)
        return is_limited, used

    async def check_rate_limit_algorithm(
        self, key: str, limit: int, period: int, *, fail_closed: bool = False
    ) -> tuple[bool, int, int]:
        """Check rate limit using GCRA; returns ``(is_limited, remaining, retry_after)``."""
        is_limited, remaining, retry_after, _degraded = await self.check_rate_limit_algorithm_with_status(
            key, limit, period, fail_closed=fail_closed
        )
        return is_limited, remaining, retry_after

    async def check_rate_limit_algorithm_with_status(
        self, key: str, limit: int, period: int, *, fail_closed: bool = False
    ) -> tuple[bool, int, int, bool]:
        """Check rate limit exclusively via GCRA (P3.1.2: no fixed-window fallback)."""
        from src.app.core.config import settings
        from src.app.core.observability.metrics import record_fail_open
        from src.app.core.utils.gcra_rate_limit import get_gcra_rate_limiter

        gcra = get_gcra_rate_limiter()
        if gcra is None:
            record_fail_open("rate_limit:gcra_uninitialized")
            logger.error("gcra_limiter_uninitialized", key=key)
            fail_open = settings.rate_limit.RATE_LIMIT_FAIL_OPEN and not fail_closed
            return (not fail_open), (limit if fail_open else 0), 0, True

        try:
            result = await gcra.check_rate_limit(key, limit, period, fail_closed=fail_closed)
            retry_after = int(math.ceil(result.retry_after)) if result.is_limited else 0
            degraded = getattr(result, "degraded", False) is True
            if degraded:
                record_fail_open("rate_limit:gcra_degraded")
            return result.is_limited, result.remaining, retry_after, degraded
        except Exception as e:
            record_fail_open("rate_limit:gcra_degraded")
            logger.error("gcra_check_failed", key=key, error=str(e))
            fail_open = settings.rate_limit.RATE_LIMIT_FAIL_OPEN and not fail_closed
            return (not fail_open), (limit if fail_open else 0), 0, True

    @classmethod
    def reset(cls) -> None:
        """Reset the singleton instance (test isolation)."""
        cls._instance = None
        logger.debug("RateLimiter singleton reset")


def get_rate_limiter() -> RateLimiter:
    """Get the singleton rate limiter instance."""
    return RateLimiter()


def reset_rate_limiter() -> None:
    """Reset the rate limiter singleton for test isolation."""
    RateLimiter.reset()


# Module-level instance for backward compatibility
rate_limiter = RateLimiter()
