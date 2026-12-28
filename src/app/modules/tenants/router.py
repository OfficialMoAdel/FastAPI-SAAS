"""Tenant API router - HTTP handlers delegating to service layer."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.api.deps import RequestContextDep, get_current_superuser
from src.app.core.db.database import async_get_db
from src.app.core.pagination import MAX_PER_PAGE, PaginationParams, pagination_dependency
from src.app.core.principal import AuthContext, get_auth_context
from src.app.core.rbac.dependencies import has_permission_cached, requires_permission
from src.app.core.rbac.permissions import Permission
from src.app.core.tenancy.context import require_tenant_match
from src.app.modules.tenants import (
    GDPRService,
    GDPRTenantExportResponse,
    GDPRTenantOffboardRequest,
    GDPRTenantOffboardResponse,
    MembershipStatus,
    TenantMembershipCreate,
    TenantMembershipList,
    TenantMembershipRead,
    TenantMembershipService,
    TenantMembershipUpdate,
    TenantService,
    UserWorkspaceList,
    WorkspaceSwitchRequest,
    WorkspaceSwitchResponse,
    get_gdpr_service,
    get_tenant_membership_service,
)
from src.app.modules.tenants.membership_service import resolve_workspace_session_absolute_exp
from src.app.modules.tenants.schemas import TenantCreate, TenantList, TenantResponse, TenantUpdate
from src.app.shared.exceptions import ForbiddenError as ForbiddenException

router = APIRouter(prefix="/tenants", tags=["tenants"])


def get_tenant_service(db: AsyncSession = Depends(async_get_db)) -> TenantService:
    """Dependency injection factory for TenantService.

    Q-M4: factories live in router.py — service files stay Depends-free.
    (Absorbs the old `_get_tenant_service` ctx wrapper, M-4.)
    """
    return TenantService(db)


def get_gdpr_service_dep(db: AsyncSession = Depends(async_get_db)) -> GDPRService:
    """Dependency injection factory for GDPRService (keeps service Depends-free)."""
    return get_gdpr_service(db)


def get_membership_service_dep(db: AsyncSession = Depends(async_get_db)) -> TenantMembershipService:
    """Dependency injection factory for TenantMembershipService (keeps service Depends-free)."""
    return get_tenant_membership_service(db)


async def _require_tenant_admin_or_superuser(
    tenant_id: UUID,
    auth_context: AuthContext = Depends(get_auth_context),
) -> None:
    """Allow either a platform superuser (cross-tenant operator on /api/v1/tenants)
    or a tenant-bound principal holding ``Permission.TENANT_UPDATE`` for ``tenant_id``.
    """
    user = auth_context.user
    if user.is_superuser and user.is_active and getattr(user, "api_key_id", None) is None:
        if auth_context.tenant and str(auth_context.tenant.tenant_id) != str(tenant_id):
            raise ForbiddenException("Bound tenant header does not match target tenant_id.")
        return

    if not auth_context.tenant:
        raise ForbiddenException("Tenant context is required.")
    require_tenant_match(tenant_id, resource="Tenant", key=tenant_id)
    if user.id is None:
        raise ForbiddenException("User ID is required.")
    if not await has_permission_cached(int(user.id), tenant_id, Permission.TENANT_UPDATE.value):
        raise ForbiddenException(f"Permission denied: {Permission.TENANT_UPDATE.value}")


TenantServiceDep = Annotated[TenantService, Depends(get_tenant_service)]


@router.get("", response_model=TenantList, dependencies=[Depends(get_current_superuser)])
async def list_tenants(
    service: TenantServiceDep,
    ctx: RequestContextDep,
    pagination: Annotated[PaginationParams, Depends(pagination_dependency(default_per_page=10))],
    is_active: bool | None = Query(default=None),
) -> dict[str, Any]:
    """List all tenants with pagination.

    Requires superuser. Returns paginated list of tenants.
    """
    tenants_data = await service.list_tenants(
        page=pagination.page,
        items_per_page=pagination.per_page,
        is_active=is_active,
    )
    data = tenants_data.get("data", [])
    total = tenants_data.get("total_count", 0)
    return {
        "items": data,
        "total": total,
        "page": pagination.page,
        "per_page": pagination.per_page,
        "has_next": pagination.page * pagination.per_page < total,
        "has_previous": pagination.page > 1,
    }


@router.post(
    "",
    response_model=TenantResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(get_current_superuser)],
)
async def create_tenant(
    tenant: TenantCreate,
    service: TenantServiceDep,
    ctx: RequestContextDep,
) -> dict[str, Any]:
    """Create a new tenant.

    Requires superuser. Slug must be unique.
    Returns 409 if slug already exists.
    """
    return await service.create_tenant(tenant)


@router.get("/me/workspaces", response_model=UserWorkspaceList)
async def list_my_workspaces(
    ctx: RequestContextDep,
    memberships: TenantMembershipService = Depends(get_membership_service_dep),
) -> dict[str, Any]:
    """List all active tenant workspaces the authenticated user belongs to (P4.4.4)."""
    return await memberships.list_user_workspaces(user_id=ctx.user_id)


@router.post("/me/switch", response_model=WorkspaceSwitchResponse)
async def switch_my_workspace(
    body: WorkspaceSwitchRequest,
    request: Request,
    ctx: RequestContextDep,
    memberships: TenantMembershipService = Depends(get_membership_service_dep),
) -> dict[str, Any]:
    """Switch active workspace and mint a freshly scoped access token (P4.4.4)."""
    from src.app.core.security.jwt_utils import extract_jwt_claims_to_state, get_cached_jwt_payload

    jwt_payload = get_cached_jwt_payload(request)
    if jwt_payload is None:
        jwt_payload = await extract_jwt_claims_to_state(request)

    def _numeric_claim(claim: str) -> float | None:
        raw = jwt_payload.get(claim) if isinstance(jwt_payload, dict) else None
        return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else None

    auth_time = _numeric_claim("auth_time")
    raw_sid = jwt_payload.get("sid") if isinstance(jwt_payload, dict) else None
    session_id = raw_sid if isinstance(raw_sid, str) and raw_sid else None
    absolute_exp = resolve_workspace_session_absolute_exp(
        absolute_exp=_numeric_claim("absolute_exp"),
        auth_time=auth_time,
        iat=_numeric_claim("iat"),
        exp=_numeric_claim("exp"),
    )
    return await memberships.switch_workspace(
        user_id=ctx.user_id,
        target_tenant_id=body.tenant_id,
        auth_time=auth_time,
        session_id=session_id,
        absolute_exp=absolute_exp,
    )


@router.get("/{tenant_id}", response_model=TenantResponse)
async def get_tenant(
    tenant_id: UUID,
    service: TenantServiceDep,
    ctx: RequestContextDep,
) -> dict[str, Any]:
    """Get a tenant by ID.

    Requires authentication. Returns 404 if not found.
    """
    user_tenant_id = ctx.user.tenant_id
    if not ctx.is_superuser:
        # P1 FIX (code-review): enumeration-safe soft-404 via the canonical
        # seam instead of ad-hoc 403 (403 vs 404 leaked tenant existence).
        require_tenant_match(tenant_id, resource="Tenant", key=tenant_id)
        if str(user_tenant_id) != str(tenant_id):
            raise ForbiddenException("You do not have permission to access this tenant.")

    return await service.get_tenant(tenant_id)


@router.patch(
    "/{tenant_id}",
    response_model=TenantResponse,
    dependencies=[Depends(requires_permission(Permission.TENANT_UPDATE))],
)
async def update_tenant(
    tenant_id: UUID,
    values: TenantUpdate,
    service: TenantServiceDep,
    ctx: RequestContextDep,
) -> dict[str, Any]:
    """Update a tenant.

    Requires TENANT_UPDATE permission. Returns 404 if not found.
    Can update name and is_active status.
    """
    user_tenant_id = ctx.user.tenant_id
    if not ctx.is_superuser:
        # P1 FIX (code-review): same soft-404-first ordering as get_tenant.
        require_tenant_match(tenant_id, resource="Tenant", key=tenant_id)
        if str(user_tenant_id) != str(tenant_id):
            raise ForbiddenException("You do not have permission to update this tenant.")

    return await service.update_tenant(tenant_id, values)


@router.post(
    "/{tenant_id}/deactivate",
    response_model=TenantResponse,
    dependencies=[Depends(get_current_superuser)],
)
async def deactivate_tenant(
    tenant_id: UUID,
    service: TenantServiceDep,
    ctx: RequestContextDep,
) -> dict[str, Any]:
    """Deactivate a tenant.

    Requires superuser. Returns 404 if not found.
    Deactivated tenants will be rejected by the middleware.
    """
    return await service.deactivate_tenant(tenant_id)


@router.post(
    "/{tenant_id}/reactivate",
    response_model=TenantResponse,
    dependencies=[Depends(get_current_superuser)],
)
async def reactivate_tenant(
    tenant_id: UUID,
    service: TenantServiceDep,
    ctx: RequestContextDep,
) -> dict[str, Any]:
    """Reactivate a deactivated tenant.

    Requires superuser. Returns 404 if not found.
    """
    return await service.reactivate_tenant(tenant_id)


@router.get(
    "/{tenant_id}/export",
    response_model=GDPRTenantExportResponse,
    dependencies=[Depends(_require_tenant_admin_or_superuser)],
)
async def export_tenant_data(
    tenant_id: UUID,
    ctx: RequestContextDep,
    gdpr: GDPRService = Depends(get_gdpr_service_dep),
) -> dict[str, Any]:
    """Export a tenant's workspace data bundle for GDPR portability (P4.4.3)."""
    return await gdpr.export_tenant_data(tenant_id=tenant_id, actor_user_id=ctx.user_id)


@router.post(
    "/{tenant_id}/offboard",
    response_model=GDPRTenantOffboardResponse,
    dependencies=[Depends(get_current_superuser)],
)
async def offboard_tenant(
    tenant_id: UUID,
    ctx: RequestContextDep,
    body: GDPRTenantOffboardRequest | None = None,
    gdpr: GDPRService = Depends(get_gdpr_service_dep),
) -> dict[str, Any]:
    """GDPR tenant offboarding: deactivate tenant, anonymize all users, retain ledgers (P4.4.3)."""
    reason = body.reason if body is not None else "gdpr_tenant_offboarding"
    return await gdpr.offboard_tenant(tenant_id=tenant_id, actor_user_id=ctx.user_id, reason=reason)


@router.get(
    "/{tenant_id}/memberships",
    response_model=TenantMembershipList,
    dependencies=[Depends(_require_tenant_admin_or_superuser)],
)
async def list_tenant_memberships(
    tenant_id: UUID,
    ctx: RequestContextDep,
    pagination: Annotated[PaginationParams, Depends(pagination_dependency(default_per_page=MAX_PER_PAGE))],
    status_filter: MembershipStatus | None = Query(default=None, alias="status"),
    memberships: TenantMembershipService = Depends(get_membership_service_dep),
) -> dict[str, Any]:
    """List multi-org memberships inside ``tenant_id`` (P4.4.4)."""
    return await memberships.list_members(
        tenant_id=tenant_id,
        status=status_filter,
        page=pagination.page,
        per_page=pagination.per_page,
        actor_user_id=ctx.user_id,
        actor_is_superuser=ctx.is_superuser,
    )


@router.post(
    "/{tenant_id}/memberships",
    response_model=TenantMembershipRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(_require_tenant_admin_or_superuser)],
)
async def add_tenant_membership(
    tenant_id: UUID,
    body: TenantMembershipCreate,
    ctx: RequestContextDep,
    memberships: TenantMembershipService = Depends(get_membership_service_dep),
) -> dict[str, Any]:
    """Grant a user membership in ``tenant_id`` with an optional role (P4.4.4)."""
    return await memberships.add_member(
        tenant_id=tenant_id,
        data=body,
        actor_user_id=ctx.user_id,
        actor_is_superuser=ctx.is_superuser,
    )


@router.patch(
    "/{tenant_id}/memberships/{user_id}",
    response_model=TenantMembershipRead,
    dependencies=[Depends(_require_tenant_admin_or_superuser)],
)
async def update_tenant_membership(
    tenant_id: UUID,
    user_id: int,
    body: TenantMembershipUpdate,
    ctx: RequestContextDep,
    memberships: TenantMembershipService = Depends(get_membership_service_dep),
) -> dict[str, Any]:
    """Update a user's membership role, status, or default workspace flag (P4.4.4)."""
    return await memberships.update_member(
        tenant_id=tenant_id,
        user_id=user_id,
        data=body,
        actor_user_id=ctx.user_id,
        actor_is_superuser=ctx.is_superuser,
    )


@router.delete(
    "/{tenant_id}/memberships/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(_require_tenant_admin_or_superuser)],
)
async def remove_tenant_membership(
    tenant_id: UUID,
    user_id: int,
    ctx: RequestContextDep,
    memberships: TenantMembershipService = Depends(get_membership_service_dep),
) -> None:
    """Revoke a user's membership and per-tenant role grants in ``tenant_id`` (P4.4.4)."""
    await memberships.remove_member(
        tenant_id=tenant_id,
        user_id=user_id,
        actor_user_id=ctx.user_id,
        actor_is_superuser=ctx.is_superuser,
    )
    return None
