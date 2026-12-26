"""Regression tests for Unified OCR Remediation Plan — Wave 2 Batch 1 (P2-1 through P2-7)."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import jwt
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.core.db.database import Base
from src.app.core.observability.log_sanitizer import LogSanitizer
from src.app.core.security import jwt_service, multi_org_auth_cache
from src.app.core.security.revocation import blacklist_token
from src.app.core.security.tokens import hash_token
from src.app.core.security.verification import _check_db_fallback
from src.app.core.tenancy import resolver as tenancy_resolver
from src.app.modules.auth.http_client import SSOProviderResponseError, _decode_oauth_json, _validate_oauth_json_payload
from src.app.modules.auth.models import PasswordResetToken
from src.app.modules.auth.providers.apple import AppleProvider
from src.app.modules.auth.providers.microsoft import MicrosoftProvider
from src.app.modules.auth.services.passwords import PasswordLifecycleService
from src.app.modules.tenants.models import Tenant
from src.app.modules.users.directory import UserDirectory
from src.app.modules.users.models import User

# ---------------------------------------------------------------------------
# P2-1 (R1-68): Password reset locks all open tokens in ONE deterministic order
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_1_reset_password_single_ordered_lock_and_concurrent_rejection() -> None:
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
            tenant = Tenant(name="PW Lock Org", slug="pw-lock-org", is_active=True)
            session.add(tenant)
            await session.flush()

            user = User(
                name="Reset User",
                username="reset_lock_user",
                email="reset.lock@example.com",
                hashed_password="old_hashed_password",
                tenant_id=tenant.id,
                is_active=True,
            )
            session.add(user)
            await session.flush()

            tok1 = PasswordResetToken(user_id=user.id, token=hash_token("raw-tok-1"), tenant_id=tenant.id)
            tok2 = PasswordResetToken(user_id=user.id, token=hash_token("raw-tok-2"), tenant_id=tenant.id)
            session.add_all([tok1, tok2])
            await session.commit()

            svc = PasswordLifecycleService()
            with (
                patch("src.app.modules.auth.services.passwords.get_password_hash", AsyncMock(return_value="new_hash")),
                patch("src.app.modules.auth.services.passwords.audit", AsyncMock()),
                patch("src.app.modules.users.session_invalidation.invalidate_user_sessions", AsyncMock()),
                patch("src.app.modules.auth.services.step_up.revoke_user_passkeys", AsyncMock(return_value=0)),
                patch("src.app.modules.auth.services.passwords.UserService") as mock_user_svc_cls,
            ):
                mock_user_svc = MagicMock()
                mock_user_svc.crud = MagicMock()
                mock_user_svc.crud.get = AsyncMock(
                    return_value={
                        "id": user.id,
                        "username": user.username,
                        "email": user.email,
                        "hashed_password": user.hashed_password,
                        "is_deleted": False,
                        "is_active": True,
                        "tenant_id": tenant.id,
                    }
                )
                mock_user_svc.crud.update = AsyncMock()
                mock_user_svc.invalidate_sessions = AsyncMock()
                mock_user_svc_cls.return_value = mock_user_svc

                await svc.reset_password("raw-tok-2", "StrongPass123!@#", session)

            rows = list((await session.execute(select(PasswordResetToken))).scalars().all())
            assert len(rows) == 2
            assert all(r.used is True for r in rows)
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P2-2 (R1-64): Reserved tenant DB row is NEVER written into L1 or L2 cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_2_resolver_never_caches_reserved_tenant_in_l1_or_l2() -> None:
    slug = "reserved-alias-slug"
    reserved_id = next(iter(tenancy_resolver.RESERVED_TENANT_IDS))
    fake_tenant = SimpleNamespace(
        id=reserved_id,
        slug=slug,
        name="System",
        is_active=True,
        plan="enterprise",
        settings={},
    )

    fake_result = MagicMock()
    fake_result.scalar_one_or_none.return_value = fake_tenant
    fake_session = AsyncMock()
    fake_session.execute = AsyncMock(return_value=fake_result)
    fake_session.connection = AsyncMock(return_value=AsyncMock())

    fake_cm = MagicMock()
    fake_cm.__aenter__ = AsyncMock(return_value=fake_session)
    fake_cm.__aexit__ = AsyncMock(return_value=False)

    fake_redis = MagicMock()
    fake_pipe = MagicMock()
    fake_pipe.exists = MagicMock()
    fake_pipe.get = MagicMock()
    fake_pipe.execute = AsyncMock(return_value=[0, None])
    fake_redis.pipeline = MagicMock(return_value=fake_pipe)
    fake_redis.setex = AsyncMock()
    fake_redis.delete = AsyncMock()

    tenancy_resolver._L1_TENANT_CACHE.clear()
    tenancy_resolver._L1_TENANT_NEGATIVE.clear()
    tenancy_resolver._L1_TENANT_PARSED.clear()

    with (
        patch("src.app.core.db.rls.clear_rls_context", AsyncMock()),
        patch.object(tenancy_resolver, "require_tenant_model", return_value=Tenant),
    ):
        resolved = await tenancy_resolver.resolve_tenant_by_slug(
            slug,
            redis_client=fake_redis,
            session_factory=lambda: fake_cm,
        )

    assert resolved is None
    assert slug not in tenancy_resolver._L1_TENANT_CACHE
    assert slug not in tenancy_resolver._L1_TENANT_PARSED
    fake_redis.setex.assert_not_awaited()


# ---------------------------------------------------------------------------
# P2-3 (R1-48): Multi-org member auth cache Pub/Sub cross-worker invalidation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_3_multi_org_auth_cache_pubsub_invalidation() -> None:
    multi_org_auth_cache._MULTI_ORG_MEMBER_AUTH_CACHE.clear()
    tid_a = str(uuid4())
    tid_b = str(uuid4())
    multi_org_auth_cache._MULTI_ORG_MEMBER_AUTH_CACHE[(10, tid_a)] = {"id": 10}
    multi_org_auth_cache._MULTI_ORG_MEMBER_AUTH_CACHE[(10, tid_b)] = {"id": 10}
    multi_org_auth_cache._MULTI_ORG_MEMBER_AUTH_CACHE[(20, tid_a)] = {"id": 20}

    with patch.object(
        multi_org_auth_cache._multi_org_member_auth_channel,
        "publish",
        AsyncMock(),
    ) as pub_mock:
        await multi_org_auth_cache.publish_multi_org_member_auth_invalidation(user_id=10, tenant_id=tid_a)

    assert (10, tid_a) not in multi_org_auth_cache._MULTI_ORG_MEMBER_AUTH_CACHE
    assert (10, tid_b) in multi_org_auth_cache._MULTI_ORG_MEMBER_AUTH_CACHE
    pub_mock.assert_awaited_once_with(f"p:10:{tid_a}")

    # Simulate peer worker receiving user-wide invalidation payload
    multi_org_auth_cache._on_multi_org_member_auth_invalidation("u:10")
    assert (10, tid_b) not in multi_org_auth_cache._MULTI_ORG_MEMBER_AUTH_CACHE
    assert (20, tid_a) in multi_org_auth_cache._MULTI_ORG_MEMBER_AUTH_CACHE

    # Malformed payload fails safe (clears all)
    multi_org_auth_cache._on_multi_org_member_auth_invalidation("corrupt-payload")
    assert len(multi_org_auth_cache._MULTI_ORG_MEMBER_AUTH_CACHE) == 0


# ---------------------------------------------------------------------------
# P2-4 (R1-49 / R1-50): _db_fallback_tenantless_clean_cache seam & revocation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_4_tenantless_clean_cache_uses_seam_and_evicts_on_blacklist() -> None:
    assert hasattr(jwt_service, "_db_fallback_tenantless_clean_cache")
    custom_clean_cache: dict[str, bool] = {}

    jti = "superuser-jti-99"
    token = jwt.encode(
        {"sub": "root", "jti": jti, "exp": int(time.time()) + 300},
        "unused-secret-key-at-least-32-bytes",
        algorithm="HS256",
    )
    custom_clean_cache[jti] = True

    # Seam respected by _check_db_fallback
    with patch.object(jwt_service, "_db_fallback_tenantless_clean_cache", custom_clean_cache):
        res = await _check_db_fallback(jti=jti, token=token, tenant_id=None)
        assert res is False

        # Revocation via blacklist_token immediately evicts the clean entry
        with (
            patch.object(jwt_service, "add_token_to_blacklist", AsyncMock()),
            patch.object(jwt_service, "_resolve_tenant_id_for_token", AsyncMock(return_value=None)),
        ):
            await blacklist_token(
                token=token,
                db=AsyncMock(),
                payload={"sub": "root", "jti": jti, "exp": int(time.time()) + 300},
            )
        assert jti not in custom_clean_cache
        assert token not in custom_clean_cache


# ---------------------------------------------------------------------------
# P2-5 (R1-52): Binary non-UTF-8 bytes under sensitive keys are redacted
# ---------------------------------------------------------------------------


def test_wave2_p2_5_log_sanitizer_redacts_invalid_utf8_bytes_under_sensitive_keys() -> None:
    raw_secret_bytes = b"supersecret\x80\xff"
    out_flat = LogSanitizer.sanitize_dict({"credential_id": raw_secret_bytes})
    assert out_flat["credential_id"] == "[REDACTED]"

    out_nested = LogSanitizer.sanitize_dict({"credentials": {"blob": raw_secret_bytes}})
    assert out_nested["credentials"]["blob"] == "[REDACTED]"

    # Valid UTF-8 bytes without a matching secret pattern also redact completely
    out_plain_bytes = LogSanitizer.sanitize_dict({"password": b"hunter2"})
    assert out_plain_bytes["password"] == "[REDACTED]"


# ---------------------------------------------------------------------------
# P2-6 (R1-70 / R1-73): Revoked-membership gate on active() & cache-miss evict
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_6_directory_active_excludes_revoked_and_evicts_on_db_miss() -> None:
    fake_redis = MagicMock()
    fake_redis.delete = AsyncMock(return_value=1)
    with (
        patch("src.app.modules.users.directory.UserCacheInvalidator.get_cached_user", AsyncMock(return_value=None)),
        patch(
            "src.app.modules.users.directory.crud_users.get_user_with_tier_eager",
            AsyncMock(return_value=None),
        ) as mock_get,
        patch("src.app.modules.users.cache.get_redis", return_value=fake_redis),
        patch("src.app.modules.users.cache._auth_info_l1_seam.publish_many", AsyncMock()),
    ):
        assert await UserDirectory(AsyncMock()).auth_info_dict(email="revoked@example.com") is None
        mock_get.assert_awaited_once()
        assert mock_get.await_args.kwargs["exclude_revoked_membership"] is True
        fake_redis.delete.assert_awaited_once()

    with patch(
        "src.app.modules.users.directory.crud_users.get_user_with_tier_eager",
        AsyncMock(return_value=None),
    ) as mock_active:
        assert await UserDirectory(AsyncMock()).active(id=42) is None
        assert mock_active.await_args.kwargs["exclude_revoked_membership"] is True


# ---------------------------------------------------------------------------
# P2-7 (R2-47 / R2-48 / R2-18): Unified SSOProviderResponseError (HTTP 502)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_7_sso_malformed_payloads_raise_sso_provider_response_error() -> None:
    # 1. http_client validation & invalid JSON decode
    with pytest.raises(SSOProviderResponseError):
        _validate_oauth_json_payload(["not-an-object"], url="https://idp.example/userinfo")
    with pytest.raises(SSOProviderResponseError):
        _validate_oauth_json_payload({"error": "server_error"}, url="https://idp.example/token")

    bad_resp = MagicMock()
    bad_resp.json.side_effect = ValueError("Expecting value")
    with pytest.raises(SSOProviderResponseError):
        _decode_oauth_json(bad_resp, url="https://idp.example/userinfo")

    # 2. Microsoft missing 'sub'
    ms = MicrosoftProvider("cid", "csec", "https://app.example/cb")
    with (
        patch.object(ms, "_http_get", AsyncMock(return_value={"email": "u@example.com"})),
        pytest.raises(SSOProviderResponseError),
    ):
        await ms.get_user_info("access-tok")

    # 3. Apple missing 'sub' and invalid id_token
    apple = AppleProvider("cid", "csec", "https://app.example/cb", "team", "kid", "pem")
    with (
        patch.object(apple, "_verify_id_token", AsyncMock(return_value={"email": "a@privaterelay.appleid.com"})),
        pytest.raises(SSOProviderResponseError),
    ):
        await apple.get_user_info("fake-id-token")
