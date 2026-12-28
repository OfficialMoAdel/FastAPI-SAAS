"""Pydantic schemas for Multi-Org Membership (tenant_memberships) and workspace switching (P4.4.4)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, Field

from src.app.core.pagination import MAX_PER_PAGE


class MembershipStatus(StrEnum):
    """Lifecycle status of a user's membership in a tenant workspace."""

    ACTIVE = "active"
    SUSPENDED = "suspended"
    REVOKED = "revoked"


class TenantMembershipCreate(BaseModel):
    """Add an existing user to a tenant workspace with an optional per-tenant role."""

    user_id: int = Field(..., ge=1)
    role_id: int | None = Field(default=None, ge=1)
    is_default: bool = False


class TenantMembershipUpdate(BaseModel):
    """Update a user's role, status, or default-workspace flag within a tenant."""

    role_id: int | None = Field(default=None, ge=1)
    status: MembershipStatus | None = None
    is_default: bool | None = None


class TenantMembershipRead(BaseModel):
    """Tenant-scoped membership representation."""

    id: UUID
    tenant_id: UUID
    user_id: int
    role_id: int | None = None
    status: MembershipStatus
    is_default: bool
    joined_at: datetime
    created_at: datetime
    updated_at: datetime | None = None


class TenantMembershipList(BaseModel):
    """List envelope for tenant memberships (backward-compatible with {items, total})."""

    items: list[TenantMembershipRead]
    total: int
    page: int = 1
    per_page: int = MAX_PER_PAGE
    has_next: bool = False
    has_previous: bool = False


class UserWorkspaceRead(BaseModel):
    """Workspace entry returned when listing all organizations a user belongs to."""

    tenant_id: UUID
    tenant_slug: str
    tenant_name: str
    role_id: int | None = None
    role_name: str | None = None
    status: MembershipStatus = MembershipStatus.ACTIVE
    is_default: bool = False
    joined_at: datetime


class UserWorkspaceList(BaseModel):
    """List envelope for a user's accessible workspaces."""

    items: list[UserWorkspaceRead]
    total: int


class WorkspaceSwitchRequest(BaseModel):
    """Target workspace for cross-organization switching."""

    tenant_id: UUID


class WorkspaceSwitchResponse(BaseModel):
    """Freshly minted tenant-scoped access token after switching workspaces."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int
    tenant_id: UUID
    tenant_slug: str
    tenant_name: str


__all__ = [
    "MembershipStatus",
    "TenantMembershipCreate",
    "TenantMembershipList",
    "TenantMembershipRead",
    "TenantMembershipUpdate",
    "UserWorkspaceList",
    "UserWorkspaceRead",
    "WorkspaceSwitchRequest",
    "WorkspaceSwitchResponse",
]
