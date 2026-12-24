"""Regression tests for OCR Audit Wave P0-C operational, isolation, GDPR & AI fixes."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import Response
from sqlalchemy.exc import (
    DataError,
    IntegrityError,
    InterfaceError,
    InternalError,
    OperationalError,
    StatementError,
)

from src.app.clients.notifications.smtp import EmailMessage, SMTPProvider, _SMTPConnectionPool
from src.app.core.cache.invalidation_channel import InvalidationChannel
from src.app.core.events.worker import process_event_handler
from src.app.core.resilience import registry as reg_mod
from src.app.core.tenancy.context import NO_TENANT, TenantContext, get_current_tenant
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.core.utils.circuit_breaker import CircuitBreaker, CircuitState
from src.app.modules.ai.completion import ChatCompletionService, PreparedChatTurn
from src.app.modules.ai.providers import AIProviderError
from src.app.modules.ai.router import chat_completion_stream
from src.app.modules.ai.schemas import ChatCompletionRequest
from src.app.modules.audit_logs.service import _is_audit_data_error, _isolate_poison_audit_rows
from src.app.modules.tenants.gdpr_service import GDPRService

# ---------------------------------------------------------------------------
# P0-C (R0-30 + R0-04 + R0-10): SMTP pool cancellation safety & idempotency
# ---------------------------------------------------------------------------


class TestP0CSmtpPoolCancellationAndIdempotency:
    @pytest.mark.asyncio
    async def test_cancelled_send_email_discards_conn_and_returns_semaphore_permit(self) -> None:
        provider = SMTPProvider(host="smtp.internal", port=587, use_tls=True)
        provider._pool = _SMTPConnectionPool(max_idle=1, max_connections=1)

        conn1 = MagicMock()
        conn1.is_connected = True
        conn1.connect = AsyncMock()
        conn1.quit = AsyncMock()
        conn1.send_message = AsyncMock(side_effect=asyncio.CancelledError())

        conn2 = MagicMock()
        conn2.is_connected = True
        conn2.connect = AsyncMock()
        conn2.quit = AsyncMock()
        conn2.send_message = AsyncMock()

        msg = EmailMessage(to_email="u@example.com", subject="hi", html_content="<p>hi</p>")
        with patch("aiosmtplib.SMTP", side_effect=[conn1, conn2]):
            with pytest.raises(asyncio.CancelledError):
                await provider.send_email(msg)

            # Permit must have been returned (not leaked), so a second send succeeds immediately
            # instead of deadlocking forever on max_connections=1.
            ok = await asyncio.wait_for(provider.send_email(msg), timeout=1.0)

        assert ok is True
        conn1.quit.assert_awaited_once()
        conn2.send_message.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cancelled_noop_closes_popped_idle_connection_and_returns_permit(self) -> None:
        pool = _SMTPConnectionPool(max_idle=2, max_connections=1, max_idle_age=60.0, noop_after_idle=5.0)
        provider = SMTPProvider(host="smtp.internal", port=587, use_tls=True)

        stale_conn = MagicMock()
        stale_conn.is_connected = True
        stale_conn.noop = AsyncMock(side_effect=asyncio.CancelledError())
        stale_conn.quit = AsyncMock()

        pool._loop = asyncio.get_running_loop()
        pool._semaphore = asyncio.Semaphore(1)
        pool._idle.append((stale_conn, time.monotonic() - 10.0))

        with pytest.raises(asyncio.CancelledError):
            await pool.acquire(provider)

        stale_conn.quit.assert_awaited_once()
        # Permit returned -> semaphore value is still 1
        assert pool._semaphore._value == 1

    @pytest.mark.asyncio
    async def test_double_release_and_discard_are_idempotent(self) -> None:
        pool = _SMTPConnectionPool(max_idle=2, max_connections=1)
        provider = SMTPProvider(host="smtp.internal", port=587, use_tls=True)

        conn = MagicMock()
        conn.is_connected = True
        conn.connect = AsyncMock()
        conn.quit = AsyncMock()

        with patch("aiosmtplib.SMTP", return_value=conn):
            acquired = await pool.acquire(provider)
            assert pool._semaphore is not None
            assert pool._semaphore._value == 0
            await pool.release(acquired)
            await pool.release(acquired)  # duplicate release must be a no-op
            await pool.discard(acquired)  # post-release discard must not over-release
            assert pool._semaphore._value == 1


# ---------------------------------------------------------------------------
# P0-C (R0-32 + R0-22): Audit poison classification & rollback on abort
# ---------------------------------------------------------------------------


class TestP0CAuditDataErrorAndRollback:
    def test_is_audit_data_error_excludes_transient_dbapi_errors(self) -> None:
        assert _is_audit_data_error(IntegrityError("INS", {}, Exception("dup"))) is True
        assert _is_audit_data_error(DataError("INS", {}, Exception("bad"))) is True
        assert _is_audit_data_error(StatementError("bind failed", "INS", {}, ValueError("bad"))) is True

        # Transient driver/connection errors inherit from DBAPIError -> StatementError;
        # they MUST return False so batches are repushed instead of quarantined to DLQ.
        assert _is_audit_data_error(OperationalError("INS", {}, Exception("conn lost"))) is False
        assert _is_audit_data_error(InterfaceError("INS", {}, Exception("pool closed"))) is False
        assert _is_audit_data_error(InternalError("INS", {}, Exception("read only"))) is False

    @pytest.mark.asyncio
    async def test_isolate_poison_audit_rows_rolls_back_on_interface_error_abort(self) -> None:
        session = AsyncMock()

        @asynccontextmanager
        async def _begin_nested():
            yield

        session.begin_nested = _begin_nested
        session.execute = AsyncMock(side_effect=InterfaceError("INS", {}, Exception("dropped")))
        session.rollback = AsyncMock()
        client = AsyncMock()

        res = await _isolate_poison_audit_rows(
            session=session,
            log_dicts=[{"action": "a"}],
            valid_payloads=["raw-1"],
            client=client,
        )

        assert res is None
        session.rollback.assert_awaited_once()
        client.rpush.assert_not_awaited()


# ---------------------------------------------------------------------------
# P0-C (R0-33 + R0-34 + R0-26): GDPR API-key tombstones & RLS-safe storage purge
# ---------------------------------------------------------------------------


class TestP0CGdprTombstonesAndStoragePurge:
    @pytest.mark.asyncio
    async def test_tombstone_api_keys_writes_revoked_markers_with_ttl(self) -> None:
        pipe = AsyncMock()
        pipe.set = MagicMock()
        pipe.execute = AsyncMock(return_value=[True, True])

        @asynccontextmanager
        async def _pipeline(transaction: bool = False):
            yield pipe

        fake_redis = MagicMock()
        fake_redis.pipeline = _pipeline

        svc = GDPRService(AsyncMock())
        with patch("src.app.core.redis_provider.get_redis", return_value=fake_redis):
            await svc._tombstone_api_keys(["hash-a", "hash-b"])

        assert pipe.set.call_count == 2
        keys_written = [c.args[0] for c in pipe.set.call_args_list]
        assert keys_written == ["api_key:hash-a", "api_key:hash-b"]
        for call in pipe.set.call_args_list:
            assert '"is_active":false' in call.args[1].replace(" ", "")
            assert call.kwargs["ex"] == 300

    @pytest.mark.asyncio
    async def test_purge_physical_storage_uses_bypass_rls_and_no_tenant_and_catches_value_error(self) -> None:
        target_tid = uuid4()
        caller_tenant = TenantContext(
            tenant_id=uuid4(), tenant_slug="caller", tenant_name="Caller", is_active=True
        )
        observed_context: list[Any] = []
        bypass_entered = False

        @asynccontextmanager
        async def _tracking_bypass(session, *args, **kwargs):
            nonlocal bypass_entered
            bypass_entered = True
            yield session

        fake_provider = MagicMock()
        fake_provider.delete = AsyncMock(return_value=SimpleNamespace(success=True))

        async def _fake_resolve(self_admin, tid):
            observed_context.append((tid, get_current_tenant()))
            return SimpleNamespace(provider=fake_provider)

        svc = GDPRService(AsyncMock())
        with (
            bound_tenant(caller_tenant),
            patch("src.app.modules.tenants.gdpr_service.bypass_rls", _tracking_bypass),
            patch("src.app.modules.storage.admin.StorageAdminService.resolve", _fake_resolve),
        ):
            await svc._purge_physical_storage_objects(target_tid, ["tenants/x/file.pdf"], actor_user_id=1)

        assert bypass_entered is True
        assert observed_context == [(target_tid, NO_TENANT)]
        fake_provider.delete.assert_awaited_once_with("tenants/x/file.pdf")

        # R0-26: ValueError/TypeError from StorageAdminService.resolve must NOT escape best-effort purge
        with (
            patch("src.app.modules.tenants.gdpr_service.bypass_rls", _tracking_bypass),
            patch(
                "src.app.modules.storage.admin.StorageAdminService.resolve",
                AsyncMock(side_effect=ValueError("S3 storage credentials missing required key")),
            ),
        ):
            await svc._purge_physical_storage_objects(target_tid, ["tenants/x/file.pdf"])


# ---------------------------------------------------------------------------
# P0-C (R1-78 + R1-41): Circuit breaker reset channel ignores "*" reconnect flush
# ---------------------------------------------------------------------------


class TestP0CCircuitBreakerResetChannel:
    @pytest.mark.asyncio
    async def test_reconnect_flush_star_does_not_reset_open_breakers_while_all_token_does(self) -> None:
        reg = reg_mod.get_registry()
        breaker = CircuitBreaker(name="p0c_cb_reconnect_test", failure_threshold=1)
        await breaker.record_failure(RuntimeError("downstream down"))
        assert breaker.state == CircuitState.OPEN
        reg.register("p0c_cb_reconnect_test", breaker)
        try:
            assert reg_mod._circuit_breaker_reset_channel._flush_on_reconnect is False

            # Reconnect flush signals ("*" / "") MUST be ignored
            reg_mod._on_circuit_breaker_reset_message("*")
            reg_mod._on_circuit_breaker_reset_message("")
            assert breaker.state == CircuitState.OPEN

            # Administrative reset_all publishes the explicit ALL token, not "*"
            with patch.object(reg_mod._circuit_breaker_reset_channel, "publish", new=AsyncMock()) as pub:
                await reg.reset_all(broadcast=True)
                pub.assert_awaited_once_with(reg_mod._RESET_ALL_TOKEN)

            # Re-open and verify explicit ALL token resets locally
            await breaker.record_failure(RuntimeError("down again"))
            assert breaker.state == CircuitState.OPEN
            reg_mod._on_circuit_breaker_reset_message(reg_mod._RESET_ALL_TOKEN)
            assert breaker.state == CircuitState.CLOSED
        finally:
            reg.unregister("p0c_cb_reconnect_test")

    def test_invalidation_channel_defaults_flush_on_reconnect_true_and_accepts_false(self) -> None:
        default_ch = InvalidationChannel("test:ch", lambda _: None)
        opt_out_ch = InvalidationChannel("test:ch2", lambda _: None, flush_on_reconnect=False)
        assert default_ch._flush_on_reconnect is True
        assert opt_out_ch._flush_on_reconnect is False


# ---------------------------------------------------------------------------
# P0-C (R1-79 + R1-52): Event worker unbinds tenant & retries unexpected import errors
# ---------------------------------------------------------------------------


class TestP0CEventWorkerImportAndUnbind:
    @pytest.mark.asyncio
    async def test_import_error_unbinds_tenant_context_before_returning(self) -> None:
        tid = str(uuid4())
        dlq_mock = AsyncMock()
        tenant_wire = {"id": tid, "slug": "acme", "name": "Acme", "is_active": True}
        with (
            bound_tenant(NO_TENANT),
            patch("src.app.core.events.event_bus.add_to_dlq", dlq_mock),
        ):
            await process_event_handler(
                {"job_try": 1},
                "evt.missing",
                "src.app.nonexistent_module_xyz",
                "missing_fn",
                {"_event_meta": {"tenant": tenant_wire}},
            )
            assert get_current_tenant() is None
        dlq_mock.assert_awaited_once()
        assert dlq_mock.await_args is not None
        assert dlq_mock.await_args.kwargs["error"].startswith("Permanent Error:")

    @pytest.mark.asyncio
    async def test_unexpected_import_runtime_error_retries_and_unbinds_tenant(self) -> None:
        from arq.worker import Retry

        tid = str(uuid4())
        tenant_wire = {"id": tid, "slug": "acme", "name": "Acme", "is_active": True}
        with (
            bound_tenant(NO_TENANT),
            patch("importlib.import_module", side_effect=RuntimeError("transient module init error")),
        ):
            with pytest.raises(Retry):
                await process_event_handler(
                    {"job_try": 1},
                    "evt.broken_init",
                    "tests.broken_mod",
                    "handler",
                    {"_event_meta": {"tenant": tenant_wire}},
                )
            assert get_current_tenant() is None


# ---------------------------------------------------------------------------
# P0-C (R1-81 + R1-82): AI fallback model resolution & SSE header whitelist
# ---------------------------------------------------------------------------


class TestP0CAiFallbackModelAndSseHeaders:
    @pytest.mark.asyncio
    async def test_complete_and_stream_wire_resolved_fallback_model(self) -> None:
        primary = MagicMock()
        primary.provider_name = "ollama"
        primary.generate_text = AsyncMock(side_effect=AIProviderError("ollama down", "ollama", "down"))

        async def _primary_stream(*args: Any, **kwargs: Any):
            raise AIProviderError("ollama stream down", "ollama", "down")
            yield ""  # pragma: no cover

        primary.generate_text_stream = _primary_stream

        fallback = MagicMock()
        fallback.provider_name = "openai"
        fallback.default_model = "gpt-4o-mini"
        fallback.generate_text = AsyncMock(
            return_value=SimpleNamespace(
                content="fallback ok",
                model="gpt-4o-mini",
                provider="openai",
                finish_reason="stop",
                token_usage=SimpleNamespace(prompt_tokens=5, completion_tokens=3, total_tokens=8),
            )
        )
        observed_stream_models: list[str] = []

        async def _fb_stream(*, model: str, **kwargs: Any):
            observed_stream_models.append(model)
            yield "hello from fallback"

        fallback.generate_text_stream = _fb_stream

        turn = PreparedChatTurn(
            model="gemma3",
            temperature=0.7,
            max_tokens=256,
            system_prompt=None,
            history=[{"role": "user", "content": "hi"}],
            user_message_id=1,
        )

        svc = ChatCompletionService(db=AsyncMock(), provider=primary)
        with (
            patch.object(svc, "_prepare_turn", AsyncMock(return_value=turn)),
            patch.object(svc, "_fallback_candidate", AsyncMock(return_value=fallback)),
            patch.object(svc, "_persist_assistant_message", AsyncMock()),
            patch("src.app.modules.ai.token_usage.AITokenUsageService.save_token_usage", AsyncMock()),
            patch("src.app.modules.ai.token_usage.log_token_usage"),
        ):
            res = await svc.complete(1, 7, ChatCompletionRequest(message="hi"))
            assert res["model"] == "gpt-4o-mini"
            assert fallback.generate_text.await_args.kwargs["model"] == "gpt-4o-mini"

            chunks = [
                c
                async for c in svc.complete_stream(
                    1, 7, ChatCompletionRequest(message="hi"), prepared_turn=turn
                )
            ]
            assert any(c.get("content") == "hello from fallback" for c in chunks)
            assert observed_stream_models == ["gpt-4o-mini"]

    @pytest.mark.asyncio
    async def test_sse_stream_does_not_copy_content_length_zero_header(self) -> None:
        resp = Response()  # Starlette Response() carries default content-length: 0
        resp.headers["X-RateLimit-Limit"] = "60"
        resp.headers["X-RateLimit-Remaining"] = "59"
        resp.headers["X-Unrelated-Header"] = "drop-me"

        mock_service = MagicMock()

        async def _fake_stream(*_args: Any, **_kwargs: Any):
            yield {"content": "chunk", "done": True}

        mock_service.complete_stream = _fake_stream
        user = SimpleNamespace(id=7)

        with patch("src.app.modules.ai.router.get_chat_completion_service", return_value=mock_service):
            stream_resp = await chat_completion_stream(
                session_id=1,
                request=ChatCompletionRequest(message="hello"),
                response=resp,
                current_user=user,  # type: ignore[arg-type]
                db=AsyncMock(),
            )

        assert "content-length" not in stream_resp.headers
        assert "x-unrelated-header" not in stream_resp.headers
        assert stream_resp.headers["x-ratelimit-limit"] == "60"
        assert stream_resp.headers["x-ratelimit-remaining"] == "59"
        assert stream_resp.headers["cache-control"] == "no-cache"
