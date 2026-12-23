"""Regression tests for P1 Batch 1 (20.2, 20.3, 24.2, 24.3, 19.2, 19.3)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from src.app.core.cache.invalidation_channel import InvalidationChannel
from src.app.core.observability.log_sanitizer import LogSanitizer, SecureFormatter
from src.app.core.security.encryption import (
    CredentialEncryption,
    get_encryption,
    reset_encryption_caches,
)
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.core.utils.cache.tenant_index import invalidate_tenant_cache
from src.app.core.utils.lua_manager import LuaScriptManager
from src.app.modules.audit_logs.service import handle_login_issued_event
from src.app.modules.auth.services.mfa import MFAService

# ---------------------------------------------------------------------------
# 20.2: InvalidationChannel self-heals from startup Redis outage & flushes on reconnect
# ---------------------------------------------------------------------------


class TestP11202InvalidationChannelReconnect:
    @pytest.mark.asyncio
    async def test_listener_starts_even_when_redis_initially_none_and_flushes_on_recovery(self) -> None:
        received: list[str] = []
        ready = asyncio.Event()
        hold = asyncio.Event()
        real_sleep = asyncio.sleep

        async def _fast_sleep(_seconds: float) -> None:
            await real_sleep(0)

        def _on_message(msg: str) -> None:
            received.append(msg)
            if msg == "after_recovery":
                ready.set()

        mock_pubsub = MagicMock()
        mock_pubsub.subscribe = AsyncMock()
        mock_pubsub.unsubscribe = AsyncMock()
        mock_pubsub.close = AsyncMock()

        async def _listen():
            yield {"type": "message", "data": "after_recovery"}
            await hold.wait()

        mock_pubsub.listen = _listen
        recovered_redis = MagicMock()
        recovered_redis.pubsub.return_value = mock_pubsub

        # Startup: Redis is None; after first retry tick, Redis recovers.
        current_redis: list[Any] = [None]

        def _get_redis() -> Any:
            val = current_redis[0]
            if val is None:
                current_redis[0] = recovered_redis
            return val

        channel = InvalidationChannel(channel="test:p1_20_2", on_message=_on_message)
        with (
            patch("src.app.core.cache.invalidation_channel.get_redis", side_effect=_get_redis),
            patch("src.app.core.cache.invalidation_channel.asyncio.sleep", side_effect=_fast_sleep),
        ):
            channel.start()
            assert channel._task is not None
            await asyncio.wait_for(ready.wait(), timeout=2.0)
            await channel.stop()

        # On first subscribe after startup outage, wildcard "*" flush ran before regular messages.
        assert received[:2] == ["*", "after_recovery"]

    @pytest.mark.asyncio
    async def test_listener_flushes_wildcard_on_pubsub_reconnect(self) -> None:
        received: list[str] = []
        reconnected = asyncio.Event()
        hold = asyncio.Event()
        real_sleep = asyncio.sleep
        attempts = 0

        async def _fast_sleep(_seconds: float) -> None:
            await real_sleep(0)

        def _on_message(msg: str) -> None:
            received.append(msg)
            if msg == "second_conn_msg":
                reconnected.set()

        def _make_pubsub() -> MagicMock:
            nonlocal attempts
            attempts += 1
            ps = MagicMock()
            ps.subscribe = AsyncMock()
            ps.unsubscribe = AsyncMock()
            ps.close = AsyncMock()
            if attempts == 1:
                async def _listen_drop():
                    yield {"type": "message", "data": "first_conn_msg"}
                    raise ConnectionError("redis restarted")

                ps.listen = _listen_drop
            else:
                async def _listen_ok():
                    yield {"type": "message", "data": "second_conn_msg"}
                    await hold.wait()

                ps.listen = _listen_ok
            return ps

        redis_mock = MagicMock()
        redis_mock.pubsub.side_effect = _make_pubsub

        channel = InvalidationChannel(channel="test:p1_20_2_reconnect", on_message=_on_message)
        with (
            patch("src.app.core.cache.invalidation_channel.get_redis", return_value=redis_mock),
            patch("src.app.core.cache.invalidation_channel.asyncio.sleep", side_effect=_fast_sleep),
        ):
            channel.start()
            await asyncio.wait_for(reconnected.wait(), timeout=2.0)
            await channel.stop()

        assert received == ["first_conn_msg", "*", "second_conn_msg"]


# ---------------------------------------------------------------------------
# 20.3: Blocking Lua SCAN+SREM script retired in favor of tracked shards + pipelined UNLINK
# ---------------------------------------------------------------------------


class TestP11203PipelinedGlobalDrain:
    def test_blocking_global_scan_lua_script_removed(self) -> None:
        assert "cache_tenant_global_drain" not in LuaScriptManager.BUILTIN_SCRIPTS

    @pytest.mark.asyncio
    async def test_global_drain_chunks_large_member_sets_and_prunes_only_empty_shards(self) -> None:
        members = {f"tenant:9:user:{i}".encode() for i in range(450)}
        shards = {b"tenant_index:9:user", b"tenant_index:9:live"}

        unlink_batches: list[int] = []
        srem_calls: list[tuple[Any, ...]] = []
        pipe_round = 0

        class _FakePipe:
            def __init__(self) -> None:
                self._ops: list[tuple[str, tuple[Any, ...]]] = []

            async def __aenter__(self) -> _FakePipe:
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

            def unlink(self, *keys: str) -> None:
                unlink_batches.append(len(keys))
                self._ops.append(("unlink", keys))

            def srem(self, key: str, *vals: str) -> None:
                srem_calls.append((key, len(vals)))
                self._ops.append(("srem", (key, vals)))

            def scard(self, key: str) -> None:
                self._ops.append(("scard", (key,)))

            async def execute(self) -> list[int]:
                nonlocal pipe_round
                pipe_round += 1
                if self._ops and self._ops[0][0] == "scard":
                    # user shard is empty (0), live shard still has a concurrently written key (1)
                    return [0 if op[1][0].endswith(":user") else 1 for op in self._ops]
                return [len(self._ops[0][1])] + [0] * (len(self._ops) - 1)

        redis_mock = AsyncMock()
        redis_mock.smembers = AsyncMock(side_effect=[members, shards])
        redis_mock.pipeline = MagicMock(side_effect=lambda transaction=False: _FakePipe())
        redis_mock.srem = AsyncMock()

        with patch("src.app.core.utils.cache.client", redis_mock):
            deleted = await invalidate_tenant_cache(9)

        assert deleted == 450
        # 450 keys split into 3 bounded chunks: 200 + 200 + 50
        assert unlink_batches == [200, 200, 50]
        # Only empty shard is pruned from tenant_shards:9; live shard survives.
        redis_mock.srem.assert_awaited_once_with("tenant_shards:9", "tenant_index:9:user")


# ---------------------------------------------------------------------------
# 24.2: Safe engine disposal, distributed lock on catalog reconcile & shielded lock release
# ---------------------------------------------------------------------------


class TestP11242LifecycleHardening:
    @pytest.mark.asyncio
    async def test_dispose_engine_never_creates_engine_when_uninitialized(self) -> None:
        import src.app.core.db.database as db_module
        from src.app.lifecycle import _dispose_engine

        orig_main = db_module._async_engine
        orig_audit = db_module._audit_engine
        try:
            db_module._async_engine = None
            db_module._audit_engine = None
            with patch.object(db_module, "get_async_engine", side_effect=AssertionError("must not create")):
                await _dispose_engine()
        finally:
            db_module._async_engine = orig_main
            db_module._audit_engine = orig_audit

    @pytest.mark.asyncio
    async def test_dispose_engine_disposes_audit_engine_even_if_main_dispose_raises(self) -> None:
        import src.app.core.db.database as db_module
        from src.app.lifecycle import _dispose_engine

        main_eng = MagicMock()
        main_eng.dispose = AsyncMock(side_effect=RuntimeError("main dispose boom"))
        audit_eng = MagicMock()
        audit_eng.dispose = AsyncMock()

        orig_main = db_module._async_engine
        orig_audit = db_module._audit_engine
        try:
            db_module._async_engine = main_eng
            db_module._audit_engine = audit_eng
            await _dispose_engine()
            main_eng.dispose.assert_awaited_once()
            audit_eng.dispose.assert_awaited_once()
            assert db_module._async_engine is None
            assert db_module._audit_engine is None
        finally:
            db_module._async_engine = orig_main
            db_module._audit_engine = orig_audit

    @pytest.mark.asyncio
    async def test_permission_catalog_reconcile_skips_when_peer_worker_holds_lock(self) -> None:
        from src.app.lifecycle import _start_permission_catalog_reconcile

        fake_redis = MagicMock()
        fake_redis.set = AsyncMock(return_value=False)

        with (
            patch("src.app.lifecycle.cache.client", fake_redis),
            patch("src.app.modules.rbac.catalog.reconcile_permission_catalog", AsyncMock()) as reconcile_spy,
        ):
            await _start_permission_catalog_reconcile()

        fake_redis.set.assert_awaited_once()
        reconcile_spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_permission_catalog_reconcile_releases_lock_after_run(self) -> None:
        from src.app.lifecycle import _start_permission_catalog_reconcile

        @dataclass
        class _Report:
            stale: tuple[str, ...] = ()

        @asynccontextmanager
        async def _fake_session():
            yield MagicMock()

        fake_redis = MagicMock()
        fake_redis.set = AsyncMock(return_value=True)
        release_spy = AsyncMock(return_value=True)

        with (
            patch("src.app.lifecycle.cache.client", fake_redis),
            patch("src.app.core.cache.client.cache_client.release_lock_if_owned", release_spy),
            patch("src.app.core.db.database.local_session", _fake_session),
            patch("src.app.modules.rbac.catalog.reconcile_permission_catalog", AsyncMock(return_value=_Report())),
        ):
            await _start_permission_catalog_reconcile()

        release_spy.assert_awaited_once()
        assert release_spy.await_args.args[0] == "system:startup:permission_catalog_reconcile_lock"


# ---------------------------------------------------------------------------
# 24.3: Fail-fast invalid ENCRYPTION_KEY_OLD, cached get_encryption & unified reset
# ---------------------------------------------------------------------------


class TestP11243EncryptionHardening:
    def test_invalid_previous_key_fails_fast_with_value_error(self) -> None:
        valid_key = Fernet.generate_key()
        with pytest.raises(ValueError, match="Invalid ENCRYPTION_KEY_OLD"):
            CredentialEncryption(key=valid_key, previous_key=b"not-a-valid-fernet-key")

    def test_reset_encryption_caches_clears_both_credential_encryption_and_mfa(self) -> None:
        from src.app.core.config import settings

        key_a = SecretStr(Fernet.generate_key().decode())
        with (
            patch.object(settings.crypt, "ENCRYPTION_KEY", key_a),
            patch.object(settings.crypt, "ENCRYPTION_KEY_OLD", None),
        ):
            reset_encryption_caches()
            enc1 = get_encryption()
            MFAService._fernet_instance = Fernet(Fernet.generate_key())
            assert MFAService._fernet_instance is not None

            reset_encryption_caches()
            assert MFAService._fernet_instance is None
            enc2 = get_encryption()
            assert enc2 is not enc1


# ---------------------------------------------------------------------------
# 19.2: LogSanitizer Redis TLS/password-only URL, nested sensitive containers & SecureFormatter
# ---------------------------------------------------------------------------


class TestP11192LogSanitizerHardening:
    @pytest.mark.parametrize(
        ("url", "expected_prefix"),
        [
            ("redis://:onlypassword@cache.local:6379/0", "redis://[USER]:[REDACTED]@cache.local:6379/0"),
            ("rediss://admin:tlssecret@cache.local:6380/0", "rediss://[USER]:[REDACTED]@cache.local:6380/0"),
            ("rediss://:tlssecret@cache.local:6380/0", "rediss://[USER]:[REDACTED]@cache.local:6380/0"),
        ],
    )
    def test_redis_and_rediss_urls_sanitized(self, url: str, expected_prefix: str) -> None:
        sanitized = LogSanitizer.sanitize_message(f"Connecting to {url}")
        assert expected_prefix in sanitized
        assert "onlypassword" not in sanitized
        assert "tlssecret" not in sanitized

    def test_nested_lists_and_dicts_under_sensitive_keys_are_redacted(self) -> None:
        payload = {
            "tokens": ["raw_secret_1", "raw_secret_2"],
            "credentials": {"client_id": "raw_id", "nested": {"raw_val": "hunter2"}},
            "safe": {"items": ["ok"]},
        }
        result = LogSanitizer.sanitize_dict(payload)
        assert result["tokens"] == ["[REDACTED]", "[REDACTED]"]
        assert result["credentials"] == {"client_id": "[REDACTED]", "nested": {"raw_val": "[REDACTED]"}}
        assert result["safe"] == {"items": ["ok"]}

    def test_secure_formatter_sanitizes_exc_info_and_restores_record_args(self) -> None:
        formatter = SecureFormatter()
        try:
            raise RuntimeError("Failed with rediss://:leakpass@redis.local:6380/0 and password=topsecret")
        except RuntimeError:
            import sys

            exc_info = sys.exc_info()

        original_args = ("alice@acme.local",)
        record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname="test.py",
            lineno=1,
            msg="Failure for %s",
            args=original_args,
            exc_info=exc_info,
        )
        formatted = formatter.format(record)
        assert "leakpass" not in formatted
        assert "topsecret" not in formatted
        assert "alice@acme.local" not in formatted
        assert "a***@acme.local" in formatted
        assert record.msg == "Failure for %s"
        assert record.args == original_args


# ---------------------------------------------------------------------------
# 19.3: Refresh channel logs auth.token_refreshed & ignores ambient tenant context
# ---------------------------------------------------------------------------


class TestP11193AuditRefreshActionAndAttribution:
    @pytest.mark.asyncio
    async def test_refresh_channel_maps_to_auth_token_refreshed_and_uses_system_when_tenant_missing(self) -> None:
        ambient_tenant = MagicMock(id=uuid4(), slug="stale-tenant", is_active=True)

        with (
            bound_tenant(ambient_tenant),
            patch("src.app.modules.audit_logs.service.buffer_audit_log", new_callable=AsyncMock) as mock_buf,
        ):
            await handle_login_issued_event(
                {
                    "user_id": "42",
                    "channel": "refresh",
                    "username": "alice",
                    "email": "alice@acme.local",
                }
            )

        mock_buf.assert_awaited_once()
        log_data = mock_buf.await_args.args[0]
        assert log_data["action"] == "auth.token_refreshed"
        # Must NOT inherit ambient_tenant when payload tenant_id is absent (use_tenant_context=False).
        assert log_data["tenant_id"] == "00000000-0000-0000-0000-000000000000"
        assert log_data["tenant_id"] != str(ambient_tenant.id)
