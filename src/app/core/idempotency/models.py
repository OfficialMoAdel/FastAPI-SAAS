"""SQLAlchemy 2.0 ORM model for tenant- and actor-scoped HTTP idempotency keys."""

from __future__ import annotations

import uuid as uuid_pkg
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.app.core.db.database import Base
from src.app.core.db.models import TimestampMixin, UUIDMixin


class IdempotencyStatus(StrEnum):
    """Lifecycle states of an HTTP idempotency claim row."""

    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


class IdempotencyKey(UUIDMixin, TimestampMixin, Base):
    """Tenant- and actor-scoped HTTP idempotency claim and response cache."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "user_id",
            "http_method",
            "route_path",
            "idempotency_key",
            name="uq_idempotency_scope_key",
        ),
        CheckConstraint(
            "status IN ('in_progress', 'completed')",
            name="ck_idempotency_status",
        ),
        Index("ix_idempotency_keys_expires_at", "expires_at"),
        Index("ix_idempotency_keys_tenant_created", "tenant_id", "created_at"),
    )

    tenant_id: Mapped[uuid_pkg.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    http_method: Mapped[str] = mapped_column(String(10), nullable=False)
    route_path: Mapped[str] = mapped_column(String(255), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    lock_token: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=IdempotencyStatus.IN_PROGRESS.value,
        server_default=text("'in_progress'"),
    )
    locked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        insert_default=lambda: datetime.now(UTC),
        default_factory=lambda: datetime.now(UTC),
        server_default=text("current_timestamp(0)"),
    )
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    response_body: Mapped[Any] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=True,
        default=None,
    )
    response_media_type: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    has_response_body: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    is_encrypted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )


__all__ = ["IdempotencyKey", "IdempotencyStatus"]
