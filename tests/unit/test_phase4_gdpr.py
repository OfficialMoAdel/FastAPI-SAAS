"""Behavioral & compliance verification suite for Phase 4.4.3 (GDPR Offboarding & Export)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.core.db.database import Base
from src.app.core.events.outbox import OutboxEvent
from src.app.modules.api_keys.models import APIKey
from src.app.modules.audit_logs.models import AuditLog
from src.app.modules.auth.models import MFAMethod
from src.app.modules.billing.models import BillingRecord, SubscriptionPlan, UserSubscription
from src.app.modules.notifications.models import Notification, NotificationStatus
from src.app.modules.tenants import GDPRService, tenants_router
from src.app.modules.tenants.models import Tenant, TenantInvitation
from src.app.modules.user_preferences.models import UserPreferences
from src.app.modules.users import User, users_router
from src.app.modules.webhooks.models import WebhookEndpoint


@pytest.fixture
async def gdpr_world():
    """In-memory async SQLite DB seeded with a tenant, user, credentials, billing & audit ledgers."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        now = datetime.now(UTC)
        tenant = Tenant(name="Acme GDPR", slug="acme-gdpr", is_active=True)
        session.add(tenant)
        await session.flush()

        user = User(
            tenant_id=tenant.id,
            name="Alice Example",
            username="alice",
            email="alice@acme.example",
            hashed_password="$2b$12$supersecretpasswordhash",
            profile_image_url="https://cdn.example/alice.png",
            is_active=True,
            is_email_verified=True,
        )
        session.add(user)
        await session.flush()

        prefs = UserPreferences(user_id=user.id, preferences={"theme": "dark"})
        mfa = MFAMethod(user_id=user.id, tenant_id=tenant.id, secret="TOTP_SECRET_VALUE")
        api_key = APIKey(
            name="cli-key",
            key_prefix="sk_live_",
            hashed_key="hashed-api-key-secret",
            user_id=user.id,
            tenant_id=tenant.id,
        )
        plan = SubscriptionPlan(
            tenant_id=tenant.id,
            name="Pro",
            price_monthly_cents=4900,
            price_yearly_cents=49000,
            stripe_price_id_monthly="price_m",
            stripe_price_id_yearly="price_y",
        )
        session.add_all([prefs, mfa, api_key, plan])
        await session.flush()

        sub = UserSubscription(
            tenant_id=tenant.id,
            user_id=user.id,
            subscription_plan_id=plan.id,
            billing_interval="monthly",
            current_period_start=now,
            current_period_end=now + timedelta(days=30),
        )
        billing_rec = BillingRecord(
            tenant_id=tenant.id,
            user_id=user.id,
            amount_cents=4900,
            status="succeeded",
            description="Pro monthly invoice",
        )
        notif = Notification(
            tenant_id=tenant.id,
            user_id=user.id,
            template_name="welcome",
            to_email="alice@acme.example",
            subject="Welcome Alice",
            body="<p>Secret link for Alice</p>",
            status=NotificationStatus.SENT,
        )
        audit_row = AuditLog(
            tenant_id=tenant.id,
            user_id=user.id,
            action="user.login",
            entity_type="user",
            entity_id=str(user.id),
            ip_address="203.0.113.10",
            user_agent="Mozilla/5.0 TestBrowser",
        )
        webhook = WebhookEndpoint(
            tenant_id=tenant.id,
            url="https://hooks.acme.example/events",
            secret="whsec_super_secret",
            event_type="user.*",
        )
        invite = TenantInvitation(
            tenant_id=tenant.id,
            email="invitee@acme.example",
            role_id=None,
            token_hash="tokhash123",
            invited_by_user_id=user.id,
            expires_at=now + timedelta(days=7),
        )
        session.add_all([sub, billing_rec, notif, audit_row, webhook, invite])
        await session.commit()

        yield session, tenant, user

    await engine.dispose()


class TestP443GDPRUserExportAndAnonymization:
    @pytest.mark.asyncio
    async def test_export_user_data_includes_portable_records_and_excludes_secrets(self, gdpr_world) -> None:
        session, tenant, user = gdpr_world
        svc = GDPRService(session)

        with patch("src.app.modules.tenants.gdpr_service.audit", new_callable=AsyncMock):
            bundle = await svc.export_user_data(user_id=user.id, tenant_id=tenant.id)

        assert bundle["schema_version"] == "1.0"
        assert bundle["profile"]["email"] == "alice@acme.example"
        assert "hashed_password" not in bundle["profile"]
        assert bundle["preferences"]["preferences"]["theme"] == "dark"
        assert len(bundle["subscriptions"]) == 1
        assert len(bundle["billing_records"]) == 1
        assert bundle["billing_records"][0]["amount_cents"] == 4900
        assert len(bundle["notifications"]) == 1
        assert "body" not in bundle["notifications"][0]
        assert len(bundle["audit_logs"]) == 1

        serialized = str(bundle)
        assert "supersecretpasswordhash" not in serialized
        assert "TOTP_SECRET_VALUE" not in serialized
        assert "hashed-api-key-secret" not in serialized

    @pytest.mark.asyncio
    async def test_anonymize_user_scrubs_pii_and_retains_financial_and_audit_ledgers(self, gdpr_world) -> None:
        session, tenant, user = gdpr_world
        svc = GDPRService(session)
        orig_token_version = user.token_version

        with (
            patch("src.app.modules.tenants.gdpr_service.audit", new_callable=AsyncMock),
            patch(
                "src.app.modules.tenants.gdpr_service.invalidate_user_sessions",
                new_callable=AsyncMock,
            ) as inv_spy,
        ):
            summary = await svc.anonymize_user(user_id=user.id, tenant_id=tenant.id, actor_user_id=user.id)

        inv_spy.assert_awaited_once()
        assert summary["user_id"] == user.id
        assert summary["anonymized_email"].endswith("@anonymized.invalid")
        assert summary["credentials_revoked"] == 2  # MFAMethod + APIKey
        assert summary["notifications_scrubbed"] == 1
        assert summary["audit_logs_anonymized"] == 1
        assert summary["billing_records_retained"] == 1
        assert summary["subscriptions_retained"] == 1

        # Verify User row PII scrubbed & token_version bumped
        await session.refresh(user)
        assert user.name == "Deleted User"
        assert user.email == summary["anonymized_email"]
        assert user.username.startswith("deleted-")
        assert user.hashed_password.startswith("!anonymized:")
        assert user.profile_image_url is None
        assert user.is_active is False
        assert user.is_deleted is True
        assert user.token_version == orig_token_version + 1

        # Verify credentials & preferences removed
        assert (await session.execute(select(MFAMethod))).scalars().all() == []
        assert (await session.execute(select(APIKey))).scalars().all() == []
        assert (await session.execute(select(UserPreferences))).scalars().all() == []

        # Verify Notification PII scrubbed
        notifs = list((await session.execute(select(Notification))).scalars().all())
        assert len(notifs) == 1
        assert notifs[0].to_email == summary["anonymized_email"]
        assert notifs[0].body is None

        # Verify AuditLog retained with IP/UA scrubbed
        audits = list((await session.execute(select(AuditLog))).scalars().all())
        assert len(audits) == 1
        assert audits[0].action == "user.login"
        assert audits[0].ip_address is None
        assert audits[0].user_agent is None

        # Verify BillingRecord & UserSubscription retained untouched
        assert len(list((await session.execute(select(BillingRecord))).scalars().all())) == 1
        assert len(list((await session.execute(select(UserSubscription))).scalars().all())) == 1


class TestP443GDPRTenantExportAndOffboarding:
    @pytest.mark.asyncio
    async def test_export_tenant_data_excludes_webhook_and_password_secrets(self, gdpr_world) -> None:
        session, tenant, _user = gdpr_world
        svc = GDPRService(session)

        with patch("src.app.modules.tenants.gdpr_service.audit", new_callable=AsyncMock):
            bundle = await svc.export_tenant_data(tenant_id=tenant.id)

        assert bundle["tenant"]["slug"] == "acme-gdpr"
        assert len(bundle["users"]) == 1
        assert len(bundle["billing_records"]) == 1
        assert len(bundle["webhook_endpoints"]) == 1
        assert "secret" not in bundle["webhook_endpoints"][0]
        assert "whsec_super_secret" not in str(bundle)
        assert "supersecretpasswordhash" not in str(bundle)

    @pytest.mark.asyncio
    async def test_offboard_tenant_deactivates_anonymizes_and_stages_outbox_event(self, gdpr_world) -> None:
        session, tenant, user = gdpr_world
        svc = GDPRService(session)

        with (
            patch("src.app.modules.tenants.gdpr_service.audit", new_callable=AsyncMock),
            patch("src.app.modules.tenants.gdpr_service.invalidate_user_sessions", new_callable=AsyncMock),
            patch("src.app.modules.tenants.service.TenantService._invalidate_tenant_cache", new_callable=AsyncMock),
        ):
            summary = await svc.offboard_tenant(tenant_id=tenant.id, actor_user_id=user.id)

        assert summary["is_active"] is False
        assert summary["users_anonymized"] == 1
        assert summary["invitations_removed"] == 1
        assert summary["billing_records_retained"] == 1
        assert summary["audit_logs_retained"] == 1

        await session.refresh(tenant)
        await session.refresh(user)
        assert tenant.is_active is False
        assert user.is_deleted is True
        assert user.email.endswith("@anonymized.invalid")
        assert (await session.execute(select(TenantInvitation))).scalars().all() == []

        # Durable transactional outbox event staged atomically
        outbox_rows = list((await session.execute(select(OutboxEvent))).scalars().all())
        assert len(outbox_rows) == 1
        assert outbox_rows[0].event_name == "tenant.offboarded"
        assert outbox_rows[0].payload["slug"] == "acme-gdpr"

    def test_gdpr_routes_registered_on_users_and_tenants_routers(self) -> None:
        user_routes = {(m, r.path) for r in users_router.routes for m in getattr(r, "methods", set())}
        tenant_routes = {(m, r.path) for r in tenants_router.routes for m in getattr(r, "methods", set())}
        assert ("GET", "/users/me/export") in user_routes
        assert ("POST", "/users/{user_id}/anonymize") in user_routes
        assert ("GET", "/tenants/{tenant_id}/export") in tenant_routes
        assert ("POST", "/tenants/{tenant_id}/offboard") in tenant_routes
