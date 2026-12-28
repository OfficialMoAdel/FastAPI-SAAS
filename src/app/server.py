"""Production ASGI entrypoint with LB-aware pre-drain window."""

from __future__ import annotations

import argparse
import asyncio
import signal
import socket
from types import FrameType

import uvicorn

from src.app.core.config import settings
from src.app.core.logger import get_logger
from src.app.core.shutdown import DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS, mark_draining


class GracefulUvicornServer(uvicorn.Server):
    """Uvicorn server that marks readiness draining before closing the socket."""

    def __init__(self, config: uvicorn.Config, drain_delay_seconds: float = 0.0) -> None:
        super().__init__(config)
        self._drain_delay_seconds = max(0.0, drain_delay_seconds)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._exit_timer: asyncio.TimerHandle | None = None
        self._signal_seen: bool = False

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        await super().startup(sockets=sockets)

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        if self._exit_timer is not None:
            self._exit_timer.cancel()
            self._exit_timer = None
        await super().shutdown(sockets=sockets)

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        # Runs inside a POSIX signal frame: stay strictly lock-free and re-entrant.
        # Track first-vs-repeated signal per server instance rather than relying on
        # mark_draining()'s return value, so pre-set draining state never turns the
        # first SIGINT into an immediate force_exit.
        mark_draining()
        first_signal = not self._signal_seen
        self._signal_seen = True
        loop = self._loop
        if loop is None or loop.is_closed():
            if not first_signal and sig == signal.SIGINT:
                self.force_exit = True
            super().handle_exit(sig, None)
            return
        try:
            loop.call_soon_threadsafe(self._on_signal_on_loop, sig, first_signal)
        except RuntimeError:
            if not first_signal and sig == signal.SIGINT:
                self.force_exit = True
            super().handle_exit(sig, None)

    def _on_signal_on_loop(self, sig: int, first_signal: bool) -> None:
        log = get_logger(__name__)
        try:
            sig_name = signal.Signals(sig).name
        except ValueError:
            sig_name = f"SIG{sig}"
        if not first_signal:
            had_timer = self._exit_timer is not None
            if self._exit_timer is not None:
                self._exit_timer.cancel()
                self._exit_timer = None
            if sig == signal.SIGINT:
                log.warning("graceful_shutdown_forced", signal=sig_name)
                self.force_exit = True
            elif had_timer:
                log.info("graceful_shutdown_drain_cancelled", signal=sig_name)
            else:
                log.info("graceful_shutdown_signal_repeated", signal=sig_name)
            super().handle_exit(sig, None)
            return

        if not self.started or self._drain_delay_seconds <= 0.0 or self._loop is None:
            log.info(
                "graceful_shutdown_started",
                signal=sig_name,
                drain_delay_seconds=0.0,
                server_started=self.started,
            )
            super().handle_exit(sig, None)
            return

        log.info(
            "graceful_shutdown_drain_started",
            signal=sig_name,
            drain_delay_seconds=self._drain_delay_seconds,
        )
        self._exit_timer = self._loop.call_later(
            self._drain_delay_seconds,
            self._trigger_delayed_exit,
            sig,
        )

    def _trigger_delayed_exit(self, sig: int) -> None:
        self._exit_timer = None
        super().handle_exit(sig, None)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run FastAPI SaaS with graceful drain support.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--timeout-graceful-shutdown",
        type=int,
        default=DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS,
    )
    parser.add_argument(
        "--drain-delay-seconds",
        type=float,
        default=settings.app.SHUTDOWN_DRAIN_DELAY_SECONDS,
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    config = uvicorn.Config(
        "src.app.main:app",
        host=args.host,
        port=args.port,
        timeout_graceful_shutdown=args.timeout_graceful_shutdown,
    )
    server = GracefulUvicornServer(
        config=config,
        drain_delay_seconds=args.drain_delay_seconds,
    )
    server.run()


if __name__ == "__main__":
    main()
