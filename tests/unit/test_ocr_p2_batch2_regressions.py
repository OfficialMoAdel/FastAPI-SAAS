"""Regression tests for OCR Audit Wave P2 Batch 2 (Reliability, GDPR, API Contracts & Audit)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.cache.warmer import warm_tenant_cache
from src.app.core.db.tenant_crud import TenantAwareCRUD
from src.app.core.resilience import registry as reg_mod
from src.app.core.tenancy.resolver import is_valid_slug, normalize_slug, resolve_tenant_by_slug
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.core.utils.circuit_breaker import CircuitBreaker, CircuitState
from src.app.core.utils.lua_manager import LuaScriptManager
from src.app.lifecycle import _dispose_engine
from src.app.modules.ai.models import AIChatMessage, AIChatSession
from src.app.modules.audit_logs.trail import _coerce_user_id
from src.app.modules.feature_flags.schemas import FeatureFlagCreate
from src.app.modules.feature_flags.service import FeatureFlagService
from src.app.modules.notifications.models import NotificationStatus
from src.app.modules.notifications.sender import mark_notification_sent
from src.app.modules.tenants import gdpr_service as gdpr_mod
from src.app.modules.tenants.gdpr_schemas import GDPRUserExportResponse
from src.app.modules.tenants.gdpr_service import GDPRService
from src.app.modules.tenants.invitations_service import (
    TenantInvitationService,
    _invitation_status,
)
from src.app.modules.tenants.models import Tenant
from src.app.modules.tenants.schemas import TenantInvitationCreate
from src.app.modules.tiers.entitlement import resolve_path_limit
from src.app.modules.users.models import User
from src.app.modules.users.schemas import UserUpdate
from src.app.modules.users.service import UserService
from src.app.modules.webhooks.delivery import _defer_for_open_circuit
from src.app.shared.exceptions import DuplicateError

# ---------------------------------------------------------------------------
# P2 (R1-38): CircuitBreaker separates monotonic recovery clock from wall-clock last_failure_time
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_38_circuit_breaker_exposes_wall_clock_and_monotonic_recovery() -> None:
    cb = CircuitBreaker(name="r1_38_test", failure_threshold=1, recovery_timeout=60.0)
    before_wall = time.time()
    await cb.record_failure(RuntimeError("boom"))
    after_wall = time.time()

    assert cb.state == CircuitState.OPEN
    assert before_wall - 1.0 <= cb.last_failure_time <= after_wall + 1.0
    assert 0.0 < cb.recovery_remaining_seconds() <= 60.0

    cb.reset()
    assert cb.last_failure_time == 0.0
    assert cb.recovery_remaining_seconds() == 0.0


# ---------------------------------------------------------------------------
# P2 (R1-47): Registry.reset broadcasts even when breaker is absent locally
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_47_registry_reset_broadcasts_when_breaker_not_local() -> None:
    reg = reg_mod.get_registry()
    with patch.object(reg_mod._circuit_breaker_reset_channel, "publish", new=AsyncMock()) as pub:
        found = await reg.reset("remote_only_breaker_xyz", broadcast=True)
    assert found is False
    pub.assert_awaited_once_with("remote_only_breaker_xyz")


# ---------------------------------------------------------------------------
# P2 (R1-40): _dispose_engine catches arbitrary Exception per engine so second still disposes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_40_dispose_engine_continues_to_audit_engine_on_unexpected_exception() -> None:
    import src.app.core.db.database as db_mod

    orig_main, orig_audit = db_mod._async_engine, db_mod._audit_engine
    main_eng = MagicMock(dispose=AsyncMock(side_effect=ValueError("unexpected driver error")))
    audit_eng = MagicMock(dispose=AsyncMock())
    db_mod._async_engine = main_eng
    db_mod._audit_engine = audit_eng
    try:
        await _dispose_engine()
        main_eng.dispose.assert_awaited_once()
        audit_eng.dispose.assert_awaited_once()
        assert db_mod._async_engine is None
        assert db_mod._audit_engine is None
    finally:
        db_mod._async_engine = orig_main
        db_mod._audit_engine = orig_audit


# ---------------------------------------------------------------------------
# P2 (R1-62): session_refresh_in_place preserves original created_at
# ---------------------------------------------------------------------------


def test_r1_62_session_refresh_lua_preserves_created_at() -> None:
    src = LuaScriptManager.BUILTIN_SCRIPTS["session_refresh_in_place"]
    assert "HGET" in src
    assert "created_at" in src
    assert "cjson.decode" in src
    assert "cjson.encode" in src
    assert '{"missing", "0"}' in src


# ---------------------------------------------------------------------------
# P2 (R1-76 + R1-33): Webhook deferral reads WEBHOOK_HTTP_TIMEOUT_SECONDS & waits 5-15s
# ---------------------------------------------------------------------------


def test_r1_76_and_r1_33_webhook_deferral_uses_http_timeout_and_half_open_wait() -> None:
    delivery = SimpleNamespace(next_retry_at=None, response_body=None)
    breaker = SimpleNamespace(state=CircuitState.OPEN, recovery_remaining_seconds=lambda: 0.0)

    with (
        patch("src.app.modules.webhooks.delivery.settings.webhooks.WEBHOOK_HTTP_TIMEOUT_SECONDS", 24.0),
        patch("src.app.modules.webhooks.delivery.jittered_delay", side_effect=lambda x: x),
    ):
        delay = _defer_for_open_circuit(delivery, breaker, uuid4())  # type: ignore[arg-type]

    assert delay == 12  # min(15, max(5, 24.0 / 2.0))
    assert "half-open" in (delivery.response_body or "").lower()


# ---------------------------------------------------------------------------
# P2 (R0-24 + R1-66 + R1-67): GDPR export newest AI messages & truncation flags
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_66_and_r1_67_gdpr_export_returns_newest_messages_and_truncation_flags(
    db_session: AsyncSession,
) -> None:
    tenant = Tenant(name="Export Org", slug=f"exp-{uuid4().hex[:8]}", is_active=True)
    db_session.add(tenant)
    await db_session.flush()

    user = User(
        name="Exporter",
        username=f"exp_{uuid4().hex[:6]}",
        email=f"exp_{uuid4().hex[:6]}@export.invalid",
        hashed_password="x",
        tenant_id=tenant.id,
        is_active=True,
    )
    db_session.add(user)
    await db_session.flush()

    sess = AIChatSession(tenant_id=tenant.id, user_id=user.id, title="Long Chat", model="gemma3")
    db_session.add(sess)
    await db_session.flush()

    base_t = datetime.now(UTC) - timedelta(minutes=10)
    for i in range(4):
        db_session.add(
            AIChatMessage(
                tenant_id=tenant.id,
                session_id=sess.id,
                role="user",
                content=f"msg-{i}",
                created_at=base_t + timedelta(minutes=i),
            )
        )
    await db_session.commit()

    svc = GDPRService(db_session)
    with (
        patch.object(gdpr_mod, "_USER_EXPORT_MESSAGES_LIMIT", 2),
        patch("src.app.modules.tenants.gdpr_service.audit", AsyncMock()),
    ):
        bundle = await svc.export_user_data(user_id=user.id, tenant_id=tenant.id)

    validated = GDPRUserExportResponse(**bundle)
    assert validated.truncation["ai_messages"] is True
    assert validated.truncation["ai_sessions"] is False
    exported_contents = [m["content"] for m in validated.ai_sessions[0]["messages"]]
    # Must be the 2 NEWEST messages in chronological order
    assert exported_contents == ["msg-2", "msg-3"]


# ---------------------------------------------------------------------------
# P2 (R1-69 + R1-70): Invitation status preserves expired history; narrow IntegrityError; single rollback
# ---------------------------------------------------------------------------


def test_r1_69_auto_closed_expired_invitation_reports_expired_not_revoked() -> None:
    now = datetime.now(UTC)
    auto_closed = SimpleNamespace(
        accepted_at=None,
        expires_at=now - timedelta(hours=2),
        revoked_at=now - timedelta(hours=1),  # closed AFTER expiry
    )
    manually_revoked = SimpleNamespace(
        accepted_at=None,
        expires_at=now + timedelta(hours=2),
        revoked_at=now - timedelta(minutes=5),  # revoked BEFORE expiry
    )
    assert _invitation_status(auto_closed, now=now) == "expired"  # type: ignore[arg-type]
    assert _invitation_status(manually_revoked, now=now) == "revoked"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_r1_70_non_duplicate_integrity_error_propagates_with_single_rollback() -> None:
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("FOREIGN KEY constraint failed")))
    db.rollback = AsyncMock()

    svc = TenantInvitationService(db)
    none_res = MagicMock()
    none_res.scalar_one_or_none.return_value = None

    with (
        patch("src.app.modules.tenants.invitations_service.execute_scoped", AsyncMock(return_value=none_res)),
        patch("src.app.modules.tenants.invitations_service.request_notification", AsyncMock()),
        pytest.raises(IntegrityError),
    ):
        await svc.create_invitation(
            tenant_id=uuid4(),
            tenant_name="Acme",
            inviter_user_id=1,
            inviter_is_superuser=True,
            data=TenantInvitationCreate(email="bob@acme.org"),
        )

    db.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# P2 (R1-57): resolve_path_limit falls back to DB on malformed cached entries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_57_resolve_path_limit_falls_back_to_db_on_corrupt_cache() -> None:
    db_row = SimpleNamespace(limit=25, period=60)
    db_res = MagicMock()
    db_res.scalar_one_or_none.return_value = db_row
    db = AsyncMock()
    db.execute = AsyncMock(return_value=db_res)

    fake_cache = MagicMock()
    fake_cache.client = MagicMock()
    fake_cache.get_json = AsyncMock(return_value={"data": [{"path": "/webhooks/test", "limit": "bad", "period": 60}]})

    with patch("src.app.core.cache.client.cache_client", fake_cache):
        limit, period = await resolve_path_limit(db, tier_id=2, path="/webhooks/test")

    assert (limit, period) == (25, 60)
    db.execute.assert_awaited_once()


# ---------------------------------------------------------------------------
# P2 (R1-25): FeatureFlagService.create_flag only converts unique-key IntegrityError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_25_create_flag_re_raises_non_unique_integrity_error() -> None:
    db = AsyncMock()
    svc = FeatureFlagService(db)
    data = FeatureFlagCreate(key="flag_x", default_value=True, value_type="boolean")

    with (
        patch.object(
            svc,
            "create",
            AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("NOT NULL constraint failed: value_type"))),
        ),
        pytest.raises(IntegrityError),
    ):
        await svc.create_flag(data)

    with (
        patch.object(
            svc,
            "create",
            AsyncMock(
                side_effect=IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed: feature_flags.key"))
            ),
        ),
        pytest.raises(DuplicateError),
    ):
        await svc.create_flag(data)


# ---------------------------------------------------------------------------
# P2 (R1-73): UserService.update_user IntegrityError uses DuplicateError("credentials", message=...)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_73_update_user_integrity_error_raises_clean_duplicate_message() -> None:
    db = AsyncMock()
    svc = UserService(db)
    tid = uuid4()
    existing = {
        "id": 10,
        "username": "old",
        "email": "old@example.com",
        "tenant_id": tid,
        "token_version": 1,
    }
    actor = SimpleNamespace(username="old", is_superuser=False)
    with (
        patch("src.app.modules.users.service.require_tenant_match"),
        patch.object(svc, "get_user_for_management", AsyncMock(return_value=existing)),
        patch.object(svc, "_email_taken", AsyncMock(return_value=False)),
        patch.object(svc.crud, "update", AsyncMock(side_effect=IntegrityError("UPD", {}, Exception("dup")))),
        pytest.raises(DuplicateError) as exc_info,
    ):
        await svc.update(username="old", values=UserUpdate(email="new@example.com"), current_user=actor)  # type: ignore[arg-type]

    assert exc_info.value.field == "credentials"
    assert exc_info.value.message == "A user with this email or username already exists."


# ---------------------------------------------------------------------------
# P2 (R1-02 + R1-12 + R1-21): TenantCRUD UUID validation, non-str slug guard, warmer ORDER BY
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_02_r1_12_r1_21_tenancy_and_warmer_guards() -> None:
    # R1-02: Non-UUID tenant_id rejected before model_copy
    crud = TenantAwareCRUD(User, scope=ExplicitTenant(tenant_id=12345, reason="test"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Invalid tenant_id"):
        crud._resolve_write_tenant("create")

    # R1-12: Non-str slugs return "" / False / None cleanly instead of AttributeError
    assert normalize_slug(None) == ""
    assert normalize_slug(123) == ""
    assert is_valid_slug(None) is False
    assert is_valid_slug(123) is False
    assert await resolve_tenant_by_slug(None) is None  # type: ignore[arg-type]

    # R1-21: warm_tenant_cache issues deterministic ORDER BY tenant_model.id
    captured_stmts: list[Any] = []
    session = AsyncMock()

    async def _exec(stmt: Any) -> MagicMock:
        captured_stmts.append(stmt)
        res = MagicMock()
        res.scalars.return_value.all.return_value = []
        return res

    session.execute = AsyncMock(side_effect=_exec)
    fake_redis = MagicMock()
    pipe = MagicMock()
    pipe.__aenter__ = AsyncMock(return_value=pipe)
    pipe.__aexit__ = AsyncMock(return_value=False)
    pipe.execute = AsyncMock(return_value=[])
    fake_redis.pipeline = MagicMock(return_value=pipe)

    with (
        patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
        patch("src.app.core.cache.warmer.require_tenant_model", return_value=Tenant),
    ):
        await warm_tenant_cache(session)

    assert "ORDER BY tenants.id" in str(captured_stmts[0])


# ---------------------------------------------------------------------------
# P2 (R0-06 + EX-4): Notification error clearing & hardened _coerce_user_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_06_mark_notification_sent_clears_stale_error_fields() -> None:
    notif = SimpleNamespace(
        status=NotificationStatus.PENDING,
        sent_at=None,
        body="<p>secret</p>",
        error_message="Enqueue error: timeout",
        error_kind="enqueue_error",
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=notif)
    await mark_notification_sent(db, uuid4())

    assert notif.status == NotificationStatus.SENT
    assert notif.body is None
    assert notif.error_message is None
    assert notif.error_kind is None


def test_ex_4_coerce_user_id_never_leaks_none_string_bool_or_repr() -> None:
    uid = uuid4()
    assert _coerce_user_id(42) == "42"
    assert _coerce_user_id(" 99 ") == "99"
    assert _coerce_user_id("   ") is None
    assert _coerce_user_id(uid) == str(uid)
    assert _coerce_user_id({"id": 7}) == "7"
    assert _coerce_user_id({"id": None}) is None
    assert _coerce_user_id(SimpleNamespace(id=None)) is None
    assert _coerce_user_id(True) is None
    assert _coerce_user_id(False) is None
    assert _coerce_user_id(object()) is None
