"""Per-tenant Enterprise SSO (OIDC + SAML 2.0) management and email-domain discovery (P4.4.1)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.db.rls import bypass_rls
from src.app.core.db.scoped import execute_scoped
from src.app.core.logger import get_logger
from src.app.core.security.encryption import get_encryption
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.modules.audit_logs import AuditGuarantee, audit
from src.app.modules.auth.enterprise_sso_schemas import (
    EnterpriseSSOProtocol,
    EnterpriseSSOProviderCreate,
    EnterpriseSSOProviderUpdate,
)
from src.app.modules.auth.models import TenantSSOProvider
from src.app.modules.tenants import Tenant
from src.app.shared.exceptions import DuplicateError, ModelNotFoundError, ValidationError

logger = get_logger(__name__)


def _serialize_provider(row: TenantSSOProvider) -> dict[str, Any]:
    """Serialize a ``TenantSSOProvider`` without ever exposing raw secrets or certificates."""
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "protocol": EnterpriseSSOProtocol(row.protocol),
        "display_name": row.display_name,
        "email_domain": row.email_domain,
        "is_enabled": row.is_enabled,
        "issuer_url": row.issuer_url,
        "authorization_url": row.authorization_url,
        "token_url": row.token_url,
        "jwks_url": row.jwks_url,
        "has_client_id": row.client_id_encrypted is not None,
        "has_client_secret": row.client_secret_encrypted is not None,
        "saml_metadata_url": row.saml_metadata_url,
        "saml_entity_id": row.saml_entity_id,
        "saml_sso_url": row.saml_sso_url,
        "has_saml_x509_cert": row.saml_x509_cert_encrypted is not None,
        "attribute_mapping": dict(row.attribute_mapping) if row.attribute_mapping is not None else None,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _validate_protocol_fields(
    protocol: EnterpriseSSOProtocol,
    *,
    issuer_url: str | None,
    has_client_id: bool,
    saml_entity_id: str | None,
    saml_sso_url: str | None,
    saml_metadata_url: str | None,
) -> None:
    if protocol == EnterpriseSSOProtocol.OIDC:
        if not issuer_url:
            raise ValidationError("OIDC provider requires 'issuer_url'")
        if not has_client_id:
            raise ValidationError("OIDC provider requires 'client_id'")
    elif protocol == EnterpriseSSOProtocol.SAML:
        if not saml_metadata_url and not (saml_entity_id and saml_sso_url):
            raise ValidationError(
                "SAML 2.0 provider requires 'saml_metadata_url' or both 'saml_entity_id' and 'saml_sso_url'"
            )


def _encrypt_optional(value: str | None) -> bytes | None:
    if value is None or not value.strip():
        return None
    return get_encryption().encrypt_column(value).encode("utf-8")


class EnterpriseSSOService:
    """Manage RLS-protected per-tenant OIDC / SAML 2.0 SSO providers and domain discovery."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def _domain_taken(self, email_domain: str, *, exclude_id: UUID | None = None) -> bool:
        """Check global uniqueness of ``email_domain`` under audited RLS bypass."""
        async with bypass_rls(self.db, reason="Enterprise SSO email_domain uniqueness check"):
            stmt = select(TenantSSOProvider.id).where(TenantSSOProvider.email_domain == email_domain)
            if exclude_id is not None:
                stmt = stmt.where(TenantSSOProvider.id != exclude_id)
            return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def create_provider(
        self,
        *,
        tenant_id: UUID,
        data: EnterpriseSSOProviderCreate,
        actor_user_id: int | None = None,
    ) -> dict[str, Any]:
        """Register a new OIDC or SAML 2.0 identity provider for ``tenant_id``."""
        _validate_protocol_fields(
            data.protocol,
            issuer_url=data.issuer_url,
            has_client_id=bool(data.client_id),
            saml_entity_id=data.saml_entity_id,
            saml_sso_url=data.saml_sso_url,
            saml_metadata_url=data.saml_metadata_url,
        )

        if await self._domain_taken(data.email_domain):
            raise DuplicateError("email_domain", data.email_domain)

        row = TenantSSOProvider(
            tenant_id=tenant_id,
            protocol=data.protocol.value,
            display_name=data.display_name,
            email_domain=data.email_domain,
            is_enabled=data.is_enabled,
            issuer_url=data.issuer_url,
            authorization_url=data.authorization_url,
            token_url=data.token_url,
            jwks_url=data.jwks_url,
            client_id_encrypted=_encrypt_optional(data.client_id),
            client_secret_encrypted=_encrypt_optional(data.client_secret),
            saml_metadata_url=data.saml_metadata_url,
            saml_entity_id=data.saml_entity_id,
            saml_sso_url=data.saml_sso_url,
            saml_x509_cert_encrypted=_encrypt_optional(data.saml_x509_cert),
            attribute_mapping=dict(data.attribute_mapping) if data.attribute_mapping is not None else None,
        )
        self.db.add(row)
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise DuplicateError("email_domain", data.email_domain) from exc
        await self.db.refresh(row)

        await audit(
            action="enterprise_sso.provider_created",
            entity_type="tenant_sso_provider",
            entity_id=str(row.id),
            tenant_id=tenant_id,
            user_id=actor_user_id,
            details={"protocol": row.protocol, "email_domain": row.email_domain},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )
        return _serialize_provider(row)

    async def list_providers(self, *, tenant_id: UUID) -> dict[str, Any]:
        """List all enterprise SSO providers belonging to ``tenant_id``."""
        scope = ExplicitTenant(tenant_id=tenant_id, reason="enterprise_sso:list_providers")
        rows = list(
            (
                await execute_scoped(
                    select(TenantSSOProvider).order_by(TenantSSOProvider.created_at.desc()),
                    db=self.db,
                    model=TenantSSOProvider,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        items = [_serialize_provider(r) for r in rows]
        return {"items": items, "total": len(items)}

    async def _get_row(self, *, tenant_id: UUID, provider_id: UUID) -> TenantSSOProvider:
        scope = ExplicitTenant(tenant_id=tenant_id, reason="enterprise_sso:get_provider")
        row: TenantSSOProvider | None = (
            await execute_scoped(
                select(TenantSSOProvider).where(TenantSSOProvider.id == provider_id),
                db=self.db,
                model=TenantSSOProvider,
                scope=scope,
            )
        ).scalar_one_or_none()
        if row is None:
            raise ModelNotFoundError("TenantSSOProvider", provider_id)
        return row

    async def get_provider(self, *, tenant_id: UUID, provider_id: UUID) -> dict[str, Any]:
        return _serialize_provider(await self._get_row(tenant_id=tenant_id, provider_id=provider_id))

    async def update_provider(
        self,
        *,
        tenant_id: UUID,
        provider_id: UUID,
        data: EnterpriseSSOProviderUpdate,
        actor_user_id: int | None = None,
    ) -> dict[str, Any]:
        """Update provider metadata or rotate encrypted credentials."""
        row = await self._get_row(tenant_id=tenant_id, provider_id=provider_id)
        fields = data.model_dump(exclude_unset=True)

        new_domain = fields.get("email_domain")
        if new_domain is not None and new_domain != row.email_domain:
            if await self._domain_taken(new_domain, exclude_id=row.id):
                raise DuplicateError("email_domain", new_domain)

        plain_fields = (
            "display_name",
            "email_domain",
            "is_enabled",
            "issuer_url",
            "authorization_url",
            "token_url",
            "jwks_url",
            "saml_metadata_url",
            "saml_entity_id",
            "saml_sso_url",
            "attribute_mapping",
        )
        non_nullable_fields = {"display_name", "email_domain", "is_enabled"}
        for name in plain_fields:
            if name not in fields:
                continue
            if fields[name] is None and name in non_nullable_fields:
                continue
            setattr(row, name, fields[name])

        if "client_id" in fields:
            row.client_id_encrypted = _encrypt_optional(fields["client_id"])
        if "client_secret" in fields:
            row.client_secret_encrypted = _encrypt_optional(fields["client_secret"])
        if "saml_x509_cert" in fields:
            row.saml_x509_cert_encrypted = _encrypt_optional(fields["saml_x509_cert"])

        _validate_protocol_fields(
            EnterpriseSSOProtocol(row.protocol),
            issuer_url=row.issuer_url,
            has_client_id=row.client_id_encrypted is not None,
            saml_entity_id=row.saml_entity_id,
            saml_sso_url=row.saml_sso_url,
            saml_metadata_url=row.saml_metadata_url,
        )

        row.updated_at = datetime.now(UTC)
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise DuplicateError("email_domain", row.email_domain) from exc
        await self.db.refresh(row)

        await audit(
            action="enterprise_sso.provider_updated",
            entity_type="tenant_sso_provider",
            entity_id=str(row.id),
            tenant_id=tenant_id,
            user_id=actor_user_id,
            details={"updated_fields": sorted(fields.keys())},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )
        return _serialize_provider(row)

    async def delete_provider(
        self,
        *,
        tenant_id: UUID,
        provider_id: UUID,
        actor_user_id: int | None = None,
    ) -> None:
        """Delete a tenant's enterprise SSO provider."""
        row = await self._get_row(tenant_id=tenant_id, provider_id=provider_id)
        domain = row.email_domain
        await self.db.delete(row)
        await self.db.commit()

        await audit(
            action="enterprise_sso.provider_deleted",
            entity_type="tenant_sso_provider",
            entity_id=str(provider_id),
            tenant_id=tenant_id,
            user_id=actor_user_id,
            details={"email_domain": domain},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

    async def discover_by_email(self, email: str) -> dict[str, Any]:
        """Resolve an active tenant enterprise SSO provider from a user's email domain."""
        raw = email.strip().lower()
        if "@" not in raw:
            return {"matched": False}
        domain = raw.rsplit("@", 1)[1].strip()
        if not domain or "." not in domain:
            return {"matched": False}

        async with bypass_rls(self.db, reason="Enterprise SSO email-domain discovery"):
            stmt = (
                select(TenantSSOProvider, Tenant.slug)
                .join(Tenant, Tenant.id == TenantSSOProvider.tenant_id)
                .where(
                    TenantSSOProvider.email_domain == domain,
                    TenantSSOProvider.is_enabled.is_(True),
                    Tenant.is_active.is_(True),
                )
            )
            found = (await self.db.execute(stmt)).first()

        if found is None:
            return {"matched": False, "email_domain": domain}

        provider, tenant_slug = found
        login_url = (
            (provider.saml_sso_url or provider.saml_metadata_url)
            if provider.protocol == EnterpriseSSOProtocol.SAML.value
            else (provider.authorization_url or provider.issuer_url)
        )
        return {
            "matched": True,
            "email_domain": provider.email_domain,
            "tenant_id": provider.tenant_id,
            "tenant_slug": tenant_slug,
            "provider_id": provider.id,
            "protocol": EnterpriseSSOProtocol(provider.protocol),
            "display_name": provider.display_name,
            "login_url": login_url,
        }


def get_enterprise_sso_service(db: AsyncSession) -> EnterpriseSSOService:
    """Factory for ``EnterpriseSSOService`` (Depends-free)."""
    return EnterpriseSSOService(db)


__all__ = ["EnterpriseSSOService", "get_enterprise_sso_service"]
