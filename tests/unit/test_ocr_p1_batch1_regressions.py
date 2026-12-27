"""Regression tests for OCR Audit Wave P1 Batch 1 (Security, Sessions, RBAC, IP & Step-Up)."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError as PydanticValidationError
from redis.exceptions import ResponseError
from starlette.datastructures import Headers

from src.app.core.config import settings
from src.app.core.config.security import SecuritySettings
from src.app.core.observability.log_sanitizer import LogSanitizer
from src.app.core.rbac.dependencies import invalidate_user_permissions_cache
from src.app.core.security.auto_ban import BanInfo
from src.app.core.security.login_helpers import register_login_session
from src.app.core.security.request_admission import RequestAdmissionService
from src.app.core.security.session_manager import SessionManager
from src.app.core.utils.ip_utils import get_client_ip
from src.app.core.utils.lua_manager import LuaScriptManager
from src.app.middleware.body_limit import RequestBodyLimitMiddleware
from src.app.modules.auth.routers.mfa import setup_mfa
from src.app.modules.auth.schemas import StepUpIssueRequest, StepUpRequest
from src.app.modules.auth.services.step_up import (
    consume_step_up_nonce,
    issue_step_up_token,
    verify_step_up_token,
)
from src.app.shared.exceptions import UnauthorizedError


class _StatefulFakeRedis:
    """Minimal async Redis stub supporting atomic SET NX for replay tests."""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self._store:
            return False
        self._store[key] = value
        return True


# ---------------------------------------------------------------------------
# P1 (R1-43 + R1-49): Atomic session refresh refuses to resurrect missing sessions
# ---------------------------------------------------------------------------


class TestP1SessionRefreshNoResurrection:
    def test_lua_script_guards_with_hexists_and_returns_missing(self) -> None:
        src = LuaScriptManager.BUILTIN_SCRIPTS["session_refresh_in_place"]
        assert "HGET" in src or "HEXISTS" in src
        assert '{"missing", "0"}' in src
        assert "HDEL" not in src
        assert "ZREM" not in src

    @pytest.mark.asyncio
    async def test_refresh_session_reports_session_missing_and_login_helper_raises_401(self) -> None:
        fake_redis = AsyncMock()
        fake_redis.evalsha = AsyncMock(return_value=[b"missing", b"0"])
        mgr = SessionManager(redis_client=fake_redis, session_ttl_seconds=3600)

        res = await mgr.refresh_session(user_id=7, session_id="evicted-sid", device_info='{"ip":"1.2.3.4"}')
        assert res == {"registered": False, "reason": "session_missing"}

        with (
            patch(
                "src.app.core.security.login_helpers.global_session_manager.refresh_session",
                AsyncMock(return_value={"registered": False, "reason": "session_missing"}),
            ),
            pytest.raises(UnauthorizedError, match="Session has been revoked"),
        ):
            await register_login_session(
                user_id=7,
                access_token="unused",
                verify=False,
                session_id="evicted-sid",
                refresh=True,
            )


# ---------------------------------------------------------------------------
# P1 (R1-32 + R1-42 + R1-59 + R1-75): Step-up single-use nonce, ASCII guard,
# multi-factor schema exclusion, and /mfa/setup token support
# ---------------------------------------------------------------------------


class TestP1StepUpHardening:
    def test_r1_42_non_ascii_step_up_token_raises_401_not_500(self) -> None:
        with pytest.raises(UnauthorizedError):
            verify_step_up_token("بادي.sig", user_id=42)
        with pytest.raises(UnauthorizedError):
            verify_step_up_token("validascii.توقيع", user_id=42)
        with pytest.raises(UnauthorizedError):
            verify_step_up_token(".onlysig", user_id=42)
        with pytest.raises(UnauthorizedError):
            verify_step_up_token("onlybody.", user_id=42)

    def test_r1_59_step_up_issue_request_rejects_multiple_factors_but_allows_zero_or_one(self) -> None:
        # 0 factors (passwordless recent_auth) and 1 factor are valid
        assert StepUpIssueRequest().password is None
        assert StepUpIssueRequest(password="secret123").password == "secret123"
        assert StepUpIssueRequest(totp_token="123456").totp_token == "123456"
        assert StepUpIssueRequest(backup_code="BC-ABCDE-12345-FGHIJ-67890").backup_code == "BC-ABCDE-12345-FGHIJ-67890"

        # Multiple factors must raise 422 PydanticValidationError
        with pytest.raises(PydanticValidationError, match="at most one step-up factor"):
            StepUpIssueRequest(password="secret123", totp_token="123456")
        with pytest.raises(PydanticValidationError, match="at most one step-up factor"):
            StepUpIssueRequest(totp_token="123456", backup_code="BC-ABCDE-12345-FGHIJ-67890")
        with pytest.raises(PydanticValidationError, match="at most one step-up factor"):
            StepUpIssueRequest(password="secret123", backup_code="BC-ABCDE-12345-FGHIJ-67890")

    @pytest.mark.asyncio
    async def test_r1_32_consume_step_up_nonce_rejects_replay(self) -> None:
        fake_redis = _StatefulFakeRedis()
        tok = issue_step_up_token(user_id=42, session_jti="jti-1", method="password")
        payload = verify_step_up_token(tok, user_id=42, session_jti="jti-1")

        # First consumption succeeds
        await consume_step_up_nonce(payload, redis_client=fake_redis)

        # Replay of the same token/nonce is rejected with 401
        with pytest.raises(UnauthorizedError):
            await consume_step_up_nonce(payload, redis_client=fake_redis)

    @pytest.mark.asyncio
    async def test_r1_75_mfa_setup_accepts_single_use_step_up_token_and_rejects_replay(self) -> None:
        fake_redis = _StatefulFakeRedis()
        tok = issue_step_up_token(user_id=42, session_jti="jti-mfa", method="recent_auth")
        req = MagicMock()
        req.state = SimpleNamespace(jwt_payload={"jti": "jti-mfa"})
        ctx = SimpleNamespace(user_id=42, db=AsyncMock())
        mfa_svc = MagicMock()
        mfa_svc.generate_totp_secret = AsyncMock(
            return_value={"setup_token": "s1", "otpauth_url": "otpauth://totp/x", "qr_code_base64": "ZmFrZQ=="}
        )

        with patch("src.app.core.redis_provider.get_redis", return_value=fake_redis):
            resp = await setup_mfa(
                ctx=ctx,  # type: ignore[arg-type]
                service=mfa_svc,
                fastapi_request=req,
                step_up=StepUpRequest(step_up_token=tok),
            )
            assert resp.setup_token == "s1"

            # Replaying the exact same step_up_token on /mfa/setup fails with 401
            with pytest.raises(UnauthorizedError):
                await setup_mfa(
                    ctx=ctx,  # type: ignore[arg-type]
                    service=mfa_svc,
                    fastapi_request=req,
                    step_up=StepUpRequest(step_up_token=tok),
                )


# ---------------------------------------------------------------------------
# P1 (R1-58): LogSanitizer redacts non-primitive objects under sensitive keys
# ---------------------------------------------------------------------------


class TestP1LogSanitizerObjects:
    def test_non_primitive_objects_under_sensitive_keys_redact_to_placeholder(self) -> None:
        @dataclass
        class Credentials:
            user: str
            password: str

        class OpaqueToken:
            def __repr__(self) -> str:
                return "OpaqueToken('raw-secret-xyz')"

        result = LogSanitizer.sanitize_dict(
            {
                "credentials": Credentials(user="alice", password="hunter2"),
                "secret": OpaqueToken(),
                "tokens": [OpaqueToken(), "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.sig_value_here"],
                "api_key": "raw-plaintext-key",
            }
        )

        assert result["credentials"] == "[REDACTED]"
        assert result["secret"] == "[REDACTED]"
        assert result["tokens"][0] == "[REDACTED]"
        assert result["tokens"][1] == "[JWT_TOKEN]"
        assert result["api_key"] == "[REDACTED]"


# ---------------------------------------------------------------------------
# P1 (R1-63): RBAC bitmask invalidation deletes L2 & publishes L1 even if gen_key fails
# ---------------------------------------------------------------------------


class TestP1RbacInvalidationResilience:
    @pytest.mark.asyncio
    async def test_gen_key_incr_error_does_not_skip_l2_delete_or_l1_publish(self) -> None:
        fake_redis = AsyncMock()
        fake_redis.incr = AsyncMock(side_effect=ResponseError("WRONGTYPE Operation against wrong kind"))
        fake_redis.delete = AsyncMock(return_value=1)
        pub_mock = AsyncMock()

        tid = uuid4()
        with (
            patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
            patch("src.app.core.rbac.dependencies._publish_bitmask_l1_invalidation", pub_mock),
        ):
            await invalidate_user_permissions_cache(user_id=9, tenant_id=tid)

        from src.app.core.rbac.dependencies import _get_bitmask_cache_key, _get_bitmask_gen_key

        deleted_keys = [call.args[0] for call in fake_redis.delete.await_args_list]
        assert _get_bitmask_cache_key(9, tid) in deleted_keys
        assert _get_bitmask_gen_key(9, tid) not in deleted_keys  # F23: atomic SET without DEL gap
        assert fake_redis.set.await_count == 1 and fake_redis.set.await_args.args[0] == _get_bitmask_gen_key(9, tid)
        pub_mock.assert_awaited_once_with(9, tid)


# ---------------------------------------------------------------------------
# P1 (R0-21 + R0-15): Malformed XFF returns "unknown" & strict CIDR parity
# ---------------------------------------------------------------------------


class TestP1ClientIpAndCidrStrictness:
    def test_r0_21_malformed_xff_from_trusted_proxy_returns_unknown_not_proxy_ip(self) -> None:
        req = MagicMock()
        req.client = SimpleNamespace(host="127.0.0.1")
        req.headers = Headers({"X-Forwarded-For": "203.0.113.5, garbage-hop"})
        assert get_client_ip(req) == "unknown"

    def test_r0_15_security_settings_rejects_cidr_with_host_bits_set(self) -> None:
        with pytest.raises(PydanticValidationError, match="Invalid CIDR in TRUSTED_PROXY_NETWORKS"):
            SecuritySettings(TRUSTED_PROXY_NETWORKS=["10.0.0.1/8"])

        valid = SecuritySettings(TRUSTED_PROXY_NETWORKS=["10.0.0.0/8", "172.16.0.0/12"])
        assert valid.TRUSTED_PROXY_NETWORKS == ["10.0.0.0/8", "172.16.0.0/12"]


# ---------------------------------------------------------------------------
# P1 (R1-55): Dual-credential request from banned IP receives reject_banned (403)
# ---------------------------------------------------------------------------


class TestP1DualCredentialsBanPrecedence:
    @pytest.mark.asyncio
    async def test_banned_ip_with_dual_credentials_gets_reject_banned_not_reject_invalid(self) -> None:
        svc = RequestAdmissionService()
        req = MagicMock()
        req.url.path = "/api/v1/users/me"
        req.method = "GET"
        req.headers = Headers({"Authorization": "Bearer fake.jwt.token", "X-API-Key": "sk-test"})
        req.client = SimpleNamespace(host="198.51.100.42", port=1234)
        req.state = SimpleNamespace()

        banned = BanInfo(is_banned=True, reason="auto-banned")
        with (
            patch.object(settings.security, "IP_BLACKLIST_ENABLED", False),
            patch.object(settings.security, "IP_WHITELIST_BYPASS_RATE_LIMIT", False),
            patch.object(settings.security, "AUTO_BAN_ENABLED", True),
            patch("src.app.core.security.request_admission.get_ban_info", AsyncMock(return_value=banned)),
        ):
            outcome = await svc.evaluate(req)

        assert outcome.action == "reject_banned"
        assert outcome.ban_info == banned


# ---------------------------------------------------------------------------
# P1 (R1-54): Overlong numeric Content-Length (>4300 digits) returns 400 not 500
# ---------------------------------------------------------------------------


class TestP1BodyLimitOverlongContentLength:
    @pytest.mark.asyncio
    async def test_5000_digit_content_length_returns_400_instead_of_value_error_500(self) -> None:
        downstream = AsyncMock()
        mw = RequestBodyLimitMiddleware(downstream, max_body_size=1024)
        scope: dict[str, Any] = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/items",
            "headers": [(b"content-length", b"1" * 5000)],
            "client": ("203.0.113.10", 54321),
        }
        sent: list[dict[str, Any]] = []

        async def _receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await mw(scope, _receive, _send)

        downstream.assert_not_awaited()
        assert sent[0]["type"] == "http.response.start"
        assert sent[0]["status"] == 400
