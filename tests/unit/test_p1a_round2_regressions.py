"""Regression tests for Round 2 Priority 1-A (Auth, RBAC, API Keys & Security Controls).

Covers all 8 verified P1-A items from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 25.2: AuthService.login emits auth.mfa_challenge_issued (not auth.login) when MFA is required
- 25.3: GitHubProvider & GoogleProvider validate provider_user_id + GitHub propagates network/5xx errors
- 26.3: reconcile_permission_catalog uses per-slug savepoints and reports only actually inserted slugs
- 32.2: rotate_api_key rejects expired keys and uses unique suffixed names (<=100 chars) on repeat rotations
- 32.3: owns_resource fails closed on None, empty, and whitespace values
- 33.2: GCRARateLimitResult.degraded propagates to rate_policy.consume() and fires record_fail_open
- 33.3: decode_verified_token and extract_jwt_claims_to_state enforce validate_jwt_length before crypto
- 35.3: Security admin router validates DELETE ip_address, returns 503 on Redis write failure, and audits mutations
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from src.app.api.deps import get_current_superuser
from src.app.api.deps.auth import AuthenticatedUser
from src.app.core.security.jwt_utils import decode_verified_token, extract_jwt_claims_to_state
from src.app.core.security.ownership import owns_resource, require_resource_ownership
from src.app.core.security.rate_policy import consume as rate_policy_consume
from src.app.core.utils.gcra_rate_limit import GCRARateLimiter, GCRARateLimitResult
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.auth.providers import github as github_mod
from src.app.modules.auth.providers import google as google_mod
from src.app.modules.auth.service import AuthService
from src.app.modules.rbac.catalog import reconcile_permission_catalog
from src.app.modules.security.router import (
    add_ip_to_blacklist,
    add_ip_to_whitelist,
    remove_ip_from_blacklist,
    remove_ip_from_whitelist,
)
from src.app.modules.security.router import router as security_router
from src.app.modules.security.schemas import IPAddressRequest
from src.app.modules.security.service import SecurityService
from src.app.shared.exceptions import ForbiddenError, ServiceUnavailableError, ValidationError

# ---------------------------------------------------------------------------
# 25.2: Duplicate auth.login audit before MFA completes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_25_2_mfa_challenge_emits_distinct_audit_action() -> None:
    """When MFA is required, login emits auth.mfa_challenge_issued instead of auth.login."""
    service = AuthService()
    tenant_id = uuid4()
    user = {
        "id": 42,
        "username": "alice",
        "email": "alice@example.com",
        "hashed_password": "hash",
        "is_active": True,
        "tenant_id": tenant_id,
    }
    mfa_challenge = SimpleNamespace(model_dump=lambda: {"mfa_required": True, "challenge_token": "tok"})
    mock_mfa = MagicMock()
    mock_mfa.challenge_if_required = AsyncMock(return_value=mfa_challenge)
    mock_lockout = MagicMock()
    mock_lockout.is_locked = AsyncMock(return_value=False)
    mock_lockout.clear = AsyncMock()
    service.lockout = mock_lockout

    with (
        patch.object(service, "_resolve_user_auth_info", AsyncMock(return_value=user)),
        patch.object(service, "authenticate_user", AsyncMock(return_value=user)),
        patch("src.app.modules.auth.services.mfa.get_mfa_service", return_value=mock_mfa),
        patch("src.app.modules.auth.service.audit", new_callable=AsyncMock) as mock_audit,
    ):
        result = await service.login(
            username="alice",
            password="Password123!",
            db=AsyncMock(),
            redis=AsyncMock(),
            ip_address="203.0.113.10",
            user_agent="pytest",
        )

    assert result == {"mfa_required": True, "challenge_token": "tok"}
    mock_audit.assert_awaited_once()
    kwargs = mock_audit.call_args.kwargs
    assert kwargs["action"] == "auth.mfa_challenge_issued"
    assert kwargs["details"]["reason"] == "mfa_required"
    assert kwargs["user_id"] == 42
    assert kwargs["tenant_id"] == tenant_id


# ---------------------------------------------------------------------------
# 25.3: GitHub & Google provider_user_id validation + GitHub network errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", [None, "", "   "])
async def test_25_3_github_rejects_missing_or_empty_id(bad_id: object) -> None:
    provider = github_mod.GitHubProvider("cid", "csec", "https://example.com/cb")
    with (
        patch.object(provider, "_http_get", AsyncMock(return_value={"id": bad_id, "login": "octocat"})),
        pytest.raises(ValueError, match="missing required 'id'"),
    ):
        await provider.get_user_info("gh-token")


@pytest.mark.asyncio
async def test_25_3_github_propagates_timeout_and_5xx_on_emails_endpoint() -> None:
    provider = github_mod.GitHubProvider("cid", "csec", "https://example.com/cb")
    mock_client = MagicMock()
    mock_client.get = AsyncMock(side_effect=httpx.ReadTimeout("timed out"))

    with (
        patch.object(provider, "_http_get", AsyncMock(return_value={"id": 12345, "login": "octocat"})),
        patch("src.app.modules.auth.http_client.get_sso_http_client", AsyncMock(return_value=mock_client)),
        pytest.raises(httpx.TimeoutException),
    ):
        await provider.get_user_info("gh-token")

    req = httpx.Request("GET", "https://api.github.com/user/emails")
    resp_503 = httpx.Response(503, request=req)
    mock_client.get = AsyncMock(return_value=resp_503)

    with (
        patch.object(provider, "_http_get", AsyncMock(return_value={"id": 12345, "login": "octocat"})),
        patch("src.app.modules.auth.http_client.get_sso_http_client", AsyncMock(return_value=mock_client)),
        pytest.raises(httpx.HTTPStatusError),
    ):
        await provider.get_user_info("gh-token")


@pytest.mark.asyncio
async def test_25_3_github_downgrades_403_scope_miss_gracefully() -> None:
    provider = github_mod.GitHubProvider("cid", "csec", "https://example.com/cb")
    req = httpx.Request("GET", "https://api.github.com/user/emails")
    resp_403 = httpx.Response(403, request=req)
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=resp_403)

    with (
        patch.object(provider, "_http_get", AsyncMock(return_value={"id": 12345, "login": "octocat"})),
        patch("src.app.modules.auth.http_client.get_sso_http_client", AsyncMock(return_value=mock_client)),
    ):
        info = await provider.get_user_info("gh-token")

    assert info.provider_user_id == "12345"
    assert info.email is None
    assert info.email_verified is False


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_sub", [None, "", "   "])
async def test_25_3_google_rejects_missing_or_empty_sub(bad_sub: object) -> None:
    provider = google_mod.GoogleProvider("cid", "csec", "https://example.com/cb")
    with (
        patch.object(provider, "_http_get", AsyncMock(return_value={"sub": bad_sub, "email": "a@b.com"})),
        pytest.raises(ValueError, match="missing required 'sub'"),
    ):
        await provider.get_user_info("google-token")


# ---------------------------------------------------------------------------
# 26.3: reconcile_permission_catalog per-slug savepoints & accurate created
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_26_3_reconcile_permission_catalog_partial_conflict_preserves_other_inserts() -> None:
    """One conflicting slug rolls back only its own savepoint and is omitted from created."""
    from src.app.core.rbac.permissions import Permission

    all_perms = list(Permission)
    missing_pair = [all_perms[0].value, all_perms[1].value]
    existing_slugs = [p.value for p in all_perms[2:]]

    added_slugs: list[str] = []
    committed_slugs: list[str] = []
    pending_slug: list[str] = []

    from sqlalchemy import column

    class _FakePerm:
        slug = column("slug")

        def __init__(self, *, slug: str, description: str) -> None:
            self.slug = slug
            self.description = description

    db = MagicMock()
    exec_result = MagicMock()
    exec_result.scalars.return_value.all.return_value = existing_slugs
    db.execute = AsyncMock(return_value=exec_result)

    def _add(obj: _FakePerm) -> None:
        pending_slug.clear()
        pending_slug.append(obj.slug)
        added_slugs.append(obj.slug)

    async def _flush() -> None:
        slug = pending_slug[-1]
        if slug == missing_pair[0]:
            raise IntegrityError("INSERT", {}, Exception("duplicate key"))
        committed_slugs.append(slug)

    @asynccontextmanager
    async def _begin_nested():
        yield

    db.add = MagicMock(side_effect=_add)
    db.flush = AsyncMock(side_effect=_flush)
    db.begin_nested = MagicMock(side_effect=_begin_nested)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()

    graph = SimpleNamespace(permission=_FakePerm)
    with patch("src.app.modules.rbac.catalog.require_permission_graph", return_value=graph):
        report = await reconcile_permission_catalog(db)

    assert set(report.missing) == set(missing_pair)
    assert report.created == (missing_pair[1],)
    assert missing_pair[0] not in report.created
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


# ---------------------------------------------------------------------------
# 32.2: API key rotation rejects expired keys & generates unique names <= 100
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expired_at",
    [
        datetime.now(UTC) - timedelta(seconds=5),
        (datetime.now(UTC) - timedelta(hours=1)).replace(tzinfo=None),
    ],
)
async def test_32_2_rotate_api_key_rejects_expired_key(expired_at: datetime) -> None:
    db = AsyncMock()
    service = APIKeyService(db)
    tenant_id = uuid4()

    old_key = SimpleNamespace(
        id=10,
        user_id=1,
        tenant_id=tenant_id,
        name="My Key",
        scopes="[]",
        expires_at=expired_at,
        is_active=True,
        key_prefix="sk_live_abc",
        hashed_key="hash",
    )
    res = MagicMock()
    res.scalar_one_or_none.return_value = old_key

    with (
        patch("src.app.modules.api_keys.service.execute_scoped", AsyncMock(return_value=res)),
        pytest.raises(ForbiddenError, match="Cannot rotate an expired key"),
    ):
        await service.rotate_api_key(key_id=10, user_id=1, tenant_id=tenant_id)


@pytest.mark.asyncio
async def test_32_2_consecutive_rotations_produce_unique_names_within_100_chars() -> None:
    db = MagicMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()

    created_records: list[object] = []

    def _capture_add(obj: object) -> None:
        obj.id = 100 + len(created_records)  # type: ignore[attr-defined]
        obj.created_at = datetime.now(UTC)  # type: ignore[attr-defined]
        created_records.append(obj)

    db.add.side_effect = _capture_add
    db.refresh = AsyncMock()

    service = APIKeyService(db)
    service.crud = MagicMock()
    service.crud.update = AsyncMock()

    tenant_id = uuid4()
    long_base_name = "A" * 95
    first_key = SimpleNamespace(
        id=1,
        user_id=7,
        tenant_id=tenant_id,
        name=long_base_name,
        scopes="[]",
        expires_at=None,
        is_active=True,
        key_prefix="sk_live_111",
        hashed_key="h1",
    )

    none_res = MagicMock()
    none_res.scalar_one_or_none.return_value = None

    first_res = MagicMock()
    first_res.scalar_one_or_none.return_value = first_key

    with (
        patch("src.app.modules.api_keys.service.execute_scoped", AsyncMock(side_effect=[first_res, none_res])),
        patch("src.app.modules.api_keys.service.cache_client.delete", AsyncMock()),
        patch("src.app.modules.api_keys.service.audit", AsyncMock()),
    ):
        rot1 = await service.rotate_api_key(key_id=1, user_id=7, tenant_id=tenant_id)

    second_key = SimpleNamespace(
        id=100,
        user_id=7,
        tenant_id=tenant_id,
        name=rot1.name,
        scopes="[]",
        expires_at=None,
        is_active=True,
        key_prefix="sk_live_222",
        hashed_key="h2",
    )
    second_res = MagicMock()
    second_res.scalar_one_or_none.return_value = second_key

    with (
        patch("src.app.modules.api_keys.service.execute_scoped", AsyncMock(side_effect=[second_res, none_res])),
        patch("src.app.modules.api_keys.service.cache_client.delete", AsyncMock()),
        patch("src.app.modules.api_keys.service.audit", AsyncMock()),
    ):
        rot2 = await service.rotate_api_key(key_id=100, user_id=7, tenant_id=tenant_id)

    assert "Rotated" in rot1.name
    assert "Rotated" in rot2.name
    assert len(rot1.name) <= 100
    assert len(rot2.name) <= 100
    assert rot1.name != rot2.name


# ---------------------------------------------------------------------------
# 32.3: owns_resource fails closed on None / empty / whitespace
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("actor", "owner", "expected"),
    [
        (None, None, False),
        ("", "", False),
        ("   ", "   ", False),
        (None, "123", False),
        ("123", None, False),
        ("", "123", False),
        ("123", "", False),
        (42, 42, True),
        (42, "42", True),
        (" 42 ", "42", True),
        (42, 43, False),
    ],
)
def test_32_3_owns_resource_fails_closed(actor: object, owner: object, expected: bool) -> None:
    assert owns_resource(actor, owner) is expected


def test_32_3_require_resource_ownership_rejects_none_pair() -> None:
    with pytest.raises(ForbiddenError):
        require_resource_ownership(None, None, is_superuser=False)


# ---------------------------------------------------------------------------
# 33.2: GCRA degradation propagates through rate_policy.consume()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_33_2_gcra_sets_degraded_flag_and_rate_policy_records_fail_open() -> None:
    limiter_no_redis = GCRARateLimiter(redis_client=None)
    res_no_redis = await limiter_no_redis.check_rate_limit("k1", 10, 60)
    assert res_no_redis.degraded is True

    limiter_err = GCRARateLimiter(redis_client=MagicMock())
    with patch.object(limiter_err, "_execute_gcra_script", AsyncMock(side_effect=RuntimeError("redis down"))):
        res_err = await limiter_err.check_rate_limit("k2", 10, 60)
    assert res_err.degraded is True

    fake_degraded = GCRARateLimitResult(
        is_limited=False,
        remaining=10,
        retry_after=0.0,
        reset_at=0.0,
        degraded=True,
    )
    mock_gcra = MagicMock()
    mock_gcra.check_rate_limit = AsyncMock(return_value=fake_degraded)

    with (
        patch("src.app.core.utils.gcra_rate_limit.get_gcra_rate_limiter", return_value=mock_gcra),
        patch("src.app.core.observability.metrics.record_fail_open") as mock_record,
    ):
        is_limited, remaining, retry_after, degraded = await rate_policy_consume("k3", 10, 60)

    assert degraded is True
    assert is_limited is False
    assert remaining == 10
    assert retry_after == 0
    mock_record.assert_called_once_with("rate_limit:gcra_degraded")


# ---------------------------------------------------------------------------
# 33.3: JWT length guard before HMAC cache-key hashing and jwt.decode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_33_3_oversized_jwt_rejected_before_crypto_in_decode_and_extract() -> None:
    oversized_token = "a" * 5000

    with (
        patch("src.app.core.security.jwt_utils._decode_failure_key") as mock_hmac,
        patch("src.app.core.security.jwt_utils.jwt.decode") as mock_decode,
    ):
        assert await decode_verified_token(oversized_token) is None
        mock_hmac.assert_not_called()
        mock_decode.assert_not_called()

    fake_request = SimpleNamespace(
        state=SimpleNamespace(),
        headers={"Authorization": f"Bearer {oversized_token}"},
    )
    with patch("src.app.core.security.jwt_utils.decode_jwt_token", new_callable=AsyncMock) as mock_decode_jwt:
        assert await extract_jwt_claims_to_state(fake_request) is None  # type: ignore[arg-type]
        mock_decode_jwt.assert_not_awaited()


# ---------------------------------------------------------------------------
# 35.3: Security admin router DELETE validation, 503 on failure, and audit()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_35_3_post_whitelist_and_blacklist_raise_503_on_redis_failure() -> None:
    admin = AuthenticatedUser(id=1, email="admin@example.com")
    req = IPAddressRequest(ip_address="203.0.113.5", reason="ops")

    with (
        patch("src.app.modules.security.service.ip_filter_service.add_to_whitelist", AsyncMock(return_value=False)),
        patch("src.app.modules.security.service.audit", new_callable=AsyncMock) as mock_audit,
        pytest.raises(ServiceUnavailableError),
    ):
        await add_ip_to_whitelist(req, admin, SecurityService())
    mock_audit.assert_not_awaited()

    with (
        patch("src.app.modules.security.service.ip_filter_service.add_to_blacklist", AsyncMock(return_value=False)),
        patch("src.app.modules.security.service.audit", new_callable=AsyncMock) as mock_audit,
        pytest.raises(ServiceUnavailableError),
    ):
        await add_ip_to_blacklist(req, admin, SecurityService())
    mock_audit.assert_not_awaited()


def test_35_3_delete_whitelist_and_blacklist_reject_invalid_ip_with_422() -> None:
    app = FastAPI()
    app.include_router(security_router)
    app.dependency_overrides[get_current_superuser] = lambda: AuthenticatedUser(id=1, email="admin@example.com")
    client = TestClient(app)

    r_white = client.delete("/security/admin/ip/whitelist", params={"ip_address": "not-an-ip;FLUSHALL"})
    assert r_white.status_code == 422

    r_black = client.delete("/security/admin/ip/blacklist", params={"ip_address": "not-an-ip"})
    assert r_black.status_code == 422


@pytest.mark.asyncio
async def test_35_3_delete_handlers_validate_direct_calls_and_normalize_ipv6() -> None:
    admin = AuthenticatedUser(id=9, email="admin@example.com")

    with pytest.raises(ValidationError):
        await remove_ip_from_whitelist("not-an-ip", admin, SecurityService())  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        await remove_ip_from_blacklist("not-an-ip", admin, SecurityService())  # type: ignore[arg-type]

    with (
        patch(
            "src.app.modules.security.service.ip_filter_service.remove_from_whitelist", AsyncMock(return_value=True)
        ) as mock_rm,
        patch("src.app.modules.security.service.audit", new_callable=AsyncMock) as mock_audit,
    ):
        resp = await remove_ip_from_whitelist("2001:0db8::0001", admin, SecurityService())  # type: ignore[arg-type]

    assert resp.ip_address == "2001:db8::1"
    mock_rm.assert_awaited_once_with("2001:db8::1")
    mock_audit.assert_awaited_once()
    assert mock_audit.call_args.kwargs["action"] == "security.ip_whitelist_removed"
    assert mock_audit.call_args.kwargs["user_id"] == 9


@pytest.mark.asyncio
async def test_35_3_security_service_emits_audit_for_all_ip_and_ban_mutations() -> None:
    svc = SecurityService()
    with (
        patch("src.app.modules.security.service.ip_filter_service.add_to_whitelist", AsyncMock(return_value=True)),
        patch("src.app.modules.security.service.ip_filter_service.remove_from_whitelist", AsyncMock(return_value=True)),
        patch("src.app.modules.security.service.ip_filter_service.add_to_blacklist", AsyncMock(return_value=True)),
        patch("src.app.modules.security.service.ip_filter_service.remove_from_blacklist", AsyncMock(return_value=True)),
        patch("src.app.modules.security.service.ban_ip", AsyncMock(return_value=True)),
        patch("src.app.modules.security.service.is_ip_banned", AsyncMock(return_value=True)),
        patch("src.app.modules.security.service.unban_ip", AsyncMock(return_value=True)),
        patch("src.app.modules.security.service.audit", new_callable=AsyncMock) as mock_audit,
    ):
        await svc.add_to_whitelist("198.51.100.1", reason="r", expires_at=None, added_by=5)
        await svc.remove_from_whitelist("198.51.100.1", actor_id=5)
        await svc.add_to_blacklist("198.51.100.2", reason="r", expires_at=None, added_by=5)
        await svc.remove_from_blacklist("198.51.100.2", actor_id=5)
        await svc.ban_ip("198.51.100.3", reason="abuse", actor_id=5)
        await svc.unban_ip("198.51.100.3", actor_id=5)

    actions = [call.kwargs["action"] for call in mock_audit.call_args_list]
    assert actions == [
        "security.ip_whitelist_added",
        "security.ip_whitelist_removed",
        "security.ip_blacklist_added",
        "security.ip_blacklist_removed",
        "security.ip_banned",
        "security.ip_unbanned",
    ]
    assert all(call.kwargs["user_id"] == 5 for call in mock_audit.call_args_list)
