"""Unit tests for Phase 1 graceful shutdown primitives, config, and shared DB disposal."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError

import src.app.core.db.database as db_module
import src.app.core.shutdown as shutdown_module
from src.app.core.config.app import AppSettings
from src.app.core.config.integrations import ArqSettings
from src.app.core.db.database import dispose_engines, get_async_engine, get_audit_engine
from src.app.core.shutdown import get_shutdown_event, is_draining, mark_draining, reset_draining


class TestShutdownState:
    def test_defaults_and_idempotent_transitions(self) -> None:
        assert is_draining() is False
        assert mark_draining() is True
        assert is_draining() is True
        assert mark_draining() is False

        reset_draining()
        assert is_draining() is False
        assert mark_draining() is True

    def test_shutdown_module_is_lock_free(self) -> None:
        # Verify at runtime that shutdown.py binds no threading primitives or locks
        # and supports re-entrant transitions without acquiring any lock.
        lock_type = type(threading.Lock())
        rlock_type = type(threading.RLock())
        for name, value in vars(shutdown_module).items():
            assert value is not threading, f"shutdown.py must not import threading (bound as {name})"
            assert not isinstance(value, (lock_type, rlock_type)), f"shutdown.py must stay lock-free ({name})"
        assert mark_draining() is True
        assert mark_draining() is False
        reset_draining()
        assert is_draining() is False

    @pytest.mark.asyncio
    async def test_get_shutdown_event_wakes_on_same_loop(self) -> None:
        event = get_shutdown_event()
        assert not event.is_set()
        assert get_shutdown_event() is event

        assert mark_draining() is True
        await asyncio.wait_for(event.wait(), timeout=1.0)
        assert event.is_set()

    @pytest.mark.asyncio
    async def test_get_shutdown_event_already_set_after_mark_draining(self) -> None:
        assert mark_draining() is True
        event = get_shutdown_event()
        assert event.is_set()

    @pytest.mark.asyncio
    async def test_mark_draining_from_worker_thread_wakes_event_loop(self) -> None:
        event = get_shutdown_event()
        assert not event.is_set()

        transition_result: list[bool] = []

        def _signal_from_thread() -> None:
            transition_result.append(mark_draining())

        thread = threading.Thread(target=_signal_from_thread, daemon=True)
        thread.start()
        await asyncio.wait_for(event.wait(), timeout=2.0)
        thread.join(timeout=2.0)

        assert transition_result == [True]
        assert is_draining() is True
        assert event.is_set()

    def test_event_resets_cleanly_across_distinct_event_loops(self) -> None:
        async def _capture_event() -> asyncio.Event:
            return get_shutdown_event()

        loop1 = asyncio.new_event_loop()
        try:
            event1 = loop1.run_until_complete(_capture_event())
            assert not event1.is_set()
        finally:
            loop1.close()

        # Marking draining against a closed loop must not raise.
        assert mark_draining() is True
        reset_draining()

        loop2 = asyncio.new_event_loop()
        try:
            event2 = loop2.run_until_complete(_capture_event())
            assert event2 is not event1
            assert not event2.is_set()
        finally:
            loop2.close()


class TestConftestIsolation:
    def test_a_sets_draining_state(self) -> None:
        assert is_draining() is False
        assert mark_draining() is True
        assert is_draining() is True

    def test_b_observes_clean_non_draining_state(self) -> None:
        assert is_draining() is False


class TestShutdownConfig:
    def test_app_settings_defaults_and_bounds(self) -> None:
        cfg = AppSettings()
        assert cfg.SHUTDOWN_DRAIN_DELAY_SECONDS == 0.0
        assert cfg.SHUTDOWN_BG_TASK_TIMEOUT_SECONDS == 5.0

        valid = AppSettings(SHUTDOWN_DRAIN_DELAY_SECONDS=5.0, SHUTDOWN_BG_TASK_TIMEOUT_SECONDS=12.5)
        assert valid.SHUTDOWN_DRAIN_DELAY_SECONDS == 5.0
        assert valid.SHUTDOWN_BG_TASK_TIMEOUT_SECONDS == 12.5

        with pytest.raises(ValidationError):
            AppSettings(SHUTDOWN_DRAIN_DELAY_SECONDS=-1.0)
        with pytest.raises(ValidationError):
            AppSettings(SHUTDOWN_DRAIN_DELAY_SECONDS=61.0)
        with pytest.raises(ValidationError):
            AppSettings(SHUTDOWN_BG_TASK_TIMEOUT_SECONDS=0.1)
        with pytest.raises(ValidationError):
            AppSettings(SHUTDOWN_BG_TASK_TIMEOUT_SECONDS=61.0)

    def test_arq_settings_job_completion_wait_defaults_and_bounds(self) -> None:
        cfg = ArqSettings()
        assert cfg.ARQ_JOB_COMPLETION_WAIT == 60

        assert ArqSettings(ARQ_JOB_COMPLETION_WAIT=0).ARQ_JOB_COMPLETION_WAIT == 0
        assert ArqSettings(ARQ_JOB_COMPLETION_WAIT=300).ARQ_JOB_COMPLETION_WAIT == 300

        with pytest.raises(ValidationError):
            ArqSettings(ARQ_JOB_COMPLETION_WAIT=-1)
        with pytest.raises(ValidationError):
            ArqSettings(ARQ_JOB_COMPLETION_WAIT=3601)


class TestSharedDisposeEngines:
    @pytest.mark.asyncio
    async def test_dispose_engines_clears_engines_and_sessionmaker(self) -> None:
        orig_main = db_module._async_engine
        orig_audit = db_module._audit_engine
        orig_session = db_module._local_session
        fake_main = MagicMock(dispose=AsyncMock())
        fake_audit = MagicMock(dispose=AsyncMock())
        fake_session = MagicMock()
        db_module._async_engine = fake_main
        db_module._audit_engine = fake_audit
        db_module._local_session = fake_session
        try:
            await dispose_engines()
            fake_main.dispose.assert_awaited_once()
            fake_audit.dispose.assert_awaited_once()
            assert db_module._async_engine is None
            assert db_module._audit_engine is None
            assert db_module._local_session is None
        finally:
            db_module._async_engine = orig_main
            db_module._audit_engine = orig_audit
            db_module._local_session = orig_session

    @pytest.mark.asyncio
    async def test_dispose_engines_isolates_sqlalchemy_and_unexpected_errors(self) -> None:
        orig_main = db_module._async_engine
        orig_audit = db_module._audit_engine
        orig_session = db_module._local_session
        fake_main = MagicMock(dispose=AsyncMock(side_effect=OperationalError("stmt", {}, Exception("boom"))))
        fake_audit = MagicMock(dispose=AsyncMock())
        db_module._async_engine = fake_main
        db_module._audit_engine = fake_audit
        db_module._local_session = MagicMock()
        try:
            await dispose_engines()
            fake_main.dispose.assert_awaited_once()
            fake_audit.dispose.assert_awaited_once()
            assert db_module._async_engine is None
            assert db_module._audit_engine is None
            assert db_module._local_session is None
        finally:
            db_module._async_engine = orig_main
            db_module._audit_engine = orig_audit
            db_module._local_session = orig_session

    def test_engine_creation_while_draining_logs_warning(self) -> None:
        orig_main = db_module._async_engine
        orig_audit = db_module._audit_engine
        db_module._async_engine = None
        db_module._audit_engine = None
        mark_draining()
        fake_main = MagicMock()
        fake_audit = MagicMock()
        try:
            with (
                patch.object(db_module, "_create_engine", return_value=fake_main),
                patch.object(db_module, "_create_audit_engine", return_value=fake_audit),
                patch.object(db_module.logger, "warning") as warn_mock,
            ):
                assert get_async_engine() is fake_main
                assert get_audit_engine() is fake_audit
            warn_calls = [(call.args[0], call.kwargs) for call in warn_mock.call_args_list]
            assert ("engine_created_while_draining", {"engine": "main"}) in warn_calls
            assert ("engine_created_while_draining", {"engine": "audit"}) in warn_calls
        finally:
            db_module._async_engine = orig_main
            db_module._audit_engine = orig_audit

    @pytest.mark.asyncio
    async def test_dispose_engines_isolates_arbitrary_driver_exception(self) -> None:
        class _CustomDriverError(Exception):
            pass

        orig_main = db_module._async_engine
        orig_audit = db_module._audit_engine
        orig_session = db_module._local_session
        fake_main = MagicMock(dispose=AsyncMock(side_effect=_CustomDriverError("driver fail")))
        fake_audit = MagicMock(dispose=AsyncMock())
        db_module._async_engine = fake_main
        db_module._audit_engine = fake_audit
        db_module._local_session = MagicMock()
        try:
            await dispose_engines()
            fake_main.dispose.assert_awaited_once()
            fake_audit.dispose.assert_awaited_once()
            assert db_module._async_engine is None
            assert db_module._audit_engine is None
            assert db_module._local_session is None
        finally:
            db_module._async_engine = orig_main
            db_module._audit_engine = orig_audit
            db_module._local_session = orig_session

    def test_app_settings_rejects_default_per_page_above_max_per_page(self) -> None:
        from src.app.core.config.app import AppSettings

        with pytest.raises(ValidationError, match="PAGINATION_DEFAULT_PER_PAGE"):
            AppSettings(PAGINATION_DEFAULT_PER_PAGE=50, PAGINATION_MAX_PER_PAGE=25)

    def test_env_validator_warns_when_shutdown_budgets_exceed_docker_headroom(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.app.core.env_validator import EnvironmentValidator, ValidationSeverity

        monkeypatch.setenv("SHUTDOWN_DRAIN_DELAY_SECONDS", "20")
        monkeypatch.setenv("SHUTDOWN_BG_TASK_TIMEOUT_SECONDS", "15")
        warnings = EnvironmentValidator._check_shutdown_budgets()
        assert len(warnings) == 1
        assert warnings[0].severity == ValidationSeverity.WARNING
        assert warnings[0].key == "SHUTDOWN_DRAIN_DELAY_SECONDS"
