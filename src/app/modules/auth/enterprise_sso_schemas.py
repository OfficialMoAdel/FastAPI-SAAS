"""Pydantic schemas for per-tenant Enterprise SSO (OIDC + SAML 2.0) and domain discovery (P4.4.1)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


class EnterpriseSSOProtocol(StrEnum):
    """Supported enterprise identity protocols."""

    OIDC = "oidc"
    SAML = "saml"


def _normalize_domain(value: str) -> str:
    cleaned = value.strip().lower().lstrip("@")
    if not cleaned or "." not in cleaned or "@" in cleaned or " " in cleaned:
        raise ValueError("email_domain must be a valid domain name (e.g. 'acme.com')")
    return cleaned


class EnterpriseSSOProviderCreate(BaseModel):
    """Create a tenant-scoped OIDC or SAML 2.0 identity provider."""

    protocol: EnterpriseSSOProtocol
    display_name: str = Field(..., min_length=1, max_length=100)
    email_domain: str = Field(..., min_length=3, max_length=255)
    is_enabled: bool = True

    # OIDC fields
    issuer_url: str | None = Field(default=None, max_length=512)
    authorization_url: str | None = Field(default=None, max_length=512)
    token_url: str | None = Field(default=None, max_length=512)
    jwks_url: str | None = Field(default=None, max_length=512)
    client_id: str | None = Field(default=None, max_length=512)
    client_secret: str | None = Field(default=None, max_length=1024)

    # SAML 2.0 fields
    saml_metadata_url: str | None = Field(default=None, max_length=512)
    saml_entity_id: str | None = Field(default=None, max_length=512)
    saml_sso_url: str | None = Field(default=None, max_length=512)
    saml_x509_cert: str | None = Field(default=None, max_length=8192)

    attribute_mapping: dict[str, str] | None = None

    @field_validator("email_domain")
    @classmethod
    def validate_domain(cls, value: str) -> str:
        return _normalize_domain(value)


class EnterpriseSSOProviderUpdate(BaseModel):
    """Partial update for a tenant-scoped enterprise SSO provider."""

    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    email_domain: str | None = Field(default=None, min_length=3, max_length=255)
    is_enabled: bool | None = None

    issuer_url: str | None = Field(default=None, max_length=512)
    authorization_url: str | None = Field(default=None, max_length=512)
    token_url: str | None = Field(default=None, max_length=512)
    jwks_url: str | None = Field(default=None, max_length=512)
    client_id: str | None = Field(default=None, max_length=512)
    client_secret: str | None = Field(default=None, max_length=1024)

    saml_metadata_url: str | None = Field(default=None, max_length=512)
    saml_entity_id: str | None = Field(default=None, max_length=512)
    saml_sso_url: str | None = Field(default=None, max_length=512)
    saml_x509_cert: str | None = Field(default=None, max_length=8192)

    attribute_mapping: dict[str, str] | None = None

    @field_validator("email_domain")
    @classmethod
    def validate_domain(cls, value: str | None) -> str | None:
        return _normalize_domain(value) if value is not None else None


class EnterpriseSSOProviderRead(BaseModel):
    """Public/admin representation of a tenant SSO provider (never exposes secrets/certs)."""

    id: UUID
    tenant_id: UUID
    protocol: EnterpriseSSOProtocol
    display_name: str
    email_domain: str
    is_enabled: bool
    issuer_url: str | None = None
    authorization_url: str | None = None
    token_url: str | None = None
    jwks_url: str | None = None
    has_client_id: bool = False
    has_client_secret: bool = False
    saml_metadata_url: str | None = None
    saml_entity_id: str | None = None
    saml_sso_url: str | None = None
    has_saml_x509_cert: bool = False
    attribute_mapping: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime


class EnterpriseSSOProviderList(BaseModel):
    """List envelope for tenant enterprise SSO providers."""

    items: list[EnterpriseSSOProviderRead]
    total: int


class EnterpriseSSODiscoveryResponse(BaseModel):
    """Result of email-domain SSO discovery for login routing."""

    matched: bool
    email_domain: str | None = None
    tenant_id: UUID | None = None
    tenant_slug: str | None = None
    provider_id: UUID | None = None
    protocol: EnterpriseSSOProtocol | None = None
    display_name: str | None = None
    login_url: str | None = None


__all__ = [
    "EnterpriseSSODiscoveryResponse",
    "EnterpriseSSOProtocol",
    "EnterpriseSSOProviderCreate",
    "EnterpriseSSOProviderList",
    "EnterpriseSSOProviderRead",
    "EnterpriseSSOProviderUpdate",
]
