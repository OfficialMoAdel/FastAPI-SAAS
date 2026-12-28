"""Process-wide graceful shutdown and draining state (zero-dependency core leaf)."""

from __future__ import annotations

import asyncio
from typing import Final

# Default web container shutdown budget constants (single source of truth shared by
# src/app/server.py and src/app/core/env_validator.py; matches docker-compose.yml).
DEFAULT_CONTAINER_STOP_GRACE_SECONDS: Final[float] = 55.0
DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS: Final[int] = 30
DEFAULT_SHUTDOWN_HEADROOM_SECONDS: Final[float] = (
    DEFAULT_CONTAINER_STOP_GRACE_SECONDS - DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS
)

_draining: bool = False
_event_state: tuple[asyncio.Event, asyncio.AbstractEventLoop] | None = None


def is_draining() -> bool:
    """Return True once graceful shutdown / connection draining has begun."""
    return _draining


def get_shutdown_event() -> asyncio.Event:
    """Return an asyncio.Event bound to the running loop that sets when draining starts.

    Must be called from the active event loop thread. If draining has already
    begun, the returned event is immediately set.
    """
    global _event_state
    loop = asyncio.get_running_loop()
    state = _event_state
    if state is None or state[1] is not loop:
        event = asyncio.Event()
        if _draining:
            event.set()
        _event_state = (event, loop)
        # Re-check after publishing in case mark_draining() raced on a signal
        # before _event_state became visible.
        if _draining:
            event.set()
        return event
    event = state[0]
    if _draining and not event.is_set():
        event.set()
    return event


def mark_draining() -> bool:
    """Transition process state to draining (idempotent, lock-free, signal-safe).

    Safe to invoke from a raw POSIX signal handler (e.g., ``uvicorn.Server.handle_exit``)
    or a worker thread: acquires no ``threading.Lock`` (preventing self-deadlock on
    re-entrant signal delivery) and wakes the event loop strictly via
    ``loop.call_soon_threadsafe``.

    Returns:
        True if this call performed the transition; False if already draining.
    """
    global _draining
    if _draining:
        return False
    _draining = True
    state = _event_state
    if state is not None:
        event, loop = state
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass
    return True


def reset_draining() -> None:
    """Reset draining state for test isolation and lifespan startup."""
    global _draining, _event_state
    _draining = False
    _event_state = None


__all__ = [
    "DEFAULT_CONTAINER_STOP_GRACE_SECONDS",
    "DEFAULT_SHUTDOWN_HEADROOM_SECONDS",
    "DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS",
    "get_shutdown_event",
    "is_draining",
    "mark_draining",
    "reset_draining",
]
