"""Regression tests for Unified OCR Remediation Plan — Wave 1 (P1-1 through P1-11)."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import yaml

from src.app.core.config.database import PostgresSettings
from src.app.core.guard import ip_rules as ip_rules_mod
from src.app.core.security import auto_ban as auto_ban_mod
from src.app.core.security.api_key_identity import (
    _API_KEY_FIRST_SEEN,
    _API_KEY_TTL_REFRESH_THROTTLE,
    API_KEY_CACHE_MAX_SLIDING_AGE,
    API_KEY_CACHE_TTL,
    resolve_api_key_identity,
)
from src.app.modules.storage.admin import StorageAdminService
from src.app.modules.storage.schemas import StorageProviderType as SchemaProviderType
from src.app.modules.storage.schemas import StorageSettingsUpdate, _storage_root

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# P1-1 (R2-54): Credential-less switch to LOCAL seeds valid encrypted base_path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave1_p1_1_switch_to_local_seeds_usable_tenant_base_path() -> None:
    db = AsyncMock()
    tid = uuid4()
    service = StorageAdminService(db)
    current = SimpleNamespace(
        tenant_id=tid,
        provider="s3",
        bucket_name="cloud-bucket",
        region="eu-west-1",
        credentials_encrypted=b"enc-s3-creds",
        max_file_size_mb=10,
        allowed_file_types=None,
        max_file_count=100,
        storage_quota_bytes=1024,
        updated_at=datetime.now(UTC),
    )
    with (
        patch.object(service, "get_settings_or_raise", AsyncMock(return_value=current)),
        patch("src.app.modules.storage.admin.close_tenant_cached_providers", AsyncMock()),
    ):
        updated = await service.update_settings(tid, StorageSettingsUpdate(provider=SchemaProviderType.LOCAL))

    assert updated.provider == "local"
    assert updated.credentials_encrypted is not None
    creds = service._decrypt_credentials(updated)
    expected_base = str((_storage_root() / str(tid)).resolve())
    assert creds["base_path"] == expected_base
    provider = service.get_provider_for_settings(updated)
    assert provider is not None


# ---------------------------------------------------------------------------
# P1-2 (R2-55): RLS conftest registered & CI uses NOBYPASSRLS role
# ---------------------------------------------------------------------------


def test_wave1_p1_2_rls_fixtures_registered_and_ci_uses_nobypassrls_role() -> None:
    import ast

    db_conftest = (REPO_ROOT / "tests/integration/core/db/conftest.py").read_text("utf-8")
    assert "tests.integration.conftest_rls" in db_conftest
    tree = ast.parse(db_conftest)
    assigned_names = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert "pytest_plugins" not in assigned_names

    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/tests.yml").read_text("utf-8"))
    steps = workflow["jobs"]["tests"]["steps"]
    provision_steps = [
        s
        for s in steps
        if "NOBYPASSRLS" in str(s.get("name", "")) or "NOBYPASSRLS" in str(s.get("run", ""))
    ]
    assert provision_steps, "CI must provision a NOBYPASSRLS role for FORCE RLS tests"

    rls_steps = [s for s in steps if "FORCE RLS" in str(s.get("name", "")) and "pytest" in str(s.get("run", ""))]
    assert len(rls_steps) == 1
    rls_env = rls_steps[0]["env"]
    assert rls_env["POSTGRES_USER"] == "rls_test_user"
    assert "rls_test_user:" in rls_env["TEST_DATABASE_URL"]


# ---------------------------------------------------------------------------
# P1-4 (R1-74): Sliding TTL stops refreshing after API_KEY_CACHE_MAX_SLIDING_AGE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave1_p1_4_api_key_sliding_ttl_bounded_by_max_age() -> None:
    _API_KEY_TTL_REFRESH_THROTTLE.clear()
    _API_KEY_FIRST_SEEN.clear()

    fresh_payload = json.dumps(
        {
            "user_id": 10,
            "tenant_id": str(uuid4()),
            "key_id": 22,
            "scopes": ["read"],
            "is_active": True,
            "cached_at": time.time() - 10,
        }
    )
    stale_payload = json.dumps(
        {
            "user_id": 10,
            "tenant_id": str(uuid4()),
            "key_id": 22,
            "scopes": ["read"],
            "is_active": True,
            "cached_at": time.time() - (API_KEY_CACHE_MAX_SLIDING_AGE + 30),
        }
    )

    expire_mock = AsyncMock(return_value=True)
    with (
        patch("src.app.core.security.api_key_identity.cache_client.get", AsyncMock(return_value=fresh_payload)),
        patch("src.app.core.security.api_key_identity.cache_client.expire", expire_mock),
    ):
        ident = await resolve_api_key_identity("sk_live_fresh_window_1")
    assert ident is not None
    expire_mock.assert_awaited_once()
    assert expire_mock.await_args.args[1] == API_KEY_CACHE_TTL

    expire_mock.reset_mock()
    _API_KEY_TTL_REFRESH_THROTTLE.clear()
    with (
        patch("src.app.core.security.api_key_identity.cache_client.get", AsyncMock(return_value=stale_payload)),
        patch("src.app.core.security.api_key_identity.cache_client.expire", expire_mock),
    ):
        ident_stale = await resolve_api_key_identity("sk_live_stale_window_2")
    assert ident_stale is not None
    # Past max sliding age: still serves current cache entry until expiry, but MUST NOT extend TTL
    expire_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# P1-7 (R2-41 / R2-42): Canonical IPv4/IPv6 on read, write & negative cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave1_p1_7_ip_rules_and_auto_ban_canonicalize_reads_and_writes() -> None:
    store: dict[str, str] = {}

    class _FakePipe:
        def __init__(self) -> None:
            self._keys: list[str] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def exists(self, key: str) -> None:
            self._keys.append(key)

        async def execute(self) -> list[int]:
            return [1 if k in store else 0 for k in self._keys]

    fake_redis = MagicMock()

    async def _set(key: str, value: str) -> bool:
        store[key] = value
        return True

    async def _get(key: str) -> str | None:
        return store.get(key)

    async def _exists(key: str) -> int:
        return 1 if key in store else 0

    async def _delete(key: str) -> int:
        return 1 if store.pop(key, None) is not None else 0

    fake_redis.set = AsyncMock(side_effect=_set)
    fake_redis.get = AsyncMock(side_effect=_get)
    fake_redis.exists = AsyncMock(side_effect=_exists)
    fake_redis.delete = AsyncMock(side_effect=_delete)
    fake_redis.ttl = AsyncMock(return_value=60)
    fake_redis.pipeline = MagicMock(side_effect=lambda *a, **kw: _FakePipe())

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _fake_client():
        yield fake_redis

    ip_rules_mod._ip_status_negative_cache.clear()
    svc = ip_rules_mod.IPFilterService()
    with (
        patch.object(ip_rules_mod, "get_redis_client", _fake_client),
        patch.object(ip_rules_mod, "_publish_ip_status_l1_invalidation", AsyncMock()),
        patch.object(ip_rules_mod.settings.security, "IP_BLACKLIST_ENABLED", True),
        patch.object(ip_rules_mod.settings.security, "IP_WHITELIST_ENABLED", True),
    ):
        # Populate negative cache with non-canonical IPv6 form
        assert await svc.check_ip_status("2001:0db8::0001") == (False, False)
        assert "2001:db8::1" in ip_rules_mod._ip_status_negative_cache
        # Blacklist using canonical form -> must evict negative cache & match non-canonical read
        assert await svc.add_to_blacklist("2001:db8::1", reason="abuse") is True
        assert await svc.is_blacklisted("2001:0db8::0001") is True
        assert await svc.check_ip_status("2001:0db8::0001") == (True, False)
        # IPv4-mapped IPv6 matches IPv4
        assert await svc.add_to_whitelist("1.2.3.4") is True
        assert await svc.is_whitelisted("::ffff:1.2.3.4") is True

    # Auto-ban read/unban parity on non-canonical IPv6
    auto_ban_mod._ban_negative_cache.clear()
    store["security:ban:2001:db8::1"] = "rate_limit"
    with (
        patch.object(auto_ban_mod, "get_redis", return_value=fake_redis),
        patch.object(auto_ban_mod, "_publish_ban_l1_invalidation", AsyncMock()),
    ):
        assert await auto_ban_mod.is_ip_banned("2001:0db8::0001") is True
        assert await auto_ban_mod.unban_ip("2001:0db8::0001") is True
        assert await auto_ban_mod.is_ip_banned("2001:db8::1") is False


# ---------------------------------------------------------------------------
# P1-11 (R2-34): POSTGRES_URL missing scheme redacts credentials & fails fast
# ---------------------------------------------------------------------------


def test_wave1_p1_11_postgres_url_missing_scheme_redacts_password_and_fails_fast() -> None:
    with pytest.raises(ValueError) as exc_info:
        PostgresSettings(
            POSTGRES_USER="u",
            POSTGRES_PASSWORD=None,
            POSTGRES_URL="user:SuperSecretPass99@db.internal:5432/mydb",
        )
    msg = str(exc_info.value)
    assert "Unsupported POSTGRES_URL scheme: <missing>" in msg
    assert "SuperSecretPass99" not in msg


# ---------------------------------------------------------------------------
# P1-3 (R2-56 / R2-37): Outbox local fallback + uniform password-reset fail-closed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave1_p1_3_outbox_local_vs_prod_and_password_reset_no_oracle() -> None:
    from src.app.core.config import EnvironmentOption, settings
    from src.app.core.env_validator import EnvironmentValidator, ValidationSeverity
    from src.app.core.events.outbox import protect_outbox_payload
    from src.app.core.security.encryption import reset_encryption_caches
    from src.app.modules.auth.services.passwords import PasswordLifecycleService
    from src.app.shared.exceptions import ServiceUnavailableError

    sample = {"to_email": "a@example.com", "context": {"reset_link": "https://app.example.com/reset?token=abc"}}

    # Local dev without ENCRYPTION_KEY degrades gracefully instead of crashing with ValueError
    with (
        patch.object(settings.env, "ENVIRONMENT", EnvironmentOption.LOCAL),
        patch.object(settings.crypt, "ENCRYPTION_KEY", None),
    ):
        reset_encryption_caches()
        local_out = protect_outbox_payload(sample)
        assert local_out["context"]["reset_link"] == sample["context"]["reset_link"]

    # Production without ENCRYPTION_KEY fails closed with ServiceUnavailableError (not raw ValueError)
    with (
        patch.object(settings.env, "ENVIRONMENT", EnvironmentOption.PRODUCTION),
        patch.object(settings.crypt, "ENCRYPTION_KEY", None),
    ):
        reset_encryption_caches()
        with pytest.raises(ServiceUnavailableError):
            protect_outbox_payload(sample)
    reset_encryption_caches()

    # env_validator flags empty FRONTEND_URL as ERROR in production
    with (
        patch.dict("os.environ", {"ENVIRONMENT": "production", "FRONTEND_URL": ""}, clear=False),
        patch.object(settings.app, "FRONTEND_URL", ""),
    ):
        res = EnvironmentValidator._check_production_settings()
        fe_errors = [r for r in res if r.key == "FRONTEND_URL" and r.severity == ValidationSeverity.ERROR]
        assert len(fe_errors) == 1

    # request_password_reset fails uniformly BEFORE querying user when FRONTEND_URL is empty
    pw_svc = PasswordLifecycleService()
    with (
        patch.object(settings.app, "FRONTEND_URL", "   "),
        patch("src.app.modules.auth.services.passwords.UserDirectory.active", AsyncMock()) as mock_active,
        pytest.raises(ServiceUnavailableError),
    ):
        await pw_svc.request_password_reset("nonexistent@example.com", AsyncMock())
    mock_active.assert_not_awaited()


# ---------------------------------------------------------------------------
# P1-5 (R1-75 / R1-33 / R1-34): consume_step_up_nonce fails closed on Redis outage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave1_p1_5_consume_step_up_nonce_fails_closed_without_or_on_redis_error() -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    from src.app.modules.auth.services.step_up import (
        consume_step_up_nonce,
        issue_step_up_token,
        verify_step_up_token,
    )
    from src.app.shared.exceptions import UnauthorizedError

    tok = issue_step_up_token(user_id=42, session_jti="jti-1", method="password")
    payload = verify_step_up_token(tok, user_id=42, session_jti="jti-1")

    # Missing Redis fails closed (401 step_up_token_unverifiable)
    with patch("src.app.core.redis_provider.get_redis", return_value=None):
        with pytest.raises(UnauthorizedError):
            await consume_step_up_nonce(payload)

    # Redis error fails closed
    broken_redis = AsyncMock()
    broken_redis.set = AsyncMock(side_effect=RedisConnectionError("redis down"))
    with pytest.raises(UnauthorizedError):
        await consume_step_up_nonce(payload, redis_client=broken_redis)


# ---------------------------------------------------------------------------
# P1-6 (R1-77 / R1-69): GDPR anonymize_user scrubs cross-tenant audit logs & username
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave1_p1_6_gdpr_anonymize_scrubs_cross_tenant_audit_and_username() -> None:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    import src.app.models  # noqa: F401
    from src.app.core.db.database import Base
    from src.app.modules.audit_logs.models import AuditLog
    from src.app.modules.tenants.gdpr_service import GDPRService
    from src.app.modules.tenants.models import Tenant
    from src.app.modules.users.models import User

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
            t_home = Tenant(name="Home Org", slug="home-org", is_active=True)
            t_other = Tenant(name="Other Org", slug="other-org", is_active=True)
            session.add_all([t_home, t_other])
            await session.flush()

            user = User(
                name="Alice Example",
                username="alice_cross_tenant",
                email="alice.cross@example.com",
                hashed_password="hashed_pw_value",
                tenant_id=t_home.id,
                is_active=True,
            )
            admin = User(
                name="Admin Other",
                username="admin_other",
                email="admin.other@example.com",
                hashed_password="hashed_pw_value",
                tenant_id=t_other.id,
                is_active=True,
            )
            session.add_all([user, admin])
            await session.flush()

            # Cross-tenant audit log authored by user in t_other
            log_authored = AuditLog(
                tenant_id=t_other.id,
                user_id=user.id,
                action="workspace.action",
                entity_type="project",
                entity_id="p-1",
                ip_address="203.0.113.10",
                user_agent="Mozilla/5.0",
                details={"email": "alice.cross@example.com"},
            )
            # Cross-tenant audit log authored by admin referencing ONLY username on non-user entity
            log_username_ref = AuditLog(
                tenant_id=t_other.id,
                user_id=admin.id,
                action="role.updated",
                entity_type="role",
                entity_id="r-1",
                ip_address="198.51.100.2",
                user_agent="AdminAgent/1.0",
                details={"target_username": "alice_cross_tenant", "role": "editor"},
            )
            session.add_all([log_authored, log_username_ref])
            await session.commit()

            svc = GDPRService(session)
            with patch.object(svc, "_post_anonymize_side_effects", AsyncMock()):
                await svc.anonymize_user(user_id=user.id, tenant_id=t_home.id, actor_user_id=user.id)

            refreshed_authored = (
                await session.execute(select(AuditLog).where(AuditLog.id == log_authored.id))
            ).scalar_one()
            refreshed_ref = (
                await session.execute(select(AuditLog).where(AuditLog.id == log_username_ref.id))
            ).scalar_one()

            assert refreshed_authored.ip_address is None
            assert refreshed_authored.user_agent is None
            assert refreshed_authored.details["email"] == "[REDACTED]"
            assert refreshed_ref.details["target_username"] == "[REDACTED]"
            assert refreshed_ref.details["role"] == "editor"
            assert refreshed_ref.ip_address == "198.51.100.2"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P1-8 (R1-65 / R1-66 / R1-67): switch_workspace carries auth_time, RESERVED_CLAIMS,
# and _user_has_totp_mfa fails closed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave1_p1_8_auth_time_forging_blocked_and_totp_check_fails_closed() -> None:
    import jwt

    from src.app.modules.auth.services.step_up import _user_has_totp_mfa
    from src.app.modules.auth.services.tokens import TokenIssuer
    from src.app.shared.exceptions import UnauthorizedError

    # 1. Forged auth_time in create_token_pair is overwritten with current time
    forged_future = time.time() + 999_999
    access, _refresh = await TokenIssuer.create_token_pair(
        {"sub": "u1", "auth_time": forged_future}
    )
    claims = jwt.decode(access, options={"verify_signature": False})
    assert claims["auth_time"] < forged_future - 1000

    # 2. _user_has_totp_mfa fails closed when db is not a concrete AsyncSession
    with pytest.raises(UnauthorizedError):
        await _user_has_totp_mfa(MagicMock(), user_id=42)


# ---------------------------------------------------------------------------
# P1-9 (R2-52 / R2-53): Multi-Org GDPR password step-up funnels through step_up.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave1_p1_9_gdpr_step_up_resolves_multi_org_member_via_shared_choke_point() -> None:
    from src.app.modules.tenants import GDPRAnonymizeRequest
    from src.app.modules.users.router import _verify_gdpr_step_up

    workspace_tid = uuid4()
    ctx = SimpleNamespace(
        is_superuser=False,
        user_id=55,
        user=SimpleNamespace(),
        request=SimpleNamespace(state=SimpleNamespace(jwt_payload={"auth_time": time.time() - 3600})),
        db=AsyncMock(),
        require_tenant=lambda: SimpleNamespace(tenant_id=workspace_tid),
    )

    with (
        patch("src.app.core.security.budgets.check", AsyncMock()) as mock_budget,
        patch(
            "src.app.modules.users.directory.UserDirectory.member",
            AsyncMock(return_value=SimpleNamespace(hashed_password="hashed_pw", is_active=True)),
        ) as mock_member,
        patch("src.app.core.security.verify_password", AsyncMock(return_value=True)),
    ):
        await _verify_gdpr_step_up(ctx, GDPRAnonymizeRequest(password="ValidPass1!"))  # type: ignore[arg-type]

    mock_budget.assert_awaited_once()
    mock_member.assert_awaited_once_with(id=55, tenant_id=workspace_tid)


# ---------------------------------------------------------------------------
# P1-10 (R1-56 / R1-57): rotate_session checks session BEFORE blacklisting &
# migrates pre-sid legacy refresh tokens
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave1_p1_10_rotate_session_rejects_missing_before_blacklist_and_migrates_legacy_sid() -> None:
    from src.app.modules.auth.services.tokens import TokenIssuer
    from src.app.shared.exceptions import UnauthorizedError

    user = {"id": 9, "username": "bob", "email": "bob@example.com", "tenant_id": str(uuid4())}
    token_data = TokenIssuer.build_token_data("bob", user)

    # 1. Evicted session: register_login_session raises 401 BEFORE blacklist_token or rotation marker!
    blacklist_mock = AsyncMock()
    cache_set_mock = AsyncMock()
    with (
        patch("src.app.core.cache.client.cache_client.set_nx", AsyncMock(return_value=True)),
        patch("src.app.core.cache.client.cache_client.release_lock_if_owned", AsyncMock(return_value=True)),
        patch("src.app.core.cache.client.cache_client.set", cache_set_mock),
        patch("src.app.core.security.blacklist_token", blacklist_mock),
        patch(
            "src.app.modules.auth.services.tokens.register_login_session",
            AsyncMock(side_effect=UnauthorizedError("Session has been revoked.")),
        ) as reg_mock,
    ):
        with pytest.raises(UnauthorizedError, match="Session has been revoked"):
            await TokenIssuer.rotate_session(
                token_data=token_data,
                old_refresh_payload={"jti": "old-jti-1", "sid": "evicted-sid", "exp": time.time() + 300},
                old_refresh_token="old.refresh.jwt",
                user=user,
                db=AsyncMock(),
            )
    assert reg_mock.await_args.kwargs["refresh"] is True
    assert reg_mock.await_args.kwargs["session_id"] == "evicted-sid"
    blacklist_mock.assert_not_awaited()
    cache_set_mock.assert_not_awaited()

    # 2. Legacy pre-sid token (sid is None): refresh=False so session migrates instead of 401
    with (
        patch("src.app.core.cache.client.cache_client.set_nx", AsyncMock(return_value=True)),
        patch("src.app.core.cache.client.cache_client.release_lock_if_owned", AsyncMock(return_value=True)),
        patch("src.app.core.cache.client.cache_client.set", AsyncMock()),
        patch("src.app.core.security.blacklist_token", AsyncMock()) as bl_legacy,
        patch(
            "src.app.modules.auth.services.tokens.register_login_session",
            AsyncMock(),
        ) as reg_legacy,
    ):
        issued = await TokenIssuer.rotate_session(
            token_data=token_data,
            old_refresh_payload={"jti": "legacy-jti-1", "exp": time.time() + 300},
            old_refresh_token="legacy.refresh.jwt",
            user=user,
            db=AsyncMock(),
        )
    assert issued.access_token
    assert reg_legacy.await_args.kwargs["refresh"] is False
    assert reg_legacy.await_args.kwargs["session_id"] is None
    bl_legacy.assert_awaited_once()

