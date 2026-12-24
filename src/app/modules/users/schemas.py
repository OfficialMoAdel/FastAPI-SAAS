"""User schemas for API request/response validation."""

import re
from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from src.app.core.config import settings
from src.app.core.schemas import PersistentDeletion, TimestampSchema, UUIDSchema
from src.app.modules._base import BaseCreate, BaseList, BaseRead, BaseUpdate

# =============================================================================
# P2-1: Pre-compiled password validation regex patterns (performance optimization)
# Compiling once at module load vs. re-compiling on every validation call
# =============================================================================
_PASSWORD_LOWERCASE_RE = re.compile(r"[a-z]")
_PASSWORD_UPPERCASE_RE = re.compile(r"[A-Z]")
_PASSWORD_DIGIT_RE = re.compile(r"\d")
_PASSWORD_SPECIAL_RE = re.compile(r"[^a-zA-Z0-9]")

# =============================================================================
# Base Schema (shared fields)
# =============================================================================


class UserBase(BaseModel):
    """Base schema with common user fields."""

    name: Annotated[str, Field(min_length=2, max_length=100, examples=["User Userson"])]
    username: Annotated[
        str,
        Field(min_length=2, max_length=50, pattern=r"^[a-z0-9]+$", examples=["userson"]),
    ]
    email: Annotated[EmailStr, Field(examples=["user.userson@example.com"])]

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, v: str | None) -> str | None:
        """Normalize email address to lowercase to prevent duplicates."""
        if isinstance(v, str):
            return v.strip().lower()
        return v

    @field_validator("username")
    @classmethod
    def validate_username_not_numeric(cls, v: str) -> str:
        """Ensure username is not entirely numeric."""
        if v.isdigit():
            raise ValueError("Username cannot consist entirely of numbers")
        return v


# =============================================================================
# Internal Schemas (for ORM/service layer)
# =============================================================================


class User(TimestampSchema, UserBase, UUIDSchema, PersistentDeletion):
    """Internal user schema with all fields including sensitive data."""

    # B2: no default. The old "https://www.profileimageurl.com" default was a
    # docs placeholder that had become a runtime value: every user row
    # carried a third-party avatar URL nobody chose. Absent avatar is now
    # None, which the read schemas and the avatar-upload flow both expect
    # (user_preferences writes profile_image_url=None to clear one).
    profile_image_url: str | None = None
    hashed_password: str
    is_superuser: bool = False
    tier_id: int | None = None
    tenant_id: UUID
    is_email_verified: bool = False
    token_version: int = 0

    # Allow validating directly from SQLAlchemy ORM instances
    model_config = ConfigDict(from_attributes=True)


class UserCreateInternal(UserBase):
    """Internal schema for creating users with hashed password."""

    hashed_password: str
    tenant_id: UUID | None = None


class UserUpdateInternal(BaseUpdate):
    """Internal schema for updating users with timestamp."""

    name: Annotated[str | None, Field(min_length=2, max_length=100, examples=["User Userberg"], default=None)]
    username: Annotated[
        str | None,
        Field(min_length=2, max_length=50, pattern=r"^[a-z0-9]+$", examples=["userberg"], default=None),
    ]
    email: Annotated[EmailStr | None, Field(examples=["user.userberg@example.com"], default=None)]

    @field_validator("username")
    @classmethod
    def validate_username_not_numeric(cls, v: str | None) -> str | None:
        """Ensure username is not entirely numeric."""
        if v and v.isdigit():
            raise ValueError("Username cannot consist entirely of numbers")
        return v

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, v: str | None) -> str | None:
        """Normalize the email to lowercase on the UPDATE path too.

        B1: ``UserBase.normalize_email`` only covered CREATE, so an update
        could write ``Victim@X.com`` while the unique index
        ``uq_user_email_tenant`` is case-SENSITIVE. Two rows differing only
        in case could then coexist, and the login lookup (which lowercases
        both sides) would match BOTH — and because it ends in
        ``scalar_one_or_none()``, that raises ``MultipleResultsFound``:
        every login for that email 500s.

        Create and update must not diverge, so the same normalisation
        applies here.
        """
        if isinstance(v, str):
            return v.strip().lower()
        return v

    profile_image_url: Annotated[
        str | None,
        Field(
            pattern=r"^https://[^\s/$.?#].[^\s]*$",
            examples=["https://www.profileimageurl.com"],
            default=None,
        ),
    ]
    hashed_password: str | None = None
    updated_at: datetime | None = None


# =============================================================================
# API Schemas (for external API)
# =============================================================================


class UserReadPublic(BaseRead):
    """Public API response schema for user data.

    S-7: Deliberately excludes privilege/tenancy fields (``is_superuser``,
    ``tenant_id``) so they cannot be enumerated from public/self endpoints.
    Admin-gated endpoints and internal code use :class:`UserRead`, which adds
    those fields back.
    """

    name: str
    username: str
    email: EmailStr
    # B2: optional — a user with no avatar has no URL. The old required
    # ``str`` here was only satisfiable because the ORM supplied a
    # placeholder; making it Optional is what lets "no avatar" be
    # representable without inventing a URL.
    profile_image_url: str | None = None
    tier_id: int | None
    is_email_verified: bool = False
    is_active: bool = True

    @model_validator(mode="after")
    def _normalize_public_avatar_url(self) -> "UserReadPublic":
        """Normalize internal storage keys to cache-busted public avatar URLs (P1-2 / S-7).

        Prevents raw ``tenants/{tenant_id}/users/{id}/profile.{ext}.{ver}`` keys from
        breaking ``<img src>`` or leaking ``tenant_id`` through public profile reads.
        """
        raw = self.profile_image_url
        if not raw or raw.startswith(("http://", "https://", "/")):
            return self
        marker = f"users/{self.id}/profile."
        if marker in raw:
            version = raw.rsplit(".", 1)[-1]
            self.profile_image_url = f"/api/v1/users/{self.id}/avatar?v={version}"
        return self


class UserRead(UserReadPublic):
    """Full API response schema for user data (admin/internal).

    S-7: Adds privilege/tenancy fields on top of :class:`UserReadPublic`.
    Used by admin-gated endpoints and as the internal CRUD projection schema —
    the router IDOR/tenant check reads ``tenant_id`` from this representation
    before FastAPI serializes the response, so it must stay complete.
    """

    tenant_id: UUID
    is_superuser: bool = False


class UserTierAuthInfo(BaseModel):
    """Tier slice carried on the tier-eager auth payload (directory seam)."""

    id: int
    created_at: datetime
    updated_at: datetime | None = None
    name: str


class UserAuthInfo(BaseModel):
    """Typed tier-eager auth payload returned by the UserDirectory seam.

    Mirrors the ``CRUDUser.get_user_with_tier_eager`` dict 1:1 (including
    ``hashed_password`` / ``token_version`` / nested ``tier``, which
    :class:`UserRead` deliberately lacks) so auth-gated readers
    (password/MFA/passkey/magic-link verification, RBAC membership) keep
    every field they consume. Plain ``str`` fields, no validators — existing
    DB values may predate current request-time regex rules.
    """

    id: int
    created_at: datetime
    updated_at: datetime | None = None
    name: str
    username: str
    email: str
    # B2: optional — mirrors the nullable ORM column.
    profile_image_url: str | None = None
    tenant_id: UUID
    tier_id: int | None = None
    hashed_password: str
    is_superuser: bool = False
    is_deleted: bool = False
    is_active: bool = True
    is_email_verified: bool = False
    token_version: int = 0
    tier: UserTierAuthInfo | None = None


class UserCreate(UserBase, BaseCreate):
    """API request schema for creating a user."""

    password: Annotated[
        str,
        Field(
            min_length=8,
            max_length=72,
            examples=["Ex4mplePw!a9Z"],  # C-1 hygiene: not a git-history-leaked value
            description="Must contain at least one lowercase, uppercase, digit, and special character",
        ),
    ]
    # Run-3 finding tenancy.zero_user_tenant_claim_by_slug: proof of intent for
    # the empty-tenant first-user bootstrap. Optional here (a superuser creating
    # a user through POST /users must not have to supply it) and REQUIRED by the
    # self-service gate when the target tenant has no users.
    registration_token: Annotated[
        str | None,
        Field(
            default=None,
            max_length=256,
            description=(
                "First-user bootstrap token. Required only for self-service "
                "registration into an empty tenant."
            ),
        ),
    ] = None

    @field_validator("username")
    @classmethod
    def validate_username_not_reserved(cls, v: str) -> str:
        """Validate username is not a reserved system name.

        SECURITY FIX: Prevents users from registering reserved system usernames
        that could be used for phishing or confusion attacks.
        """
        if v.lower() in settings.app.RESERVED_USERNAMES:
            raise ValueError(f"Username '{v}' is reserved and cannot be used")
        return v

    @field_validator("password")
    @classmethod
    def validate_password_complexity(cls, v: str) -> str:
        """Validate password length and required character types.

        Length floor lives here (not only in Field constraints) so every
        server-side path that calls this validator (register, change,
        reset) enforces it. Uses pre-compiled regex patterns for
        better performance.
        """
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters long")
        if not _PASSWORD_LOWERCASE_RE.search(v):
            raise ValueError("Password must contain at least one lowercase letter")
        if not _PASSWORD_UPPERCASE_RE.search(v):
            raise ValueError("Password must contain at least one uppercase letter")
        if not _PASSWORD_DIGIT_RE.search(v):
            raise ValueError("Password must contain at least one digit")
        if not _PASSWORD_SPECIAL_RE.search(v):
            raise ValueError("Password must contain at least one special character")
        return v


class UserUpdate(BaseUpdate):
    """API request schema for updating a user."""

    name: Annotated[str | None, Field(min_length=2, max_length=100, examples=["User Userberg"], default=None)]
    username: Annotated[
        str | None,
        Field(min_length=2, max_length=50, pattern=r"^[a-z0-9]+$", examples=["userberg"], default=None),
    ]
    email: Annotated[EmailStr | None, Field(examples=["user.userberg@example.com"], default=None)]

    profile_image_url: Annotated[
        str | None,
        Field(
            pattern=r"^https://[^\s/$.?#].[^\s]*$",
            examples=["https://www.profileimageurl.com"],
            default=None,
        ),
    ]

    @field_validator("username")
    @classmethod
    def validate_reserved_usernames(cls, v: str | None) -> str | None:
        """Prevent updating to a reserved username."""
        if v is None:
            return v
        if v.lower() in settings.app.RESERVED_USERNAMES:
            raise ValueError(f"Username '{v}' is reserved.")
        return v

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, v: str | None) -> str | None:
        """Normalize the email to lowercase on the UPDATE path too.

        B1: ``UserBase.normalize_email`` only covered CREATE, so an update
        could write ``Victim@X.com`` while the unique index
        ``uq_user_email_tenant`` is case-SENSITIVE. Two rows differing only
        in case could then coexist, and the login lookup (which lowercases
        both sides) would match BOTH — and because it ends in
        ``scalar_one_or_none()``, that raises ``MultipleResultsFound``:
        every login for that email 500s.

        Create and update must not diverge, so the same normalisation
        applies here.
        """
        if isinstance(v, str):
            return v.strip().lower()
        return v


class UserTierUpdate(BaseModel):
    """Schema for updating user tier."""

    # Reject unknown fields: a superuser-only tier escalation must not be
    # accepted alongside typos ("tier"), aliases, or mass-assignment attempts
    # (is_superuser, tenant_id) that would otherwise be silently dropped.
    model_config = ConfigDict(extra="forbid")

    tier_id: int


class UserStatusUpdate(BaseModel):
    """Schema for activating/deactivating a user (superuser only)."""

    # Reject unknown fields so status flips cannot smuggle privileged
    # attributes past the superuser-only gate on the route.
    model_config = ConfigDict(extra="forbid")

    is_active: bool


class UserDelete(BaseUpdate):
    """Schema for soft-deleting a user."""

    is_deleted: bool
    deleted_at: datetime


class UserRestoreDeleted(BaseModel):
    """Schema for restoring a soft-deleted user."""

    is_deleted: bool


class UserList(BaseList[UserRead]):
    """Paginated list of users."""

    pass


class UserDeleteResponse(BaseModel):
    """Response schema for user deletion."""

    message: str = "User deleted successfully"


class UserRestoreResponse(BaseModel):
    """Response schema for user restoration."""

    message: str = "User restored successfully"


class UserUpdateResponse(BaseModel):
    """Response schema for user update (PATCH/PUT)."""

    message: str = "User updated successfully"


class UserTierResponse(BaseModel):
    """Response schema for user tier information (P3.4.3: dead tier_price/tier_currency removed)."""

    tier_id: int | None = None
    tier_name: str | None = None
