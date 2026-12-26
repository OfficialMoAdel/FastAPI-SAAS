import re
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from src.app.core.tenancy.resolver import RESERVED_TENANT_SLUGS, is_reserved_tenant
from src.app.modules._base.schemas import BaseCreate, BaseList, BaseReadUUID, BaseUpdate

SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# P2-A (39.4): Unify reserved slugs with core/tenancy (includes "system").
RESERVED_SLUGS = frozenset({"host", "admin", "api"}) | RESERVED_TENANT_SLUGS


class TenantBase(BaseModel):
    """Base schema for tenant data."""

    name: Annotated[str, Field(min_length=1, max_length=100, examples=["Acme Corporation"])]


class TenantCreate(TenantBase, BaseCreate):
    """Schema for creating a new tenant."""

    model_config = ConfigDict(extra="forbid")

    slug: Annotated[
        str,
        Field(
            min_length=3,
            max_length=50,
            examples=["acme-corp"],
            description="URL-safe identifier for X-Tenant-ID header (lowercase alphanumeric with hyphens)",
        ),
    ]

    @field_validator("slug", mode="before")
    @classmethod
    def normalize_slug(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.lower().strip()
        return v

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, v: str) -> str:
        """Validate slug format and reserved values."""
        # v is already normalized by normalize_slug; SLUG_PATTERN already rejects "--"
        if not SLUG_PATTERN.fullmatch(v):
            raise ValueError(
                "Slug must be lowercase alphanumeric with single hyphens, starting and ending with alphanumeric"
            )
        if v in RESERVED_SLUGS or is_reserved_tenant(slug=v):
            raise ValueError(f"Slug '{v}' is reserved and cannot be used")
        return v

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        """Validate name is not empty after trimming."""
        v = v.strip()
        if not v:
            raise ValueError("Name cannot be empty or whitespace only")
        return v


class TenantUpdate(BaseUpdate):
    """Schema for updating an existing tenant."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[str | None, Field(min_length=1, max_length=100, default=None)]

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str | None:
        """Validate name is not empty after trimming."""
        if v is not None:
            v = v.strip()
            if not v:
                raise ValueError("Name cannot be empty or whitespace only")
        return v


class TenantUpdateInternal(TenantUpdate):
    """Internal schema for updating tenant with timestamp."""

    updated_at: datetime


class TenantDelete(BaseUpdate):
    """Schema for soft-deleting a tenant."""

    is_active: bool


class TenantResponse(BaseReadUUID):
    """Schema for tenant response."""

    model_config = ConfigDict(from_attributes=True)

    name: str
    slug: str
    is_active: bool
    storage_usage_bytes: int = 0
    file_count: int = 0


class TenantList(BaseList[TenantResponse]):
    """Standardized paginated tenant list response.

    Inherits from BaseList: items, total, page, per_page, has_next, has_previous
    """

    pass


class TenantListResponse(BaseModel):
    """Schema for paginated tenant list response.

    Deprecated: Use TenantList for new endpoints.
    This schema is kept for backward compatibility with existing API contracts.
    """

    data: list[TenantResponse]
    total: int
    page: int
    items_per_page: int


# =============================================================================
# Tenant Invitation Schemas (P1.7.1)
# =============================================================================

InvitationStatus = Literal["pending", "accepted", "revoked", "expired"]


class TenantInvitationCreate(BaseCreate):
    """Request payload to invite a teammate to the current tenant."""

    model_config = ConfigDict(extra="forbid")

    email: Annotated[EmailStr, Field(examples=["teammate@acme.org"])]
    role_id: Annotated[int | None, Field(default=None, ge=1, description="Optional tenant role to assign on accept")]
    expires_in_hours: Annotated[int, Field(default=72, ge=1, le=168, description="Invitation validity window (hours)")]

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.strip().lower()
        return v


class TenantInvitationRead(BaseReadUUID):
    """Public metadata for a tenant invitation (never exposes token_hash)."""

    model_config = ConfigDict(from_attributes=True)

    tenant_id: UUID
    email: str
    role_id: int | None = None
    invited_by_user_id: int | None = None
    expires_at: datetime
    accepted_at: datetime | None = None
    revoked_at: datetime | None = None
    status: InvitationStatus = "pending"


class TenantInvitationCreatedResponse(TenantInvitationRead):
    """Returned once on creation; includes the single-use invitation token."""

    invitation_token: str


class TenantInvitationList(BaseList[TenantInvitationRead]):
    """Paginated list of tenant invitations."""

    pass


class TenantInvitationRevokeResponse(BaseModel):
    """Confirmation returned when an invitation is revoked."""

    id: UUID
    status: InvitationStatus = "revoked"
    message: str = "Invitation revoked successfully"


class TenantInvitationAccept(BaseCreate):
    """Request payload for an invited user to accept an invitation and create their account."""

    model_config = ConfigDict(extra="forbid")

    token: Annotated[str, Field(min_length=16, max_length=256)]
    name: Annotated[str, Field(min_length=2, max_length=100, examples=["Jane Doe"])]
    username: Annotated[str, Field(min_length=2, max_length=50, pattern=r"^[a-z0-9]+$", examples=["janedoe"])]
    password: Annotated[str, Field(min_length=8, max_length=72)]

    @field_validator("username")
    @classmethod
    def validate_username_not_numeric(cls, v: str) -> str:
        if v.isdigit():
            raise ValueError("Username cannot consist entirely of numbers")
        return v


class TenantInvitationAcceptResponse(BaseModel):
    """Response returned when an invitation is accepted."""

    user_id: int
    tenant_id: UUID
    tenant_slug: str
    email: str
    username: str
    role_id: int | None = None
    message: str = "Invitation accepted successfully"
