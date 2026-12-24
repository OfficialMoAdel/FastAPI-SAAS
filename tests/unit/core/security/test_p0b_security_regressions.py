"""Regression tests for P0-B critical security fixes (15.1, 15.2, 16.1, 16.4, 24.1).

Companion tests for 8.2 live in ``tests/unit/modules/auth/test_sso_microsoft_relink.py``
and for 11.1 in ``tests/unit/test_phase4_multi_org_membership.py``.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError as PydanticValidationError
from starlette.datastructures import Headers

from src.app.api.deps.auth import (
    _enforce_user_tenant_match,
    _extract_token_tenant_id,
    _resolve_optional_bearer_flow,
    _resolve_strict_bearer_flow,
)
from src.app.core.config import EnvironmentOption, settings
from src.app.core.config.security import SecuritySettings
from src.app.core.schemas import TokenData
from src.app.core.security.request_admission import RequestAdmissionService
from src.app.core.security.verification import _check_db_fallback
from src.app.core.utils import ip_utils
from src.app.core.utils.ip_utils import get_client_ip, is_trusted_proxy
from src.app.shared.exceptions import ForbiddenError as ForbiddenException


def _make_request(
    *,
    path: str = "/api/v1/users/me",
    method: str = "GET",
    headers: dict[str, str] | None = None,
    peer: str = "203.0.113.10",
) -> MagicMock:
    req = MagicMock()
    req.url.path = path
    req.method = method
    req.headers = Headers(headers or {})
    req.client = SimpleNamespace(host=peer, port=12345)
    req.state = SimpleNamespace()
    return req


# ---------------------------------------------------------------------------
# 15.1: Manual IP blacklist enforcement in RequestAdmissionService
# ---------------------------------------------------------------------------


class TestP0B151ManualIpBlacklistEnforcement:
    @pytest.mark.asyncio
    async def test_blacklisted_ip_is_rejected_even_when_whitelist_disabled(self) -> None:
        svc = RequestAdmissionService()
        req = _make_request(peer="198.51.100.42")

        with (
            patch.object(settings.security, "IP_BLACKLIST_ENABLED", True),
            patch.object(settings.security, "IP_WHITELIST_ENABLED", False),
            patch.object(settings.security, "IP_WHITELIST_BYPASS_RATE_LIMIT", False),
            patch.object(settings.security, "AUTO_BAN_ENABLED", False),
            patch(
                "src.app.core.guard.ip_rules.ip_filter_service.check_ip_status",
                AsyncMock(return_value=(True, False)),
            ) as check_spy,
        ):
            outcome = await svc.evaluate(req)

        check_spy.assert_awaited_once_with("198.51.100.42")
        assert outcome.action == "reject_banned"
        assert outcome.ban_info is not None
        assert outcome.ban_info.is_banned is True
        assert "blacklisted" in (outcome.ban_info.reason or "").lower()

    @pytest.mark.asyncio
    async def test_blacklisted_ip_is_also_blocked_on_options_and_webhook_exempt_paths(self) -> None:
        svc = RequestAdmissionService()
        req = _make_request(path="/api/v1/billing/webhook", method="POST", peer="198.51.100.43")

        with (
            patch.object(settings.security, "IP_BLACKLIST_ENABLED", True),
            patch.object(settings.security, "AUTO_BAN_ENABLED", False),
            patch(
                "src.app.core.guard.ip_rules.ip_filter_service.check_ip_status",
                AsyncMock(return_value=(True, False)),
            ),
        ):
            outcome = await svc.evaluate(req)

        assert outcome.action == "reject_banned"

    @pytest.mark.asyncio
    async def test_blacklist_disabled_skips_ip_filter_lookup(self) -> None:
        svc = RequestAdmissionService()
        req = _make_request(path="/api/v1/users/me", peer="198.51.100.44")

        with (
            patch.object(settings.security, "IP_BLACKLIST_ENABLED", False),
            patch.object(settings.security, "IP_WHITELIST_ENABLED", False),
            patch.object(settings.security, "IP_WHITELIST_BYPASS_RATE_LIMIT", False),
            patch.object(settings.security, "AUTO_BAN_ENABLED", False),
            patch(
                "src.app.core.guard.ip_rules.ip_filter_service.check_ip_status",
                AsyncMock(return_value=(True, False)),
            ) as check_spy,
            patch(
                "src.app.core.security.request_admission.consume",
                AsyncMock(return_value=(False, 9, 3600, False)),
            ),
            patch.object(
                RequestAdmissionService,
                "_check_anonymous_aggregate",
                AsyncMock(return_value=(False, 299, 3600)),
            ),
        ):
            outcome = await svc.evaluate(req)

        check_spy.assert_not_awaited()
        assert outcome.action == "admit"


# ---------------------------------------------------------------------------
# 15.2: Eager cache warming on APIKeyService.create_api_key
# ---------------------------------------------------------------------------


class TestP0B152ApiKeyCreateWarmsCache:
    @pytest.mark.asyncio
    async def test_create_api_key_warms_identity_cache_with_owner_tier(self) -> None:
        from datetime import UTC, datetime

        from src.app.modules.api_keys.schemas import APIKeyCreate
        from src.app.modules.api_keys.service import APIKeyService

        tenant_id = uuid4()
        db = AsyncMock()
        # Tier lookup query returns (tier_id=3, tier_name="pro").
        tier_res = MagicMock()
        tier_res.first.return_value = (3, "pro")
        db.execute = AsyncMock(return_value=tier_res)

        async def _fake_refresh(obj: Any) -> None:
            obj.id = 99
            obj.created_at = datetime.now(UTC)

        db.refresh = AsyncMock(side_effect=_fake_refresh)

        no_dup = MagicMock()
        no_dup.scalar_one_or_none.return_value = None

        fake_cache = MagicMock()
        fake_cache.client = object()
        fake_cache.set = AsyncMock()

        svc = APIKeyService(db)
        with (
            patch("src.app.modules.api_keys.service.execute_scoped", AsyncMock(return_value=no_dup)),
            patch("src.app.modules.api_keys.service.cache_client", fake_cache),
            patch("src.app.modules.api_keys.service.audit", new_callable=AsyncMock),
        ):
            resp = await svc.create_api_key(
                APIKeyCreate(name="ci-key", scopes=["read"]),
                user_id=7,
                tenant_id=tenant_id,
            )

        assert resp.id == 99
        fake_cache.set.assert_awaited_once()
        cache_key, raw_payload = fake_cache.set.await_args.args
        assert cache_key.startswith("api_key:")
        payload = json.loads(raw_payload)
        assert payload["user_id"] == 7
        assert payload["tenant_id"] == str(tenant_id)
        assert payload["tier_id"] == 3
        assert payload["tier_name"] == "pro"
        assert payload["is_active"] is True


# ---------------------------------------------------------------------------
# 16.1: Cross-tenant JWT replay blocked in multi-org flows
# ---------------------------------------------------------------------------


class TestP0B161JwtTenantClaimBinding:
    def test_extract_token_tenant_id_handles_dict_and_token_data(self) -> None:
        tid = str(uuid4())
        assert _extract_token_tenant_id({"tenant_id": tid}) == tid
        td = TokenData(username_or_email="alice", raw_payload={"sub": "alice", "tenant_id": tid})
        assert _extract_token_tenant_id(td) == tid
        assert _extract_token_tenant_id(TokenData(username_or_email="alice")) is None

    def test_enforce_user_tenant_match_rejects_mismatched_jwt_tenant_claim(self) -> None:
        tenant_a = str(uuid4())
        tenant_b = uuid4()
        ctx_b = SimpleNamespace(id=tenant_b, tenant_id=tenant_b, slug="tenant-b", is_active=True)
        # Simulate _load_multi_org_member_user having rewritten user["tenant_id"] = tenant_b.
        multi_org_user = {"id": 10, "tenant_id": tenant_b, "is_superuser": False}

        with pytest.raises(ForbiddenException):
            _enforce_user_tenant_match(multi_org_user, ctx_b, token_tenant_id=tenant_a)

        # Matching JWT claim (e.g. minted via switch_workspace) succeeds.
        _enforce_user_tenant_match(multi_org_user, ctx_b, token_tenant_id=str(tenant_b))

        # Superusers bypass tenant claim restriction as designed.
        superuser = {"id": 1, "tenant_id": tenant_a, "is_superuser": True}
        _enforce_user_tenant_match(superuser, ctx_b, token_tenant_id=tenant_a)

    @pytest.mark.asyncio
    async def test_strict_and_optional_bearer_flows_reject_cross_tenant_multi_org_jwt(self) -> None:
        tenant_a = str(uuid4())
        tenant_b = uuid4()
        ctx_b = SimpleNamespace(id=tenant_b, tenant_id=tenant_b, slug="tenant-b", is_active=True)
        req = _make_request()
        db = AsyncMock()
        cached_payload = {
            "sub": "alice",
            "token_type": "access",
            "token_version": 1,
            "jti": "jti-1",
            "exp": 9999999999,
            "sid": "sid-1",
            "tenant_id": tenant_a,
        }
        multi_org_user = {
            "id": 10,
            "username": "alice",
            "email": "alice@example.com",
            "name": "Alice",
            "tenant_id": tenant_b,
            "is_superuser": False,
            "is_active": True,
            "is_deleted": False,
            "token_version": 1,
        }

        with (
            patch("src.app.api.deps.auth._is_token_blacklisted_with_fallback", AsyncMock(return_value=False)),
            patch("src.app.api.deps.auth._load_and_validate_user", AsyncMock(return_value=multi_org_user)),
            patch(
                "src.app.core.security.auth_prefetch.execute_composite_auth_prefetch",
                AsyncMock(return_value=(False, True, 7)),
            ),
            patch("src.app.api.deps.auth._enforce_session_valid", AsyncMock()),
        ):
            with pytest.raises(ForbiddenException):
                await _resolve_strict_bearer_flow(req, db, "tok", cached_payload=cached_payload, current_tenant=ctx_b)
            assert not hasattr(req.state, "cached_permissions_bitmask")

            with pytest.raises(ForbiddenException):
                await _resolve_optional_bearer_flow(req, db, "tok", cached_payload=cached_payload, current_tenant=ctx_b)


# ---------------------------------------------------------------------------
# 16.4: _check_db_fallback RLS binding + audited bypass + shield
# ---------------------------------------------------------------------------


class TestP0B164BlacklistDbFallbackRlsAndShield:
    @pytest.mark.asyncio
    async def test_db_fallback_uses_rls_context_when_token_carries_tenant_id(self) -> None:
        tenant_id = str(uuid4())
        entered: list[tuple[str, Any]] = []

        @asynccontextmanager
        async def _fake_rls_context(session: Any, tid: str):
            entered.append(("rls_context", tid))
            yield session

        @asynccontextmanager
        async def _fake_bypass_rls(session: Any, *, reason: str):
            entered.append(("bypass_rls", reason))
            yield session

        @asynccontextmanager
        async def _fake_local_session():
            yield AsyncMock()

        with (
            patch("src.app.core.db.database.local_session", _fake_local_session),
            patch("src.app.core.db.rls.rls_context", _fake_rls_context),
            patch("src.app.core.db.rls.bypass_rls", _fake_bypass_rls),
            patch("src.app.core.security.jwt_service.crud_token_blacklist.exists", AsyncMock(return_value=True)),
        ):
            result = await _check_db_fallback("jti-rls-1", "tok-rls-1", tenant_id=tenant_id)

        assert result is True
        assert entered == [("rls_context", tenant_id)]

    @pytest.mark.asyncio
    async def test_db_fallback_uses_audited_bypass_when_tenant_id_absent(self) -> None:
        entered: list[tuple[str, Any]] = []

        @asynccontextmanager
        async def _fake_bypass_rls(session: Any, *, reason: str):
            entered.append(("bypass_rls", reason))
            yield session

        @asynccontextmanager
        async def _fake_local_session():
            yield AsyncMock()

        with (
            patch("src.app.core.db.database.local_session", _fake_local_session),
            patch("src.app.core.db.rls.bypass_rls", _fake_bypass_rls),
            patch("src.app.core.security.jwt_service.crud_token_blacklist.exists", AsyncMock(return_value=True)),
        ):
            result = await _check_db_fallback("jti-su-1", "not-a-jwt")

        assert result is True
        assert len(entered) == 1
        assert entered[0][0] == "bypass_rls"

    @pytest.mark.asyncio
    async def test_singleflight_waiter_cancellation_does_not_abort_shared_db_lookup(self) -> None:
        gate = asyncio.Event()
        started = asyncio.Event()

        async def _slow_exists(*args: Any, **kwargs: Any) -> bool:
            started.set()
            await gate.wait()
            return True

        @asynccontextmanager
        async def _fake_bypass_rls(session: Any, *, reason: str):
            yield session

        @asynccontextmanager
        async def _fake_local_session():
            yield AsyncMock()

        with (
            patch("src.app.core.db.database.local_session", _fake_local_session),
            patch("src.app.core.db.rls.bypass_rls", _fake_bypass_rls),
            patch("src.app.core.security.jwt_service.crud_token_blacklist.exists", side_effect=_slow_exists),
        ):
            waiter1 = asyncio.create_task(_check_db_fallback("jti-shield", "tok-shield"))
            await started.wait()
            waiter2 = asyncio.create_task(_check_db_fallback("jti-shield", "tok-shield"))
            await asyncio.sleep(0)

            # Cancel the first caller; waiter2 must still receive True cleanly.
            waiter1.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter1

            gate.set()
            assert await waiter2 is True


# ---------------------------------------------------------------------------
# 24.1: Strict IP validation, IPv6 normalization, testclient & CIDR startup
# ---------------------------------------------------------------------------


class TestP0B241ClientIpHardening:
    @pytest.mark.parametrize(
        "malformed_xff",
        [
            "203.0.113.1, ",
            "not-an-ip",
            "203.0.113.1, garbage-hop",
            "   ",
        ],
    )
    def test_malformed_or_empty_xff_fails_closed_to_unknown(self, malformed_xff: str) -> None:
        req = _make_request(peer="127.0.0.1", headers={"X-Forwarded-For": malformed_xff})
        assert get_client_ip(req) == "unknown"

    def test_ipv6_and_ipv4_mapped_addresses_are_canonicalized(self) -> None:
        expanded_v6 = "2001:0db8:0000:0000:0000:0000:0000:0001"
        req_expanded = _make_request(peer="127.0.0.1", headers={"X-Forwarded-For": expanded_v6})
        req_compact = _make_request(peer="127.0.0.1", headers={"X-Forwarded-For": "2001:db8::1"})
        assert get_client_ip(req_expanded) == "2001:db8::1"
        assert get_client_ip(req_compact) == "2001:db8::1"

        req_v4_mapped = _make_request(peer="127.0.0.1", headers={"X-Forwarded-For": "::ffff:198.51.100.7"})
        assert get_client_ip(req_v4_mapped) == "198.51.100.7"

        req_mapped_peer = _make_request(peer="::ffff:198.51.100.8")
        assert get_client_ip(req_mapped_peer) == "198.51.100.8"

    def test_testclient_is_only_trusted_in_local_not_staging_or_production(self) -> None:
        ip_utils._is_trusted_proxy_cached.cache_clear()
        with patch.object(settings.env, "ENVIRONMENT", EnvironmentOption.LOCAL):
            assert is_trusted_proxy("testclient") is True
        with patch.object(settings.env, "ENVIRONMENT", EnvironmentOption.STAGING):
            assert is_trusted_proxy("testclient") is False
        with patch.object(settings.env, "ENVIRONMENT", EnvironmentOption.PRODUCTION):
            assert is_trusted_proxy("testclient") is False

    def test_security_settings_fails_fast_on_invalid_trusted_proxy_cidr(self) -> None:
        with pytest.raises(PydanticValidationError, match="Invalid CIDR in TRUSTED_PROXY_NETWORKS"):
            SecuritySettings(TRUSTED_PROXY_NETWORKS=["10.0.0.0/8", "not-a-cidr"])

        valid = SecuritySettings(TRUSTED_PROXY_NETWORKS=["10.0.0.0/8", "2001:db8::/32"])
        assert valid.TRUSTED_PROXY_NETWORKS == ["10.0.0.0/8", "2001:db8::/32"]
