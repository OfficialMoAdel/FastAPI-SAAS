"""Circuit breaker pattern for external service resilience.

Prevents cascade failures when external services (webhooks, email, etc.) are unavailable.
States: CLOSED (normal) → OPEN (failing) → HALF_OPEN (testing recovery)
"""

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from functools import wraps
from typing import TYPE_CHECKING, Any, TypeVar

from src.app.core.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T")


class CircuitState(StrEnum):
    """Circuit breaker states."""

    CLOSED = "closed"  # Normal operation, requests pass through
    OPEN = "open"  # Failing, requests are rejected immediately
    HALF_OPEN = "half_open"  # Testing if service recovered


@dataclass
class CircuitBreaker:
    """Async circuit breaker for external service calls.

    Tracks failures and opens the circuit to stop hammering an unavailable
    service, then tests recovery after ``recovery_timeout``.
    """

    name: str
    failure_threshold: int = 5
    recovery_timeout: float = 60.0
    success_threshold: int = 2

    _state: CircuitState = field(default=CircuitState.CLOSED, init=False)
    _failure_count: int = field(default=0, init=False)
    _success_count: int = field(default=0, init=False)
    _last_failure_time: float = field(default=0.0, init=False)
    # Never default_factory=asyncio.Lock: module-level breakers are created at
    # import time, which binds the lock to a stale or nonexistent loop
    # (DeprecationWarning / RuntimeError on Python >= 3.10). Created lazily so
    # it always binds to the running loop.
    _lock: asyncio.Lock | None = field(default=None, init=False)
    # Without this, concurrent callers all probe at once and the breaker stops
    # protecting the recovering service.
    _probe_in_progress: bool = field(default=False, init=False)
    # D6: when the probe slot was claimed. The claim is a LEASE: a claim older
    # than `recovery_timeout` belongs to a caller that died without releasing it
    # (a cancelled probe) and is reclaimed. Without this, one cancelled probe
    # wedges the breaker for the life of the process — for the DB breaker that
    # is 503 for all traffic.
    _probe_claimed_at: float = field(default=0.0, init=False)
    # Ownership token for the lease above. `try_acquire_probe` stamps a fresh
    # token on every successful claim; the release paths release ONLY when
    # handed the token that is still current. Without it, a call admitted while
    # CLOSED that later failed cleared the lease of a DIFFERENT caller that
    # claimed the probe after the breaker flipped to HALF_OPEN — two probes
    # admitted against a recovering dependency, which is the single-flight
    # guarantee this whole mechanism exists to provide.
    _probe_token: int = field(default=0, init=False)

    def _get_lock(self) -> asyncio.Lock:
        """Return the internal asyncio.Lock, creating it lazily on first access."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    @property
    def state(self) -> CircuitState:
        """OPEN reads as HALF_OPEN once the recovery window has elapsed."""
        if self._state == CircuitState.OPEN:
            if time.time() - self._last_failure_time >= self.recovery_timeout:
                return CircuitState.HALF_OPEN
        return self._state

    @property
    def is_closed(self) -> bool:
        return self.state in (CircuitState.CLOSED, CircuitState.HALF_OPEN)

    @property
    def last_failure_time(self) -> float:
        return self._last_failure_time

    @property
    def failure_count(self) -> int:
        return self._failure_count

    async def record_success(self, probe_token: int | None = None) -> None:
        """Record a successful call, potentially closing the circuit.

        Pass ``probe_token`` (the lease from :meth:`try_acquire_probe`) when
        this call owns the HALF_OPEN probe, so the lease is released on success.
        Omit it when the call was admitted while CLOSED: it holds no lease, and
        a straggler admitted before the circuit opened must NOT advance
        HALF_OPEN recovery — counting it would close the circuit while the real
        probe is still in flight.

        Fast path: a healthy CLOSED breaker with zero failures and no probe in
        flight skips the lock entirely. Every DB op wraps ``db_circuit_guard()``,
        so this is the hottest path here.
        """
        if self._state is CircuitState.CLOSED and self._failure_count == 0 and not self._probe_in_progress:
            return
        from src.app.core.config import settings
        from src.app.core.monitoring.r1_unified_metrics import record_circuit_breaker_transition

        async with self._get_lock():
            # Capture ownership before the release invalidates the lease.
            owns_probe = self._owns_probe(probe_token)
            previous_state = self.state

            # Release the lease ONLY when this call owns it (see `_probe_token`).
            self._release_probe_if_owned(probe_token)

            if previous_state == CircuitState.HALF_OPEN:
                if not owns_probe:
                    # A CLOSED-admitted call (or a stale probe holder) finished
                    # while another caller owns recovery. Ignore its success:
                    # only the live probe may advance the HALF_OPEN counters.
                    return
                self._success_count += 1
                if self._success_count >= self.success_threshold:
                    self._close()
                    logger.info(
                        "circuit_breaker_closed",
                        breaker=self.name,
                        success_threshold=self.success_threshold,
                    )
                    if settings.r1_unified.CIRCUIT_BREAKER_USE_DOUBLE_CHECK:
                        record_circuit_breaker_transition("closed")
            elif previous_state == CircuitState.CLOSED and self._failure_count:
                # A success in CLOSED proves the dependency healthy; reset
                # here or failures accumulate for the breaker's lifetime.
                self._failure_count = 0

    async def record_failure(self, error: Exception | None = None, probe_token: int | None = None) -> None:
        """Record a failed call, potentially opening the circuit.

        ``probe_token`` has the same ownership semantics as in
        :meth:`record_success`.

        The transition is chosen from the state observed BEFORE this failure is
        recorded, because ``state`` is computed: it reports HALF_OPEN from OPEN
        plus an elapsed window. Reading it after refreshing
        ``_last_failure_time`` would make the HALF_OPEN arm unreachable.
        """
        from src.app.core.config import settings
        from src.app.core.monitoring.r1_unified_metrics import record_circuit_breaker_transition

        async with self._get_lock():
            # Capture ownership before the release invalidates the lease.
            owns_probe = self._owns_probe(probe_token)
            previous_state = self.state

            self._release_probe_if_owned(probe_token)

            if previous_state == CircuitState.HALF_OPEN:
                if not owns_probe:
                    # A CLOSED-admitted call (or a stale probe holder) failed
                    # while another caller owns recovery. It must not reopen
                    # the circuit or extend the recovery window: the live probe
                    # decides the outcome.
                    return
                self._failure_count += 1
                # The probe failed: reopen and start a fresh recovery window.
                self._open()
                logger.warning(
                    "circuit_breaker_reopened",
                    breaker=self.name,
                    error=str(error),
                )
                if settings.r1_unified.CIRCUIT_BREAKER_USE_DOUBLE_CHECK:
                    record_circuit_breaker_transition("open")
            elif previous_state == CircuitState.OPEN:
                # Straggler admitted before OPEN. Touching the timestamp
                # here would extend OPEN per in-flight call and starve the
                # recovery window under load.
                return
            else:
                self._failure_count += 1
                if self._failure_count >= self.failure_threshold:
                    self._open()
                    logger.warning(
                        "circuit_breaker_opened",
                        breaker=self.name,
                        failure_threshold=self.failure_threshold,
                        error=str(error),
                    )
                    if settings.r1_unified.CIRCUIT_BREAKER_USE_DOUBLE_CHECK:
                        record_circuit_breaker_transition("open")

    def _open(self) -> None:
        """Open the circuit (start rejecting requests)."""
        self._state = CircuitState.OPEN
        self._last_failure_time = time.time()
        self._success_count = 0

    def _close(self) -> None:
        """Close the circuit (resume normal operation)."""
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._success_count = 0

    def reset(self) -> None:
        """Reset circuit to closed state (for testing/admin)."""
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._success_count = 0
        self._last_failure_time = 0.0
        self._probe_in_progress = False
        self._probe_claimed_at = 0.0
        # `_probe_token` is deliberately NOT reset: it is a monotonic lease id,
        # and rewinding it would let a stale holder's token match a lease minted
        # after the reset (the ABA case). Clearing `_probe_in_progress` above is
        # what invalidates the outstanding lease.

    def reset_lock(self) -> None:
        """Fresh lock for a new event loop (test isolation)."""
        self._lock = asyncio.Lock()

    def try_acquire_probe(self) -> int | None:
        """Try to acquire the HALF_OPEN probe slot (non-blocking; caller holds the lock).

        The claim is a LEASE (D6): one older than ``recovery_timeout`` belongs
        to a caller that died without releasing it — usually a cancelled probe —
        and is reclaimed here, so a lost claim blocks the breaker for at most
        one recovery window instead of forever.

        Returns the lease token, or ``None`` when another caller holds a fresh
        claim. The token makes the release ownership-checked, and is always a
        positive int so ``if not try_acquire_probe():`` keeps meaning "could
        not claim".
        """
        if self._probe_in_progress:
            if time.time() - self._probe_claimed_at < self.recovery_timeout:
                return None
            logger.warning(
                "circuit_breaker_stale_probe_reclaimed",
                breaker=self.name,
                claimed_for_s=round(time.time() - self._probe_claimed_at, 1),
            )
        self._probe_token += 1
        self._probe_in_progress = True
        self._probe_claimed_at = time.time()
        return self._probe_token

    async def _admit(self) -> tuple[bool, int | None]:
        """Admit one call and report the probe lease it claimed (or ``None``).

        The CLOSED fast path avoids taking the lock on the hottest call sites
        (every token-cache and webhook delivery). A call admitted here owns no
        lease; if the breaker flips to HALF_OPEN while it is in flight, its
        ``record_*`` call is correctly treated as a non-owner.
        """
        if self._state is CircuitState.CLOSED:
            return True, None
        async with self._get_lock():
            state = self.state
            if state == CircuitState.CLOSED:
                return True, None
            if state == CircuitState.OPEN:
                return False, None
            token = self.try_acquire_probe()
            return (token is not None), token

    async def allow_single_flight(self) -> bool:
        """Gate for enqueue-style callers during HALF_OPEN recovery.

        ``is_closed`` is True during virtual HALF_OPEN, so gating on it alone
        floods the recovering dependency. This admits all calls when CLOSED,
        none when OPEN, and exactly one in HALF_OPEN. The claim is a lease, so a
        caller that never releases it blocks the breaker for one recovery
        window at most.

        Callers that release the probe themselves must use
        :meth:`allow_single_flight_with_claim`.
        """
        allowed, _ = await self._admit()
        return allowed

    async def allow_single_flight_with_claim(self) -> tuple[bool, int | None]:
        """Admit one call and report the probe lease this call owns.

        Returns ``(allowed, probe_token)``; the token is ``None`` when nothing
        was claimed (CLOSED admission or OPEN rejection). Pass it to
        :meth:`release_probe` / ``record_success`` / ``record_failure`` so the
        release is ownership-checked.
        """
        return await self._admit()

    @asynccontextmanager
    async def probe_gate_with_claim(self) -> AsyncIterator[tuple[bool, int | None]]:
        """Gate one call and expose the probe lease this call owns.

        Same admission semantics as :meth:`probe_gate`, but yields
        ``(allowed, probe_token)`` so callers can pass the lease to
        :meth:`record_success` / :meth:`record_failure`; without it a success or
        failure is treated as a non-owner and cannot drive HALF_OPEN recovery.
        """
        allowed, probe_token = await self.allow_single_flight_with_claim()
        if not allowed:
            yield False, None
            return
        try:
            yield True, probe_token
        finally:
            if probe_token is not None:
                self.release_probe(probe_token)

    @asynccontextmanager
    async def probe_gate(self) -> AsyncIterator[bool]:
        """Gate one call on the breaker, releasing the probe slot on every exit.

        Admits every call in CLOSED, none in OPEN, and exactly ONE in HALF_OPEN
        — the probe. ``is_closed`` is True during virtual HALF_OPEN, so gating
        on it would let every caller through at once.

        The slot is released on EVERY exit path — success, failure, or
        cancellation — so a cancelled probe cannot wedge the breaker (the D6
        failure mode). ``record_success``/``record_failure`` inside the block may
        release it earlier; the release is idempotent and ownership-checked, so
        a CLOSED-admitted call cannot clear another caller's claim.

        This form does not expose the lease; use :meth:`probe_gate_with_claim`
        to record the probe outcome.
        """
        async with self.probe_gate_with_claim() as (allowed, _):
            yield allowed

    def _owns_probe(self, probe_token: int | None) -> bool:
        """Whether ``probe_token`` is the live HALF_OPEN lease."""
        return probe_token is not None and self._probe_in_progress and probe_token == self._probe_token

    def _release_probe_if_owned(self, probe_token: int | None) -> None:
        """Drop the lease only when ``probe_token`` is the current one.

        Caller must already hold the lock (``record_success`` /
        ``record_failure`` do; ``release_probe`` is the lock-free form).
        """
        if not probe_token or probe_token != self._probe_token:
            return
        self._probe_in_progress = False
        self._probe_claimed_at = 0.0

    def release_probe(self, probe_token: int | None = None) -> None:
        """Release the probe slot (idempotent).

        With ``probe_token`` the release happens ONLY if this call still owns
        that lease. ``None`` is the unconditional form, reserved for ``reset()``
        and administrative paths.
        """
        if probe_token is None:
            self._probe_in_progress = False
            self._probe_claimed_at = 0.0
            return
        self._release_probe_if_owned(probe_token)

    async def clear_probe_async(self, probe_token: int | None = None) -> None:
        """Async-safe probe release for use in exception handlers.

        Same ownership semantics as :meth:`release_probe`.
        """
        try:
            async with self._get_lock():
                self.release_probe(probe_token)
        except Exception:
            # Lock acquisition failed (shutdown / loop-teardown edge): write
            # directly so a cancelled probe still cannot wedge the breaker.
            self.release_probe(probe_token)


class CircuitBreakerOpen(Exception):
    """Raised when circuit is open and call is rejected."""

    def __init__(self, name: str, recovery_in: float):
        self.name = name
        self.recovery_in = recovery_in
        super().__init__(f"Circuit breaker '{name}' is open. Recovery in {recovery_in:.1f}s")


def circuit_breaker(
    breaker: CircuitBreaker,
) -> Callable[
    [Callable[..., Coroutine[Any, Any, T]]],
    Callable[..., Coroutine[Any, Any, T]],
]:
    """Decorator to wrap async functions with circuit breaker protection.

    Usage:
        webhook_breaker = CircuitBreaker(name="webhook", failure_threshold=5)

        @circuit_breaker(webhook_breaker)
        async def deliver_webhook(url: str, payload: dict):
            async with httpx.AsyncClient() as client:
                return await client.post(url, json=payload)
    """

    def decorator(
        func: Callable[..., Coroutine[Any, Any, T]],
    ) -> Callable[..., Coroutine[Any, Any, T]]:
        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> T:
            from src.app.core.config import settings

            state = breaker.state  # Fast path: no lock
            probe_token: int | None = None

            # P4-1: double-check under the lock so a state flip between the
            # lock-free read and the lock is not acted on.
            if settings.r1_unified.CIRCUIT_BREAKER_USE_DOUBLE_CHECK:
                if state == CircuitState.OPEN:
                    async with breaker._get_lock():
                        if breaker.state == CircuitState.OPEN:
                            recovery_in = breaker.recovery_timeout - (time.time() - breaker.last_failure_time)
                            raise CircuitBreakerOpen(breaker.name, max(0, recovery_in))
                        state = breaker.state

                # HALF_OPEN needs the lock: exactly one probe may pass.
                if state == CircuitState.HALF_OPEN:
                    async with breaker._get_lock():
                        if breaker.state == CircuitState.HALF_OPEN:
                            # Without this gate every concurrent HALF_OPEN
                            # caller probes at once, defeating the breaker.
                            probe_token = breaker.try_acquire_probe()
                            if probe_token is None:
                                recovery_in = breaker.recovery_timeout - (time.time() - breaker.last_failure_time)
                                raise CircuitBreakerOpen(breaker.name, max(0, recovery_in))
                            # try_acquire_probe stamps the lease, so this claim
                            # cannot be mistaken for a stale one.
                        elif breaker.state == CircuitState.OPEN:
                            recovery_in = breaker.recovery_timeout - (time.time() - breaker.last_failure_time)
                            raise CircuitBreakerOpen(breaker.name, max(0, recovery_in))
            else:
                # Original path (fallback)
                if state == CircuitState.OPEN:
                    recovery_in = breaker.recovery_timeout - (time.time() - breaker.last_failure_time)
                    raise CircuitBreakerOpen(breaker.name, max(0, recovery_in))

            try:
                result = await func(*args, **kwargs)
                await breaker.record_success(probe_token)
                return result
            except Exception as e:
                await breaker.record_failure(e, probe_token)
                raise
            except BaseException:
                # D6: a CANCELLED call is a BaseException, so the arm above
                # never runs and the HALF_OPEN probe slot would stay claimed
                # for the life of the process. Every later HALF_OPEN caller
                # would then be rejected with CircuitBreakerOpen — for the
                # DB breaker, 503 for all traffic until a restart.
                # Only clear a probe THIS call claimed: a CLOSED call that did
                # not claim one must not clear a probe claimed by another
                # caller after the state flipped.
                if probe_token is not None:
                    await breaker.clear_probe_async(probe_token)
                raise

        return wrapper

    return decorator


# Named singletons are built in core/resilience/breakers.py (via the
# registering create_circuit_breaker) and re-exported lazily below: a bare
# CircuitBreaker(...) here would never register, so the admin panel could
# not see or reset it. They live there, not here, because registry.py
# imports this module, so this module cannot import the registry back.
# Per-endpoint webhook breakers live in registry.get_webhook_breaker.

_LAZY_BREAKERS = (
    "arq_circuit",
    "email_circuit",
    "reset_all_circuit_breakers",
    "webhook_circuit",
)

if TYPE_CHECKING:
    # Static-only re-exports: gives mypy the real objects for the lazy
    # __getattr__ facade below. Never executed at runtime.
    from src.app.core.resilience.breakers import arq_circuit as arq_circuit
    from src.app.core.resilience.breakers import email_circuit as email_circuit
    from src.app.core.resilience.breakers import (
        reset_all_circuit_breakers as reset_all_circuit_breakers,
    )
    from src.app.core.resilience.breakers import webhook_circuit as webhook_circuit


def __getattr__(name: str) -> Any:
    """Resolve the named breakers from their owning module.

    Lazy so ``core.utils.circuit_breaker`` never imports the registry at module
    level (see the note above); identity is preserved, so
    ``get_webhook_breaker(None) is webhook_circuit`` still holds.
    """
    if name in _LAZY_BREAKERS:
        from src.app.core.resilience import breakers

        return getattr(breakers, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ``reset_all_circuit_breakers`` moved with them: it has to know every named
# breaker, so it belongs next to the named breakers. It is re-exported lazily
# above for its existing import sites (tests/conftest.py).
