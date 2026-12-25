"""Regression tests for P1 Batch 3 (14.1, 14.2, 14.3, 5.3, 5.1)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.core.db.database import Base
from src.app.core.db.token_blacklist import TokenBlacklist
from src.app.core.security.revocation import blacklist_tokens
from src.app.core.security.session_manager import SessionManager
from src.app.core.security.tokens import hash_token
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.core.utils.lua_manager import LuaScriptManager
from src.app.modules.auth.models import PasswordResetToken
from src.app.modules.auth.services.email_verification import EmailVerificationService
from src.app.modules.auth.services.magic_link import MagicLinkService
from src.app.modules.auth.services.passwords import PasswordLifecycleService
from src.app.modules.auth.services.step_up import (
    issue_step_up_for_user,
    issue_step_up_token,
    verify_step_up_token,
)
from src.app.modules.tenants.models import Tenant
from src.app.modules.users.models import User
from src.app.shared.exceptions import UnauthorizedError
from tests.helpers.auth import override_test_principal

# ---------------------------------------------------------------------------
# 14.1: Atomic in-place session refresh (no delete-then-recreate 401 window)
# ---------------------------------------------------------------------------


class TestP13141AtomicSessionRefresh:
    def test_session_refresh_in_place_lua_script_registered_without_hdel(self) -> None:
        src = LuaScriptManager.BUILTIN_SCRIPTS["session_refresh_in_place"]
        assert "HSET" in src
        assert "ZADD" in src
        assert "EXPIRE" in src
        assert "HDEL" not in src
        assert "ZREM" not in src

    @pytest.mark.asyncio
    async def test_refresh_session_executes_atomic_lua_script(self) -> None:
        fake_redis = AsyncMock()
        fake_redis.evalsha = AsyncMock(return_value=[b"refreshed", b"2"])
        mgr = SessionManager(redis_client=fake_redis, session_ttl_seconds=3600)

        res = await mgr.refresh_session(user_id=7, session_id="sid-abc", device_info='{"ip":"1.2.3.4"}')

        assert res == {"registered": True, "refreshed": True, "active_sessions": 2}
        fake_redis.evalsha.assert_awaited_once()
        args = fake_redis.evalsha.await_args.args
        assert "user_sessions_order:7" in args
        assert "user_sessions_v2:7" in args
        assert "sid-abc" in args


# ---------------------------------------------------------------------------
# 14.2: Per-row savepoints prevent duplicate access_token from dropping refresh_token
# ---------------------------------------------------------------------------


class TestP13142BlacklistTokensPerRowSavepoint:
    @pytest.mark.asyncio
    async def test_duplicate_access_token_still_persists_refresh_token_and_jti(self) -> None:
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
                tenant = Tenant(name="Revoke Org", slug="revoke-org", is_active=True)
                session.add(tenant)
                await session.commit()
                await session.refresh(tenant)

                exp = (datetime.now(UTC) + timedelta(hours=1)).timestamp()
                # Pre-insert access_token so flushing it hits UNIQUE constraint.
                session.add(
                    TokenBlacklist(
                        token="access-dup-1",
                        expires_at=datetime.fromtimestamp(exp, tz=UTC),
                        tenant_id=tenant.id,
                    )
                )
                await session.commit()

                access_payload = {"exp": exp, "jti": "jti-acc-1", "tenant_id": str(tenant.id)}
                refresh_payload = {"exp": exp, "jti": "jti-ref-1", "tenant_id": str(tenant.id)}

                with patch("src.app.core.security.jwt_service.add_tokens_to_blacklist", AsyncMock()):
                    await blacklist_tokens(
                        "access-dup-1",
                        "refresh-fresh-1",
                        session,
                        access_payload=access_payload,
                        refresh_payload=refresh_payload,
                    )

                tokens = set((await session.execute(select(TokenBlacklist.token))).scalars().all())
                assert "access-dup-1" in tokens
                assert "jti:jti-acc-1" in tokens
                assert "refresh-fresh-1" in tokens
                assert "jti:jti-ref-1" in tokens
        finally:
            await engine.dispose()


# ---------------------------------------------------------------------------
# 14.3 & 5.3: Superuser tenant_id=None anti-enumeration, timing floor & sibling reset revocation
# ---------------------------------------------------------------------------


class TestP13143And53AntiEnumerationAndSiblingResetRevocation:
    @pytest.mark.asyncio
    async def test_password_reset_superuser_without_tenant_returns_uniform_200_and_equalizes_timing(self) -> None:
        svc = PasswordLifecycleService()
        su_dump = {
            "id": 1,
            "username": "root",
            "email": "root@acme.local",
            "tenant_id": None,
            "hashed_password": "$2b$12$fakehashvalue",
        }
        fake_found = MagicMock()
        fake_found.model_dump.return_value = su_dump

        db = AsyncMock()
        db.add = MagicMock()
        sleep_mock = AsyncMock()

        with (
            patch("src.app.modules.auth.services.passwords.UserDirectory") as ud_cls,
            patch("src.app.modules.auth.services.passwords.asyncio.sleep", sleep_mock),
        ):
            ud_cls.return_value.active = AsyncMock(return_value=fake_found)
            res = await svc.request_password_reset("root@acme.local", db)

        assert "reset link has been sent" in res["message"].lower()
        db.add.assert_not_called()
        sleep_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_email_verification_superuser_without_tenant_returns_uniform_200_without_500(self) -> None:
        svc = EmailVerificationService()
        su_dump = {
            "id": 1,
            "username": "root",
            "email": "root@acme.local",
            "tenant_id": None,
            "is_active": True,
            "is_email_verified": False,
        }
        fake_found = MagicMock()
        fake_found.model_dump.return_value = su_dump

        db = AsyncMock()
        db.add = MagicMock()
        sleep_mock = AsyncMock()

        with (
            patch("src.app.modules.auth.services.email_verification.UserDirectory") as ud_cls,
            patch("src.app.modules.auth.services.email_verification.asyncio.sleep", sleep_mock),
        ):
            ud_cls.return_value.by_email = AsyncMock(return_value=fake_found)
            res = await svc.send_verification_email("root@acme.local", db)

        assert "verification link has been sent" in res["message"].lower()
        db.add.assert_not_called()
        sleep_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_send_magic_link_applies_timing_floor_on_success_branch_too(self) -> None:
        svc = MagicLinkService(db=AsyncMock(), redis=AsyncMock())
        user = {"id": 9, "tenant_id": str(uuid4()), "is_deleted": False, "is_active": True}
        manager = AsyncMock()
        sleep_mock = AsyncMock()

        with (
            patch.object(svc, "_get_user_by_email", AsyncMock(return_value=user)),
            patch.object(svc, "_get_magic_link_manager", return_value=manager),
            patch("src.app.modules.auth.crud.create_magic_link", AsyncMock()),
            patch.object(svc, "_queue_magic_link_email", AsyncMock()),
            patch("src.app.modules.auth.services.magic_link.asyncio.sleep", sleep_mock),
        ):
            resp = await svc.send_magic_link("alice@acme.local", "1.2.3.4", "ua")

        assert "magic link has been sent" in resp.message.lower()
        # Success branch must ALSO wait out remaining minimum duration (no inverted timing oracle).
        sleep_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reset_password_invalidates_all_open_sibling_reset_tokens(self) -> None:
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
                tenant = Tenant(name="Reset Org", slug="reset-org", is_active=True)
                session.add(tenant)
                await session.commit()
                await session.refresh(tenant)

                user = User(
                    name="Alice",
                    username="alice_reset",
                    email="alice@reset.local",
                    hashed_password="$2b$12$oldpasswordhashvalue",
                    tenant_id=tenant.id,
                    is_active=True,
                )
                session.add(user)
                await session.commit()
                await session.refresh(user)

                raw_1 = "reset-token-one-secret"
                raw_2 = "reset-token-two-secret"
                tok_1 = PasswordResetToken(user_id=user.id, token=hash_token(raw_1), tenant_id=tenant.id)
                tok_2 = PasswordResetToken(user_id=user.id, token=hash_token(raw_2), tenant_id=tenant.id)
                session.add_all([tok_1, tok_2])
                await session.commit()

                svc = PasswordLifecycleService()
                with (
                    bound_tenant(tenant),
                    patch(
                        "src.app.modules.auth.services.passwords.get_password_hash",
                        AsyncMock(return_value="new_hash"),
                    ),
                    patch("src.app.modules.auth.services.step_up.revoke_user_passkeys", AsyncMock(return_value=0)),
                    patch("src.app.modules.users.UserService.invalidate_sessions", AsyncMock()),
                    patch("src.app.modules.auth.services.passwords.audit", AsyncMock()),
                ):
                    await svc.reset_password(raw_2, "StrongPass123!@#", session)
                    await session.commit()

                rows = list((await session.execute(select(PasswordResetToken))).scalars().all())
                assert len(rows) == 2
                assert all(r.used is True for r in rows)
        finally:
            await engine.dispose()


# ---------------------------------------------------------------------------
# 5.1: Short-lived multi-factor step-up token, passwordless support & header DELETE
# ---------------------------------------------------------------------------


class TestP1351MultiFactorStepUpToken:
    def test_step_up_token_binds_user_id_and_session_jti(self) -> None:
        tok = issue_step_up_token(user_id=42, session_jti="jti-session-1", method="recent_auth")
        payload = verify_step_up_token(tok, user_id=42, session_jti="jti-session-1")
        assert payload["uid"] == 42
        assert payload["method"] == "recent_auth"

        with pytest.raises(UnauthorizedError):
            verify_step_up_token(tok, user_id=99, session_jti="jti-session-1")

        with pytest.raises(UnauthorizedError):
            verify_step_up_token(tok, user_id=42, session_jti="jti-different-session")

    @pytest.mark.asyncio
    async def test_passwordless_user_with_fresh_auth_can_issue_step_up_token_while_stale_session_rejected(self) -> None:
        fresh_req = MagicMock()
        fresh_req.state = SimpleNamespace(jwt_payload={"jti": "jti-sso-1", "auth_time": time.time() - 30})
        stale_req = MagicMock()
        stale_req.state = SimpleNamespace(jwt_payload={"jti": "jti-sso-2", "auth_time": time.time() - 900})

        with (
            patch("src.app.core.security.budgets.check", AsyncMock()),
            patch(
                "src.app.modules.users.UserDirectory.active",
                AsyncMock(return_value=MagicMock(model_dump=lambda: {"id": 42, "hashed_password": "!SSO_ONLY"})),
            ),
            patch("src.app.modules.auth.services.step_up._user_has_totp_mfa", AsyncMock(return_value=False)),
        ):
            token, method = await issue_step_up_for_user(db=MagicMock(), user_id=42, request=fresh_req)
            assert method == "recent_auth"
            verify_step_up_token(token, user_id=42, session_jti="jti-sso-1")

            with pytest.raises(UnauthorizedError):
                await issue_step_up_for_user(db=MagicMock(), user_id=42, request=stale_req)

    @pytest.mark.asyncio
    async def test_passkey_register_verify_and_delete_accept_step_up_token_without_double_password(
        self, get_test_app
    ) -> None:
        tenant_id = UUID("00000000-0000-0000-0000-000000000001")
        tenant = MagicMock(id=tenant_id, slug="test-tenant", is_active=True)
        user = {"id": 42, "is_superuser": False, "tenant_id": tenant_id}
        headers = {"Authorization": "Bearer fake-token", "X-Tenant-ID": "test-tenant"}

        mock_redis = AsyncMock()
        mock_redis.evalsha = AsyncMock(return_value=1)
        mock_redis.script_load = AsyncMock(return_value="sha")
        mock_redis.get = AsyncMock(return_value=None)
        mock_redis.set = AsyncMock(return_value=True)
        mock_redis.setex = AsyncMock(return_value=True)
        mock_redis.exists = AsyncMock(return_value=False)
        mock_redis.pipeline = MagicMock(return_value=AsyncMock())

        issued_cred = {
            "id": 7,
            "device_type": "platform",
            "created_at": datetime.now(UTC).isoformat(),
            "last_used_at": None,
            "aaguid": None,
            "transports": ["internal"],
        }

        async def _get_tenant(*args, **kwargs):
            return tenant

        with (
            patch("src.app.core.utils.cache.client", mock_redis),
            patch("src.app.middleware.tenant.TenantMiddleware._get_tenant_by_slug", new=_get_tenant),
            override_test_principal(user, tenant),
            patch(
                "src.app.modules.auth.routers.passkey.verify_step_up_password",
                new=AsyncMock(return_value=None),
            ) as pw_step_up_spy,
            patch(
                "src.app.modules.auth.routers.passkey.passkey_service.generate_registration_challenge",
                new=AsyncMock(return_value=({"challenge": "c"}, "reg-1")),
            ),
            patch(
                "src.app.modules.auth.routers.passkey.passkey_service.verify_registration",
                new=AsyncMock(return_value=issued_cred),
            ),
            patch(
                "src.app.modules.auth.routers.passkey.passkey_service.delete_credential",
                new=AsyncMock(return_value=None),
            ) as del_spy,
        ):
            transport = ASGITransport(app=get_test_app)
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                # 1. Begin with password -> receives short-lived step_up_token
                r1 = await ac.post(
                    "/api/v1/auth/passkey/register",
                    json={"device_type": "platform", "password": "correct-password"},
                    headers=headers,
                )
                assert r1.status_code == 200, r1.text
                step_up_token = r1.json()["step_up_token"]
                assert step_up_token

                # 2. Verify with step_up_token -> NO second verify_step_up_password call
                r2 = await ac.post(
                    "/api/v1/auth/passkey/register/verify",
                    json={
                        "credential": {"id": "cred-1"},
                        "registration_id": "reg-1",
                        "step_up_token": step_up_token,
                    },
                    headers=headers,
                )
                assert r2.status_code == 200, r2.text

                # 3. DELETE with X-Step-Up-Token header (no DELETE body required)
                r3 = await ac.delete(
                    "/api/v1/auth/passkey/credentials/7",
                    headers={**headers, "X-Step-Up-Token": step_up_token},
                )
                assert r3.status_code == 204, r3.text

        pw_step_up_spy.assert_awaited_once()
        del_spy.assert_awaited_once()
