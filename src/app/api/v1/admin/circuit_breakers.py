"""Circuit breaker administration API endpoints.

Provides admin-level access to circuit breaker monitoring and control,
including health summaries, state inspection, and reset operations.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from src.app.api.deps import get_current_superuser
from src.app.api.v1.admin._helpers import extract_actor_user_id
from src.app.core.resilience.registry import get_registry
from src.app.core.utils.ip_utils import get_client_ip
from src.app.modules.audit_logs.trail import SYSTEM_TENANT_ID, AuditGuarantee, audit
from src.app.schemas.responses import (
    CircuitBreakerResetAllResponse,
    CircuitBreakerResetResponse,
)

router = APIRouter(
    prefix="/circuit-breakers",
    tags=["admin", "circuit-breakers"],
)


@router.get("/", response_model=dict[str, Any])
async def get_health_summary() -> dict[str, Any]:
    """Get health summary for all circuit breakers.

    Returns dashboard metrics including total count, state distribution,
    health percentage, and list of all circuit breakers with their details.
    """
    registry = get_registry()
    health = registry.get_health_summary()

    # Include detailed list of all circuit breakers
    health["circuit_breakers"] = registry.get_all_stats()

    return health


@router.get("/{name}", response_model=dict[str, Any])
async def get_circuit_breaker(name: str) -> dict[str, Any]:
    """Get details for a specific circuit breaker.

    Parameters
    ----------
        name: Circuit breaker identifier

    Returns
    -------
        Circuit breaker details including state, failure count, thresholds, and service type

    Raises
    ------
        HTTPException: 404 if circuit breaker not found
    """
    registry = get_registry()
    breaker = registry.get(name)

    if not breaker:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Circuit breaker '{name}' not found",
        )

    # Get spec for additional metadata
    specs = registry.get_all()
    spec = specs.get(name)

    return {
        "name": name,
        "state": breaker.state.value,
        "failure_count": breaker.failure_count,
        "failure_threshold": breaker.failure_threshold,
        "recovery_timeout": breaker.recovery_timeout,
        "success_threshold": breaker.success_threshold,
        "last_failure_time": breaker.last_failure_time,
        "service_type": spec.service_type.value if spec else "unknown",
        "description": spec.description if spec else "",
    }


@router.post("/{name}/reset", response_model=CircuitBreakerResetResponse)
async def reset_circuit_breaker(
    name: str,
    request: Request,
    current_user: Annotated[Any, Depends(get_current_superuser)],
) -> CircuitBreakerResetResponse:
    """Reset a specific circuit breaker to closed state.

    Parameters
    ----------
        name: Circuit breaker identifier

    Returns
    -------
        Status confirmation with circuit breaker name

    Raises
    ------
        HTTPException: 404 if circuit breaker not found
    """
    registry = get_registry()
    success = await registry.reset(name)

    # P2-4 (23.4) + Wave 2 P2-12 (R1-47): Even when absent locally, registry.reset()
    # broadcasts the reset to sibling workers that may hold a dynamic breaker.
    # Audit the fleet-wide broadcast BEFORE raising 404 so no destructive reset
    # goes unaudited.
    from src.app.core.resilience.registry import _RESET_ALL_TOKEN

    is_reserved_token = not name or name in ("*", _RESET_ALL_TOKEN)
    if success or not is_reserved_token:
        await audit(
            action="admin.circuit_breaker_reset",
            entity_type="circuit_breaker",
            entity_id=name,
            tenant_id=SYSTEM_TENANT_ID,
            user_id=extract_actor_user_id(current_user),
            ip_address=get_client_ip(request),
            details={"name": name, "broadcast": True, "local_found": success},
            guarantee=AuditGuarantee.BEST_EFFORT,
            use_tenant_context=False,
        )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Circuit breaker '{name}' not found",
        )

    return CircuitBreakerResetResponse(status="reset", name=name)


@router.post("/reset-all", response_model=CircuitBreakerResetAllResponse)
async def reset_all_circuit_breakers(
    request: Request,
    current_user: Annotated[Any, Depends(get_current_superuser)],
) -> CircuitBreakerResetAllResponse:
    """Reset all circuit breakers to closed state.

    Useful for incident response and recovery operations.
    Resets every registered circuit breaker back to healthy state.

    Returns
    -------
        Status confirmation with count of reset circuit breakers
    """
    registry = get_registry()
    count = await registry.reset_all()

    # P2-4 (23.4): Audit destructive admin reset-all operation.
    await audit(
        action="admin.circuit_breakers_reset_all",
        entity_type="circuit_breaker",
        tenant_id=SYSTEM_TENANT_ID,
        user_id=extract_actor_user_id(current_user),
        ip_address=get_client_ip(request),
        details={"count": count, "broadcast": True},
        guarantee=AuditGuarantee.BEST_EFFORT,
        use_tenant_context=False,
    )

    return CircuitBreakerResetAllResponse(status="reset", count=count)
