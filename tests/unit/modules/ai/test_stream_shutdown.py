"""Unit tests for Phase 5 graceful shutdown of AI SSE chat streaming."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, Response

from src.app.core.shutdown import mark_draining
from src.app.modules.ai.completion import ChatCompletionService, PreparedChatTurn, _iter_until_draining
from src.app.modules.ai.providers import AIProviderError
from src.app.modules.ai.router import chat_completion_stream
from src.app.modules.ai.schemas import ChatCompletionRequest


def _prepared_turn() -> PreparedChatTurn:
    return PreparedChatTurn(
        model="gemma3",
        temperature=0.7,
        max_tokens=128,
        system_prompt=None,
        history=[{"role": "user", "content": "hello"}],
    )


class TestAIRouterStreamDrainRejection:
    @pytest.mark.asyncio
    async def test_chat_completion_stream_rejects_503_before_prepare_when_draining(self) -> None:
        mark_draining()
        mock_db = AsyncMock()
        mock_user = SimpleNamespace(id=42)
        req = ChatCompletionRequest(message="hello")

        with patch("src.app.modules.ai.router.get_chat_completion_service") as svc_factory:
            with pytest.raises(HTTPException) as exc_info:
                await chat_completion_stream(
                    session_id=1,
                    request=req,
                    response=Response(),
                    current_user=mock_user,  # type: ignore[arg-type]
                    db=mock_db,
                )

        assert exc_info.value.status_code == 503
        assert exc_info.value.headers == {"Retry-After": "5"}
        svc_factory.assert_not_called()

    @pytest.mark.asyncio
    async def test_chat_completion_non_streaming_rejects_503_when_draining(self) -> None:
        from src.app.modules.ai.router import chat_completion

        mark_draining()
        mock_db = AsyncMock()
        mock_user: Any = SimpleNamespace(id=42)
        req = ChatCompletionRequest(message="hello")

        with patch("src.app.modules.ai.router.get_chat_completion_service") as svc_factory:
            with pytest.raises(HTTPException) as exc_info:
                await chat_completion(
                    session_id=1,
                    request=req,
                    current_user=mock_user,
                    db=mock_db,
                )

        assert exc_info.value.status_code == 503
        assert exc_info.value.headers == {"Retry-After": "5"}
        svc_factory.assert_not_called()

    @pytest.mark.asyncio
    async def test_drain_dependency_short_circuits_before_rate_limiter_and_db(self) -> None:
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient

        from src.app.api.deps.ai_rate_limit import check_rate_limit_dependency
        from src.app.core.db.database import async_get_db
        from src.app.modules.ai.router import router as ai_router

        mark_draining()
        rate_limit_called = False
        db_called = False

        async def _fail_if_called_rate_limit() -> Any:
            nonlocal rate_limit_called
            rate_limit_called = True
            return SimpleNamespace(id=1)

        async def _fail_if_called_db() -> AsyncGenerator[Any]:
            nonlocal db_called
            db_called = True
            yield AsyncMock()

        app = FastAPI()
        app.include_router(ai_router)
        app.dependency_overrides[check_rate_limit_dependency] = _fail_if_called_rate_limit
        app.dependency_overrides[async_get_db] = _fail_if_called_db

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for path in ("/ai/sessions/1/chat", "/ai/sessions/1/chat/stream"):
                resp = await client.post(path, json={"message": "hi"})
                assert resp.status_code == 503
                assert resp.headers.get("retry-after") == "5"

        assert rate_limit_called is False
        assert db_called is False
        openapi = app.openapi()
        assert "503" in openapi["paths"]["/ai/sessions/{session_id}/chat/stream"]["post"]["responses"]


class TestIterUntilDraining:
    @pytest.mark.asyncio
    async def test_wakes_immediately_while_blocked_on_slow_upstream_and_closes_iterator(self) -> None:
        closed = False
        first_chunk_delivered = asyncio.Event()
        never_resolves = asyncio.Event()

        async def _slow_upstream() -> AsyncGenerator[dict[str, Any]]:
            nonlocal closed
            try:
                yield {"content": "hello ", "done": False, "token_count": None}
                first_chunk_delivered.set()
                await never_resolves.wait()
                yield {"content": "unreachable", "done": False, "token_count": None}
            finally:
                closed = True

        collected: list[dict[str, Any]] = []

        async def _consume() -> None:
            async for chunk in _iter_until_draining(_slow_upstream()):
                collected.append(chunk)

        consumer = asyncio.create_task(_consume())
        await asyncio.wait_for(first_chunk_delivered.wait(), timeout=1.0)
        # Allow consumer to suspend waiting on the second chunk.
        await asyncio.sleep(0.02)

        mark_draining()
        await asyncio.wait_for(consumer, timeout=1.0)

        assert closed is True
        assert collected == [
            {"content": "hello ", "done": False, "token_count": None},
            {"content": "", "done": True, "interrupted": True, "reason": "server_shutdown"},
        ]

    @pytest.mark.asyncio
    async def test_normal_done_chunk_racing_with_shutdown_emits_no_duplicate_done(self) -> None:
        async def _completing_upstream() -> AsyncGenerator[dict[str, Any]]:
            yield {"content": "complete", "done": False, "token_count": None}
            yield {"content": "", "done": True, "token_count": 12}

        chunks: list[dict[str, Any]] = []
        async for chunk in _iter_until_draining(_completing_upstream()):
            chunks.append(chunk)
            if chunk.get("done"):
                mark_draining()

        done_chunks = [c for c in chunks if c.get("done")]
        assert len(done_chunks) == 1
        assert done_chunks[0] == {"content": "", "done": True, "token_count": 12}
        assert all(not c.get("interrupted") for c in chunks)

    @pytest.mark.asyncio
    async def test_external_cancellation_mid_wait_cancels_inner_tasks_before_aclose(self) -> None:
        entered_wait = asyncio.Event()
        never_resolves = asyncio.Event()
        closed = False

        async def _blocked_upstream() -> AsyncGenerator[dict[str, Any]]:
            nonlocal closed
            try:
                entered_wait.set()
                await never_resolves.wait()
                yield {"content": "never", "done": False, "token_count": None}
            finally:
                closed = True

        gen = _iter_until_draining(_blocked_upstream())

        async def _runner() -> None:
            async for _ in gen:
                pass

        task = asyncio.create_task(_runner())
        await asyncio.wait_for(entered_wait.wait(), timeout=1.0)
        await asyncio.sleep(0.02)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Must have closed the upstream generator cleanly with no "already running" RuntimeError.
        assert closed is True


class TestCompleteStreamShutdownBehavior:
    @pytest.mark.asyncio
    async def test_complete_stream_already_draining_skips_provider_call(self) -> None:
        mark_draining()
        provider = MagicMock(provider_name="ollama")
        provider.generate_text_stream = MagicMock()
        service = ChatCompletionService(AsyncMock(), provider=provider)
        req = ChatCompletionRequest(message="hi")

        chunks = [
            chunk
            async for chunk in service.complete_stream(1, 7, req, prepared_turn=_prepared_turn())
        ]

        assert chunks == [{"content": "", "done": True, "interrupted": True, "reason": "server_shutdown"}]
        provider.generate_text_stream.assert_not_called()

    @pytest.mark.asyncio
    async def test_primary_error_during_drain_skips_fallback_provider(self) -> None:
        provider = MagicMock(provider_name="ollama")
        fallback = MagicMock(provider_name="openai")
        service = ChatCompletionService(AsyncMock(), provider=provider, fallback_provider=fallback)
        req = ChatCompletionRequest(message="hi")

        async def _failing_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[dict[str, Any]]:
            mark_draining()
            raise AIProviderError("upstream error", provider="ollama", error_code="provider_down")
            yield {}  # pragma: no cover

        fallback_spy = AsyncMock(return_value=fallback)
        with (
            patch.object(service, "_invoke_chat_stream", side_effect=_failing_stream),
            patch.object(service, "_fallback_candidate", new=fallback_spy),
        ):
            with pytest.raises(Exception, match="upstream error"):
                async for _ in service.complete_stream(1, 7, req, prepared_turn=_prepared_turn()):
                    pass

        fallback_spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_partial_output_persists_with_bounded_retry_backoff_during_drain(self) -> None:
        provider = MagicMock(provider_name="ollama")
        service = ChatCompletionService(AsyncMock(), provider=provider)
        req = ChatCompletionRequest(message="hi")
        never_resolves = asyncio.Event()
        first_sent = asyncio.Event()

        async def _partial_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[dict[str, Any]]:
            yield {"content": "partial reply", "done": False, "token_count": None}
            first_sent.set()
            await never_resolves.wait()

        scheduled_tasks: list[asyncio.Task[Any]] = []
        sleep_delays: list[float] = []
        attempts = 0

        async def _flaky_persist(*_args: Any, **_kwargs: Any) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient db error")

        real_sleep = asyncio.sleep

        async def _fake_sleep(delay: float) -> None:
            sleep_delays.append(delay)

        def _capture_task(coro: Any, **_kwargs: Any) -> asyncio.Task[Any]:
            t = asyncio.create_task(coro)
            scheduled_tasks.append(t)
            return t

        fake_usage_ctx = MagicMock()
        fake_usage_ctx.__aenter__ = AsyncMock(return_value=AsyncMock())
        fake_usage_ctx.__aexit__ = AsyncMock(return_value=False)

        collected: list[dict[str, Any]] = []

        async def _consume() -> None:
            async for chunk in service.complete_stream(1, 7, req, prepared_turn=_prepared_turn()):
                collected.append(chunk)

        with (
            patch.object(service, "_invoke_chat_stream", side_effect=_partial_stream),
            patch.object(service, "_persist_assistant_message", side_effect=_flaky_persist),
            patch("src.app.modules.ai.completion.local_session", return_value=fake_usage_ctx),
            patch("src.app.modules.ai.token_usage.AITokenUsageService.save_token_usage", new=AsyncMock()),
            patch("src.app.modules.ai.token_usage.log_token_usage"),
            patch("src.app.core.utils.background_task.create_safe_task", side_effect=_capture_task),
            patch("src.app.modules.ai.completion.asyncio.sleep", side_effect=_fake_sleep),
        ):
            consumer = asyncio.create_task(_consume())
            await asyncio.wait_for(first_sent.wait(), timeout=1.0)
            await real_sleep(0.02)
            mark_draining()
            await asyncio.wait_for(consumer, timeout=1.0)
            assert len(scheduled_tasks) == 1
            await asyncio.wait_for(scheduled_tasks[0], timeout=1.0)

        assert collected[-1] == {"content": "", "done": True, "interrupted": True, "reason": "server_shutdown"}
        assert attempts == 2
        assert sleep_delays == [0.5]

    @pytest.mark.asyncio
    async def test_pre_first_chunk_drain_and_provider_error_clean_up_orphaned_user_message(self) -> None:
        """F-11 regression: committed user turn is deleted if streaming fails or drains before first chunk."""
        req = ChatCompletionRequest(message="hi")
        turn_with_id = PreparedChatTurn(
            model="gemma3",
            temperature=0.7,
            max_tokens=128,
            system_prompt=None,
            history=[{"role": "user", "content": "hi"}],
            user_message_id=99,
        )

        # Case 1: Draining before any chunk is yielded cleans up user_message_id=99.
        mark_draining()
        provider = MagicMock(provider_name="ollama")
        service = ChatCompletionService(AsyncMock(), provider=provider)
        scheduled: list[asyncio.Task[Any]] = []
        fresh_db = AsyncMock()
        fake_session_ctx = MagicMock()
        fake_session_ctx.__aenter__ = AsyncMock(return_value=fresh_db)
        fake_session_ctx.__aexit__ = AsyncMock(return_value=False)
        fake_crud = MagicMock()
        fake_crud.delete = AsyncMock()

        def _capture_task(coro: Any, **_kwargs: Any) -> asyncio.Task[Any]:
            t = asyncio.create_task(coro)
            scheduled.append(t)
            return t

        with (
            patch("src.app.modules.ai.service.local_session", return_value=fake_session_ctx),
            patch("src.app.modules.ai.service.crud_chat_messages", fake_crud),
            patch("src.app.core.utils.background_task.create_safe_task", side_effect=_capture_task),
        ):
            chunks = [c async for c in service.complete_stream(1, 7, req, prepared_turn=turn_with_id)]
            assert chunks == [{"content": "", "done": True, "interrupted": True, "reason": "server_shutdown"}]
            assert len(scheduled) == 1
            await asyncio.wait_for(scheduled[0], timeout=1.0)

        fake_crud.delete.assert_awaited_once_with(db=fresh_db, id=99)
        fresh_db.commit.assert_awaited_once()

        # Case 2: Primary provider error before first chunk (with no fallback) also cleans up user_message_id=99.
        from src.app.core.shutdown import reset_draining

        reset_draining()
        scheduled.clear()
        fake_crud.delete.reset_mock()
        fresh_db.commit.reset_mock()

        async def _failing_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[dict[str, Any]]:
            raise AIProviderError("provider down", provider="ollama", error_code="provider_down")
            yield {}  # pragma: no cover

        with (
            patch.object(service, "_invoke_chat_stream", side_effect=_failing_stream),
            patch("src.app.modules.ai.service.local_session", return_value=fake_session_ctx),
            patch("src.app.modules.ai.service.crud_chat_messages", fake_crud),
            patch("src.app.core.utils.background_task.create_safe_task", side_effect=_capture_task),
        ):
            with pytest.raises(Exception, match="provider down"):
                async for _ in service.complete_stream(1, 7, req, prepared_turn=turn_with_id):
                    pass
            assert len(scheduled) == 1
            await asyncio.wait_for(scheduled[0], timeout=1.0)

        fake_crud.delete.assert_awaited_once_with(db=fresh_db, id=99)
        fresh_db.commit.assert_awaited_once()
