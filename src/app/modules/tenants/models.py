import uuid as uuid_pkg
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from uuid6 import uuid7

from src.app.core.db.database import Base

if TYPE_CHECKING:
    from src.app.modules.ai.models import AIChatSession, AITokenUsage
    from src.app.modules.api_keys.models import APIKey
    from src.app.modules.audit_logs.models import AuditLog
    from src.app.modules.billing.models import Product, StripeSettings, SubscriptionPlan
    from src.app.modules.feature_flags.models import FeatureFlagOverride
    from src.app.modules.notifications.models import EmailTemplateOverride, Notification
    from src.app.modules.storage.models import File, StorageSettings
    from src.app.modules.users.models import User
    from src.app.modules.webhooks.models import WebhookDelivery, WebhookEndpoint


class Tenant(Base):
    """Tenant model for multi-tenant organization management.

    Represents an organization/customer in the multi-tenant system.
    Used for row-level data isolation via tenant_id foreign keys.
    """

    __tablename__ = "tenants"
    __table_args__ = (
        # P1-E (37.3): Enforce case-insensitive slug uniqueness at the DB level.
        Index("uq_tenants_lower_slug", text("lower(slug)"), unique=True),
    )

    id: Mapped[uuid_pkg.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        insert_default=uuid7,
        server_default=text("gen_random_uuid()"),
        init=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Storage quota counters (denormalized for O(1) quota checks)
    storage_usage_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default_factory=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None, nullable=True, onupdate=lambda: datetime.now(UTC)
    )

    # Relationships
    # NOTE ON LAZY LOADING STRATEGY (P-M3):
    # - Large collections (users, audit_logs, etc.) keep default lazy="select" to
    #   avoid loading thousands of rows on every Tenant fetch.
    # - ALL relationships use lazy="noload" — the scalar associations
    #   (storage_settings, stripe_settings) previously used lazy="selectin",
    #   which silently amplified every Tenant load into 3 queries (tenant +
    #   settings + billing). No code reads these attributes off a Tenant
    #   instance (services query StorageSettings/StripeSettings by tenant_id
    #   directly), so noload is behavior-identical for every existing caller.
    #   Eager-load explicitly (selectinload/async resolve) where a future
    #   caller genuinely needs them.
    users: Mapped[list["User"]] = relationship(back_populates="tenant", init=False, lazy="noload")
    notifications: Mapped[list["Notification"]] = relationship(back_populates="tenant", init=False, lazy="noload")
    email_template_overrides: Mapped[list["EmailTemplateOverride"]] = relationship(
        back_populates="tenant", init=False, lazy="noload"
    )
    webhook_endpoints: Mapped[list["WebhookEndpoint"]] = relationship(
        back_populates="tenant", init=False, lazy="noload"
    )
    webhook_deliveries: Mapped[list["WebhookDelivery"]] = relationship(
        back_populates="tenant", init=False, lazy="noload"
    )
    feature_flag_overrides: Mapped[list["FeatureFlagOverride"]] = relationship(
        back_populates="tenant", init=False, lazy="noload"
    )
    audit_logs: Mapped[list["AuditLog"]] = relationship(back_populates="tenant", init=False, lazy="noload")
    storage_settings: Mapped["StorageSettings | None"] = relationship(
        back_populates="tenant", uselist=False, init=False, lazy="noload"
    )
    files: Mapped[list["File"]] = relationship(back_populates="tenant", init=False, lazy="noload")
    api_keys: Mapped[list["APIKey"]] = relationship(back_populates="tenant", init=False, lazy="noload")
    # Billing & AI relationships (Phase 3/5)
    stripe_settings: Mapped["StripeSettings | None"] = relationship(
        back_populates="tenant", uselist=False, init=False, lazy="noload"
    )
    subscription_plans: Mapped[list["SubscriptionPlan"]] = relationship(
        back_populates="tenant", init=False, lazy="noload"
    )
    products: Mapped[list["Product"]] = relationship(back_populates="tenant", init=False, lazy="noload")
    ai_chat_sessions: Mapped[list["AIChatSession"]] = relationship(back_populates="tenant", init=False, lazy="noload")
    ai_token_usage: Mapped[list["AITokenUsage"]] = relationship(back_populates="tenant", init=False, lazy="noload")


class TenantInvitation(Base, kw_only=True):
    """Signed single-use invitation for a teammate to join a tenant workspace (P1.7.1)."""

    __tablename__ = "tenant_invitations"
    __table_args__ = (
        Index("idx_tenant_invitations_tenant_email", "tenant_id", "email"),
        # P1-5 (11.3): Prevent concurrent duplicate pending invitations for the
        # same (tenant, lower(email)) pair at the database level.
        Index(
            "uq_tenant_invitations_pending_tenant_email",
            "tenant_id",
            text("lower(email)"),
            unique=True,
            postgresql_where=text("accepted_at IS NULL AND revoked_at IS NULL"),
            sqlite_where=text("accepted_at IS NULL AND revoked_at IS NULL"),
        ),
    )

    id: Mapped[uuid_pkg.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        insert_default=uuid7,
        server_default=text("gen_random_uuid()"),
        init=False,
    )
    tenant_id: Mapped[uuid_pkg.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=False
    )
    email: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    role_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("roles.id", ondelete="SET NULL"), index=True, nullable=True, default=None
    )
    invited_by_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True, default=None
    )
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default_factory=lambda: datetime.now(UTC), nullable=False, init=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None, nullable=True, onupdate=lambda: datetime.now(UTC), init=False
    )


class TenantMembership(Base, kw_only=True):
    """Per-tenant user membership decoupling global User identity from workspace roles (P4.4.4)."""

    __tablename__ = "tenant_memberships"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_tenant_memberships_tenant_user"),
        CheckConstraint("status IN ('active', 'suspended', 'revoked')", name="ck_tenant_memberships_status_valid"),
        Index("idx_tenant_memberships_user_status", "user_id", "status"),
        Index("idx_tenant_memberships_tenant_status", "tenant_id", "status"),
        # P1-E (37.3): Guarantee at most one default workspace per user.
        Index(
            "uq_tenant_memberships_user_default",
            "user_id",
            unique=True,
            postgresql_where=text("is_default = true"),
            sqlite_where=text("is_default = 1"),
        ),
    )

    id: Mapped[uuid_pkg.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        insert_default=uuid7,
        server_default=text("gen_random_uuid()"),
        init=False,
    )
    tenant_id: Mapped[uuid_pkg.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    role_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("roles.id", ondelete="SET NULL"), index=True, nullable=True, default=None
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    joined_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default_factory=lambda: datetime.now(UTC), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default_factory=lambda: datetime.now(UTC), nullable=False, init=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None, nullable=True, onupdate=lambda: datetime.now(UTC), init=False
    )


# A-M6: registration note. This module deliberately does NOT force-import the
# sibling model modules it references. All relationships above are string-based
# forward references (TYPE_CHECKING imports + ``Mapped["..."]`` annotations)
# resolved by SQLAlchemy against the shared ``Base`` registry at mapper-configure
# time. The single point that imports every model — and therefore the one
# entry point every mapper-consuming process must use — is
# ``src/app/models/__init__.py`` (mirrored by core/setup.py and
# core/worker/settings.py). Importing the full registry from here instead would
# re-create the circular-import coupling this god model is being reduced from.
