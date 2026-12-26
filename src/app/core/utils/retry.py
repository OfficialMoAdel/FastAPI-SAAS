"""Lightweight retry and fallback utilities.

Provides:
- with_retry: async exponential backoff retry execution
- with_fallback: async primary/fallback execution
- with_fallback_sync: sync primary/fallback execution
- LuaScriptError: exception raised during Lua script execution failures
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Literal, TypeVar, overload

from src.app.core.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T")

class R1OptimizationError(Exception):
    """Base exception for optimization errors."""

    def __init__(self, message: str, optimization: str = "unknown") -> None:
        super().__init__(message)
        self.optimization = optimization
        self.timestamp = time.time()


class LuaScriptError(R1OptimizationError):
    """Error executing a Lua script."""

    def __init__(self, message: str, script_name: str = "unknown") -> None:
        super().__init__(message, optimization="lua_script")
        self.script_name = script_name

# Exceptions that signal a BUG, not a dependency blip. Retrying them wastes
# the caller's latency budget and delays a stack trace nobody wanted anyway.
# Checked before `exceptions` so they win even when a caller passes the
# `(Exception,)` default.
#
# Deliberately excludes ValueError-adjacent cases that services use as real
# transient signals (e.g. an HTTP error wrapped in ValueError) — narrowing
# further belongs in the caller's `exceptions` tuple, not here.
_NEVER_RETRY: tuple[type[BaseException], ...] = (
    TypeError,
    AttributeError,
    AssertionError,
    ImportError,
    NameError,
    UnboundLocalError,
)


async def with_retry[T](
    fn: Callable[[], Awaitable[T]],
    max_attempts: int = 3,
    delay_seconds: float = 0.1,
    backoff_factor: float = 2.0,
    exceptions: tuple[type[Exception], ...] = (Exception,),
    on_retry: Callable[[Exception, int], None] | None = None,
    retry_after_attr: str | None = None,
    max_retry_after: float = 120.0,
    max_elapsed: float | None = None,
    jitter: bool = True,
) -> T:
    """Execute function with exponential backoff retry.

    Args:
        fn: Async function to execute
        max_attempts: Maximum number of attempts
        delay_seconds: Initial delay between retries
        backoff_factor: Multiplier for delay on each retry
        exceptions: Tuple of exceptions to catch and retry
        on_retry: Optional callback on each retry (exception, attempt_number)
        retry_after_attr: Optional attribute name read off the caught
            exception for a server-directed wait (e.g. parsed `Retry-After`).
            Honored when it is a positive number, capped at max_retry_after;
            otherwise the computed exponential delay is used.
        max_retry_after: Upper bound for a server-directed wait (seconds).
        max_elapsed: Optional total budget across all waits (seconds).
            Stops retrying once the budget is exhausted even if attempts
            remain — bounds synchronized-retry storms.
        jitter: Apply full-jitter (wait * uniform(0.5, 1.5)) so fleet
            retries do not synchronize. P1 FIX (code-review).

    Returns:
        Result from fn

    Raises:
        Exception: Last exception if all attempts fail
    """
    import random
    import time as _time

    last_exception: Exception | None = None
    delay = delay_seconds
    start = _time.monotonic()

    for attempt in range(1, max_attempts + 1):
        try:
            return await fn()
        except asyncio.CancelledError:
            raise
        except _NEVER_RETRY:
            # A programming error is not a transient dependency failure; no
            # retry count can fix a TypeError. Re-raise immediately even when
            # the caller passed `exceptions=(Exception,)` — which is the
            # default, so without this guard the next caller to omit the
            # argument silently inherits "retry everything, including bugs".
            raise
        except exceptions as e:
            last_exception = e

            if attempt == max_attempts:
                break

            if on_retry:
                on_retry(e, attempt)
            else:
                logger.debug(
                    "Attempt failed, retrying",
                    attempt=attempt,
                    max_attempts=max_attempts,
                    error=str(e),
                    delay=delay,
                )

            wait = delay
            using_retry_after = False
            if retry_after_attr is not None:
                server_wait = getattr(e, retry_after_attr, None)
                if isinstance(server_wait, int | float) and server_wait > 0:
                    wait = min(float(server_wait), max_retry_after)
                    using_retry_after = True
                    logger.debug(
                        "Honoring server-directed retry wait",
                        retry_after=wait,
                    )
            if jitter:
                # P2-B (29.4): Never halve a server-directed Retry-After wait;
                # apply positive-only jitter [1.0, 1.25] when honoring Retry-After.
                wait = wait * (random.uniform(1.0, 1.25) if using_retry_after else random.uniform(0.5, 1.5))
            if max_elapsed is not None and (_time.monotonic() - start + wait) > max_elapsed:
                logger.debug("Retry budget exhausted", elapsed=_time.monotonic() - start)
                break

            await asyncio.sleep(wait)
            delay *= backoff_factor

    if last_exception:
        raise last_exception
    raise RuntimeError("Unexpected: no exception but retry loop completed")


@overload
async def with_fallback[T](
    primary_fn: Callable[[], Awaitable[T]],
    fallback_fn: Callable[[], Awaitable[T]],
    error_msg: str = "Primary operation failed",
    log_level: int = logging.WARNING,
    reraise_on_fallback_failure: Literal[True] = True,
) -> T: ...


@overload
async def with_fallback[T](
    primary_fn: Callable[[], Awaitable[T]],
    fallback_fn: Callable[[], Awaitable[T]],
    error_msg: str = "Primary operation failed",
    log_level: int = logging.WARNING,
    *,
    reraise_on_fallback_failure: Literal[False],
) -> T | None: ...


@overload
async def with_fallback[T](
    primary_fn: Callable[[], Awaitable[T]],
    fallback_fn: Callable[[], Awaitable[T]],
    error_msg: str = "Primary operation failed",
    log_level: int = logging.WARNING,
    reraise_on_fallback_failure: bool = True,
) -> T | None: ...


async def with_fallback[T](
    primary_fn: Callable[[], Awaitable[T]],
    fallback_fn: Callable[[], Awaitable[T]],
    error_msg: str = "Primary operation failed",
    log_level: int = logging.WARNING,
    reraise_on_fallback_failure: bool = True,
) -> T | None:
    """Execute primary function with automatic fallback on failure.

    Args:
        primary_fn: Async function to try first
        fallback_fn: Async function to use on failure
        error_msg: Message to log on primary failure
        log_level: Logging level for primary failure
        reraise_on_fallback_failure: Whether to raise if fallback also fails

    Returns:
        Result from primary_fn or fallback_fn (or None if fallback also fails and reraise is False)
    """
    try:
        return await primary_fn()
    except asyncio.CancelledError:
        raise
    except Exception as primary_error:
        logger.warning(f"{error_msg}", error=str(primary_error))

        try:
            return await fallback_fn()
        except Exception as fallback_error:
            logger.error(
                "Fallback also failed after primary error",
                primary_error=str(primary_error),
                fallback_error=str(fallback_error),
            )
            if reraise_on_fallback_failure:
                if fallback_error is primary_error:
                    raise fallback_error
                raise fallback_error from primary_error
            return None


def with_fallback_sync[T](
    primary_fn: Callable[[], T],
    fallback_fn: Callable[[], T],
    error_msg: str = "Primary operation failed",
    log_level: int = logging.WARNING,
) -> T:
    """Synchronous version of with_fallback."""
    try:
        return primary_fn()
    except Exception as primary_error:
        logger.warning(f"{error_msg}", error=str(primary_error))
        return fallback_fn()


__all__ = [
    "LuaScriptError",
    "R1OptimizationError",
    "with_fallback",
    "with_fallback_sync",
    "with_retry",
]
