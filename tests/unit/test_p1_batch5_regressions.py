"""Regression tests for P1 Batch 5 (7.2, 7.3, 23.2, 23.3, 11.3, 12.3)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.core.db.database import Base
from src.app.core.events.outbox import OutboxEvent
from src.app.core.tenancy.context import TenantContext
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.modules.ai.models import AIChatMessage, AIChatSession
from src.app.modules.billing.checkout_service import CheckoutService, validate_portal_return_url
from src.app.modules.billing.subscription_service import UserSubscriptionService
from src.app.modules.billing.webhook.handlers.invoices import handle_invoice_payment_succeeded
from src.app.modules.billing.webhook.handlers.refunds import handle_charge_refunded
from src.app.modules.billing.webhook.locks import SubscriptionRef
from src.app.modules.rbac.models import Role
from src.app.modules.tenants.gdpr_service import GDPRService
from src.app.modules.tenants.invitations_service import TenantInvitationService
from src.app.modules.tenants.models import Tenant, TenantInvitation, TenantMembership
from src.app.modules.tenants.schemas import TenantInvitationAccept, TenantInvitationCreate
from src.app.modules.users.models import User
from src.app.shared.exceptions import DuplicateError, ValidationError

_FRONTEND_HOST = "app.local"
_OTHER_HOST = "other.local"
_FRONTEND_ORIGIN = "https" + "://" + _FRONTEND_HOST
_PORTAL_URL = "https" + "://billing.local/p"


@asynccontextmanager
async def _sqlite_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with maker() as session:
            yield session
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 7.2: Concurrent payment_failed / payment_succeeded IntegrityError promotes & recovers past_due
# ---------------------------------------------------------------------------


class TestP1572ConcurrentInvoiceRecovery:
    @pytest.mark.asyncio
    async def test_integrity_error_rereads_failed_row_promotes_to_succeeded_and_recovers_past_due(self) -> None:
        tenant_id = uuid4()
        sub_ref = SubscriptionRef(tenant_id=tenant_id, user_id=10, subscription_id=55)
        locked_sub = SimpleNamespace(id=55, status="past_due", tenant_id=tenant_id, user_id=10)
        tenant_db = AsyncMock()

        @asynccontextmanager
        async def _tenant_ctx(_tid: Any):
            yield tenant_db

        # First get() returns None (before concurrent payment_failed inserts);
        # create() hits IntegrityError; re-read get() sees the "failed" row.
        mock_crud_billing = MagicMock()
        mock_crud_billing.get = AsyncMock(side_effect=[None, {"id": 99, "status": "failed"}])
        mock_crud_billing.create = AsyncMock(
            side_effect=IntegrityError("INSERT", {}, Exception("uq_billing_records_stripe_invoice"))
        )
        mock_crud_billing.update = AsyncMock()
        mock_crud_subs = MagicMock()
        mock_crud_subs.update = AsyncMock()

        event: Any = {
            "data": {
                "object": {
                    "id": "in_race_1",
                    "subscription": "sub_race_1",
                    "payment_intent": "pi_race_1",
                    "amount_paid": 2900,
                    "currency": "usd",
                }
            }
        }

        with (
            patch(
                "src.app.modules.billing.webhook.handlers.invoices.find_subscription_by_stripe_id",
                AsyncMock(return_value=sub_ref),
            ),
            patch("src.app.modules.billing.webhook.job_tenant_context", _tenant_ctx),
            patch("src.app.modules.billing.webhook.crud_billing_records", mock_crud_billing),
            patch("src.app.modules.billing.webhook.crud_user_subscriptions", mock_crud_subs),
            patch(
                "src.app.modules.billing.webhook.handlers.invoices.lock_subscription_by_id",
                AsyncMock(return_value=locked_sub),
            ),
        ):
            await handle_invoice_payment_succeeded(event)

        tenant_db.rollback.assert_awaited_once()
        mock_crud_billing.update.assert_awaited_once()
        assert mock_crud_billing.update.await_args.kwargs["id"] == 99
        assert mock_crud_billing.update.await_args.kwargs["object"]["status"] == "succeeded"
        mock_crud_subs.update.assert_awaited_once()
        assert mock_crud_subs.update.await_args.kwargs["object"] == {"status": "active"}
        tenant_db.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# 7.3: Tenant-owned Stripe key refund lookup + filter only status == "succeeded" refunds
# ---------------------------------------------------------------------------


class TestP1573RefundTenantOwnershipAndStatusFilter:
    @pytest.mark.asyncio
    async def test_filters_out_failed_and_pending_refunds_and_resolves_owner_locally(self) -> None:
        tenant_id = uuid4()
        sub_ref = SubscriptionRef(tenant_id=tenant_id, user_id=7, subscription_id=12)
        tenant_db = AsyncMock()
        in_result = MagicMock()
        in_result.scalars.return_value.all.return_value = []
        tenant_db.execute = AsyncMock(return_value=in_result)

        @asynccontextmanager
        async def _tenant_ctx(_tid: Any):
            yield tenant_db

        event: Any = {
            "data": {
                "object": {
                    "id": "ch_tenant_1",
                    "invoice": "in_tenant_1",
                    "payment_intent": "pi_tenant_1",
                    "currency": "usd",
                    "amount_refunded": 1000,
                    "refunds": {
                        "data": [
                            {"id": "re_failed", "amount": 500, "status": "failed"},
                            {"id": "re_pending", "amount": 500, "status": "pending"},
                            {"id": "re_ok", "amount": 1000, "status": "succeeded"},
                        ]
                    },
                }
            }
        }

        with (
            patch(
                "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
                AsyncMock(return_value=(sub_ref, tenant_id)),
            ),
            patch("src.app.clients.billing.stripe.get_payment_gateway") as gw_spy,
            patch("src.app.modules.billing.webhook.job_tenant_context", _tenant_ctx),
        ):
            await handle_charge_refunded(event)

        # Resolved locally from billing_records: never fell back to platform-key retrieve_invoice.
        gw_spy.assert_not_called()
        tenant_db.add_all.assert_called_once()
        (rows,) = tenant_db.add_all.call_args.args
        assert [r.stripe_refund_id for r in rows] == ["re_ok"]
        assert rows[0].amount_cents == -1000
        tenant_db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_completely_when_all_itemized_refunds_failed_or_canceled(self) -> None:
        tenant_id = uuid4()
        sub_ref = SubscriptionRef(tenant_id=tenant_id, user_id=7, subscription_id=12)
        tenant_db = AsyncMock()

        @asynccontextmanager
        async def _tenant_ctx(_tid: Any):
            yield tenant_db

        event: Any = {
            "data": {
                "object": {
                    "id": "ch_none_ok",
                    "invoice": "in_none_ok",
                    "payment_intent": "pi_none_ok",
                    "currency": "usd",
                    "amount_refunded": 0,
                    "refunds": {
                        "data": [
                            {"id": "re_1", "amount": 500, "status": "failed"},
                            {"id": "re_2", "amount": 500, "status": "canceled"},
                        ]
                    },
                }
            }
        }

        with (
            patch(
                "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
                AsyncMock(return_value=(sub_ref, tenant_id)),
            ),
            patch("src.app.modules.billing.webhook.job_tenant_context", _tenant_ctx),
        ):
            await handle_charge_refunded(event)

        tenant_db.add_all.assert_not_called()
        tenant_db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# 23.2: Portal return_url open-redirect / scheme / backslash / userinfo & settings_service reuse
# ---------------------------------------------------------------------------


class TestP15232PortalReturnUrlAndSettingsReuse:
    @pytest.mark.parametrize(
        "bad_url",
        [
            "/" + "\\" + _OTHER_HOST + "/billing",
            "//" + _OTHER_HOST + "/billing",
            "http" + "://" + _FRONTEND_HOST + "/billing",  # scheme downgrade vs https
            "javascript" + "://" + _FRONTEND_HOST + "/%0aalert(1)",
            "https" + "://user:pass@" + _FRONTEND_HOST + "/billing",
            "https" + "://" + _OTHER_HOST + "/billing",
        ],
    )
    def test_rejects_open_redirect_and_scheme_bypass_vectors(self, bad_url: str) -> None:
        with pytest.raises(ValidationError):
            validate_portal_return_url(bad_url, _FRONTEND_ORIGIN)

    def test_accepts_relative_and_exact_origin_urls(self) -> None:
        assert validate_portal_return_url("/billing", _FRONTEND_ORIGIN + "/") == _FRONTEND_ORIGIN + "/billing"
        assert (
            validate_portal_return_url(_FRONTEND_ORIGIN + "/billing", _FRONTEND_ORIGIN)
            == _FRONTEND_ORIGIN + "/billing"
        )

    @pytest.mark.asyncio
    async def test_create_portal_session_reuses_injected_settings_service(self) -> None:
        tenant = SimpleNamespace(id=uuid4(), slug="acme", is_active=True)
        db = AsyncMock()
        injected_settings = MagicMock()
        injected_settings.get_settings = AsyncMock(return_value={"stripe_customer_id": "cus_injected"})
        mock_gateway = MagicMock()
        mock_gateway.create_portal_session = AsyncMock(return_value=SimpleNamespace(url=_PORTAL_URL))

        svc = CheckoutService(db, gateway=mock_gateway, settings_service=injected_settings)
        with (
            patch("src.app.modules.billing.checkout_service.require_active_tenant", return_value=tenant),
            patch("src.app.modules.billing.checkout_service.StripeSettingsService") as ctor_spy,
        ):
            url = await svc.create_portal_session("/billing")

        assert url == _PORTAL_URL
        injected_settings.get_settings.assert_awaited_once()
        ctor_spy.assert_not_called()


# ---------------------------------------------------------------------------
# 23.3: Superuser cancel passes user_id=None & commits DB before Stripe modify_subscription
# ---------------------------------------------------------------------------


class TestP15233SuperuserCancelAndCommitBeforeStripe:
    @pytest.mark.asyncio
    async def test_superuser_can_cancel_other_users_subscription_and_commits_before_stripe(self) -> None:
        tenant_id = uuid4()
        order: list[str] = []
        db = AsyncMock()

        async def _commit() -> None:
            order.append("commit")

        db.commit.side_effect = _commit

        sub_row = {
            "id": 77,
            "user_id": 200,  # owned by another user, not superuser (id=1)
            "tenant_id": tenant_id,
            "stripe_subscription_id": "sub_stripe_77",
            "cancel_at_period_end": False,
        }
        updated_row = {**sub_row, "cancel_at_period_end": True}

        mock_gateway = MagicMock()
        mock_gateway.get_api_key = AsyncMock(return_value="sk_test_tenant")

        async def _modify(*args: Any, **kwargs: Any) -> Any:
            order.append("stripe_modify")
            return MagicMock()

        mock_gateway.modify_subscription = AsyncMock(side_effect=_modify)

        svc = UserSubscriptionService(db)
        with (
            patch.object(svc, "_resolve_tenant", return_value=tenant_id),
            patch(
                "src.app.modules.billing.subscription_service.crud_user_subscriptions.get",
                AsyncMock(side_effect=[sub_row, sub_row, updated_row]),
            ),
            patch(
                "src.app.modules.billing.subscription_service.crud_user_subscriptions.update",
                AsyncMock(),
            ),
            patch("src.app.clients.billing.stripe.get_payment_gateway", return_value=mock_gateway),
        ):
            result = await svc.cancel_subscription_for_user(77, user_id=1, is_superuser=True)

        assert result["cancel_at_period_end"] is True
        # DB commit releasing pooled connection must happen BEFORE Stripe network call.
        assert order[0] == "commit"
        assert order.index("commit") < order.index("stripe_modify")
        assert mock_gateway.modify_subscription.await_args.kwargs["api_key"] == "sk_test_tenant"


# ---------------------------------------------------------------------------
# 11.3: Invitation creates outbox notification atomically, partial unique index & TenantMembership
# ---------------------------------------------------------------------------


class TestP15113InvitationMembershipAndOutboxAtomicity:
    @pytest.mark.asyncio
    async def test_create_invitation_stages_outbox_atomically_and_accept_creates_membership(self) -> None:
        async with _sqlite_session() as db:
            tenant = Tenant(name="Invite Org", slug="invite-org", is_active=True)
            db.add(tenant)
            await db.commit()
            await db.refresh(tenant)

            role = Role(tenant_id=tenant.id, name="Member", description="Member")
            inviter = User(
                tenant_id=tenant.id,
                name="Owner",
                username="owner_inv",
                email="owner@invite.local",
                hashed_password="h",
                is_active=True,
                is_superuser=True,
            )
            db.add_all([role, inviter])
            await db.commit()
            await db.refresh(role)
            await db.refresh(inviter)

            svc = TenantInvitationService(db)
            tenant_ctx = TenantContext.from_model(tenant)
            tenant_id = tenant.id
            tenant_name = tenant.name
            role_id = role.id
            inviter_id = inviter.id

            # 1. Notification staging failure rolls back the invitation (no stranded row).
            with (
                bound_tenant(tenant_ctx),
                patch(
                    "src.app.modules.tenants.invitations_service.request_notification",
                    AsyncMock(side_effect=RuntimeError("outbox failure")),
                ),
            ):
                with pytest.raises(RuntimeError, match="outbox failure"):
                    await svc.create_invitation(
                        tenant_id=tenant_id,
                        tenant_name=tenant_name,
                        inviter_user_id=inviter_id,
                        inviter_is_superuser=True,
                        data=TenantInvitationCreate(email="newbie@acme.org", role_id=role_id),
                    )
            assert list((await db.execute(select(TenantInvitation))).scalars().all()) == []

            # 2. Successful create stages an OutboxEvent in the same DB transaction.
            with (
                bound_tenant(tenant_ctx),
                patch("src.app.modules.tenants.invitations_service.audit", AsyncMock()),
            ):
                created = await svc.create_invitation(
                    tenant_id=tenant_id,
                    tenant_name=tenant_name,
                    inviter_user_id=inviter_id,
                    inviter_is_superuser=True,
                    data=TenantInvitationCreate(email="newbie@acme.org", role_id=role_id),
                )

            outbox_rows = list((await db.execute(select(OutboxEvent))).scalars().all())
            assert len(outbox_rows) == 1
            assert outbox_rows[0].event_name == "notification.request"
            assert outbox_rows[0].idempotency_key == f"invitation:{created.id}"

            # 3. Duplicate pending invitation for same (tenant, email) raises DuplicateError.
            with (
                bound_tenant(tenant_ctx),
                pytest.raises(DuplicateError),
            ):
                await svc.create_invitation(
                    tenant_id=tenant_id,
                    tenant_name=tenant_name,
                    inviter_user_id=inviter_id,
                    inviter_is_superuser=True,
                    data=TenantInvitationCreate(email="NEWBIE@acme.org", role_id=role_id),
                )

            # 4. Accepting invitation creates an active default TenantMembership with assigned role.
            with patch("src.app.modules.tenants.invitations_service.audit", AsyncMock()):
                accepted = await svc.accept_invitation(
                    TenantInvitationAccept(
                        token=created.invitation_token,
                        name="Newbie",
                        username="newbieuser",
                        password="StrongPass123!@#",
                    )
                )

            membership = (
                await db.execute(
                    select(TenantMembership).where(
                        TenantMembership.tenant_id == tenant_id,
                        TenantMembership.user_id == accepted.user_id,
                    )
                )
            ).scalar_one_or_none()
            assert membership is not None
            assert membership.status == "active"
            assert membership.is_default is True
            assert membership.role_id == role_id


# ---------------------------------------------------------------------------
# 12.3: Deterministic offboard idempotency key & AIChatMessage in GDPR user export
# ---------------------------------------------------------------------------


class TestP15123GdprExportMessagesAndDeterministicOffboardKey:
    @pytest.mark.asyncio
    async def test_export_user_data_includes_ai_chat_messages_and_offboard_uses_deterministic_key(self) -> None:
        async with _sqlite_session() as db:
            tenant = Tenant(name="GDPR Org", slug="gdpr-org", is_active=True)
            db.add(tenant)
            await db.commit()
            await db.refresh(tenant)

            user = User(
                tenant_id=tenant.id,
                name="Alice",
                username="alice_gdpr",
                email="alice@gdpr.local",
                hashed_password="h",
                is_active=True,
            )
            db.add(user)
            await db.commit()
            await db.refresh(user)

            chat_session = AIChatSession(tenant_id=tenant.id, user_id=user.id, title="Help", model="gpt-4o")
            db.add(chat_session)
            await db.commit()
            await db.refresh(chat_session)

            msg = AIChatMessage(
                tenant_id=tenant.id,
                session_id=chat_session.id,
                role="user",
                content="My personal question",
            )
            db.add(msg)
            await db.commit()

            svc = GDPRService(db)
            with patch("src.app.modules.tenants.gdpr_service.audit", AsyncMock()):
                bundle = await svc.export_user_data(user_id=user.id, tenant_id=tenant.id)

            assert len(bundle["ai_sessions"]) == 1
            assert len(bundle["ai_sessions"][0]["messages"]) == 1
            assert bundle["ai_sessions"][0]["messages"][0]["content"] == "My personal question"

            with (
                patch("src.app.modules.tenants.gdpr_service.audit", AsyncMock()),
                patch("src.app.modules.tenants.gdpr_service.invalidate_user_permissions_cache", AsyncMock()),
                patch("src.app.modules.tenants.service.TenantService._invalidate_tenant_cache", AsyncMock()),
                patch("src.app.modules.users.service.UserService.invalidate_sessions", AsyncMock()),
            ):
                await svc.offboard_tenant(tenant_id=tenant.id, actor_user_id=user.id, reason="closure")

            outbox_row = (
                await db.execute(select(OutboxEvent).where(OutboxEvent.event_name == "tenant.offboarded"))
            ).scalar_one()
            assert outbox_row.idempotency_key == f"tenant:offboard:{tenant.id}"
