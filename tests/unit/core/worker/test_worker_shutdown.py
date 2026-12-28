"""Unit tests for Phase 4 ARQ worker graceful drain and reverse-order teardown."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app.core.config import settings
from src.app.core.security.session_manager import _UNSET, SessionManager
from src.app.core.worker.functions import shutdown as worker_shutdown
from src.app.core.worker.settings import LowPriorityWorkerSettings, WorkerSettings


class TestWorkerJobCompletionWait:
    def test_job_completion_wait_wired_and_mirrored(self) -> None:
        assert WorkerSettings.handle_signals is True
        assert WorkerSettings.job_completion_wait == settings.arq.ARQ_JOB_COMPLETION_WAIT
        assert WorkerSettings.job_completion_wait > 0
        assert "job_completion_wait" in vars(LowPriorityWorkerSettings)
        assert LowPriorityWorkerSettings.job_completion_wait == WorkerSettings.job_completion_wait


class TestSessionManagerResetRedisClient:
    def test_reset_redis_client_restores_unset_and_lazy_provider_fallback(self) -> None:
        mgr = SessionManager()
        bound_client = MagicMock(name="bound_redis")
        provider_client = MagicMock(name="provider_redis")

        mgr.set_redis_client(bound_client)
        assert mgr.redis_client is bound_client

        with (
            patch("src.app.core.redis_provider.get_redis", return_value=provider_client) as get_redis_mock,
            patch("src.app.core.security.session_manager.logger.info") as log_info,
        ):
            mgr.reset_redis_client()
            assert mgr._redis_client is _UNSET
            assert mgr.redis_client is provider_client

        get_redis_mock.assert_called_once()
        log_info.assert_not_called()


class TestWorkerShutdownTeardown:
    @pytest.mark.asyncio
    async def test_shutdown_executes_in_strict_reverse_dependency_order(self) -> None:
        events: list[str] = []
        observed_timeout: list[float] = []

        async def _drain(timeout: float = 5.0) -> int:
            observed_timeout.append(timeout)
            events.append("drain_background_tasks")
            return 0

        async def _close_http() -> None:
            events.append("close_webhook_http_client")

        def _reset_container(token: Any) -> None:
            events.append(f"reset_container:{token}")

        def _reset_session_mgr() -> None:
            events.append("reset_session_manager")

        def _reset_bus() -> None:
            events.append("reset_event_bus")

        async def _dispose_db() -> None:
            events.append("dispose_engines")

        async def _shutdown_redis() -> None:
            events.append("shutdown_clients")

        def _shutdown_log() -> None:
            events.append("shutdown_logging")

        fake_collabs = SimpleNamespace(close_webhook_http_client=_close_http)
        ctx: dict[str, Any] = {"_container_token": "tok-1", "container": object()}

        with (
            patch.object(settings.app, "SHUTDOWN_BG_TASK_TIMEOUT_SECONDS", 9.5),
            patch("src.app.core.utils.background_task.drain_background_tasks", side_effect=_drain),
            patch("src.app.core.worker.registry.require_feature_collaborators", return_value=fake_collabs),
            patch("src.app.core.container.reset_active_container", side_effect=_reset_container),
            patch(
                "src.app.core.security.session_manager.session_manager.reset_redis_client",
                side_effect=_reset_session_mgr,
            ),
            patch("src.app.core.events.reset_event_bus", side_effect=_reset_bus),
            patch("src.app.core.db.database.dispose_engines", side_effect=_dispose_db),
            patch("src.app.core.redis_provider.shutdown", side_effect=_shutdown_redis),
            patch("src.app.core.logger.shutdown_logging", side_effect=_shutdown_log),
        ):
            await worker_shutdown(ctx)  # type: ignore[arg-type]

        assert observed_timeout == [9.5]
        assert "_container_token" not in ctx
        assert "container" not in ctx
        assert events == [
            "drain_background_tasks",
            "close_webhook_http_client",
            "reset_container:tok-1",
            "reset_session_manager",
            "reset_event_bus",
            "dispose_engines",
            "shutdown_clients",
            "shutdown_logging",
        ]

    @pytest.mark.asyncio
    async def test_shutdown_isolates_failures_and_always_flushes_logging(self) -> None:
        fake_collabs = SimpleNamespace(
            close_webhook_http_client=AsyncMock(side_effect=RuntimeError("http fail"))
        )
        shutdown_log_mock = MagicMock()
        dispose_mock = AsyncMock(side_effect=RuntimeError("db fail"))
        redis_mock = AsyncMock(side_effect=RuntimeError("redis fail"))
        ctx: dict[str, Any] = {"_container_token": "bad-tok", "container": object()}

        with (
            patch(
                "src.app.core.utils.background_task.drain_background_tasks",
                new=AsyncMock(side_effect=RuntimeError("drain fail")),
            ),
            patch("src.app.core.worker.registry.require_feature_collaborators", return_value=fake_collabs),
            patch("src.app.core.container.reset_active_container", side_effect=ValueError("token mismatch")),
            patch(
                "src.app.core.security.session_manager.session_manager.reset_redis_client",
                side_effect=RuntimeError("session fail"),
            ),
            patch("src.app.core.events.reset_event_bus", side_effect=RuntimeError("bus fail")),
            patch("src.app.core.db.database.dispose_engines", new=dispose_mock),
            patch("src.app.core.redis_provider.shutdown", new=redis_mock),
            patch("src.app.core.logger.shutdown_logging", new=shutdown_log_mock),
        ):
            await worker_shutdown(ctx)  # type: ignore[arg-type]

        fake_collabs.close_webhook_http_client.assert_awaited_once()
        dispose_mock.assert_awaited_once()
        redis_mock.assert_awaited_once()
        shutdown_log_mock.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_shutdown_marks_draining_and_isolates_logging_shutdown_failure(self) -> None:
        from src.app.core.shutdown import is_draining, reset_draining

        reset_draining()
        draining_during_drain = False

        async def _capture_draining(timeout: float = 5.0) -> int:
            nonlocal draining_during_drain
            draining_during_drain = is_draining()
            return 0

        fake_collabs = SimpleNamespace(close_webhook_http_client=AsyncMock())
        with (
            patch("src.app.core.utils.background_task.drain_background_tasks", side_effect=_capture_draining),
            patch("src.app.core.worker.registry.require_feature_collaborators", return_value=fake_collabs),
            patch("src.app.core.security.session_manager.session_manager.reset_redis_client"),
            patch("src.app.core.events.reset_event_bus"),
            patch("src.app.core.db.database.dispose_engines", new=AsyncMock()),
            patch("src.app.core.redis_provider.shutdown", new=AsyncMock()),
            patch("src.app.core.logger.shutdown_logging", side_effect=OSError("handler close failed")),
        ):
            await worker_shutdown({})  # type: ignore[arg-type]

        assert draining_during_drain is True
        assert is_draining() is True
