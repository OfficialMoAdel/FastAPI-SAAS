"""Pydantic schemas for GDPR data export, user anonymization, and tenant offboarding (P4.4.3)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class GDPRUserExportResponse(BaseModel):
    """Portable GDPR Art. 15 / Art. 20 user data export bundle (zero secrets/hashes)."""

    schema_version: str = "1.0"
    exported_at: datetime
    tenant_id: UUID
    profile: dict[str, Any]
    preferences: dict[str, Any] | None = None
    subscriptions: list[dict[str, Any]] = Field(default_factory=list)
    billing_records: list[dict[str, Any]] = Field(default_factory=list)
    notifications: list[dict[str, Any]] = Field(default_factory=list)
    files: list[dict[str, Any]] = Field(default_factory=list)
    ai_sessions: list[dict[str, Any]] = Field(default_factory=list)
    audit_logs: list[dict[str, Any]] = Field(default_factory=list)
    truncation: dict[str, bool] = Field(default_factory=dict)


class GDPRAnonymizeRequest(BaseModel):
    """Optional operator/user reason and flexible step-up credentials for GDPR Art. 17 anonymization."""

    reason: str = Field(default="gdpr_erasure", min_length=1, max_length=255)
    password: str | None = Field(default=None, max_length=128)
    totp_code: str | None = Field(default=None, min_length=6, max_length=12)


class GDPRAnonymizeResponse(BaseModel):
    """Summary of GDPR Art. 17 user anonymization (financial & audit ledgers retained)."""

    user_id: int
    tenant_id: UUID
    anonymized_at: datetime
    anonymized_email: str
    credentials_revoked: int
    notifications_scrubbed: int
    audit_logs_anonymized: int
    billing_records_retained: int
    subscriptions_retained: int


class GDPRTenantExportResponse(BaseModel):
    """Portable GDPR tenant-level data export bundle (zero secrets/hashes)."""

    schema_version: str = "1.0"
    exported_at: datetime
    tenant: dict[str, Any]
    users: list[dict[str, Any]] = Field(default_factory=list)
    subscription_plans: list[dict[str, Any]] = Field(default_factory=list)
    subscriptions: list[dict[str, Any]] = Field(default_factory=list)
    billing_records: list[dict[str, Any]] = Field(default_factory=list)
    files: list[dict[str, Any]] = Field(default_factory=list)
    webhook_endpoints: list[dict[str, Any]] = Field(default_factory=list)
    feature_flag_overrides: list[dict[str, Any]] = Field(default_factory=list)
    audit_logs: list[dict[str, Any]] = Field(default_factory=list)


class GDPRTenantOffboardRequest(BaseModel):
    """Optional operator reason for full tenant GDPR offboarding."""

    reason: str = Field(default="gdpr_tenant_offboarding", min_length=1, max_length=255)


class GDPRTenantOffboardResponse(BaseModel):
    """Summary of full tenant offboarding (deactivated + all users anonymized + ledgers retained)."""

    tenant_id: UUID
    slug: str
    offboarded_at: datetime
    is_active: bool
    users_anonymized: int
    invitations_removed: int
    billing_records_retained: int
    audit_logs_retained: int
    audit_logs_anonymized: int = 0


__all__ = [
    "GDPRAnonymizeRequest",
    "GDPRAnonymizeResponse",
    "GDPRTenantExportResponse",
    "GDPRTenantOffboardRequest",
    "GDPRTenantOffboardResponse",
    "GDPRUserExportResponse",
]
