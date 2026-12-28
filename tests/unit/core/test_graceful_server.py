"""Unit tests for Phase 6 GracefulUvicornServer entrypoint."""

from __future__ import annotations

import asyncio
import signal
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import uvicorn

from src.app.core.shutdown import is_draining
from src.app.server import GracefulUvicornServer, main, parse_args


def _make_server(*, drain_delay_seconds: float = 0.0) -> GracefulUvicornServer:
    config = uvicorn.Config("src.app.main:app", host="127.0.0.1", port=8000, timeout_graceful_shutdown=30)
    return GracefulUvicornServer(config=config, drain_delay_seconds=drain_delay_seconds)


class TestParseArgsAndMain:
    def test_parse_args_defaults_and_overrides(self) -> None:
        default_args = parse_args([])
        assert default_args.host == "0.0.0.0"
        assert default_args.port == 8000
        assert default_args.timeout_graceful_shutdown == 30

        custom = parse_args(
            [
                "--host",
                "127.0.0.1",
                "--port",
                "9000",
                "--timeout-graceful-shutdown",
                "45",
                "--drain-delay-seconds",
                "5.5",
            ]
        )
        assert custom.host == "127.0.0.1"
        assert custom.port == 9000
        assert custom.timeout_graceful_shutdown == 45
        assert custom.drain_delay_seconds == 5.5

    def test_main_wires_graceful_uvicorn_server_and_runs(self) -> None:
        with patch.object(GracefulUvicornServer, "run") as run_mock:
            main(
                [
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8123",
                    "--timeout-graceful-shutdown",
                    "25",
                    "--drain-delay-seconds",
                    "3",
                ]
            )
        run_mock.assert_called_once_with()


class TestGracefulUvicornServerSignals:
    @pytest.mark.asyncio
    async def test_exits_immediately_when_not_started_even_with_drain_delay(self) -> None:
        server = _make_server(drain_delay_seconds=5.0)
        server._loop = asyncio.get_running_loop()
        server.started = False

        with patch.object(uvicorn.Server, "handle_exit") as super_exit:
            server.handle_exit(signal.SIGTERM, MagicMock())
            await asyncio.sleep(0)

        assert is_draining() is True
        assert server._exit_timer is None
        super_exit.assert_called_once_with(signal.SIGTERM, None)

    @pytest.mark.asyncio
    async def test_exits_immediately_when_drain_delay_is_zero(self) -> None:
        server = _make_server(drain_delay_seconds=0.0)
        server._loop = asyncio.get_running_loop()
        server.started = True

        with patch.object(uvicorn.Server, "handle_exit") as super_exit:
            server.handle_exit(signal.SIGTERM, MagicMock())
            await asyncio.sleep(0)

        assert is_draining() is True
        assert server._exit_timer is None
        super_exit.assert_called_once_with(signal.SIGTERM, None)

    @pytest.mark.asyncio
    async def test_delays_super_handle_exit_without_retaining_frame_when_started(self) -> None:
        server = _make_server(drain_delay_seconds=0.05)
        server._loop = asyncio.get_running_loop()
        server.started = True

        with patch.object(uvicorn.Server, "handle_exit") as super_exit:
            server.handle_exit(signal.SIGTERM, MagicMock())
            await asyncio.sleep(0)
            assert is_draining() is True
            assert server._exit_timer is not None
            super_exit.assert_not_called()

            await asyncio.sleep(0.08)

        assert server._exit_timer is None
        super_exit.assert_called_once_with(signal.SIGTERM, None)

    @pytest.mark.asyncio
    async def test_duplicate_sigterm_cancels_delay_without_force_exit(self) -> None:
        server = _make_server(drain_delay_seconds=5.0)
        server._loop = asyncio.get_running_loop()
        server.started = True

        with patch.object(uvicorn.Server, "handle_exit") as super_exit:
            server.handle_exit(signal.SIGTERM, None)
            await asyncio.sleep(0)
            assert server._exit_timer is not None

            # Second SIGTERM cancels the pre-drain timer and enters normal graceful exit (not force_exit).
            server.handle_exit(signal.SIGTERM, None)
            await asyncio.sleep(0)

        assert server._exit_timer is None
        assert server.force_exit is False
        super_exit.assert_called_once_with(signal.SIGTERM, None)

    @pytest.mark.asyncio
    async def test_duplicate_sigint_cancels_delay_and_sets_force_exit(self) -> None:
        server = _make_server(drain_delay_seconds=5.0)
        server._loop = asyncio.get_running_loop()
        server.started = True

        with patch.object(uvicorn.Server, "handle_exit") as super_exit:
            server.handle_exit(signal.SIGINT, None)
            await asyncio.sleep(0)
            assert server._exit_timer is not None

            server.handle_exit(signal.SIGINT, None)
            await asyncio.sleep(0)

        assert server._exit_timer is None
        assert server.force_exit is True
        super_exit.assert_called_once_with(signal.SIGINT, None)

    @pytest.mark.asyncio
    async def test_shutdown_cancels_pending_exit_timer(self) -> None:
        server = _make_server(drain_delay_seconds=5.0)
        server._loop = asyncio.get_running_loop()
        server.started = True

        async def _fake_super_shutdown(*_args: Any, **_kwargs: Any) -> None:
            return None

        with patch.object(uvicorn.Server, "shutdown", side_effect=_fake_super_shutdown):
            server.handle_exit(signal.SIGTERM, None)
            await asyncio.sleep(0)
            timer = server._exit_timer
            assert timer is not None
            await server.shutdown()

        assert server._exit_timer is None
        assert timer.cancelled() is True

    def test_handle_exit_falls_back_cleanly_when_loop_is_absent(self) -> None:
        server = _make_server(drain_delay_seconds=5.0)
        server._loop = None

        with patch.object(uvicorn.Server, "handle_exit") as super_exit:
            server.handle_exit(signal.SIGTERM, None)
            assert is_draining() is True
            assert server.force_exit is False

            # Duplicate SIGINT without a loop sets force_exit.
            server.handle_exit(signal.SIGINT, None)
            assert server.force_exit is True

        assert super_exit.call_count == 2

    @pytest.mark.asyncio
    async def test_non_enum_signal_number_still_triggers_super_handle_exit(self) -> None:
        server = _make_server(drain_delay_seconds=0.0)
        server._loop = asyncio.get_running_loop()
        server.started = True

        with patch.object(uvicorn.Server, "handle_exit") as super_exit:
            server.handle_exit(999, None)
            await asyncio.sleep(0)

        assert is_draining() is True
        super_exit.assert_called_once_with(999, None)

    @pytest.mark.asyncio
    async def test_first_sigint_does_not_force_exit_when_draining_was_pre_marked(self) -> None:
        """F-05 regression: pre-existing draining state must not turn first SIGINT into force_exit."""
        from src.app.core.shutdown import mark_draining

        mark_draining()
        server = _make_server(drain_delay_seconds=5.0)
        server._loop = asyncio.get_running_loop()
        server.started = True

        with patch.object(uvicorn.Server, "handle_exit") as super_exit:
            server.handle_exit(signal.SIGINT, None)
            await asyncio.sleep(0)
            assert server.force_exit is False
            assert server._exit_timer is not None
            super_exit.assert_not_called()

            # Second SIGINT on this instance forces exit.
            server.handle_exit(signal.SIGINT, None)
            await asyncio.sleep(0)
            assert server.force_exit is True
            assert server._exit_timer is None
            super_exit.assert_called_once_with(signal.SIGINT, None)

    @pytest.mark.asyncio
    async def test_second_sigterm_after_timer_elapsed_logs_signal_repeated_not_cancelled(self) -> None:
        """F-05 regression: repeated SIGTERM after drain timer already fired logs signal_repeated."""
        server = _make_server(drain_delay_seconds=0.02)
        server._loop = asyncio.get_running_loop()
        server.started = True

        log_mock = MagicMock()
        with (
            patch.object(uvicorn.Server, "handle_exit") as super_exit,
            patch("src.app.server.get_logger", return_value=log_mock),
        ):
            server.handle_exit(signal.SIGTERM, None)
            await asyncio.sleep(0.05)
            assert server._exit_timer is None

            server.handle_exit(signal.SIGTERM, None)
            await asyncio.sleep(0)

        assert super_exit.call_count == 2
        info_events = [call.args[0] for call in log_mock.info.call_args_list]
        assert "graceful_shutdown_signal_repeated" in info_events
        assert "graceful_shutdown_drain_cancelled" not in info_events
