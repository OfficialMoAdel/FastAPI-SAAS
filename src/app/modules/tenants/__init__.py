"""Tenants module - multi-tenant organization management.

Components are imported lazily to avoid circular imports.
Cross-module imports MUST use the package root (P1-20: ruff TID252 bans
deep `tenants.service` / `tenants.router` imports outside this package):
    from src.app.modules.tenants import TenantService, get_tenant_service
    from src.app.modules.tenants import Tenant, crud_tenants
    from src.app.modules.tenants import router as tenants_router
"""

from typing import TYPE_CHECKING

__all__ = [
    "GDPRAnonymizeRequest",
    "GDPRAnonymizeResponse",
    "GDPRService",
    "GDPRTenantExportResponse",
    "GDPRTenantOffboardRequest",
    "GDPRTenantOffboardResponse",
    "GDPRUserExportResponse",
    "MembershipStatus",
    "Tenant",
    "TenantInvitation",
    "TenantInvitationService",
    "TenantMembership",
    "TenantMembershipCreate",
    "TenantMembershipList",
    "TenantMembershipRead",
    "TenantMembershipService",
    "TenantMembershipUpdate",
    "TenantService",
    "UserWorkspaceList",
    "UserWorkspaceRead",
    "WorkspaceSwitchRequest",
    "WorkspaceSwitchResponse",
    "crud_tenants",
    "get_gdpr_service",
    "get_tenant_membership_service",
    "get_tenant_service",
    "tenant_invitations_router",
    "tenants_router",
]

if TYPE_CHECKING:
    # Static-only re-exports: gives mypy real classes for the lazy
    # __getattr__ facade below (P1-20). Never executed at runtime.
    from src.app.modules.tenants.crud import crud_tenants as crud_tenants
    from src.app.modules.tenants.gdpr_schemas import (
        GDPRAnonymizeRequest as GDPRAnonymizeRequest,
    )
    from src.app.modules.tenants.gdpr_schemas import (
        GDPRAnonymizeResponse as GDPRAnonymizeResponse,
    )
    from src.app.modules.tenants.gdpr_schemas import (
        GDPRTenantExportResponse as GDPRTenantExportResponse,
    )
    from src.app.modules.tenants.gdpr_schemas import (
        GDPRTenantOffboardRequest as GDPRTenantOffboardRequest,
    )
    from src.app.modules.tenants.gdpr_schemas import (
        GDPRTenantOffboardResponse as GDPRTenantOffboardResponse,
    )
    from src.app.modules.tenants.gdpr_schemas import (
        GDPRUserExportResponse as GDPRUserExportResponse,
    )
    from src.app.modules.tenants.gdpr_service import GDPRService as GDPRService
    from src.app.modules.tenants.gdpr_service import get_gdpr_service as get_gdpr_service
    from src.app.modules.tenants.invitations_router import router as tenant_invitations_router
    from src.app.modules.tenants.invitations_service import TenantInvitationService as TenantInvitationService
    from src.app.modules.tenants.membership_schemas import (
        MembershipStatus as MembershipStatus,
    )
    from src.app.modules.tenants.membership_schemas import (
        TenantMembershipCreate as TenantMembershipCreate,
    )
    from src.app.modules.tenants.membership_schemas import (
        TenantMembershipList as TenantMembershipList,
    )
    from src.app.modules.tenants.membership_schemas import (
        TenantMembershipRead as TenantMembershipRead,
    )
    from src.app.modules.tenants.membership_schemas import (
        TenantMembershipUpdate as TenantMembershipUpdate,
    )
    from src.app.modules.tenants.membership_schemas import (
        UserWorkspaceList as UserWorkspaceList,
    )
    from src.app.modules.tenants.membership_schemas import (
        UserWorkspaceRead as UserWorkspaceRead,
    )
    from src.app.modules.tenants.membership_schemas import (
        WorkspaceSwitchRequest as WorkspaceSwitchRequest,
    )
    from src.app.modules.tenants.membership_schemas import (
        WorkspaceSwitchResponse as WorkspaceSwitchResponse,
    )
    from src.app.modules.tenants.membership_service import (
        TenantMembershipService as TenantMembershipService,
    )
    from src.app.modules.tenants.membership_service import (
        get_tenant_membership_service as get_tenant_membership_service,
    )
    from src.app.modules.tenants.models import Tenant as Tenant
    from src.app.modules.tenants.models import TenantInvitation as TenantInvitation
    from src.app.modules.tenants.models import TenantMembership as TenantMembership
    from src.app.modules.tenants.router import get_tenant_service as get_tenant_service
    from src.app.modules.tenants.router import router as tenants_router
    from src.app.modules.tenants.service import TenantService as TenantService


def __getattr__(name: str):
    """Lazy import to avoid circular imports."""
    if name == "tenants_router":
        from src.app.modules.tenants.router import router as tenants_router

        return tenants_router
    if name == "tenant_invitations_router":
        from src.app.modules.tenants.invitations_router import router as tenant_invitations_router

        return tenant_invitations_router
    if name == "get_tenant_service":
        from src.app.modules.tenants.router import get_tenant_service

        return get_tenant_service
    if name == "TenantService":
        from src.app.modules.tenants.service import TenantService

        return TenantService
    if name == "TenantInvitationService":
        from src.app.modules.tenants.invitations_service import TenantInvitationService

        return TenantInvitationService
    if name == "crud_tenants":
        from src.app.modules.tenants.crud import crud_tenants

        return crud_tenants
    if name == "Tenant":
        from src.app.modules.tenants.models import Tenant

        return Tenant
    if name == "TenantInvitation":
        from src.app.modules.tenants.models import TenantInvitation

        return TenantInvitation
    if name == "TenantMembership":
        from src.app.modules.tenants.models import TenantMembership

        return TenantMembership
    if name in ("TenantMembershipService", "get_tenant_membership_service"):
        from src.app.modules.tenants import membership_service

        return getattr(membership_service, name)
    if name in (
        "MembershipStatus",
        "TenantMembershipCreate",
        "TenantMembershipList",
        "TenantMembershipRead",
        "TenantMembershipUpdate",
        "UserWorkspaceList",
        "UserWorkspaceRead",
        "WorkspaceSwitchRequest",
        "WorkspaceSwitchResponse",
    ):
        from src.app.modules.tenants import membership_schemas

        return getattr(membership_schemas, name)
    if name in ("GDPRService", "get_gdpr_service"):
        from src.app.modules.tenants import gdpr_service

        return getattr(gdpr_service, name)
    if name in (
        "GDPRAnonymizeRequest",
        "GDPRAnonymizeResponse",
        "GDPRTenantExportResponse",
        "GDPRTenantOffboardRequest",
        "GDPRTenantOffboardResponse",
        "GDPRUserExportResponse",
    ):
        from src.app.modules.tenants import gdpr_schemas

        return getattr(gdpr_schemas, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
