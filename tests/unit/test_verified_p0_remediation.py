"""Regression tests for Verified Code Review Remediation Plan — P0 tasks (P0-1 through P0-6)."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import jwt
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.app.core.db.database import Base
from src.app.core.security import jwt_service
from src.app.core.security.revocation import blacklist_token, blacklist_tokens
from src.app.core.security.verification import _check_db_fallback, get_tenantless_clean_epoch
from src.app.core.tenancy.lifecycle import bound_tenant, fabricate_job_tenant
from src.app.modules.api_keys.schemas import APIKeyCreate
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.audit_logs.models import AuditLog
from src.app.modules.auth.services.tokens import TokenIssuer
from src.app.modules.billing.models import BillingRecord
from src.app.modules.billing.webhook.handlers.refunds import handle_refund_updated
from src.app.modules.billing.webhook.locks import SubscriptionRef
from src.app.modules.tenants.gdpr_service import GDPRService, _redact_audit_details
from src.app.modules.tenants.membership_schemas import WorkspaceSwitchRequest
from src.app.modules.tenants.membership_service import TenantMembershipService
from src.app.modules.tenants.models import Tenant, TenantMembership
from src.app.modules.tenants.router import switch_my_workspace
from src.app.modules.users.directory import UserDirectory
from src.app.modules.users.models import User
from src.app.shared.exceptions import UnauthorizedError


async def _make_sqlite_session_factory() -> tuple[Any, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


# ---------------------------------------------------------------------------
# P0-1 (#53): API key creation survives SQLAlchemy rollback during warmup
# without raising MissingGreenlet on expired ORM attributes.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_1_create_api_key_survives_real_rollback_without_missing_greenlet() -> None:
    engine, maker = await _make_sqlite_session_factory()
    try:
        async with maker() as session:
            tenant = Tenant(name="Key Org", slug="key-org", is_active=True)
            session.add(tenant)
            await session.commit()
            await session.refresh(tenant)

            owner = User(
                name="Key Owner",
                username="key_owner",
                email="owner@key-org.local",
                hashed_password="pw",
                tenant_id=tenant.id,
                is_active=True,
            )
            session.add(owner)
            await session.commit()
            await session.refresh(owner)

            svc = APIKeyService(session)
            real_execute = session.execute
            call_count = 0

            async def _fail_warmup_tier_select(stmt: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal call_count
                call_count += 1
                stmt_sql = str(stmt)
                if "tier" in stmt_sql.lower() and "users" in stmt_sql.lower():
                    raise OperationalError("SELECT tier", {}, Exception("transient db hiccup"))
                return await real_execute(stmt, *args, **kwargs)

            audit_spy = AsyncMock()
            fake_redis = MagicMock()
            with (
                patch.object(session, "execute", side_effect=_fail_warmup_tier_select),
                patch("src.app.core.events.enqueue_outbox_event", AsyncMock()),
                patch("src.app.modules.api_keys.service.audit", audit_spy),
                patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
                patch("src.app.core.cache.client.cache_client.set", AsyncMock()),
            ):
                created = await svc.create_api_key(
                    user_id=owner.id,
                    tenant_id=tenant.id,
                    api_key_data=APIKeyCreate(name="prod-key", scopes=["read"]),
                )

            assert created.id is not None
            assert created.name == "prod-key"
            assert len(created.key) >= 32
            assert created.key_prefix == created.key[:8]
            assert created.created_at is not None
            assert call_count >= 1
            audit_spy.assert_awaited_once()
            assert audit_spy.await_args.kwargs["entity_id"] == created.id
            assert audit_spy.await_args.kwargs["details"]["key_name"] == "prod-key"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P0-2 (#54): Partial & multi-refund reconciliation against unattributed deltas
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_2_refund_updated_reconciles_partial_and_multi_refund_deltas_accurately() -> None:
    engine, maker = await _make_sqlite_session_factory()
    try:
        async with maker() as session:
            tenant = Tenant(name="Billing Org", slug="billing-org", is_active=True)
            session.add(tenant)
            await session.commit()
            await session.refresh(tenant)

            # Scenario A: Earlier distinct unattributed delta (-500) + later refund.updated for 1000
            # -> preserve earlier -500 delta untouched and insert attributed -1000 row (net -1500).
            partial_delta = BillingRecord(
                tenant_id=tenant.id,
                user_id=None,
                user_subscription_id=None,
                stripe_payment_intent_id="pi_partial",
                stripe_invoice_id=None,
                stripe_refund_id=None,
                amount_cents=-500,
                currency="usd",
                status="refunded",
                description="Delta refund for ch_partial",
            )
            # Scenario B: Cumulative delta (-1000) covering two refunds: re_a (600) + re_b (400),
            # followed by a third refund re_c (250) -> net -1250 across 3 attributed rows, 0 deltas.
            multi_delta = BillingRecord(
                tenant_id=tenant.id,
                user_id=None,
                user_subscription_id=None,
                stripe_payment_intent_id="pi_multi",
                stripe_invoice_id=None,
                stripe_refund_id=None,
                amount_cents=-1000,
                currency="usd",
                status="refunded",
                description="Cumulative delta refund for ch_multi",
            )
            session.add_all([partial_delta, multi_delta])
            await session.commit()

            @asynccontextmanager
            async def _tenant_ctx(tid: Any):
                with bound_tenant(fabricate_job_tenant(tid)):
                    yield session

            sub_ref = SubscriptionRef(tenant_id=tenant.id, user_id=None, subscription_id=None)

            def _refund_event(refund_id: str, pi_id: str, amount: int) -> Any:
                return {
                    "id": f"evt_{refund_id}",
                    "type": "refund.updated",
                    "data": {
                        "object": {
                            "id": refund_id,
                            "status": "succeeded",
                            "amount": amount,
                            "currency": "usd",
                            "payment_intent": pi_id,
                            "charge": f"ch_{pi_id}",
                        }
                    },
                }

            with (
                patch(
                    "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
                    AsyncMock(return_value=(sub_ref, tenant.id)),
                ),
                patch("src.app.modules.billing.webhook.job_tenant_context", _tenant_ctx),
            ):
                # Scenario A: 0 < delta < amount preserves earlier unattributed delta and inserts -1000 row
                await handle_refund_updated(_refund_event("re_partial_1", "pi_partial", 1000))
                rows_a = list(
                    (
                        await session.execute(
                            select(BillingRecord)
                            .where(BillingRecord.stripe_payment_intent_id == "pi_partial")
                            .order_by(BillingRecord.id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(rows_a) == 2
                assert sum(r.amount_cents for r in rows_a) == -1500
                assert rows_a[0].stripe_refund_id is None
                assert rows_a[0].amount_cents == -500
                assert rows_a[1].stripe_refund_id == "re_partial_1"
                assert rows_a[1].amount_cents == -1000

                # Scenario B
                await handle_refund_updated(_refund_event("re_multi_a", "pi_multi", 600))
                await handle_refund_updated(_refund_event("re_multi_b", "pi_multi", 400))
                await handle_refund_updated(_refund_event("re_multi_c", "pi_multi", 250))

                rows_b = list(
                    (
                        await session.execute(
                            select(BillingRecord)
                            .where(BillingRecord.stripe_payment_intent_id == "pi_multi")
                            .order_by(BillingRecord.id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                assert sum(r.amount_cents for r in rows_b) == -1250
                assert {r.stripe_refund_id: r.amount_cents for r in rows_b} == {
                    "re_multi_a": -600,
                    "re_multi_b": -400,
                    "re_multi_c": -250,
                }
                assert all(r.stripe_refund_id is not None for r in rows_b)
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P0-3 (#50): UserDirectory.member() defaults exclude_revoked_membership=True
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_3_user_directory_member_excludes_revoked_by_default() -> None:
    mock_db = MagicMock()
    directory = UserDirectory(mock_db)

    with patch(
        "src.app.modules.users.directory.crud_users.get_user_with_tier_eager",
        AsyncMock(return_value=None),
    ) as mock_get:
        await directory.member(id=77)
        assert mock_get.await_args.kwargs["exclude_revoked_membership"] is True

    with patch(
        "src.app.modules.users.directory.crud_users.get_user_with_tier_eager",
        AsyncMock(return_value=None),
    ) as mock_get_opt_out:
        await directory.member(id=77, exclude_revoked_membership=False)
        assert mock_get_opt_out.await_args.kwargs["exclude_revoked_membership"] is False


# ---------------------------------------------------------------------------
# P0-4 (#35 & #40): Tenant-less clean cache epoch fences singleflight write-back
# and revocation re-evicts AFTER DB commit & Redis write.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_4_tenantless_clean_cache_epoch_blocks_stale_singleflight_writeback() -> None:
    custom_fallback_cache: dict[str, bool] = {}
    custom_clean_cache: dict[str, bool] = {}
    custom_in_flight: dict[str, asyncio.Task[bool]] = {}
    custom_lock = asyncio.Lock()

    jti = "race-jti-p0-4"
    token = jwt.encode(
        {"sub": "root", "jti": jti, "exp": int(time.time()) + 300},
        "unused-secret-key-at-least-32-bytes",
        algorithm="HS256",
    )

    db_read_started = asyncio.Event()
    allow_db_read_finish = asyncio.Event()

    async def _slow_exists(_session: Any, **_kwargs: Any) -> bool:
        db_read_started.set()
        await allow_db_read_finish.wait()
        return False

    fake_crud = MagicMock()
    fake_crud.exists = AsyncMock(side_effect=_slow_exists)

    @asynccontextmanager
    async def _fake_session_cm():
        yield AsyncMock()

    @asynccontextmanager
    async def _fake_bypass(_session: Any, **_kwargs: Any):
        yield

    epoch_start = get_tenantless_clean_epoch()
    with (
        patch.object(jwt_service, "_db_fallback_cache", custom_fallback_cache),
        patch.object(jwt_service, "_db_fallback_tenantless_clean_cache", custom_clean_cache),
        patch.object(jwt_service, "_in_flight_db_checks", custom_in_flight),
        patch.object(jwt_service, "_db_fallback_lock", custom_lock),
        patch.object(jwt_service, "crud_token_blacklist", fake_crud),
        patch.object(jwt_service, "add_token_to_blacklist", AsyncMock()),
        patch.object(jwt_service, "add_tokens_to_blacklist", AsyncMock()),
        patch.object(jwt_service, "_resolve_tenant_id_for_token", AsyncMock(return_value=None)),
        patch("src.app.core.db.database.local_session", _fake_session_cm),
        patch("src.app.core.db.rls.bypass_rls", _fake_bypass),
    ):
        verify_task = asyncio.create_task(_check_db_fallback(jti=jti, token=token, tenant_id=None))
        await db_read_started.wait()

        # Revocation commits while _check_db_fallback is mid-flight.
        await blacklist_token(
            token=token,
            db=AsyncMock(),
            payload={"sub": "root", "jti": jti, "exp": int(time.time()) + 300},
        )
        assert get_tenantless_clean_epoch() > epoch_start

        # Now let the stale in-flight DB lookup finish (returning False).
        allow_db_read_finish.set()
        assert await verify_task is False

        # Stale negative memoization MUST NOT have been written back!
        assert jti not in custom_clean_cache
        assert token not in custom_clean_cache

        # Also verify blacklist_tokens re-evicts AFTER Redis write (in finally).
        custom_clean_cache[jti] = True
        epoch_before_batch = get_tenantless_clean_epoch()

        async def _inject_mid_write(_items: Any) -> None:
            # Simulate a concurrent reader repopulating during add_many_fn.
            custom_clean_cache[jti] = True

        with patch.object(jwt_service, "add_tokens_to_blacklist", AsyncMock(side_effect=_inject_mid_write)):
            await blacklist_tokens(
                access_token=token,
                refresh_token=None,
                db=AsyncMock(),
                access_payload={"sub": "root", "jti": jti, "exp": int(time.time()) + 300},
            )
        assert jti not in custom_clean_cache
        assert get_tenantless_clean_epoch() >= epoch_before_batch + 2


# ---------------------------------------------------------------------------
# P0-5 (#51 & #47): GDPR audit scrub protects unrelated tenants' homonymous
# usernames while scrubbing embedded username mentions in participating tenants.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_5_gdpr_scrub_protects_unrelated_tenant_username_and_redacts_embedded_mentions() -> None:
    # Pure helper check: word-boundary matching redacts "bob" inside sentences without mangling "kabob".
    redacted, changed = _redact_audit_details(
        {"note": "invited bob to workspace", "food": "kabob", "exact": "Bob"},
        known_pii=frozenset({"bob"}),
        redact_all_pii_keys=False,
    )
    assert changed is True
    assert redacted["note"] == "invited [REDACTED] to workspace"
    assert redacted["exact"] == "[REDACTED]"
    assert redacted["food"] == "kabob"

    engine, maker = await _make_sqlite_session_factory()
    try:
        async with maker() as session:
            t_home = Tenant(name="Home Org", slug="p05-home", is_active=True)
            t_member = Tenant(name="Member Org", slug="p05-member", is_active=True)
            t_unrelated = Tenant(name="Unrelated Org", slug="p05-unrelated", is_active=True)
            session.add_all([t_home, t_member, t_unrelated])
            await session.commit()
            for t in (t_home, t_member, t_unrelated):
                await session.refresh(t)

            erased_user = User(
                name="Bob Home",
                username="bob",
                email="bob@home.local",
                hashed_password="pw",
                tenant_id=t_home.id,
                is_active=True,
            )
            unrelated_bob = User(
                name="Bob Unrelated",
                username="bob",
                email="bob@unrelated.local",
                hashed_password="pw",
                tenant_id=t_unrelated.id,
                is_active=True,
            )
            admin_member = User(
                name="Admin Member",
                username="admin_m",
                email="admin@member.local",
                hashed_password="pw",
                tenant_id=t_member.id,
                is_active=True,
            )
            admin_unrelated = User(
                name="Admin Unrelated",
                username="admin_u",
                email="admin@unrelated.local",
                hashed_password="pw",
                tenant_id=t_unrelated.id,
                is_active=True,
            )
            session.add_all([erased_user, unrelated_bob, admin_member, admin_unrelated])
            await session.flush()

            session.add(TenantMembership(tenant_id=t_member.id, user_id=erased_user.id, status="active"))

            # Embedded username mention in participating workspace -> MUST be scrubbed.
            log_member_embedded = AuditLog(
                tenant_id=t_member.id,
                user_id=admin_member.id,
                action="workspace.invite",
                entity_type="invite",
                entity_id="inv-1",
                ip_address=None,
                user_agent=None,
                details={"message": "invited bob to workspace", "safe": "kabob"},
            )
            # Homonymous username in unrelated tenant -> MUST remain completely untouched!
            log_unrelated_bob = AuditLog(
                tenant_id=t_unrelated.id,
                user_id=admin_unrelated.id,
                action="workspace.invite",
                entity_type="invite",
                entity_id="inv-2",
                ip_address=None,
                user_agent=None,
                details={"target_username": "bob", "message": "invited bob to unrelated org"},
            )
            # Global email match in unrelated tenant -> still scrubbed (email is globally unique).
            log_unrelated_email = AuditLog(
                tenant_id=t_unrelated.id,
                user_id=admin_unrelated.id,
                action="webhook.alert",
                entity_type="webhook",
                entity_id="wh-1",
                ip_address=None,
                user_agent=None,
                details={"note": "contacted bob@home.local"},
            )
            session.add_all([log_member_embedded, log_unrelated_bob, log_unrelated_email])
            await session.commit()

            svc = GDPRService(session)
            with patch.object(svc, "_post_anonymize_side_effects", AsyncMock()):
                await svc.anonymize_user(
                    user_id=erased_user.id,
                    tenant_id=t_home.id,
                    actor_user_id=erased_user.id,
                )

            ref_member = (
                await session.execute(select(AuditLog).where(AuditLog.id == log_member_embedded.id))
            ).scalar_one()
            ref_unrelated = (
                await session.execute(select(AuditLog).where(AuditLog.id == log_unrelated_bob.id))
            ).scalar_one()
            ref_email = (
                await session.execute(select(AuditLog).where(AuditLog.id == log_unrelated_email.id))
            ).scalar_one()

            assert ref_member.details == {"message": "invited [REDACTED] to workspace", "safe": "kabob"}
            assert ref_unrelated.details == {
                "target_username": "bob",
                "message": "invited bob to unrelated org",
            }
            assert ref_email.details == {"note": "contacted [REDACTED]"}
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P0-6 (#52 & #49): absolute_exp stamped at login, decoded fallback in router,
# propagated & clamped in switch_workspace, rejected once expired.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_6_absolute_exp_propagated_clamped_and_enforced_across_workspace_switch() -> None:
    # 1. Initial login token pair stamps identical absolute_exp on access and refresh tokens.
    access_token, refresh_token = await TokenIssuer.create_token_pair({"sub": "alice"})
    access_claims = jwt.decode(access_token, options={"verify_signature": False})
    refresh_claims = jwt.decode(refresh_token, options={"verify_signature": False})
    assert "absolute_exp" in access_claims
    assert access_claims["absolute_exp"] == refresh_claims["absolute_exp"]

    # 2. switch_my_workspace falls back to extract_jwt_claims_to_state when request.state has no cache.
    target_tid = uuid4()
    fake_request = SimpleNamespace(state=SimpleNamespace(), headers={"Authorization": f"Bearer {access_token}"})
    fake_ctx = SimpleNamespace(user_id=42)
    fake_memberships = MagicMock()
    fake_memberships.switch_workspace = AsyncMock(return_value={"ok": True})

    with (
        patch("src.app.core.security.jwt_utils.get_cached_jwt_payload", return_value=None),
        patch(
            "src.app.core.security.jwt_utils.extract_jwt_claims_to_state",
            AsyncMock(return_value=access_claims),
        ) as extract_spy,
    ):
        await switch_my_workspace(
            body=WorkspaceSwitchRequest(tenant_id=target_tid),
            request=fake_request,  # type: ignore[arg-type]
            ctx=fake_ctx,  # type: ignore[arg-type]
            memberships=fake_memberships,
        )
    extract_spy.assert_awaited_once_with(fake_request)
    fake_memberships.switch_workspace.assert_awaited_once_with(
        user_id=42,
        target_tenant_id=target_tid,
        auth_time=float(access_claims["auth_time"]),
        session_id=access_claims["sid"],
        absolute_exp=float(access_claims["absolute_exp"]),
    )

    # 3. switch_workspace rejects already-expired absolute_exp and clamps exp when near ceiling.
    engine, maker = await _make_sqlite_session_factory()
    try:
        async with maker() as session:
            t_home = Tenant(name="Switch Home", slug="sw-home", is_active=True)
            t_target = Tenant(name="Switch Target", slug="sw-target", is_active=True)
            session.add_all([t_home, t_target])
            await session.commit()
            await session.refresh(t_home)
            await session.refresh(t_target)

            user = User(
                name="Alice",
                username="alice_switch",
                email="alice.switch@example.com",
                hashed_password="pw",
                tenant_id=t_home.id,
                is_active=True,
            )
            session.add(user)
            await session.flush()
            session.add(TenantMembership(tenant_id=t_target.id, user_id=user.id, status="active"))
            await session.commit()

            svc = TenantMembershipService(session)

            # Expired absolute_exp -> UnauthorizedError before minting a token.
            with pytest.raises(UnauthorizedError, match="maximum duration"):
                await svc.switch_workspace(
                    user_id=user.id,
                    target_tenant_id=t_target.id,
                    auth_time=time.time() - 3600,
                    session_id="sid-expired",
                    absolute_exp=time.time() - 10,
                )

            # Near-expiry absolute_exp (120s left) -> carried in JWT & clamps expires_in <= 120.
            tight_ceiling = (datetime.now(UTC) + timedelta(seconds=120)).timestamp()
            with patch("src.app.modules.tenants.membership_service.audit", AsyncMock()):
                switched = await svc.switch_workspace(
                    user_id=user.id,
                    target_tenant_id=t_target.id,
                    auth_time=time.time() - 60,
                    session_id="sid-clamped",
                    absolute_exp=tight_ceiling,
                )
            switched_claims = jwt.decode(switched["access_token"], options={"verify_signature": False})
            assert switched_claims["sid"] == "sid-clamped"
            assert switched_claims["absolute_exp"] == tight_ceiling
            assert 1 <= switched["expires_in"] <= 120
            assert switched_claims["exp"] <= int(tight_ceiling) + 1
    finally:
        await engine.dispose()
