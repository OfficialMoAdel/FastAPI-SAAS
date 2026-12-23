from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from src.app.api.deps import get_current_superuser
from src.app.core.job_monitoring import get_job_monitor
from src.app.core.utils.ip_utils import get_client_ip
from src.app.modules.audit_logs.trail import SYSTEM_TENANT_ID, AuditGuarantee, audit
from src.app.schemas.job import (
    DLQItemResponse,
    JobMetrics,
    JobMetricsResponse,
    JobStatusResponse,
    JobSummaryResponse,
)

router = APIRouter(
    prefix="/jobs",
    tags=["admin", "jobs"],
)


@router.get("/summary", response_model=JobSummaryResponse)
async def get_jobs_summary() -> JobSummaryResponse:
    """
    Get a high-level summary of job system health.
    """
    monitor = get_job_monitor()
    summary_data = await monitor.get_summary()
    return JobSummaryResponse(**summary_data)


@router.get("/metrics", response_model=JobMetricsResponse)
async def get_jobs_metrics(function_name: str | None = None) -> JobMetricsResponse:
    """
    Get aggregated metrics for job functions.
    If function_name is provided, returns metrics only for that function.
    """
    monitor = get_job_monitor()
    metrics_data = await monitor.get_job_metrics()

    # Convert dicts to Pydantic models
    metrics_models = {k: JobMetrics(**v) for k, v in metrics_data.items()}

    if function_name:
        if function_name in metrics_models:
            return JobMetricsResponse(metrics={function_name: metrics_models[function_name]})
        return JobMetricsResponse(metrics={})

    return JobMetricsResponse(metrics=metrics_models)


@router.get("/status/{job_id}", response_model=JobStatusResponse)
async def get_job_status(job_id: str) -> JobStatusResponse:
    """
    Get the status and details of a specific job.
    """
    monitor = get_job_monitor()
    job_data = await monitor.get_job_status(job_id)

    if job_data.get("status") == "not_found":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found")

    if "error" in job_data and job_data["status"] == "unknown":
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=job_data["error"])

    return JobStatusResponse(**job_data)


@router.get("/dlq", response_model=list[DLQItemResponse])
async def get_dlq_items(
    # P2 pagination-drift fix: align with the shared 100-item page cap.
    limit: int = Query(100, ge=1, le=100, description="Number of items to retrieve"),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
) -> list[DLQItemResponse]:
    """
    Get items from the Dead Letter Queue.
    """
    monitor = get_job_monitor()
    dlq_items = await monitor.get_dead_letter_queue(limit=limit, offset=offset)
    return [DLQItemResponse(**item) for item in dlq_items]


def _extract_actor_user_id(current_user: Any) -> int | None:
    raw_id = current_user.get("id") if isinstance(current_user, dict) else getattr(current_user, "id", None)
    return raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None


@router.delete("/dlq", status_code=status.HTTP_204_NO_CONTENT)
async def clear_dlq(
    request: Request,
    current_user: Annotated[Any, Depends(get_current_superuser)],
) -> None:
    """
    Clear the Dead Letter Queue.
    """
    monitor = get_job_monitor()
    success = await monitor.clear_dlq()
    if not success:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Failed to clear DLQ (Redis unavailable)"
        )
    # P2-4 (23.4): Audit destructive admin DLQ clear operation.
    await audit(
        action="admin.dlq_cleared",
        entity_type="dlq",
        tenant_id=SYSTEM_TENANT_ID,
        user_id=_extract_actor_user_id(current_user),
        ip_address=get_client_ip(request),
        details={"cleared": True},
        guarantee=AuditGuarantee.BEST_EFFORT,
        use_tenant_context=False,
    )
