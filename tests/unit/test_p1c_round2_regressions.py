"""Regression tests for Round 2 Priority 1-C (AI Providers, Workers, Pagination, Lifecycle & Resilience).

Covers all 5 verified P1-C items from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 29.2: @monitor_job swallows Redis telemetry errors (never fails succeeded jobs) + propagates arq.worker.Retry
        without staging DLQ + stages DLQ only on final attempt (job_try >= max_tries)
- 29.3: OpenAI & Anthropic _get_client recreate closed AsyncClient with explicit Limits; all 3 AI providers
        call await response.aread() before response.raise_for_status() in streaming methods
- 30.3: decode_keyset_cursor handles non-ASCII digits ("²"), rejects empty id, and rejects naive timestamps
- 31.3: compose_phases tears down only started phases on startup failure and isolates teardown/tail errors
- 36.3: db_circuit_guard releases probe synchronously on BaseException cancellation; CircuitBreaker.reset_async
        acquires breaker lock and CircuitBreakerRegistry._get_lock rebinds cleanly across event loops
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from arq.worker import Retry

from src.app.core.pagination import decode_keyset_cursor
from src.app.core.resilience.db_circuit_breaker import db_circuit_guard
from src.app.core.resilience.registry import CircuitBreakerRegistry
from src.app.core.runtime import StartupPhase, compose_phases
from src.app.core.utils.circuit_breaker import CircuitBreaker, CircuitState
from src.app.core.utils.job_wrapper import monitor_job
from src.app.modules.ai.anthropic_provider import AnthropicProvider
from src.app.modules.ai.ollama_provider import OllamaProvider
from src.app.modules.ai.openai_provider import OpenAIProvider
from src.app.modules.ai.providers import AIProviderError, ChatMessage

# ---------------------------------------------------------------------------
# 29.2: @monitor_job Redis error isolation + Retry guard + final-attempt DLQ
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_29_2_monitor_job_does_not_fail_succeeded_job_when_redis_errors() -> None:
    mock_monitor = MagicMock()
    mock_monitor.record_job_start = AsyncMock(side_effect=RuntimeError("redis down on start"))
    mock_monitor.record_job_success = AsyncMock(side_effect=RuntimeError("redis down on success"))
    mock_monitor.record_job_failure = AsyncMock()

    @monitor_job("my_task")
    async def sample_task(ctx: dict) -> str:
        return "ok"

    with patch("src.app.core.utils.job_wrapper.get_job_monitor", return_value=mock_monitor):
        result = await sample_task({"job_id": "j1"})

    assert result == "ok"
    mock_monitor.record_job_failure.assert_not_awaited()


@pytest.mark.asyncio
async def test_29_2_monitor_job_propagates_arq_retry_without_recording_failure() -> None:
    mock_monitor = MagicMock()
    mock_monitor.record_job_start = AsyncMock()
    mock_monitor.record_job_success = AsyncMock()
    mock_monitor.record_job_failure = AsyncMock()

    @monitor_job("retryable_task")
    async def sample_task(ctx: dict) -> None:
        raise Retry(defer=5)

    with (
        patch("src.app.core.utils.job_wrapper.get_job_monitor", return_value=mock_monitor),
        pytest.raises(Retry),
    ):
        await sample_task({"job_id": "j2", "job_try": 1, "max_tries": 3})

    mock_monitor.record_job_failure.assert_not_awaited()
    mock_monitor.record_job_success.assert_not_awaited()


@pytest.mark.asyncio
async def test_29_2_monitor_job_stages_dlq_only_on_final_attempt() -> None:
    mock_monitor = MagicMock()
    mock_monitor.record_job_start = AsyncMock()
    mock_monitor.record_job_failure = AsyncMock()

    @monitor_job("failing_task")
    async def sample_task(ctx: dict) -> None:
        raise ValueError("boom")

    with (
        patch("src.app.core.utils.job_wrapper.get_job_monitor", return_value=mock_monitor),
        pytest.raises(ValueError, match="boom"),
    ):
        await sample_task({"job_id": "j3", "job_try": 1, "max_tries": 3})
    mock_monitor.record_job_failure.assert_awaited_once_with("j3", "failing_task", "boom", stage_dlq=False)

    mock_monitor.record_job_failure.reset_mock()
    with (
        patch("src.app.core.utils.job_wrapper.get_job_monitor", return_value=mock_monitor),
        pytest.raises(ValueError, match="boom"),
    ):
        await sample_task({"job_id": "j3", "job_try": 3, "max_tries": 3})
    mock_monitor.record_job_failure.assert_awaited_once_with("j3", "failing_task", "boom", stage_dlq=True)


# ---------------------------------------------------------------------------
# 29.3: Closed AsyncClient reuse + pool Limits + streaming aread() error body
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_29_3_openai_and_anthropic_recreate_closed_client_with_limits() -> None:
    openai = OpenAIProvider(api_key="sk-test")
    c1 = openai._get_client()
    assert c1._transport._pool._max_connections == 100  # type: ignore[attr-defined]
    await openai.close()
    assert c1.is_closed
    c2 = openai._get_client()
    assert c2 is not c1
    assert not c2.is_closed
    await openai.close()

    anthropic = AnthropicProvider(api_key="ak-test")
    a1 = anthropic._get_client()
    assert a1._transport._pool._max_connections == 100  # type: ignore[attr-defined]
    await anthropic.close()
    assert a1.is_closed
    a2 = anthropic._get_client()
    assert a2 is not a1
    assert not a2.is_closed
    await anthropic.close()


@pytest.mark.asyncio
async def test_29_3_streaming_reads_error_body_before_raise_for_status() -> None:
    """All three providers read the error response body so _map_error preserves provider detail."""

    class _UnreadErrorStream(httpx.AsyncByteStream):
        def __init__(self, body: bytes) -> None:
            self._body = body

        async def __aiter__(self):
            yield self._body

    def _make_stream_client(status_code: int, body: bytes) -> MagicMock:
        req = httpx.Request("POST", "https://api.example.invalid/stream")
        resp = httpx.Response(status_code, request=req, stream=_UnreadErrorStream(body))

        @asynccontextmanager
        async def _stream(*args, **kwargs):
            yield resp

        client = MagicMock()
        client.stream = _stream
        return client

    msg = [ChatMessage(role="user", content="hello")]

    # OpenAI
    openai = OpenAIProvider(api_key="sk-test")
    with (
        patch.object(openai, "_get_client", return_value=_make_stream_client(429, b'{"error":{"message":"rate cap"}}')),
        pytest.raises(AIProviderError, match="rate cap"),
    ):
        async for _ in openai.generate_text_stream(msg, model="gpt-4o"):
            pass

    # Anthropic
    anthropic = AnthropicProvider(api_key="ak-test")
    with (
        patch.object(
            anthropic,
            "_get_client",
            return_value=_make_stream_client(400, b'{"error":{"message":"bad prompt"}}'),
        ),
        pytest.raises(AIProviderError, match="bad prompt"),
    ):
        async for _ in anthropic.generate_text_stream(msg, model="claude-3-5-sonnet"):
            pass

    # Ollama
    ollama = OllamaProvider(base_url="http://localhost:11434")
    with (
        patch.object(ollama, "_get_client", return_value=_make_stream_client(404, b'{"error":"model not found"}')),
        pytest.raises(AIProviderError, match="model not found"),
    ):
        async for _ in ollama.generate_text_stream(msg, model="missing-model"):
            pass


# ---------------------------------------------------------------------------
# 30.3: decode_keyset_cursor non-ASCII digits, empty ID & naive datetime
# ---------------------------------------------------------------------------


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def test_30_3_decode_keyset_cursor_handles_non_ascii_digits_and_rejects_empty_or_naive() -> None:
    # Non-ASCII digit ("²") must NOT crash int(); stays a string
    created_at, row_id = decode_keyset_cursor(_b64("2026-01-01T00:00:00+00:00|²"))
    assert created_at.tzinfo is not None
    assert row_id == "²"

    # Empty id after delimiter must raise ValueError
    with pytest.raises(ValueError, match="Malformed keyset cursor"):
        decode_keyset_cursor(_b64("2026-01-01T00:00:00+00:00|"))

    # Naive timestamp is normalized to UTC so asyncpg TIMESTAMPTZ bindings succeed
    naive_dt, naive_id = decode_keyset_cursor(_b64("2026-01-01T00:00:00|42"))
    assert naive_dt.tzinfo is not None
    assert naive_id == 42


# ---------------------------------------------------------------------------
# 31.3: compose_phases tears down only started phases & isolates teardown errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_31_3_compose_phases_tears_down_only_started_and_runs_all_cleanups_on_error() -> None:
    events: list[str] = []

    async def start_a() -> None:
        events.append("start:a")

    async def stop_a() -> None:
        events.append("stop:a")
        raise RuntimeError("stop_a exploded")

    async def start_b() -> None:
        events.append("start:b")

    async def stop_b() -> None:
        events.append("stop:b")
        raise RuntimeError("stop_b exploded")

    async def start_c_fail() -> None:
        events.append("start:c")
        raise ValueError("boot failure in c")

    async def stop_c() -> None:
        events.append("stop:c")

    async def tail_1() -> None:
        events.append("tail:1")
        raise RuntimeError("tail_1 exploded")

    async def tail_2() -> None:
        events.append("tail:2")

    phases = [
        StartupPhase("a", start_a, stop_a),
        StartupPhase("b", start_b, stop_b),
        StartupPhase("c", start_c_fail, stop_c),
    ]

    with pytest.raises(ValueError, match="boot failure in c"):
        async with compose_phases(phases, tail=(tail_1, tail_2), teardown_on_startup_failure=True):
            pass

    # c never started -> stop:c NOT called; errors in stop:b, stop:a, tail:1 do not abort tail:2
    assert events == ["start:a", "start:b", "start:c", "stop:b", "stop:a", "tail:1", "tail:2"]


# ---------------------------------------------------------------------------
# 36.3: db_circuit_guard sync release_probe on cancel + CircuitBreaker.reset_async
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_36_3_db_circuit_guard_releases_probe_synchronously_on_cancel() -> None:
    breaker = CircuitBreaker(name="test_db", failure_threshold=1, recovery_timeout=0.01)
    await breaker.record_failure(RuntimeError("down"))
    await asyncio.sleep(0.02)
    assert breaker.state == CircuitState.HALF_OPEN

    with (
        patch("src.app.core.resilience.db_circuit_breaker.db_circuit", breaker),
        patch.object(breaker, "clear_probe_async", AsyncMock()) as mock_async_clear,
        patch.object(breaker, "release_probe", wraps=breaker.release_probe) as mock_sync_release,
    ):
        with pytest.raises(asyncio.CancelledError):
            async with db_circuit_guard():
                raise asyncio.CancelledError

    mock_async_clear.assert_not_awaited()
    mock_sync_release.assert_called_once()
    assert breaker._probe_in_progress is False


@pytest.mark.asyncio
async def test_36_3_registry_reset_uses_breaker_reset_async_and_rebinds_lock_across_loops() -> None:
    reg = CircuitBreakerRegistry()
    breaker = CircuitBreaker(name="svc", failure_threshold=1, recovery_timeout=60.0)
    reg.register("svc", breaker)
    await breaker.record_failure(RuntimeError("err"))
    assert breaker.state == CircuitState.OPEN

    with patch.object(breaker, "reset_async", wraps=breaker.reset_async) as mock_reset_async:
        assert await reg.reset("svc", broadcast=False) is True
    mock_reset_async.assert_awaited_once()
    assert breaker.state == CircuitState.CLOSED

    # Simulate stale loop binding: _get_lock must rebind to the current running loop
    reg._lock_loop = MagicMock()
    old_lock = reg._lock
    new_lock = reg._get_lock()
    assert new_lock is not old_lock
    assert reg._lock_loop is asyncio.get_running_loop()
