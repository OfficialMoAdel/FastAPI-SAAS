"""Behavioral & security verification suite for Phase 4.4.1 (Per-Tenant Enterprise SSO)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.core.db.database import Base
from src.app.modules.auth import EnterpriseSSOService, TenantSSOProvider, sso_router
from src.app.modules.auth.enterprise_sso_schemas import (
    EnterpriseSSOProtocol,
    EnterpriseSSOProviderCreate,
    EnterpriseSSOProviderUpdate,
)
from src.app.modules.tenants.models import Tenant
from src.app.shared.exceptions import DuplicateError, ModelNotFoundError, ValidationError


@asynccontextmanager
async def _noop_bypass_rls(session, *, reason: str, user_id: str | None = None):
    yield session


@pytest.fixture
async def sso_world():
    """In-memory async SQLite session with three tenants (two active, one suspended)."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        t_acme = Tenant(name="Acme Corp", slug="acme", is_active=True)
        t_beta = Tenant(name="Beta Inc", slug="beta", is_active=True)
        t_inactive = Tenant(name="Suspended LLC", slug="suspended", is_active=False)
        session.add_all([t_acme, t_beta, t_inactive])
        await session.commit()
        for t in (t_acme, t_beta, t_inactive):
            await session.refresh(t)
        yield session, t_acme, t_beta, t_inactive

    await engine.dispose()


class TestP441EnterpriseSSOProviders:
    @pytest.mark.asyncio
    async def test_create_oidc_provider_encrypts_secrets_and_omits_them_from_read(self, sso_world) -> None:
        session, acme, _beta, _inactive = sso_world
        svc = EnterpriseSSOService(session)

        payload = EnterpriseSSOProviderCreate(
            protocol=EnterpriseSSOProtocol.OIDC,
            display_name="Acme Workforce OIDC",
            email_domain="@ACME.EXAMPLE",
            issuer_url="https://idp.acme.example/oauth2/default",
            authorization_url="https://idp.acme.example/oauth2/default/v1/authorize",
            token_url="https://idp.acme.example/oauth2/default/v1/token",
            jwks_url="https://idp.acme.example/oauth2/default/v1/keys",
            client_id="oidc-client-123",
            client_secret="oidc-super-secret-xyz",
            attribute_mapping={"email": "email", "name": "name"},
        )

        with (
            patch("src.app.modules.auth.services.enterprise_sso.bypass_rls", _noop_bypass_rls),
            patch("src.app.modules.auth.services.enterprise_sso.audit", new_callable=AsyncMock),
        ):
            created = await svc.create_provider(tenant_id=acme.id, data=payload, actor_user_id=1)

        assert created["email_domain"] == "acme.example"
        assert created["protocol"] == EnterpriseSSOProtocol.OIDC
        assert created["has_client_id"] is True
        assert created["has_client_secret"] is True
        assert "oidc-client-123" not in str(created)
        assert "oidc-super-secret-xyz" not in str(created)

        # Stored DB row carries encrypted bytes, never plaintext.
        row = (
            await session.execute(select(TenantSSOProvider).where(TenantSSOProvider.id == created["id"]))
        ).scalar_one()
        assert row.client_id_encrypted is not None
        assert b"oidc-client-123" not in row.client_id_encrypted
        assert row.client_secret_encrypted is not None
        assert b"oidc-super-secret-xyz" not in row.client_secret_encrypted

    @pytest.mark.asyncio
    async def test_create_saml_provider_validates_fields_and_encrypts_certificate(self, sso_world) -> None:
        session, acme, _beta, _inactive = sso_world
        svc = EnterpriseSSOService(session)

        # Missing both metadata_url and entity_id/sso_url -> ValidationError
        bad = EnterpriseSSOProviderCreate(
            protocol=EnterpriseSSOProtocol.SAML,
            display_name="Broken SAML",
            email_domain="broken.example",
        )
        with pytest.raises(ValidationError, match="SAML 2.0"):
            await svc.create_provider(tenant_id=acme.id, data=bad)

        good = EnterpriseSSOProviderCreate(
            protocol=EnterpriseSSOProtocol.SAML,
            display_name="Corp SAML IdP",
            email_domain="corp.acme.example",
            saml_entity_id="https://sts.acme.example/tenant-guid/",
            saml_sso_url="https://sso.acme.example/tenant-guid/saml2",
            saml_x509_cert="-----BEGIN CERTIFICATE-----\nFAKECERT\n-----END CERTIFICATE-----",
        )
        with (
            patch("src.app.modules.auth.services.enterprise_sso.bypass_rls", _noop_bypass_rls),
            patch("src.app.modules.auth.services.enterprise_sso.audit", new_callable=AsyncMock),
        ):
            created = await svc.create_provider(tenant_id=acme.id, data=good)

        assert created["protocol"] == EnterpriseSSOProtocol.SAML
        assert created["has_saml_x509_cert"] is True
        assert "FAKECERT" not in str(created)

    @pytest.mark.asyncio
    async def test_duplicate_domain_rejected_and_tenant_isolation_enforced(self, sso_world) -> None:
        session, acme, beta, _inactive = sso_world
        svc = EnterpriseSSOService(session)

        payload = EnterpriseSSOProviderCreate(
            protocol=EnterpriseSSOProtocol.OIDC,
            display_name="Acme IdP",
            email_domain="shared-domain.example",
            issuer_url="https://idp.acme.example",
            client_id="cid-1",
        )
        with (
            patch("src.app.modules.auth.services.enterprise_sso.bypass_rls", _noop_bypass_rls),
            patch("src.app.modules.auth.services.enterprise_sso.audit", new_callable=AsyncMock),
        ):
            created = await svc.create_provider(tenant_id=acme.id, data=payload)

            # Second tenant claiming the same domain fails with DuplicateError.
            with pytest.raises(DuplicateError):
                await svc.create_provider(tenant_id=beta.id, data=payload)

            # Tenant B cannot read, update, or delete Tenant A's provider.
            with pytest.raises(ModelNotFoundError):
                await svc.get_provider(tenant_id=beta.id, provider_id=created["id"])
            with pytest.raises(ModelNotFoundError):
                await svc.update_provider(
                    tenant_id=beta.id,
                    provider_id=created["id"],
                    data=EnterpriseSSOProviderUpdate(display_name="Hijacked"),
                )
            with pytest.raises(ModelNotFoundError):
                await svc.delete_provider(tenant_id=beta.id, provider_id=created["id"])

            # Tenant A can update and delete its own provider.
            updated = await svc.update_provider(
                tenant_id=acme.id,
                provider_id=created["id"],
                data=EnterpriseSSOProviderUpdate(display_name="Acme IdP v2", is_enabled=False),
            )
            assert updated["display_name"] == "Acme IdP v2"
            assert updated["is_enabled"] is False

            await svc.delete_provider(tenant_id=acme.id, provider_id=created["id"])
            listed = await svc.list_providers(tenant_id=acme.id)
            assert listed["total"] == 0


class TestP441EmailDomainDiscovery:
    @pytest.mark.asyncio
    async def test_discover_by_email_matches_active_tenant_and_skips_disabled_or_inactive(self, sso_world) -> None:
        session, acme, beta, inactive = sso_world
        svc = EnterpriseSSOService(session)

        with (
            patch("src.app.modules.auth.services.enterprise_sso.bypass_rls", _noop_bypass_rls),
            patch("src.app.modules.auth.services.enterprise_sso.audit", new_callable=AsyncMock),
        ):
            oidc_p = await svc.create_provider(
                tenant_id=acme.id,
                data=EnterpriseSSOProviderCreate(
                    protocol=EnterpriseSSOProtocol.OIDC,
                    display_name="Acme IdP",
                    email_domain="acme.example",
                    issuer_url="https://idp.acme.example",
                    authorization_url="https://idp.acme.example/authorize",
                    client_id="cid-acme",
                ),
            )
            await svc.create_provider(
                tenant_id=beta.id,
                data=EnterpriseSSOProviderCreate(
                    protocol=EnterpriseSSOProtocol.SAML,
                    display_name="Beta SAML (Disabled)",
                    email_domain="beta.example",
                    is_enabled=False,
                    saml_entity_id="https://idp.beta.example",
                    saml_sso_url="https://idp.beta.example/sso",
                ),
            )
            await svc.create_provider(
                tenant_id=inactive.id,
                data=EnterpriseSSOProviderCreate(
                    protocol=EnterpriseSSOProtocol.OIDC,
                    display_name="Suspended IdP",
                    email_domain="suspended.example",
                    issuer_url="https://idp.suspended.example",
                    client_id="cid-susp",
                ),
            )

            # Active tenant + enabled provider -> matched
            hit = await svc.discover_by_email("  Alice@ACME.EXAMPLE ")
            assert hit["matched"] is True
            assert hit["tenant_id"] == acme.id
            assert hit["tenant_slug"] == "acme"
            assert hit["provider_id"] == oidc_p["id"]
            assert hit["protocol"] == EnterpriseSSOProtocol.OIDC
            assert hit["login_url"] == "https://idp.acme.example/authorize"

            # Disabled provider -> not matched
            assert (await svc.discover_by_email("bob@beta.example"))["matched"] is False
            # Inactive tenant -> not matched
            assert (await svc.discover_by_email("carol@suspended.example"))["matched"] is False
            # Unknown domain or invalid email -> not matched
            assert (await svc.discover_by_email("dave@unknown.example"))["matched"] is False
            assert (await svc.discover_by_email("not-an-email"))["matched"] is False

    def test_enterprise_sso_routes_registered_on_sso_router(self) -> None:
        paths = [r.path for r in sso_router.routes]
        assert paths.index("/account/sso/discover") < paths.index("/account/sso/{provider}")
        routes = {(m, r.path) for r in sso_router.routes for m in getattr(r, "methods", set())}
        assert ("GET", "/account/sso/discover") in routes
        assert ("POST", "/account/sso/enterprise/providers") in routes
        assert ("GET", "/account/sso/enterprise/providers") in routes
        assert ("GET", "/account/sso/enterprise/providers/{provider_id}") in routes
        assert ("PATCH", "/account/sso/enterprise/providers/{provider_id}") in routes
        assert ("DELETE", "/account/sso/enterprise/providers/{provider_id}") in routes

    def test_enterprise_sso_rejects_invalid_domains_and_non_https_urls(self) -> None:
        from pydantic import ValidationError as PydanticValidationError

        with pytest.raises(PydanticValidationError):
            EnterpriseSSOProviderCreate(
                protocol=EnterpriseSSOProtocol.OIDC,
                display_name="Bad URL",
                email_domain="acme.example",
                issuer_url="javascript:alert(1)",
                client_id="cid",
            )
        with pytest.raises(PydanticValidationError):
            EnterpriseSSOProviderCreate(
                protocol=EnterpriseSSOProtocol.OIDC,
                display_name="Bad Domain",
                email_domain="acme.example/path",
                issuer_url="https://idp.acme.example",
                client_id="cid",
            )

    @pytest.mark.asyncio
    async def test_saml_metadata_only_returns_login_url_and_null_patch_preserves_not_null(self, sso_world) -> None:
        session, acme, _beta, _inactive = sso_world
        svc = EnterpriseSSOService(session)
        with (
            patch("src.app.modules.auth.services.enterprise_sso.bypass_rls", _noop_bypass_rls),
            patch("src.app.modules.auth.services.enterprise_sso.audit", new_callable=AsyncMock),
        ):
            created = await svc.create_provider(
                tenant_id=acme.id,
                data=EnterpriseSSOProviderCreate(
                    protocol=EnterpriseSSOProtocol.SAML,
                    display_name="Meta Only",
                    email_domain="metaonly.example",
                    saml_metadata_url="https://idp.metaonly.example/metadata.xml",
                ),
            )
            hit = await svc.discover_by_email("alice@metaonly.example")
            assert hit["matched"] is True
            assert hit["login_url"] == "https://idp.metaonly.example/metadata.xml"

            # Explicit null on NOT NULL fields is skipped; nullable URLs can still be cleared.
            updated = await svc.update_provider(
                tenant_id=acme.id,
                provider_id=created["id"],
                data=EnterpriseSSOProviderUpdate(display_name=None, is_enabled=None),
            )
            assert updated["display_name"] == "Meta Only"
            assert updated["is_enabled"] is True
