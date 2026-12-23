"""Regression tests for P1 Batch 6 (22.1, 22.2, 22.3, 21.1, 21.2, 21.3, 18.3, 18.4)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.core.db.database import Base
from src.app.core.principal import AuthenticatedUser
from src.app.core.tenancy.context import TenantContext
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.modules.feature_flags.schemas import FeatureFlagCreate
from src.app.modules.feature_flags.service import FeatureFlagService
from src.app.modules.notifications.sender import check_email_rate_limit, should_send_notification
from src.app.modules.rate_limits.schemas import RateLimitCreate, RateLimitUpdate
from src.app.modules.rate_limits.service import RateLimitService
from src.app.modules.tenants.models import Tenant
from src.app.modules.user_preferences.schemas import UserPreferencesUpdate
from src.app.modules.user_preferences.service import PreferencesService
from src.app.modules.users.cache import UserCacheInvalidator, _auth_info_l1, bump_auth_info_epoch, get_auth_info_epoch
from src.app.modules.users.directory import UserDirectory
from src.app.modules.users.models import User
from src.app.modules.users.schemas import UserUpdate
from src.app.modules.users.service import UserService
from src.app.modules.users.session_invalidation import InvalidationReason, invalidate_user_sessions
from src.app.shared.exceptions import DuplicateError, ValidationError


@asynccontextmanager
async def _sqlite_session():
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
            yield session
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 22.1: Email update resets is_email_verified=False, invalidates old & new keys, catches IntegrityError
# ---------------------------------------------------------------------------


class TestP16221UserEmailUpdateHardening:
    @pytest.mark.asyncio
    async def test_email_change_resets_verified_and_invalidates_both_old_and_new_identities(self) -> None:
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
        values = UserUpdate(email="new@acme.org")

        with (
            patch.object(svc.crud, "get", AsyncMock(return_value=db_user)),
            patch.object(svc, "_email_taken", AsyncMock(return_value=False)),
            patch.object(svc.crud, "update", AsyncMock()) as update_spy,
            patch.object(svc, "invalidate_sessions", AsyncMock()) as inv_sessions_spy,
            patch.object(svc, "_invalidate_user_cache", AsyncMock()) as inv_cache_spy,
        ):
            await svc.update("alice", values, current_user)

        update_obj = update_spy.await_args.kwargs["object"]
        assert update_obj["email"] == "new@acme.org"
        assert update_obj["is_email_verified"] is False
        inv_sessions_spy.assert_awaited_once()
        # New identity cache key is also explicitly invalidated (without double-bumping token_version).
        inv_cache_spy.assert_awaited_once()
        assert inv_cache_spy.await_args.args[0]["email"] == "new@acme.org"
        assert inv_cache_spy.await_args.kwargs["bump_token_version"] is False

    @pytest.mark.asyncio
    async def test_concurrent_integrity_error_on_update_maps_to_duplicate_error(self) -> None:
        tenant_id = uuid4()
        db = AsyncMock()
        svc = UserService(db)
        db_user = {"id": 10, "username": "alice", "email": "old@acme.org", "tenant_id": tenant_id}
        current_user = AuthenticatedUser(id=10, username="alice", email="old@acme.org", tenant_id=tenant_id)

        with (
            patch.object(svc.crud, "get", AsyncMock(return_value=db_user)),
            patch.object(svc, "_email_taken", AsyncMock(return_value=False)),
            patch.object(
                svc.crud,
                "update",
                AsyncMock(side_effect=IntegrityError("UPDATE", {}, Exception("uq_user_email_tenant"))),
            ),
        ):
            with pytest.raises(DuplicateError):
                await svc.update("alice", UserUpdate(email="taken@acme.org"), current_user)

        db.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# 22.2: Case-insensitive DB fallback in UserDirectory.by_email & by_username
# ---------------------------------------------------------------------------


class TestP16222UserDirectoryCaseInsensitiveFallback:
    @pytest.mark.asyncio
    async def test_by_email_and_by_username_match_mixed_case_on_cache_miss(self) -> None:
        async with _sqlite_session() as db:
            tenant = Tenant(name="Case Org", slug="case-org", is_active=True)
            db.add(tenant)
            await db.commit()
            await db.refresh(tenant)

            user = User(
                tenant_id=tenant.id,
                name="Alice",
                username="alicecase",
                email="alice@acme.org",
                hashed_password="h",
                is_active=True,
            )
            db.add(user)
            await db.commit()

            tenant_ctx = TenantContext.from_model(tenant)
            directory = UserDirectory(db)
            with (
                bound_tenant(tenant_ctx),
                patch.object(UserCacheInvalidator, "get_cached_user", AsyncMock(return_value=None)),
                patch.object(UserCacheInvalidator, "cache_user", AsyncMock()),
            ):
                by_email = await directory.by_email("  Alice@ACME.ORG  ")
                by_username = await directory.by_username("  AliceCase  ")

            assert by_email.email == "alice@acme.org"
            assert by_username.username == "alicecase"


# ---------------------------------------------------------------------------
# 22.3: Auth-info epoch guard & SessionManager.invalidate_all_sessions on revocation
# ---------------------------------------------------------------------------


class TestP16223AuthInfoEpochAndSessionManagerClear:
    @pytest.mark.asyncio
    async def test_stale_auth_info_write_skipped_when_epoch_advances(self) -> None:
        fake_redis = AsyncMock()
        _auth_info_l1.clear()
        epoch_before = get_auth_info_epoch()
        bump_auth_info_epoch()  # simulates concurrent invalidation

        with patch("src.app.modules.users.cache.get_redis", return_value=fake_redis):
            await UserCacheInvalidator.cache_user_auth_info(
                "user_auth:t1:alice",
                {"id": 1, "email": "alice@acme.org", "is_active": True},
                expected_epoch=epoch_before,
            )

        fake_redis.setex.assert_not_awaited()
        assert "user_auth:t1:alice" not in _auth_info_l1

    @pytest.mark.asyncio
    async def test_invalidate_user_sessions_clears_session_manager_on_security_revocations(self) -> None:
        db = AsyncMock()
        user_dict = {"id": 42, "username": "alice", "email": "alice@acme.org", "tenant_id": uuid4(), "token_version": 1}

        with (
            patch(
                "src.app.modules.users.session_invalidation._invalidate_caches_delegate",
                AsyncMock(),
            ),
            patch(
                "src.app.core.security.session_manager.session_manager.invalidate_all_sessions",
                AsyncMock(return_value=2),
            ) as sm_spy,
        ):
            await invalidate_user_sessions(
                db,
                user_dict,
                InvalidationReason.DEACTIVATION,
                explicit_token_version=2,
                commit=False,
            )

        sm_spy.assert_awaited_once_with(42)


# ---------------------------------------------------------------------------
# 21.1, 21.2 & 21.3: Feature flags cache backfill, invalidate-after-delete, epoch & DuplicateError
# ---------------------------------------------------------------------------


class TestP16211To213FeatureFlagsAndRateLimits:
    @pytest.mark.asyncio
    async def test_get_flag_by_key_or_none_backfills_redis_on_db_miss(self) -> None:
        db = AsyncMock()
        svc = FeatureFlagService(db)
        flag = SimpleNamespace(
            id=1,
            key="dark_mode",
            description="Dark UI",
            default_value=True,
            value_type="boolean",
            flag_metadata={},
            is_system=False,
        )
        with (
            patch("src.app.modules.feature_flags.service.cache_client.get", AsyncMock(return_value=None)),
            patch("src.app.modules.feature_flags.service.cache_client.set", AsyncMock()) as set_spy,
            patch.object(svc.crud, "get", AsyncMock(return_value=flag)),
        ):
            found = await svc.get_flag_by_key_or_none("dark_mode")

        assert found is flag
        set_spy.assert_awaited_once()
        assert set_spy.await_args.args[0] == "feature_flag:dark_mode"

    @pytest.mark.asyncio
    async def test_delete_flag_and_delete_override_invalidate_after_db_delete(self) -> None:
        order: list[str] = []
        db = AsyncMock()
        db.get = AsyncMock(return_value=SimpleNamespace(id=5, key="beta_flag"))
        svc = FeatureFlagService(db)

        async def _db_delete_flag(_id: int) -> None:
            order.append("db_delete_flag")

        async def _cache_del(*_keys: str) -> int:
            order.append("cache_delete")
            return 1

        async def _db_delete_override(**_kwargs: Any) -> None:
            order.append("db_delete_override")

        async def _inv_cache(*_args: Any) -> None:
            order.append("override_cache_invalidate")

        with (
            patch.object(svc.crud, "get", AsyncMock(return_value=SimpleNamespace(id=5, key="beta_flag"))),
            patch.object(svc, "delete", side_effect=_db_delete_flag),
            patch("src.app.modules.feature_flags.service.cache_client.delete", side_effect=_cache_del),
            patch.object(svc, "_purge_registry_caches", AsyncMock()),
        ):
            await svc.delete_flag(5)
        assert order[:2] == ["db_delete_flag", "cache_delete"]

        order.clear()
        tid = uuid4()
        with (
            patch.object(
                svc.override_crud,
                "get",
                AsyncMock(return_value={"feature_flag_id": 5, "tenant_id": tid}),
            ),
            patch.object(svc.override_crud, "delete", side_effect=_db_delete_override),
            patch.object(svc, "_invalidate_cache", side_effect=_inv_cache),
        ):
            await svc.delete_override(99)
        assert order == ["db_delete_override", "override_cache_invalidate"]

    @pytest.mark.asyncio
    async def test_create_flag_converts_integrity_error_to_duplicate_error(self) -> None:
        db = AsyncMock()
        svc = FeatureFlagService(db)
        with patch.object(
            svc,
            "create",
            AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("uq_feature_flags_key"))),
        ):
            with pytest.raises(DuplicateError):
                await svc.create_flag(FeatureFlagCreate(key="dup_flag", description="x", default_value=False))
        db.rollback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_rate_limit_fetch_uses_limit_none_and_update_guards_duplicate_path(self) -> None:
        db = AsyncMock()
        svc = RateLimitService(db)

        async def _passthrough_read_through(_key: str, fetcher: Any, **_kwargs: Any) -> Any:
            return await fetcher()

        with (
            patch(
                "src.app.modules.rate_limits.service.cache_client.read_through",
                side_effect=_passthrough_read_through,
            ),
            patch.object(
                svc, "get_page_with_total", AsyncMock(return_value={"data": [], "total_count": 0})
            ) as page_spy,
        ):
            await svc.get_rate_limits_by_tier_id(3)

        page_spy.assert_awaited_once_with(tier_id=3, limit=None)

        # Duplicate (tier_id, path) on update raises DuplicateError.
        with (
            patch.object(svc, "_get_tier_or_404", AsyncMock(return_value=SimpleNamespace(id=3, name="pro"))),
            patch.object(svc.crud, "get", AsyncMock(return_value={"id": 10, "name": "rl1", "path": "/a"})),
            patch.object(svc.crud, "exists", AsyncMock(return_value=True)),
        ):
            with pytest.raises(DuplicateError):
                await svc.update_rate_limit("pro", 10, RateLimitUpdate(path="/b"))

        # Concurrent IntegrityError on create maps to DuplicateError.
        with (
            patch.object(svc, "_get_tier_or_404", AsyncMock(return_value=SimpleNamespace(id=3, name="pro"))),
            patch.object(svc.crud, "exists", AsyncMock(return_value=False)),
            patch.object(
                svc.crud,
                "create",
                AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("uq_rate_limit"))),
            ),
        ):
            with pytest.raises(DuplicateError):
                await svc.create_rate_limit("pro", RateLimitCreate(path="/c", limit=10, period=60))
        db.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# 18.3 & 18.4: Quiet hours start==end + timezone + sequential minute-before-hour quota
# ---------------------------------------------------------------------------


class TestP16183And184NotificationsQuietHoursAndQuota:
    @pytest.mark.asyncio
    async def test_quiet_hours_equal_endpoints_do_not_block_and_respects_user_timezone(self) -> None:
        # 1. Equal start == end must NOT block notifications.
        prefs_equal = SimpleNamespace(
            email_notifications_enabled=True,
            disabled_notification_types=[],
            quiet_hours_enabled=True,
            quiet_hours_start="22:00",
            quiet_hours_end="22:00",
            preferences={"timezone": "UTC"},
        )
        res_eq = MagicMock()
        res_eq.scalar_one_or_none.return_value = prefs_equal
        db = AsyncMock()
        db.execute.return_value = res_eq

        assert await should_send_notification(db, 1, "marketing", current_time=datetime(2026, 6, 1, 22, 0, tzinfo=UTC))

        # 2. Timezone conversion: 20:30 UTC is 23:30 in Africa/Cairo (UTC+3 in summer),
        # which falls inside 23:00-07:00 quiet hours in Cairo even though 20:30 UTC is outside.
        prefs_tz = SimpleNamespace(
            email_notifications_enabled=True,
            disabled_notification_types=[],
            quiet_hours_enabled=True,
            quiet_hours_start="23:00",
            quiet_hours_end="07:00",
            preferences={"timezone": "Africa/Cairo"},
        )
        res_tz = MagicMock()
        res_tz.scalar_one_or_none.return_value = prefs_tz
        db.execute.return_value = res_tz

        allowed = await should_send_notification(
            db, 1, "marketing", current_time=datetime(2026, 6, 1, 20, 30, tzinfo=UTC)
        )
        assert allowed is False

        # 3. Partial PATCH in PreferencesService rejects setting end == stored start.
        pref_svc = PreferencesService()
        existing = SimpleNamespace(quiet_hours_start="22:00", quiet_hours_end="07:00")
        with patch(
            "src.app.modules.user_preferences.service.crud_user_preferences.get_by_user",
            AsyncMock(return_value=existing),
        ):
            with pytest.raises(ValidationError, match="cannot be identical"):
                await pref_svc.update_preferences(db, 1, UserPreferencesUpdate(quiet_hours_end="22:00"))

    @pytest.mark.asyncio
    async def test_minute_limit_does_not_drain_hourly_quota_and_normalizes_email_case(self) -> None:
        consumed_keys: list[str] = []

        async def _fake_consume(key: str, limit: int, period: int) -> tuple[bool, int, int, bool]:
            consumed_keys.append(key)
            # First call (minute bucket) is rate-limited.
            return (True, 0, 30, False)

        with patch("src.app.modules.notifications.service.consume", side_effect=_fake_consume):
            refusal = await check_email_rate_limit(None, "  Alice@ACME.ORG ", "welcome")

        assert refusal is not None
        assert "per minute" in refusal[0]
        # Hourly bucket was NEVER consumed when minute bucket rejected, and email is lowercased.
        assert consumed_keys == ["notif:min:general:global:alice@acme.org"]
