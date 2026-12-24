"""Regression tests for OCR Audit Wave P3 (Maintainability, Typing, Deduplication & Docs)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestP3EventBusPublishStrict:
    """R0-01 + R0-07: publish_strict uses get_handlers(), preserves pre-check, and surfaces failure cause."""

    @pytest.mark.asyncio
    async def test_publish_strict_uses_get_handlers_and_preserves_precheck(self) -> None:
        from src.app.core.events.bus import EventBus

        bus = EventBus()
        with patch.object(bus, "get_handlers", return_value=[]) as mock_get:
            with pytest.raises(RuntimeError, match="No event handler registered"):
                await bus.publish_strict("p3.missing.event", {"k": "v"})
        mock_get.assert_called_once_with("p3.missing.event")

    @pytest.mark.asyncio
    async def test_publish_strict_surfaces_short_failure_reason(self) -> None:
        from src.app.core.events.bus import EventBus, EventPriority

        bus = EventBus()

        @bus.subscribe("p3.fail.event")
        async def _boom(data: dict) -> None:
            raise ValueError("handler blew up")

        with pytest.raises(RuntimeError, match="critical sync handler failed"):
            await bus.publish_strict("p3.fail.event", {"k": "v"}, priority=EventPriority.CRITICAL)


class TestP3L1ListenerStartCount:
    """R1-23: InvalidationChannel.start() returns bool and start_all_l1_listeners counts real starts."""

    def test_start_returns_false_without_running_event_loop(self) -> None:
        from src.app.core.cache.invalidation_channel import InvalidationChannel

        ch = InvalidationChannel(channel="test:p3:no_loop", on_message=lambda _m: None)
        assert ch.start() is False

    @pytest.mark.asyncio
    async def test_start_is_idempotent_and_returns_true_only_on_actual_start(self) -> None:
        from src.app.core.cache.invalidation_channel import InvalidationChannel

        ch = InvalidationChannel(channel="test:p3:idempotent", on_message=lambda _m: None)
        try:
            assert ch.start() is True
            assert ch.start() is False
            await asyncio.sleep(0)
        finally:
            await ch.stop()

    def test_start_all_l1_listeners_counts_only_truthy_starts(self) -> None:
        from src.app.core.cache import l1

        started_ch = MagicMock()
        started_ch.start.return_value = True
        skipped_ch = MagicMock()
        skipped_ch.start.return_value = False

        with patch.dict(l1._CHANNELS, {"c1": started_ch, "c2": skipped_ch}, clear=True):
            assert l1.start_all_l1_listeners() == 1


class TestP3WarmerAndAdminHelpers:
    """R1-22 (warmer structured truncation fields) & R1-16 (shared extract_actor_user_id)."""

    def test_extract_actor_user_id_handles_dict_obj_bool_and_none(self) -> None:
        from src.app.api.v1.admin._helpers import extract_actor_user_id

        assert extract_actor_user_id({"id": 42}) == 42
        assert extract_actor_user_id(SimpleNamespace(id=7)) == 7
        assert extract_actor_user_id({"id": True}) is None
        assert extract_actor_user_id({"id": None}) is None
        assert extract_actor_user_id({"id": "42"}) is None

    @pytest.mark.asyncio
    async def test_warmer_logs_typed_truncation_fields(self) -> None:
        from src.app.core.cache import warmer

        fake_tenants = [SimpleNamespace(id=i, slug=f"t{i}") for i in range(1001)]
        fake_result = MagicMock()
        fake_result.scalars.return_value.all.return_value = fake_tenants
        fake_session = AsyncMock()
        fake_session.execute = AsyncMock(return_value=fake_result)

        fake_pipe = MagicMock()
        fake_pipe.setex = MagicMock()
        fake_pipe.execute = AsyncMock(return_value=[])
        fake_pipe.__aenter__ = AsyncMock(return_value=fake_pipe)
        fake_pipe.__aexit__ = AsyncMock(return_value=None)

        fake_redis = MagicMock()
        fake_redis.pipeline.return_value = fake_pipe

        fake_model = MagicMock()
        fake_model.is_active.is_.return_value = True

        with (
            patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
            patch.object(warmer, "require_tenant_model", return_value=fake_model),
            patch.object(warmer, "select", return_value=MagicMock()),
            patch.object(warmer, "tenant_cache_data_from_model", return_value={"id": "1"}),
            patch.object(warmer, "logger") as mock_logger,
        ):
            count = await warmer.warm_tenant_cache(fake_session)

        assert count == 1000
        mock_logger.warning.assert_called_once_with(
            "Warmer tenant fetch capped",
            fetched=1001,
            cap=1000,
            truncated=True,
        )


class TestP3AuthInfoCacheSafeSubset:
    """R1-30 (safe subset): defer L1 fill past epoch recheck while keeping pop() epoch bump intact."""

    @pytest.mark.asyncio
    async def test_pop_always_bumps_epoch_even_on_cold_miss(self) -> None:
        from src.app.modules.users import cache as user_cache

        before = user_cache._auth_info_epoch
        val = user_cache._auth_info_l1.pop("nonexistent:p3:key", None)
        assert val is None
        assert user_cache._auth_info_epoch == before + 1

    @pytest.mark.asyncio
    async def test_cache_user_auth_info_skips_l1_write_when_epoch_changes_during_serialize(self) -> None:
        from src.app.modules.users import cache as user_cache

        cache_key = "auth_info:p3:test"
        user_cache._auth_info_l1.pop(cache_key, None)
        epoch_before = user_cache._auth_info_epoch

        payload = {
            "id": 1,
            "username": "alice",
            "email": "alice@example.com",
            "is_active": True,
            "is_deleted": False,
            "is_superuser": False,
            "tenant_id": "00000000-0000-0000-0000-000000000001",
            "token_version": 1,
            "tier_id": 1,
            "tier_name": "free",
        }
        fake_redis = MagicMock()
        fake_redis.setex = AsyncMock()

        def _bump_during_dumps(_obj: object) -> str:
            user_cache._auth_info_epoch += 1
            return "{}"

        with (
            patch.object(user_cache, "get_redis", return_value=fake_redis),
            patch.object(user_cache, "assert_user_payload_shape"),
            patch.object(user_cache, "json_dumps", side_effect=_bump_during_dumps),
        ):
            await user_cache.UserCacheInvalidator.cache_user_auth_info(
                cache_key,
                payload,
                expected_epoch=epoch_before,
            )

        assert cache_key not in user_cache._auth_info_l1
        fake_redis.setex.assert_not_awaited()


class TestP3Contracts:
    """R0-14, R1-17, R1-20 contract assertions."""

    def test_rate_limit_context_has_no_unused_api_key_field(self) -> None:
        from src.app.core.security.request_admission import _RateLimitContext

        assert "api_key" not in _RateLimitContext._fields
        assert "api_key_identity" in _RateLimitContext._fields

    def test_login_audit_actions_excludes_token_refreshed(self) -> None:
        from src.app.modules.audit_logs.trail import LOGIN_AUDIT_ACTIONS

        assert "auth.token_refreshed" not in LOGIN_AUDIT_ACTIONS
        assert LOGIN_AUDIT_ACTIONS == ("auth.login", "auth.sso_login")
