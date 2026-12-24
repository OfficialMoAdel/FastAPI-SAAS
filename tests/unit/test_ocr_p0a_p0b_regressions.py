"""Regression tests for OCR Audit Wave P0-A and P0-B security & migration fixes."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.principal import AuthenticatedUser
from src.app.core.security.api_key_identity import (
    _API_KEY_TTL_REFRESH_THROTTLE,
    API_KEY_CACHE_TTL,
    resolve_api_key_identity,
)
from src.app.core.tenancy.context import NO_TENANT
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.modules.auth.schemas import StepUpIssueRequest
from src.app.modules.auth.services import sso as sso_module
from src.app.modules.auth.services.sso import SSOService
from src.app.modules.auth.services.step_up import issue_step_up_for_user, revoke_user_passkeys
from src.app.modules.auth.services.tokens import TokenIssuer
from src.app.modules.tenants.membership_schemas import TenantMembershipCreate
from src.app.modules.tenants.membership_service import TenantMembershipService
from src.app.modules.users.directory import UserDirectory
from src.app.modules.users.router import _verify_gdpr_step_up
from src.app.modules.users.schemas import UserUpdate
from src.app.modules.users.service import UserService
from src.app.modules.webhooks.http_client import SSRFSafePoolTransport
from src.app.shared.exceptions import ForbiddenError, UnauthorizedError, ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# P0-A: Consolidated 8 origin layers (01..08), all revision IDs <= 32 chars, _PG_MANAGED_INDEXES
# ---------------------------------------------------------------------------


def test_p0a_migrations_consolidated_eight_layers_and_env_managed_indexes() -> None:
    import importlib

    versions_dir = REPO_ROOT / "src/migrations/versions"
    migration_files = sorted(p.name for p in versions_dir.glob("*.py") if p.name != "__init__.py")
    expected_files = [
        "01_foundation.py",
        "02_authentication.py",
        "03_access_control.py",
        "04_billing.py",
        "05_content_storage.py",
        "06_ai_features.py",
        "07_observability.py",
        "08_enable_rls_policies.py",
    ]
    assert migration_files == expected_files

    for fname in expected_files:
        mod = importlib.import_module(f"src.migrations.versions.{fname[:-3]}")
        assert len(mod.revision) <= 32, f"revision {mod.revision!r} exceeds VARCHAR(32)"

    m01 = (versions_dir / "01_foundation.py").read_text(encoding="utf-8")
    assert '"uq_tenants_lower_slug"' in m01
    assert '"idx_tenants_slug_lower"' not in m01
    assert 'sa.text("lower(email)")' in m01
    assert 'sa.text("lower(username)")' in m01
    assert 'sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("false"))' in m01

    m02 = (versions_dir / "02_authentication.py").read_text(encoding="utf-8")
    assert 'sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"))' in m02

    m03 = (versions_dir / "03_access_control.py").read_text(encoding="utf-8")
    assert "uq_tenant_invitations_pending_tenant_email" in m03
    assert "uq_tenant_memberships_user_default" in m03

    m06 = (versions_dir / "06_ai_features.py").read_text(encoding="utf-8")
    assert "uq_ai_settings_tenant_user" in m06
    assert 'op.create_index("ix_ai_settings_user_id", "ai_settings", ["user_id"], unique=False)' in m06
    assert "server_default=sa.text(\"'gemma3'\")" in m06
    assert 'server_default=sa.text("2048")' in m06

    env_src = (REPO_ROOT / "src/migrations/env.py").read_text(encoding="utf-8")
    assert '"idx_tenants_slug_lower"' not in env_src
    for idx in (
        "uq_tenant_invitations_pending_tenant_email",
        "uq_tenant_memberships_user_default",
        "uq_tenants_lower_slug",
        "uq_user_email_tenant",
        "uq_user_username_tenant",
    ):
        assert f'"{idx}"' in env_src


# ---------------------------------------------------------------------------
# P0-B (R1-80 + EX-2 + R1-60 + R1-83 + R1-61): auth_time, Step-Up, Passkeys
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_80_create_and_rotate_token_pair_preserves_immutable_auth_time() -> None:
    import jwt

    token_data = {"sub": "alice", "tenant_id": str(uuid4()), "token_version": 1}
    access_tok, refresh_tok = await TokenIssuer.create_token_pair(token_data)
    access_claims = jwt.decode(access_tok, options={"verify_signature": False})
    refresh_claims = jwt.decode(refresh_tok, options={"verify_signature": False})

    assert isinstance(access_claims.get("auth_time"), int | float)
    assert refresh_claims["auth_time"] == access_claims["auth_time"]

    # Simulate an old login (10 minutes ago) being rotated now:
    old_auth_time = time.time() - 600
    old_refresh_payload = {
        "sid": refresh_claims["sid"],
        "absolute_exp": refresh_claims["absolute_exp"],
        "iat": old_auth_time,
        "auth_time": old_auth_time,
    }
    rot_access, rot_refresh = await TokenIssuer.rotate_token_pair(token_data, old_refresh_payload)
    rot_access_claims = jwt.decode(rot_access, options={"verify_signature": False})
    rot_refresh_claims = jwt.decode(rot_refresh, options={"verify_signature": False})

    # Access token's iat is fresh, but auth_time stays pinned to original login time!
    assert rot_access_claims["iat"] > old_auth_time + 500
    assert rot_access_claims["auth_time"] == old_auth_time
    assert rot_refresh_claims["auth_time"] == old_auth_time


@pytest.mark.asyncio
async def test_r1_80_and_ex2_reject_fresh_iat_without_auth_time() -> None:
    iat_only_req = MagicMock()
    iat_only_req.state = SimpleNamespace(jwt_payload={"jti": "jti-rot-1", "iat": time.time() - 5})

    with patch("src.app.core.security.budgets.check", AsyncMock()):
        with pytest.raises(UnauthorizedError):
            await issue_step_up_for_user(db=MagicMock(), user_id=42, request=iat_only_req)

    gdpr_ctx = SimpleNamespace(
        is_superuser=False,
        user_id=42,
        user=SimpleNamespace(hashed_password="!SSO_ONLY"),
        request=iat_only_req,
        db=AsyncMock(),
    )
    with pytest.raises(ForbiddenError):
        await _verify_gdpr_step_up(gdpr_ctx, None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_r1_60_recent_auth_rejected_for_password_and_totp_accounts() -> None:
    fresh_req = MagicMock()
    fresh_req.state = SimpleNamespace(jwt_payload={"jti": "jti-pw-1", "auth_time": time.time() - 10})

    # Account with local password cannot use factor-less recent_auth
    with (
        patch("src.app.core.security.budgets.check", AsyncMock()),
        patch(
            "src.app.modules.users.UserDirectory.active",
            AsyncMock(return_value=MagicMock(model_dump=lambda: {"id": 42, "hashed_password": "$2b$12$realhash"})),
        ),
    ):
        with pytest.raises(UnauthorizedError):
            await issue_step_up_for_user(db=MagicMock(), user_id=42, request=fresh_req)

    # Passwordless account with TOTP enabled also cannot bypass TOTP via recent_auth
    with (
        patch("src.app.core.security.budgets.check", AsyncMock()),
        patch(
            "src.app.modules.users.UserDirectory.active",
            AsyncMock(return_value=MagicMock(model_dump=lambda: {"id": 42, "hashed_password": "!SSO_ONLY"})),
        ),
        patch("src.app.modules.auth.services.step_up._user_has_totp_mfa", AsyncMock(return_value=True)),
    ):
        with pytest.raises(UnauthorizedError):
            await issue_step_up_for_user(db=MagicMock(), user_id=42, request=fresh_req)


def test_r1_83_step_up_issue_request_accepts_26_char_backup_code_and_normalizes() -> None:
    req = StepUpIssueRequest(backup_code="  ab12c-de34f-56789-0abcd  ")
    assert req.backup_code == "BC-AB12C-DE34F-56789-0ABCD"

    full_req = StepUpIssueRequest(backup_code="BC-ABCDE-12345-FGHIJ-67890")
    assert full_req.backup_code == "BC-ABCDE-12345-FGHIJ-67890"

    with pytest.raises(PydanticValidationError):
        StepUpIssueRequest(backup_code="not-a-valid-code")


@pytest.mark.asyncio
async def test_r1_61_revoke_user_passkeys_handles_no_tenant_sentinel() -> None:
    db = AsyncMock()
    exec_mock = AsyncMock(return_value=SimpleNamespace(rowcount=2))
    with (
        bound_tenant(NO_TENANT),
        patch("src.app.core.db.scoped.execute_scoped", exec_mock),
    ):
        removed = await revoke_user_passkeys(db=db, user_id=77, tenant_id=None)

    assert removed == 2
    used_scope = exec_mock.await_args.kwargs["scope"]
    assert used_scope is not None
    assert type(used_scope).__name__ == "Unscoped"


# ---------------------------------------------------------------------------
# P0-B (R0-20 + R0-29 + R0-11): Microsoft SSO Relink Safe Rules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_29_r0_11_entra_absent_email_verified_relinks_iff_verified_oid_matches() -> None:
    legacy_uuid = "11111111-2222-3333-4444-555555555555"
    legacy = MagicMock(id=9, user_id=100, provider_user_id=legacy_uuid.replace("-", ""), provider_email="u@corp.com")
    db = AsyncMock()
    user_info = SimpleNamespace(
        provider_user_id="oidc-sub-1",
        email="u@corp.com",
        email_verified=None,
        oid="{" + legacy_uuid.upper() + "}",
    )

    with (
        patch.object(sso_module.crud_user_sso_connections, "get_by_provider_email", AsyncMock(return_value=legacy)),
        patch.object(sso_module.crud_user_sso_connections, "get_by_provider_user_id", AsyncMock(return_value=None)),
    ):
        res = await SSOService()._relink_microsoft_connection(db, "microsoft", user_info, uuid4())

    assert res is legacy
    assert legacy.provider_user_id == "oidc-sub-1"
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_r0_20_connect_mode_ownership_checked_before_relink_commit() -> None:
    legacy_uuid = "11111111-2222-3333-4444-555555555555"
    victim_row = MagicMock(id=9, user_id=100, provider_user_id=legacy_uuid, provider_email="victim@corp.com")
    db = AsyncMock()
    user_info = SimpleNamespace(
        provider_user_id="attacker-sub",
        email="victim@corp.com",
        email_verified=True,
        oid=legacy_uuid,
    )

    with (
        patch.object(
            sso_module.crud_user_sso_connections,
            "get_by_provider_email",
            AsyncMock(return_value=victim_row),
        ),
        patch.object(sso_module.crud_user_sso_connections, "get_by_provider_user_id", AsyncMock(return_value=None)),
    ):
        with pytest.raises(ValidationError, match="already connected to another user"):
            await SSOService()._relink_microsoft_connection(
                db,
                "microsoft",
                user_info,
                uuid4(),
                expected_user_id=999,
            )

    assert victim_row.provider_user_id == legacy_uuid
    db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# P0-B (R1-84): UserService.update propagates post-bump token_version to new identity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_84_email_update_writes_fresh_post_bump_token_version_to_new_identity() -> None:
    tenant_id = uuid4()
    db = AsyncMock()
    svc = UserService(db)
    db_user = {
        "id": 10,
        "username": "alice",
        "email": "old@acme.org",
        "tenant_id": tenant_id,
        "is_email_verified": True,
        "token_version": 2,
    }
    current_user = AuthenticatedUser(id=10, username="alice", email="old@acme.org", tenant_id=tenant_id)

    with (
        patch.object(svc.crud, "get", AsyncMock(return_value=db_user)),
        patch.object(svc, "_email_taken", AsyncMock(return_value=False)),
        patch.object(svc.crud, "update", AsyncMock()),
        patch.object(svc, "invalidate_sessions", AsyncMock(return_value={10: 3})),
        patch.object(svc, "_invalidate_user_cache", AsyncMock()) as inv_cache_spy,
    ):
        await svc.update("alice", UserUpdate(email="new@acme.org"), current_user)

    inv_cache_spy.assert_awaited_once()
    assert inv_cache_spy.await_args.args[0]["token_version"] == 3
    assert inv_cache_spy.await_args.kwargs["explicit_token_version"] == 3


# ---------------------------------------------------------------------------
# P0-B (R0-31): Sliding TTL refresh on valid API key cache hit (not on tombstones)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_31_api_key_sliding_ttl_refreshes_valid_key_throttled_and_skips_tombstone() -> None:
    _API_KEY_TTL_REFRESH_THROTTLE.clear()
    live_payload = json.dumps(
        {
            "user_id": 5,
            "tenant_id": str(uuid4()),
            "key_id": 11,
            "scopes": ["read"],
            "is_active": True,
            "tier_id": 1,
            "tier_name": "pro",
        }
    )
    tombstone_payload = json.dumps({"is_active": False, "revoked": True})

    expire_mock = AsyncMock(return_value=True)
    with (
        patch("src.app.core.security.api_key_identity.cache_client.get", AsyncMock(return_value=live_payload)),
        patch("src.app.core.security.api_key_identity.cache_client.expire", expire_mock),
    ):
        ident1 = await resolve_api_key_identity("sk_live_valid_key_123")
        ident2 = await resolve_api_key_identity("sk_live_valid_key_123")

    assert ident1 is not None and ident2 is not None
    # Refreshed once on first hit, throttled on immediate second hit
    expire_mock.assert_awaited_once()
    assert expire_mock.await_args.args[1] == API_KEY_CACHE_TTL

    # Tombstone must NEVER refresh TTL
    expire_mock.reset_mock()
    _API_KEY_TTL_REFRESH_THROTTLE.clear()
    with (
        patch("src.app.core.security.api_key_identity.cache_client.get", AsyncMock(return_value=tombstone_payload)),
        patch("src.app.core.security.api_key_identity.cache_client.expire", expire_mock),
    ):
        assert await resolve_api_key_identity("sk_live_revoked_key_456") is None
    expire_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# P0-B (R0-28): SSRFSafePoolTransport fails closed when pinning backend is inactive
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_28_ssrf_transport_fails_closed_if_pinning_backend_inactive() -> None:
    transport = SSRFSafePoolTransport()
    try:
        assert transport._pinning_active is True
        transport._pinning_active = False
        req = httpx.Request("POST", "https://hooks.example.com/cb", extensions={"resolved_ip": "198.51.100.10"})
        with pytest.raises(RuntimeError, match="SSRF IP pinning backend is not active"):
            await transport.handle_async_request(req)
    finally:
        await transport.aclose()


# ---------------------------------------------------------------------------
# P0-B (R0-27): Revoked home-tenant membership blocks auth_info_dict resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_27_revoked_home_tenant_membership_blocks_auth_info_dict(db_session: AsyncSession) -> None:
    from contextlib import asynccontextmanager

    from src.app.modules.tenants.models import Tenant
    from src.app.modules.users.models import User

    @asynccontextmanager
    async def _noop_bypass(session, *args, **kwargs):
        yield session

    tenant = Tenant(name="Home Org", slug=f"home-{uuid4().hex[:8]}", is_active=True)
    db_session.add(tenant)
    await db_session.flush()

    user = User(
        name="Revoked Home User",
        username=f"revoked_{uuid4().hex[:8]}",
        email=f"revoked_{uuid4().hex[:8]}@home.invalid",
        hashed_password="$2b$12$fakehashedpasswordvalue000000000000000000000000000000",
        tenant_id=tenant.id,
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()

    svc = TenantMembershipService(db_session)
    with (
        patch("src.app.modules.tenants.membership_service.bypass_rls", _noop_bypass),
        patch("src.app.modules.tenants.membership_service.audit", new_callable=AsyncMock),
        patch("src.app.modules.users.cache.UserCacheInvalidator.get_cached_user", AsyncMock(return_value=None)),
        patch("src.app.modules.users.cache.UserCacheInvalidator.cache_user_auth_info", AsyncMock()),
    ):
        # Before removal, home-tenant user resolves cleanly.
        before = await UserDirectory(db_session).auth_info_dict(username=user.username, tenant_id=tenant.id)
        assert before is not None and before["id"] == user.id

        await svc.add_member(
            tenant_id=tenant.id,
            data=TenantMembershipCreate(user_id=user.id),
            actor_is_superuser=True,
        )
        await svc.remove_member(tenant_id=tenant.id, user_id=user.id, actor_is_superuser=True)

        # User.tenant_id stays set for audit/FKs, but REVOKED row blocks home-tenant auth!
        refreshed_user = (await db_session.execute(select(User).where(User.id == user.id))).scalar_one()
        assert refreshed_user.tenant_id == tenant.id
        after = await UserDirectory(db_session).auth_info_dict(username=user.username, tenant_id=tenant.id)
        assert after is None
