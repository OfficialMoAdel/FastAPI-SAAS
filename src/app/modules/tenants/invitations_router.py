"""Tenant Invitations API router — /api/v1/invitations endpoints (P1.7.1)."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.db.database import async_get_db
from src.app.core.pagination import PaginationParams, get_pagination_params
from src.app.core.principal import AuthContext, get_auth_context
from src.app.core.rbac.dependencies import requires_permission
from src.app.core.rbac.permissions import Permission
from src.app.core.security.budgets import Identity, SecurityAction, check
from src.app.core.tenancy.context import require_active_tenant
from src.app.core.utils.ip_utils import get_client_ip
from src.app.modules.tenants.invitations_service import TenantInvitationService
from src.app.modules.tenants.schemas import (
    TenantInvitationAccept,
    TenantInvitationAcceptResponse,
    TenantInvitationCreate,
    TenantInvitationCreatedResponse,
    TenantInvitationList,
    TenantInvitationRevokeResponse,
)

router = APIRouter(prefix="/invitations", tags=["invitations"])


def get_invitation_service(db: Annotated[AsyncSession, Depends(async_get_db)]) -> TenantInvitationService:
    """Dependency factory for TenantInvitationService."""
    return TenantInvitationService(db)


InvitationServiceDep = Annotated[TenantInvitationService, Depends(get_invitation_service)]


@router.post(
    "",
    response_model=TenantInvitationCreatedResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(requires_permission(Permission.USERS_MANAGE))],
)
async def create_invitation(
    body: TenantInvitationCreate,
    auth_context: Annotated[AuthContext, Depends(get_auth_context)],
    service: InvitationServiceDep,
) -> TenantInvitationCreatedResponse:
    """Create a signed teammate invitation for the current tenant workspace."""
    tenant = auth_context.tenant or require_active_tenant()
    return await service.create_invitation(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        inviter_user_id=auth_context.user.id,
        inviter_is_superuser=auth_context.user.is_superuser,
        data=body,
    )


@router.get(
    "",
    response_model=TenantInvitationList,
    dependencies=[Depends(requires_permission(Permission.USERS_READ))],
)
async def list_invitations(
    auth_context: Annotated[AuthContext, Depends(get_auth_context)],
    service: InvitationServiceDep,
    pagination: Annotated[PaginationParams, Depends(get_pagination_params)],
    pending_only: bool = Query(default=False),
) -> dict[str, Any]:
    """List workspace invitations scoped to the current tenant."""
    tenant = auth_context.tenant or require_active_tenant()
    return await service.list_invitations(
        tenant_id=tenant.id,
        page=pagination.page,
        per_page=pagination.per_page,
        pending_only=pending_only,
    )


@router.delete(
    "/{invitation_id}",
    response_model=TenantInvitationRevokeResponse,
    dependencies=[Depends(requires_permission(Permission.USERS_MANAGE))],
)
async def revoke_invitation(
    invitation_id: UUID,
    auth_context: Annotated[AuthContext, Depends(get_auth_context)],
    service: InvitationServiceDep,
) -> TenantInvitationRevokeResponse:
    """Revoke a pending workspace invitation."""
    tenant = auth_context.tenant or require_active_tenant()
    revoked = await service.revoke_invitation(
        tenant_id=tenant.id,
        invitation_id=invitation_id,
        actor_user_id=auth_context.user.id,
    )
    return TenantInvitationRevokeResponse(id=revoked.id, status=revoked.status)


@router.post(
    "/accept",
    response_model=TenantInvitationAcceptResponse,
    status_code=status.HTTP_201_CREATED,
)
async def accept_invitation(
    request: Request,
    body: TenantInvitationAccept,
    service: InvitationServiceDep,
) -> TenantInvitationAcceptResponse:
    """Accept a workspace invitation token and create the invited user account."""
    await check(SecurityAction.AUTH, Identity(ip=get_client_ip(request)))
    return await service.accept_invitation(body)


__all__ = ["get_invitation_service", "router"]
