import functools
import time
from collections.abc import Callable
from typing import Any, TypeVar, cast

from arq.worker import Retry
from redis.exceptions import RedisError

from src.app.core.job_monitoring import get_job_monitor
from src.app.core.logger import get_logger

logger = get_logger(__name__)

F = TypeVar("F", bound=Callable[..., Any])


_MONITORING_ERRORS = (
    RedisError,
    OSError,
    RuntimeError,
    TimeoutError,
    TypeError,
    ValueError,
    KeyError,
    AttributeError,
)


def _is_final_attempt(ctx: Any) -> bool:
    """Return True when ARQ is on its final attempt (or attempt info is unavailable)."""
    job_try = ctx.get("job_try") if isinstance(ctx, dict) else getattr(ctx, "job_try", None)
    max_tries = ctx.get("max_tries") if isinstance(ctx, dict) else getattr(ctx, "max_tries", None)
    if not isinstance(max_tries, int) or isinstance(max_tries, bool) or max_tries <= 0:
        from src.app.core.config import settings

        max_tries = settings.arq.ARQ_MAX_TRIES
    if isinstance(job_try, int) and not isinstance(job_try, bool) and max_tries > 0:
        return job_try >= max_tries
    return True


def monitor_job(function_name: str | None = None) -> Callable[[F], F]:
    """
    Decorator to monitor ARQ job execution.
    Records start, success (with duration), and failure (with error) to Redis.

    P1-C (29.2): Redis monitoring errors are logged and swallowed so transient
    telemetry blips never fail an already-succeeded job or mask the real error.
    ``arq.worker.Retry`` is re-raised directly without recording a permanent
    failure or staging the job into ``arq:dlq``.

    Args:
        function_name: Optional override for function name in metrics.
                       Defaults to func.__name__.
    """

    def decorator(func: F) -> F:
        @functools.wraps(func)
        async def wrapper(ctx: Any, *args: Any, **kwargs: Any) -> Any:
            monitor = get_job_monitor()
            # ARQ passes ctx as first argument. It's usually a dict.
            job_id = "unknown"
            if isinstance(ctx, dict):
                job_id = ctx.get("job_id", "unknown")
            elif hasattr(ctx, "job_id"):
                job_id = getattr(ctx, "job_id", "unknown")

            name = function_name or func.__name__

            try:
                await monitor.record_job_start(job_id, name)
            except _MONITORING_ERRORS as mon_err:
                logger.warning("job_monitor_record_start_failed", job_id=job_id, function=name, error=str(mon_err))

            start_time = time.perf_counter()

            try:
                result = await func(ctx, *args, **kwargs)
            except Retry:
                raise
            except Exception as e:
                stage_dlq = _is_final_attempt(ctx)
                try:
                    await monitor.record_job_failure(job_id, name, str(e), stage_dlq=stage_dlq)
                except _MONITORING_ERRORS as mon_err:
                    logger.warning(
                        "job_monitor_record_failure_failed", job_id=job_id, function=name, error=str(mon_err)
                    )
                raise

            duration = time.perf_counter() - start_time
            try:
                await monitor.record_job_success(job_id, name, duration)
            except _MONITORING_ERRORS as mon_err:
                logger.warning("job_monitor_record_success_failed", job_id=job_id, function=name, error=str(mon_err))
            return result

        return cast(F, wrapper)

    return decorator
