"""Health endpoints — the canonical HTTP health surface (A-M7).

The check implementations live in ``src/app/core/health.py`` (the canonical
check library; also delegated to by api/monitoring.py's richer ops
endpoints). This module owns only the HTTP surface: /health and /ready.
"""

import logging
from datetime import UTC, datetime
from typing import cast

from fastapi import APIRouter, Response, status

from src.app.core.config import settings
from src.app.core.health import (
    collect_readiness_results,
    resolve_readiness_status,
)
from src.app.core.schemas import HealthCheck, HealthStatus, ReadinessStatus, ReadyCheck
from src.app.core.shutdown import is_draining

router = APIRouter(tags=["health"])

STATUS_HEALTHY = "healthy"
STATUS_UNHEALTHY = "unhealthy"
STATUS_DRAINING = "draining"
STATUS_SKIPPED = "skipped"

LOGGER = logging.getLogger(__name__)


@router.get("/health", response_model=HealthCheck)
async def health() -> HealthCheck:
    return HealthCheck(
        status=cast(HealthStatus, STATUS_HEALTHY),
        environment=settings.env.ENVIRONMENT.value,
        version=settings.app.APP_VERSION,
        timestamp=datetime.now(UTC).isoformat(timespec="seconds"),
    )


@router.get("/ready", response_model=ReadyCheck)
async def ready(response: Response) -> ReadyCheck:
    # Short-circuit before opening any DB session or probing Redis during shutdown.
    if is_draining():
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        response.headers["Retry-After"] = "5"
        return ReadyCheck(
            status=cast(ReadinessStatus, STATUS_DRAINING),
            environment=settings.env.ENVIRONMENT.value,
            version=settings.app.APP_VERSION,
            app=STATUS_DRAINING,
            database=STATUS_SKIPPED,
            redis=STATUS_SKIPPED,
            queue=STATUS_SKIPPED,
            events=STATUS_DRAINING,
            timestamp=datetime.now(UTC).isoformat(timespec="seconds"),
        )

    # P0-A (38.1): Never inject Depends(async_get_redis) or Depends(async_get_db)
    # here — collect_readiness_results() opens probes lazily and reports structured 503/200.
    database_result, redis_result, queue_result, events_ready = await collect_readiness_results()
    overall_status = resolve_readiness_status(
        database=database_result,
        redis=redis_result,
        queue=queue_result,
        events_ready=events_ready,
    )
    response.status_code = (
        status.HTTP_200_OK if overall_status == STATUS_HEALTHY else status.HTTP_503_SERVICE_UNAVAILABLE
    )
    return ReadyCheck(
        status=cast(ReadinessStatus, overall_status),
        environment=settings.env.ENVIRONMENT.value,
        version=settings.app.APP_VERSION,
        app=STATUS_HEALTHY,
        database=database_result.status,
        redis=redis_result.status,
        queue=queue_result.status,
        events=STATUS_HEALTHY if events_ready else STATUS_UNHEALTHY,
        timestamp=datetime.now(UTC).isoformat(timespec="seconds"),
    )
