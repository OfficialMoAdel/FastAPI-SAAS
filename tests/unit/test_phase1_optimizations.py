"""Behavioral verification suite for Phase 1 (P1.1 - P1.6) hardening & optimizations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.app.core.security.session_manager import SessionManager
from src.app.modules.ai.models import AIChatSession, AISettings
from src.app.modules.ai.providers import AIProvider, AIProviderError, ChatCompletionResponse
from src.app.modules.ai.schemas import ChatCompletionRequest, ChatSessionCreate
from src.app.modules.ai.service import ChatCompletionError, ChatCompletionService, ChatSessionService
from src.app.modules.auth.routers.sso import _get_clear_cookie_str, _resolve_redirect_uri
from src.app.modules.auth.schemas import SSOProvider
from src.app.modules.auth.services.mfa import MFAService
from src.app.modules.auth.services.passkey import PasskeyService
from src.app.modules.auth.services.sso import SSOService
from src.app.modules.billing.models import SubscriptionPlan
from src.app.modules.billing.schemas import SubscriptionPlanCreate
from src.app.modules.notifications.models import NotificationStatus
from src.app.modules.notifications.service import (
    NOTIFICATION_MAX_PENDING_AGE_HOURS,
    NotificationService,
    recover_stuck_notifications,
)
from src.app.modules.rbac.service import RoleService
from src.app.modules.storage.admin import _PROVIDER_CACHE, close_tenant_cached_providers
from src.app.modules.tiers.entitlement import resolve_entitlement
from src.app.shared.exceptions import ForbiddenError, ValidationError

# =============================================================================
# P1.1 — Billing Plans ($0 + tier_id), Entitlements & Checkout Tier Upgrade
# =============================================================================


class TestP11BillingAndEntitlements:
    def test_subscription_plan_allows_zero_dollar_free_plan_and_tier_id(self) -> None:
        plan = SubscriptionPlanCreate(
            name="Free",
            price_monthly_cents=0,
            price_yearly_cents=0,
            tier_id=1,
        )
        assert plan.price_monthly_cents == 0
        assert plan.price_yearly_cents == 0
        assert plan.tier_id == 1
        assert "tier_id" in SubscriptionPlan.__table__.c

    def test_entitlements_progress_monotonically_across_tiers(self) -> None:
        free = resolve_entitlement("free")
        basic = resolve_entitlement("basic")
        pro = resolve_entitlement("pro")
        ent = resolve_entitlement("enterprise")

        assert free.ai_max_sessions < basic.ai_max_sessions < pro.ai_max_sessions < ent.ai_max_sessions
        assert free.ai_monthly_tokens < basic.ai_monthly_tokens < pro.ai_monthly_tokens < ent.ai_monthly_tokens
        assert free.emails_per_hour < basic.emails_per_hour < pro.emails_per_hour < ent.emails_per_hour
        assert free.storage_quota_bytes < basic.storage_quota_bytes < pro.storage_quota_bytes < ent.storage_quota_bytes

    @pytest.mark.asyncio
    async def test_user_service_upgrade_to_tier_by_id_commits_and_invalidates(self) -> None:
        from src.app.modules.users.service import UserService

        db = AsyncMock()
        svc = UserService(db)
        svc.crud = MagicMock()
        svc.crud.update = AsyncMock()
        svc.invalidate_sessions = AsyncMock()

        with patch("src.app.modules.users.service.TierService") as mock_tier_cls:
            mock_tier_cls.return_value.get_tier_by_id = AsyncMock(return_value={"id": 3, "name": "pro"})
            upgraded = await svc.upgrade_to_tier(user_id=42, tier_id=3)

        assert upgraded == 3
        svc.crud.update.assert_awaited_once_with(db=db, object={"tier_id": 3}, id=42, commit=False)
        svc.invalidate_sessions.assert_awaited_once()


# =============================================================================
# P1.2 — AI Streaming Metering, Mid-Stream Fallback Guard & Model Widths
# =============================================================================


class _FakeProvider(AIProvider):
    def __init__(self, name: str, *, fail_after_chunks: int | None = None) -> None:
        self._name = name
        self._fail_after_chunks = fail_after_chunks
        self.stream_calls = 0

    @property
    def provider_name(self) -> str:
        return self._name

    async def generate_text(self, messages, model, temperature=0.7, max_tokens=None, system_prompt=None, **kwargs):
        return ChatCompletionResponse(
            content="fallback answer",
            model=model,
            finish_reason="stop",
            token_usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    def generate_text_stream(self, messages, model, temperature=0.7, max_tokens=None, system_prompt=None, **kwargs):
        async def _gen():
            self.stream_calls += 1
            if self._fail_after_chunks == 0:
                raise AIProviderError("primary down", "provider_down", self._name)
            yield "partial "
            if self._fail_after_chunks == 1:
                raise AIProviderError("mid-stream disconnect", "stream_broken", self._name)
            yield "answer"

        return _gen()

    async def embed_text(self, text, model, **kwargs):
        raise NotImplementedError

    async def list_models(self):
        return ["gpt-4o"]

    async def health_check(self):
        return True


class TestP12AiStreamingAndQuotas:
    def test_ai_model_columns_match_128_char_schema(self) -> None:
        assert AIChatSession.__table__.c.model.type.length == 128
        assert AISettings.__table__.c.model.type.length == 128

    @pytest.mark.asyncio
    async def test_mid_stream_failure_does_not_concatenate_fallback(self) -> None:
        primary = _FakeProvider("openai", fail_after_chunks=1)
        fallback = _FakeProvider("anthropic", fail_after_chunks=None)
        svc = ChatCompletionService(AsyncMock(), provider=primary, fallback_provider=fallback)
        prepared = SimpleNamespace(
            model="gpt-4o",
            temperature=0.5,
            max_tokens=200,
            system_prompt=None,
            history=[{"role": "user", "content": "hello"}],
            user_message_id=1,
        )

        received: list[str] = []
        with (
            patch("src.app.modules.ai.service.get_current_tenant", return_value=None),
            patch("src.app.core.utils.background_task.create_safe_task"),
            pytest.raises(ChatCompletionError, match="mid-stream disconnect"),
        ):
            async for chunk in svc.complete_stream(
                session_id=1,
                user_id=7,
                request=ChatCompletionRequest(message="hello"),
                prepared_turn=prepared,
            ):
                if chunk.get("content"):
                    received.append(chunk["content"])

        assert received == ["partial "]
        assert fallback.stream_calls == 0

    @pytest.mark.asyncio
    async def test_session_limit_honors_pro_entitlement(self) -> None:
        tenant = SimpleNamespace(id=uuid4())
        svc = ChatSessionService(AsyncMock())
        with (
            patch("src.app.modules.ai.service.get_current_tenant", return_value=tenant),
            patch("src.app.modules.ai.service.crud_chat_sessions") as mock_crud,
        ):
            mock_crud.count = AsyncMock(return_value=150)  # Above Free (100), below Pro (500)
            mock_crud.create = AsyncMock(return_value={"id": 99})
            mock_crud.get = AsyncMock(
                return_value={"id": 99, "tenant_id": tenant.id, "user_id": 1, "title": "t", "model": "gpt-4o"}
            )
            created = await svc.create_session(1, ChatSessionCreate(title="t", model="gpt-4o"), tier_name="pro")
        assert created["id"] == 99


# =============================================================================
# P1.3 — Auth, Session TTL, MFA Replay, Passkey Counter & SSO Hygiene
# =============================================================================


class TestP13AuthAndSessionHardening:
    def test_session_manager_uses_configured_auth_session_ttl(self) -> None:
        from src.app.core.config import settings

        mgr = SessionManager()
        assert mgr._session_ttl_seconds == settings.auth.AUTH_SESSION_TTL_SECONDS
        assert mgr._session_ttl_seconds == 86400 * 7

    @pytest.mark.asyncio
    async def test_disable_mfa_enables_replay_protection(self) -> None:
        svc = MFAService()
        fake_redis = MagicMock()
        mock_user = SimpleNamespace(model_dump=lambda: {"id": 1, "hashed_password": "h", "tenant_id": uuid4()})

        with (
            patch("src.app.modules.users.UserDirectory") as mock_dir,
            patch("src.app.core.security.verify_password", AsyncMock(return_value=True)),
            patch("src.app.modules.auth.services.mfa.crud_mfa_methods") as mock_crud,
            patch("src.app.modules.auth.services.mfa.get_redis", return_value=fake_redis),
            patch.object(svc, "verify_totp_token", AsyncMock(return_value={"valid": True})) as verify_spy,
            patch("src.app.modules.auth.services.mfa.audit", AsyncMock()),
        ):
            mock_dir.return_value.active = AsyncMock(return_value=mock_user)
            mock_crud.get = AsyncMock(return_value={"id": 5, "user_id": 1})
            mock_crud.delete = AsyncMock()
            await svc.disable_mfa(1, "pw", "123456", None, AsyncMock())

        assert verify_spy.await_args.kwargs["prevent_replay"] is True
        assert verify_spy.await_args.kwargs["redis_client"] is fake_redis

    @pytest.mark.asyncio
    async def test_passkey_rejects_counter_drop_from_positive_to_zero(self) -> None:
        svc = PasskeyService()
        cred = SimpleNamespace(id=1, user_id=7, counter=5)
        with (
            patch.object(svc, "_get_stored_auth_challenge", AsyncMock(return_value=b"chal")),
            patch.object(svc, "_find_credential_by_id", AsyncMock(return_value=cred)),
            patch.object(svc, "_verify_authentication_response", return_value=SimpleNamespace(new_sign_count=0)),
            patch.object(svc, "_update_credential_counter", AsyncMock()) as update_spy,
            pytest.raises(ValidationError, match="Invalid passkey assertion"),
        ):
            await svc.verify_authentication(
                db=AsyncMock(),
                redis=MagicMock(),
                credential={"rawId": "abc"},
                challenge_id="cid",
            )
        update_spy.assert_not_awaited()

    def test_sso_cookie_and_relative_redirect_resolution(self) -> None:
        from src.app.core.config import settings

        apple_clear = _get_clear_cookie_str(SSOProvider.APPLE.value)
        assert "SameSite=None" in apple_clear
        assert "Secure" in apple_clear

        with patch.object(settings.app, "FRONTEND_URL", "http://localhost:3000"):
            assert _resolve_redirect_uri("/auth/callback") == "http://localhost:3000/auth/callback"
            assert _resolve_redirect_uri(None) is None

    @pytest.mark.asyncio
    async def test_sso_create_user_normalizes_long_names_and_numeric_local_parts(self) -> None:
        svc = SSOService()
        user_info = SimpleNamespace(
            email="123456789012345678901234567890@corp.org",
            name="X" * 150,
        )
        captured: dict[str, object] = {}

        async def _fake_create(user, **_kwargs):
            captured["user"] = user
            return SimpleNamespace(id=55)

        with patch("src.app.modules.auth.services.sso.UserService") as mock_usr:
            mock_usr.return_value.create = AsyncMock(side_effect=_fake_create)
            mock_usr.return_value.crud.update = AsyncMock()
            await svc._create_sso_user(AsyncMock(), user_info)

        created_in = captured["user"]
        assert len(created_in.username) <= 30
        assert not created_in.username.isdigit()
        assert len(created_in.name) == 100


# =============================================================================
# P1.4 — RBAC Grant Ceiling & Atomic Session Invalidation
# =============================================================================


class TestP14RbacGrantCeiling:
    @pytest.mark.asyncio
    async def test_non_superuser_cannot_grant_permission_they_do_not_hold(self) -> None:
        tenant_id = uuid4()
        db = AsyncMock()
        db.begin_nested = MagicMock(return_value=AsyncMock())
        svc = RoleService(db=db, tenant_id=tenant_id)
        role = SimpleNamespace(id=10, is_system=False)
        perm = SimpleNamespace(id=20, slug="billing:manage")

        with (
            patch.object(svc, "get_role", AsyncMock(return_value=role)),
            patch("src.app.modules.rbac.service.crud_permissions.get_by_slug", AsyncMock(return_value=perm)),
            patch("src.app.modules.rbac.service.get_user_permissions", AsyncMock(return_value={"roles:manage"})),
            pytest.raises(ForbiddenError, match="billing:manage"),
        ):
            await svc.add_permission_to_role(10, "billing:manage", actor_user_id=7, actor_is_superuser=False)

    @pytest.mark.asyncio
    async def test_non_superuser_cannot_assign_role_with_higher_permissions(self) -> None:
        tenant_id = uuid4()
        db = AsyncMock()
        svc = RoleService(db=db, tenant_id=tenant_id)
        role = SimpleNamespace(id=10, is_system=False)

        with (
            patch.object(svc, "get_role", AsyncMock(return_value=role)),
            patch("src.app.modules.rbac.service.get_user_permissions", AsyncMock(return_value={"roles:assign"})),
            patch(
                "src.app.modules.rbac.service.crud_permissions.get_by_role",
                AsyncMock(return_value=[SimpleNamespace(slug="audit_logs:download")]),
            ),
            pytest.raises(ForbiddenError, match="do not hold"),
        ):
            await svc.assign_role_to_user(99, 10, actor_user_id=7, actor_is_superuser=False)


# =============================================================================
# P1.5 — Storage Admin Provider Eviction Cleanup
# =============================================================================


class TestP15StorageProviderEviction:
    @pytest.mark.asyncio
    async def test_close_tenant_cached_providers_closes_only_superseded_entries(self) -> None:
        t1 = uuid4()
        t2 = uuid4()
        old_ts = datetime(2026, 1, 1, tzinfo=UTC)
        new_ts = datetime(2026, 1, 2, tzinfo=UTC)
        old_p, new_p, other_p = AsyncMock(), AsyncMock(), AsyncMock()

        _PROVIDER_CACHE.clear()
        _PROVIDER_CACHE[(t1, old_ts)] = old_p
        _PROVIDER_CACHE[(t1, new_ts)] = new_p
        _PROVIDER_CACHE[(t2, old_ts)] = other_p
        try:
            closed = await close_tenant_cached_providers(t1, keep_updated_at=new_ts)
            assert closed == 1
            old_p.close.assert_awaited_once()
            new_p.close.assert_not_awaited()
            other_p.close.assert_not_awaited()
            assert (t1, old_ts) not in _PROVIDER_CACHE
            assert (t1, new_ts) in _PROVIDER_CACHE
            assert (t2, old_ts) in _PROVIDER_CACHE
        finally:
            _PROVIDER_CACHE.clear()


# =============================================================================
# P1.6 — Notification Outbox Recovery & Scrubbing on SENT
# =============================================================================


class TestP16NotificationOutboxRecovery:
    @pytest.mark.asyncio
    async def test_mark_sent_scrubs_persisted_body(self) -> None:
        notif = SimpleNamespace(status=NotificationStatus.PENDING, sent_at=None, body="<html>secret link</html>")
        db = AsyncMock()
        db.get = AsyncMock(return_value=notif)
        svc = NotificationService(db)
        await svc.mark_sent(uuid4())
        assert notif.status == NotificationStatus.SENT
        assert notif.body is None
        db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_recover_stuck_notifications_reenqueues_when_body_persisted(self) -> None:
        notif = SimpleNamespace(
            id=uuid4(),
            tenant_id=uuid4(),
            to_email="alice@corp.org",
            subject="Magic Link",
            body="<html>link</html>",
            status=NotificationStatus.PENDING,
            retry_count=0,
            created_at=datetime.now(UTC) - timedelta(hours=NOTIFICATION_MAX_PENDING_AGE_HOURS + 1),
        )
        db = AsyncMock()
        res = MagicMock()
        res.scalars.return_value.all.return_value = [notif]
        db.execute = AsyncMock(return_value=res)
        db_ctx = AsyncMock()
        db_ctx.__aenter__.return_value = db
        bypass = AsyncMock()
        bypass.__aenter__.return_value = db
        pool = MagicMock()
        pool.enqueue_job = AsyncMock()

        with (
            patch("src.app.core.db.database.get_db_context", return_value=db_ctx),
            patch("src.app.core.db.rls.bypass_rls", return_value=bypass),
            patch(
                "src.app.modules.notifications.service._notifications_jobs_live",
                AsyncMock(return_value={notif.id: False}),
            ),
            patch("src.app.core.utils.queue.pool", pool),
        ):
            recovered = await recover_stuck_notifications({})

        assert recovered == 1
        assert notif.status == NotificationStatus.PENDING
        assert notif.retry_count == 1
        pool.enqueue_job.assert_awaited_once()
        db.commit.assert_awaited_once()
