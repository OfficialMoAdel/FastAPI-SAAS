"""Regression tests for Round 2 Priority 0-B (Security, Auth, RBAC & Multi-Org).

Covers all 6 verified P0-B items from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 25.1: refresh_access_token validates session_manager.is_session_valid() + refresh replay bumps token_version
- 26.1: Multi-Org TenantMembership in UserDirectory.member & session_invalidation + commit/flush
- 26.2: remove_role_from_user blocks system roles (Owner) + actor permission ceiling on delete/remove-perm/remove-role
- 32.1: Legacy SHA-256 API key upgrade commits before caching under HMAC digest (or falls back to legacy cache key)
- 33.1: runtime_config strict Redis read/write, SecuritySettings ge/le enforcement, Pub/Sub multi-worker sync
- 35.2: CRUDAdmin UserUpdateInternal, post-commit cache/session invalidation, derived secret, staging HTTPS, env check
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.app.admin import initialize as admin_init
from src.app.admin.views import register_admin_views
from src.app.core.config import EnvironmentOption, settings
from src.app.core.env_validator import EnvironmentValidator, ValidationSeverity
from src.app.core.schemas import TokenData
from src.app.core.security import runtime_config
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.auth.service import AuthService
from src.app.modules.rbac.service import RoleService
from src.app.modules.users.directory import UserDirectory
from src.app.modules.users.schemas import UserUpdateInternal
from src.app.modules.users.session_invalidation import InvalidationReason, invalidate_user_sessions
from src.app.shared.exceptions import ForbiddenError, UnauthorizedError

# ---------------------------------------------------------------------------
# 25.1: Evicted/revoked sessions blocked on refresh + replay bumps token_version
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_25_1_refresh_rejects_evicted_or_revoked_session() -> None:
    """refresh_access_token must reject a token whose sid was evicted/revoked in SessionManager."""
    service = AuthService.__new__(AuthService)
    tenant_id = uuid4()
    token_data = TokenData(
        username_or_email="alice",
        jti="jti-1",
        sid="sess-evicted",
        token_version=1,
        exp=(datetime.now(UTC) + timedelta(hours=1)).timestamp(),
        raw_payload={"sub": "alice", "sid": "sess-evicted", "tenant_id": str(tenant_id), "exp": 4102444800.0},
    )
    db_user = {
        "id": 42,
        "username": "alice",
        "email": "alice@example.com",
        "tenant_id": tenant_id,
        "is_active": True,
        "is_deleted": False,
        "token_version": 1,
    }
    mock_db = MagicMock()
    mock_session_mgr = MagicMock()
    mock_session_mgr.redis_client = object()
    mock_session_mgr.is_session_valid = AsyncMock(return_value=False)

    with (
        patch("src.app.core.security.jwt_utils.decode_verified_token", new=AsyncMock(return_value=None)),
        patch.object(service, "_reject_reused_refresh_token", new=AsyncMock()),
        patch("src.app.modules.auth.service.verify_token", new=AsyncMock(return_value=token_data)),
        patch.object(service, "_resolve_user_auth_info", new=AsyncMock(return_value=db_user)),
        patch("src.app.core.security.session_manager.session_manager", mock_session_mgr),
        patch("src.app.modules.auth.services.tokens.TokenIssuer.rotate_session", new=AsyncMock()) as mock_rotate,
    ):
        with pytest.raises(UnauthorizedError, match="Session has been revoked"):
            await service.refresh_access_token("refresh-tok", db=mock_db)

    mock_session_mgr.is_session_valid.assert_awaited_once()
    mock_rotate.assert_not_awaited()


@pytest.mark.asyncio
async def test_25_1_refresh_reuse_replay_bumps_token_version() -> None:
    """Confirmed refresh-token replay must call invalidate_user_sessions(CREDENTIAL_CHANGE)."""
    service = AuthService.__new__(AuthService)
    marker = json.dumps(
        {"user_id": 77, "sid": "sess-9", "new_jti": "jti-child", "new_exp": 4102444800.0}
    )
    mock_db = MagicMock()

    with (
        patch("src.app.core.security.session_manager.session_manager.invalidate_session", new=AsyncMock()),
        patch("src.app.core.security.token_blacklist_cache.add_token_to_blacklist", new=AsyncMock()),
        patch(
            "src.app.modules.users.session_invalidation.invalidate_user_sessions",
            new=AsyncMock(),
        ) as mock_invalidate,
        patch("src.app.modules.auth.service.audit", new=AsyncMock()),
    ):
        with pytest.raises(UnauthorizedError, match="Invalid refresh token"):
            await service._consume_rotated_refresh_marker("jti-parent", marker, db=mock_db)

    mock_invalidate.assert_awaited_once_with(
        mock_db,
        [77],
        reason=InvalidationReason.CREDENTIAL_CHANGE,
        tenant_id=None,
        commit=True,
    )


# ---------------------------------------------------------------------------
# 26.1: Multi-Org TenantMembership lookup + guaranteed commit & perm flush
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_26_1_user_directory_member_falls_back_to_multi_org_membership() -> None:
    """UserDirectory.member() resolves an external Multi-Org member via active TenantMembership."""
    home_tenant = uuid4()
    guest_tenant = uuid4()
    member_payload = {
        "id": 99,
        "created_at": datetime.now(UTC),
        "updated_at": None,
        "name": "External Member",
        "username": "extmember",
        "email": "ext@example.com",
        "profile_image_url": None,
        "tenant_id": home_tenant,
        "tier_id": None,
        "hashed_password": "hash",
        "is_superuser": False,
        "is_deleted": False,
        "is_active": True,
        "is_email_verified": True,
        "token_version": 1,
        "tier": None,
    }
    mock_db = MagicMock()
    directory = UserDirectory(mock_db)

    with (
        patch("src.app.modules.users.directory.crud_users.get_user_with_tier_eager", new=AsyncMock(return_value=None)),
        patch(
            "src.app.modules.users.directory.crud_users.get_multi_org_member_with_tier_eager",
            new=AsyncMock(return_value=member_payload),
        ) as mock_multi_org,
    ):
        result = await directory.member(id=99, tenant_id=guest_tenant)

    assert result is not None
    assert result.id == 99
    assert result.tenant_id == home_tenant
    mock_multi_org.assert_awaited_once_with(
        db=mock_db,
        id=99,
        username=None,
        email=None,
        require_active=False,
        tenant_id=guest_tenant,
    )


@pytest.mark.asyncio
async def test_26_1_invalidate_user_sessions_commits_and_flushes_even_if_zero_user_rows() -> None:
    """Caller-staged RBAC mutations must never be silently discarded when _extract_user_records is empty."""
    tenant_id = uuid4()
    mock_db = MagicMock()
    mock_db.commit = AsyncMock()

    with (
        patch(
            "src.app.modules.users.session_invalidation._extract_user_records",
            new=AsyncMock(return_value=([], [101, 102], True)),
        ),
        patch(
            "src.app.modules.users.session_invalidation._flush_permissions",
            new=AsyncMock(),
        ) as mock_flush,
    ):
        await invalidate_user_sessions(
            mock_db,
            [101, 102],
            reason=InvalidationReason.CREDENTIAL_CHANGE,
            tenant_id=tenant_id,
            flush_permissions=True,
            commit=True,
        )

    mock_db.commit.assert_awaited_once()
    mock_flush.assert_awaited_once_with([101, 102], tenant_id)


# ---------------------------------------------------------------------------
# 26.2: System role (Owner) removal blocked + permission ceiling enforced
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_26_2_remove_role_from_user_blocks_system_role() -> None:
    """Stripping a system role (such as Owner) must raise ForbiddenError(reason='system_role')."""
    svc = RoleService(MagicMock(), uuid4())
    owner_role = SimpleNamespace(id=1, name="Owner", is_system=True)

    with patch.object(svc, "get_role", new=AsyncMock(return_value=owner_role)):
        with pytest.raises(ForbiddenError) as exc_info:
            await svc.remove_role_from_user(user_id=5, role_id=1, actor_user_id=10, actor_is_superuser=False)

    assert exc_info.value.reason == "system_role"


@pytest.mark.asyncio
async def test_26_2_permission_ceiling_enforced_on_delete_remove_perm_and_remove_role() -> None:
    """Non-superuser actors cannot delete, strip permissions from, or unassign higher-privileged roles."""
    svc = RoleService(MagicMock(), uuid4())
    custom_role = SimpleNamespace(id=2, name="AdminCustom", is_system=False)
    high_perm = SimpleNamespace(id=9, slug="billing:manage")

    with (
        patch.object(svc, "get_role", new=AsyncMock(return_value=custom_role)),
        patch(
            "src.app.modules.rbac.service.get_user_permissions",
            new=AsyncMock(return_value={"roles:manage", "roles:assign"}),
        ),
        patch("src.app.modules.rbac.service.crud_permissions.get_by_role", new=AsyncMock(return_value=[high_perm])),
        patch("src.app.modules.rbac.service.crud_permissions.get_by_slug", new=AsyncMock(return_value=high_perm)),
    ):
        with pytest.raises(ForbiddenError) as del_exc:
            await svc.delete_role(2, actor_user_id=10, actor_is_superuser=False)
        assert del_exc.value.reason == "permission_ceiling"

        with pytest.raises(ForbiddenError) as rm_perm_exc:
            await svc.remove_permission_from_role(2, "billing:manage", actor_user_id=10, actor_is_superuser=False)
        assert rm_perm_exc.value.reason == "permission_ceiling"

        with pytest.raises(ForbiddenError) as rm_role_exc:
            await svc.remove_role_from_user(5, 2, actor_user_id=10, actor_is_superuser=False)
        assert rm_role_exc.value.reason == "permission_ceiling"


# ---------------------------------------------------------------------------
# 32.1: Legacy SHA-256 API key upgrade commits before caching under HMAC key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_32_1_legacy_api_key_commits_digest_upgrade_before_caching() -> None:
    """validate_api_key must commit=True on legacy SHA-256 -> HMAC upgrade before caching."""
    mock_db = MagicMock()
    svc = APIKeyService(mock_db)
    svc.crud = MagicMock()
    svc.crud.update = AsyncMock()
    tenant_id = uuid4()

    db_result = {
        "user_id": 1,
        "tenant_id": str(tenant_id),
        "scopes": ["read"],
        "key_id": 55,
        "expires_at": None,
        "valid_from": None,
        "tier_id": 1,
        "tier_name": "pro",
        "_legacy_digest": True,
    }
    call_order: list[str] = []

    async def _track_update(*args, **kwargs):
        assert kwargs.get("commit") is True
        call_order.append("db_update_commit")

    async def _track_set(key, payload, ttl=None):
        call_order.append(f"cache_set:{key}")

    svc.crud.update.side_effect = _track_update
    with (
        patch("src.app.modules.api_keys.service.cache_client.get", new=AsyncMock(return_value=None)),
        patch("src.app.modules.api_keys.service.cache_client.set", new=AsyncMock(side_effect=_track_set)),
        patch.object(svc, "_validate_from_db", new=AsyncMock(return_value=db_result)),
    ):
        validated = await svc.validate_api_key("sk_legacy_12345")

    assert validated is not None
    assert call_order[0] == "db_update_commit"
    assert call_order[1].startswith("cache_set:api_key:")


# ---------------------------------------------------------------------------
# 33.1: runtime_config strict Redis read/write, ge/le bounds, Pub/Sub sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_33_1_runtime_config_enforces_field_bounds_and_strict_read() -> None:
    """ge/le bounds from SecuritySettings are enforced and Redis read errors never wipe stored overrides."""
    with pytest.raises(ValueError, match="Invalid value"):
        await runtime_config.apply_and_store_runtime_config({"AUTO_BAN_THRESHOLD": 0})

    with pytest.raises(ValueError, match="Invalid value"):
        await runtime_config.apply_and_store_runtime_config({"AUTO_BAN_DURATION": -5})

    # Strict read prevents wiping stored keys on transient Redis error
    stub_cache = MagicMock()
    stub_cache.client = MagicMock()
    stub_cache.get_strict = AsyncMock(side_effect=ConnectionError("redis timeout"))
    stub_cache.set_strict = AsyncMock()
    lock_cm = MagicMock()
    lock_cm.__aenter__ = AsyncMock(return_value=lock_cm)
    lock_cm.__aexit__ = AsyncMock(return_value=False)
    stub_cache.client.lock.return_value = lock_cm

    with patch("src.app.core.security.runtime_config.cache_client", stub_cache):
        persisted = await runtime_config._merge_stored_runtime_config({"AUTO_BAN_THRESHOLD": 25})

    assert persisted is False
    stub_cache.set_strict.assert_not_awaited()


def test_33_1_runtime_config_pubsub_handler_syncs_sibling_worker() -> None:
    """Receiving a Pub/Sub payload applies validated overrides in sibling workers immediately."""
    original = settings.security.AUTO_BAN_THRESHOLD
    try:
        runtime_config._on_runtime_config_invalidation(json.dumps({"AUTO_BAN_THRESHOLD": 77}))
        assert settings.security.AUTO_BAN_THRESHOLD == 77
    finally:
        settings.security.AUTO_BAN_THRESHOLD = original


# ---------------------------------------------------------------------------
# 35.2: CRUDAdmin UserUpdateInternal, derived secret, staging HTTPS, env check
# ---------------------------------------------------------------------------


def test_35_2_admin_views_use_user_update_internal_and_allow_partial_updates() -> None:
    """User view uses UserUpdateInternal (optional fields + optional hashed_password)."""
    fake_admin = MagicMock()
    register_admin_views(fake_admin)

    user_call = next(c for c in fake_admin.add_view.call_args_list if c.kwargs["model"].__name__ == "User")
    assert user_call.kwargs["update_internal_schema"] is UserUpdateInternal

    # Partial update without hashed_password or username must validate cleanly
    partial = UserUpdateInternal.model_validate({"name": "Updated Name"})
    assert partial.name == "Updated Name"
    assert partial.hashed_password is None


def test_35_2_admin_secret_domain_separated_and_staging_enforces_https() -> None:
    """CRUDAdmin derives a domain-separated key and enforces HTTPS in STAGING and PRODUCTION."""
    mock_settings = MagicMock()
    mock_settings.admin.CRUD_ADMIN_ENABLED = True
    mock_settings.admin.CRUD_ADMIN_REDIS_ENABLED = False
    mock_settings.admin.CRUD_ADMIN_MOUNT_PATH = "/admin"
    mock_settings.admin.CRUD_ADMIN_ALLOWED_IPS_LIST = []
    mock_settings.admin.CRUD_ADMIN_ALLOWED_NETWORKS_LIST = []
    mock_settings.admin.CRUD_ADMIN_MAX_SESSIONS = 5
    mock_settings.admin.CRUD_ADMIN_SESSION_TIMEOUT = 60
    mock_settings.admin.SESSION_SECURE_COOKIES = True
    mock_settings.admin.CRUD_ADMIN_TRACK_EVENTS = False
    mock_settings.admin.CRUD_ADMIN_TRACK_SESSIONS = False
    mock_settings.crypt.SECRET_KEY.get_secret_value.return_value = "raw-jwt-secret"
    mock_settings.env.ENVIRONMENT = EnvironmentOption.STAGING
    mock_settings.first_user.ADMIN_USERNAME = ""
    mock_settings.first_user.ADMIN_PASSWORD = None

    with (
        patch.object(admin_init, "settings", mock_settings),
        patch.object(admin_init, "register_admin_views"),
        patch("src.app.admin.initialize.CRUDAdmin") as mock_crud_admin,
    ):
        admin_init.create_admin_interface()

    kwargs = mock_crud_admin.call_args.kwargs
    assert kwargs["SECRET_KEY"] != "raw-jwt-secret"
    assert kwargs["SECRET_KEY"] == admin_init._derive_admin_secret_key("raw-jwt-secret")
    assert kwargs["enforce_https"] is True


def test_35_2_env_validator_blocks_memory_admin_sessions_in_multi_worker_prod() -> None:
    """Multi-worker production/staging with CRUD_ADMIN_REDIS_ENABLED=false fails env validation."""
    with patch.dict(
        os.environ,
        {
            "ENVIRONMENT": "production",
            "DEBUG": "false",
            "DB_WORKERS": "4",
            "CRUD_ADMIN_ENABLED": "true",
            "CRUD_ADMIN_REDIS_ENABLED": "false",
        },
        clear=False,
    ):
        results = EnvironmentValidator._check_production_settings()

    keys = {r.key: r for r in results}
    assert "CRUD_ADMIN_REDIS_ENABLED" in keys
    assert keys["CRUD_ADMIN_REDIS_ENABLED"].severity == ValidationSeverity.ERROR
