"""Rate limit API router - HTTP handlers delegating to service layer."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status
from fastcrud import PaginatedListResponse
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.api.deps import RequestContextDep, get_current_superuser
from src.app.core.db.database import async_get_db
from src.app.core.pagination import PaginationParams, pagination_dependency
from src.app.core.schemas import MessageResponse
from src.app.modules.rate_limits.schemas import RateLimitCreate, RateLimitRead, RateLimitUpdate
from src.app.modules.rate_limits.service import RateLimitService

router = APIRouter(tags=["rate_limits"])


def get_rate_limit_service(db: AsyncSession = Depends(async_get_db)) -> RateLimitService:
    """Dependency injection factory for RateLimitService.

    Q-M4: factories live in router.py — service files stay Depends-free.
    """
    return RateLimitService(db)


@router.post(
    "/tiers/{tier_name}/rate-limits",
    response_model=RateLimitRead,
    dependencies=[Depends(get_current_superuser)],
    status_code=status.HTTP_201_CREATED,
)
async def write_rate_limit(
    request: Request,
    tier_name: str,
    rate_limit: RateLimitCreate,
    service: RateLimitService = Depends(get_rate_limit_service),
) -> Any:
    """Create a new rate limit for a tier (superuser only)."""
    return await service.create_rate_limit(tier_name, rate_limit)


@router.get("/tiers/{tier_name}/rate-limits", response_model=PaginatedListResponse[RateLimitRead])
async def read_rate_limits(
    ctx: RequestContextDep,
    tier_name: str,
    service: Annotated[RateLimitService, Depends(get_rate_limit_service)],
    pagination: Annotated[PaginationParams, Depends(pagination_dependency(default_per_page=10))],
) -> Any:
    """Get paginated rate limits for a tier (authenticated).

    Run-3 pgo0.1 (rate_limits.catalog_reads_are_anonymous): the writes in this
    router are superuser-gated while the reads carried no auth, so the per-tier
    rate policy was reachable anonymously. ``RequestContextDep`` is the
    billing-catalog treatment (``billing/routers/products.py``, pinned by
    ``test_legacy_catalog_auth.py``) — an authenticated principal, tenant
    resolved from that principal rather than a caller-supplied header.

    Authentication — not a superuser gate — because ``RateLimit`` rows hang off
    the GLOBAL ``Tier`` catalog (``tiers/models.py``: no ``tenant_id``) and
    describe the policy the caller's own users are already subject to.
    """
    return await service.get_rate_limits(tier_name, pagination.page, pagination.per_page)


@router.get("/tiers/{tier_name}/rate-limits/{id}", response_model=RateLimitRead)
async def read_rate_limit(
    ctx: RequestContextDep,
    tier_name: str,
    id: int,
    service: RateLimitService = Depends(get_rate_limit_service),
) -> Any:
    """Get a single rate limit by ID (authenticated).

    Same ``RequestContextDep`` gate as ``read_rate_limits`` — see its docstring.
    """
    return await service.get_rate_limit(tier_name, id)


@router.patch(
    "/tiers/{tier_name}/rate-limits/{id}",
    response_model=MessageResponse,
    dependencies=[Depends(get_current_superuser)],
)
async def patch_rate_limit(
    request: Request,
    tier_name: str,
    id: int,
    values: RateLimitUpdate,
    service: RateLimitService = Depends(get_rate_limit_service),
) -> Any:
    """Update a rate limit (superuser only)."""
    return await service.update_rate_limit(tier_name, id, values)


@router.delete(
    "/tiers/{tier_name}/rate-limits/{id}",
    response_model=MessageResponse,
    dependencies=[Depends(get_current_superuser)],
)
async def erase_rate_limit(
    request: Request,
    tier_name: str,
    id: int,
    service: RateLimitService = Depends(get_rate_limit_service),
) -> Any:
    """Delete a rate limit (superuser only)."""
    return await service.delete_rate_limit(tier_name, id)
