"""Email provider interface and SMTP / InMemory integration clients."""

import asyncio
import time
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import SecretStr

if TYPE_CHECKING:
    from aiosmtplib import SMTP


@dataclass
class EmailAttachment:
    """Email attachment dataclass."""

    filename: str
    content: bytes
    content_type: str = "application/octet-stream"


@dataclass
class EmailMessage:
    """Email message dataclass."""

    to_email: str
    subject: str
    html_content: str
    from_name: str | None = None
    from_email: str | None = None
    text_content: str | None = None
    reply_to: str | None = None
    attachments: list[EmailAttachment] | None = None


class EmailProvider(ABC):
    """Abstract email provider interface."""

    @abstractmethod
    async def send_email(self, message: EmailMessage) -> bool:
        """Send email message.

        Args:
            message: Email message to send

        Returns:
            True if sent successfully
        """
        pass

    @abstractmethod
    async def send_bulk_emails(self, messages: list[EmailMessage]) -> dict:
        """Send multiple email messages.

        Args:
            messages: List of email messages

        Returns:
            Dictionary with success/failure counts
        """
        pass


async def _close_quietly(conn: "SMTP") -> None:
    """Close an SMTP connection, swallowing shutdown errors.

    DELIBERATE boundary (muse 22 triage), and the widest one in this module:
    this is a teardown path whose callers are themselves teardown. Every
    caller — pool release, pool discard, stale-connection drain — is already
    handling a send that failed or a loop that changed. What must NOT
    propagate is the connection's own close failure: a peer that already
    dropped the socket, a half-finished QUIT, an event loop tearing down
    underneath us. Propagating any of those would convert a recoverable
    "this message could not be sent" into a crash in cleanup code, taking
    the caller down with a failure that has no bearing on the work already
    done. The connection is being discarded either way, so there is nothing
    left to salvage by reporting.

    It is broad on purpose rather than pinned to ``SMTPException``/``OSError``
    because ``conn.quit()`` is an aiosmtplib coroutine that can also fail on
    attribute access on a partially-constructed connection, and because a
    close whose failure is ignored has no useful failure mode to distinguish.
    """
    try:
        if conn.is_connected:
            await conn.quit()
    except Exception:  # noqa: BLE001 - deliberate: a close failure must not crash teardown
        pass


class _SMTPConnectionPool:
    """Bounded pool of reusable authenticated SMTP connections.

    P2-D: ``aiosmtplib.send()`` performs a fresh TCP connect + STARTTLS +
    AUTH handshake for every email. The pool keeps up to ``max_idle`` live
    connections so consecutive sends (bulk fan-out, worker bursts) reuse one
    connection. Each connection is checked out for a single send
    (acquire → send → release); a failed send discards the connection
    because its session state is unknown.

    Loop-safety: aiosmtplib transports bind to the event loop that created
    them. When the running loop differs from the pool's loop (worker
    restart, pytest function-scoped loops), all idle connections are closed.
    """

    def __init__(
        self,
        max_idle: int = 4,
        *,
        max_connections: int = 8,
        max_idle_age: float = 60.0,
        noop_after_idle: float = 15.0,
        connect_timeout: float = 15.0,
    ) -> None:
        self._max_idle = max_idle
        self._max_connections = max(1, max_connections)
        self._max_idle_age = max_idle_age
        self._noop_after_idle = noop_after_idle
        self._connect_timeout = connect_timeout
        self._idle: deque[tuple[SMTP, float]] = deque()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._semaphore: asyncio.Semaphore | None = None
        # P0-C (R0-30/R0-04): Track the owning semaphore per checked-out
        # connection so release()/discard() are idempotent and never release
        # a permit onto a different loop's semaphore after an event-loop swap.
        self._checked_out: dict[int, asyncio.Semaphore] = {}

    async def _ensure_loop_semaphore(self, loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
        if self._loop is not loop:
            stale = list(self._idle)
            self._idle.clear()
            # Wave 2 P2-10 (R1-45) + P2-3: Publish the new loop & semaphore BEFORE
            # awaiting network close I/O AND return the local semaphore minted for
            # this loop so a concurrent swap during _close_quietly cannot mix loops.
            semaphore = asyncio.Semaphore(self._max_connections)
            self._loop = loop
            self._semaphore = semaphore
            for conn, _released_at in stale:
                await _close_quietly(conn)
            return semaphore
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._max_connections)
        return self._semaphore

    async def acquire(self, provider: "SMTPProvider") -> "SMTP":
        """Return a connected (and TLS/AUTH-ready) SMTP connection under concurrency cap.

        P0-C2 (18.1):
        - Configures ``start_tls`` (port != 465) and ``use_tls`` (port == 465)
          directly on ``aiosmtplib.SMTP`` so ``connect()`` negotiates TLS BEFORE
          ``AUTH`` without a broken duplicate ``starttls()`` call.
        - Enforces an explicit ``timeout`` and a per-pool ``asyncio.Semaphore``
          capping concurrent active connections.
        - Drops idle connections older than ``max_idle_age`` and probes
          connections idle for at least ``noop_after_idle`` via ``NOOP``.
        """
        from aiosmtplib import SMTP, SMTPException

        loop = asyncio.get_running_loop()
        semaphore = await self._ensure_loop_semaphore(loop)
        await semaphore.acquire()
        acquired_conn = False
        try:
            now = time.monotonic()
            while self._idle:
                conn, released_at = self._idle.popleft()
                idle_for = now - released_at
                if not conn.is_connected or idle_for > self._max_idle_age:
                    await _close_quietly(conn)
                    continue
                if idle_for >= self._noop_after_idle:
                    # P0-C (R0-10): Always close popped idle connections if NOOP
                    # fails or is interrupted by BaseException (e.g. CancelledError).
                    noop_ok = False
                    try:
                        await conn.noop()
                        noop_ok = True
                    except (SMTPException, OSError, TimeoutError):
                        pass
                    finally:
                        if not noop_ok:
                            await _close_quietly(conn)
                    if not noop_ok:
                        continue
                self._checked_out[id(conn)] = semaphore
                acquired_conn = True
                return conn

            use_implicit_tls = bool(provider.use_tls and provider.port == 465)
            use_start_tls = bool(provider.use_tls and provider.port != 465)
            conn = SMTP(
                hostname=provider.host,
                port=provider.port,
                username=provider.username or None,
                password=provider.password.get_secret_value() if provider.password else None,
                start_tls=use_start_tls,
                use_tls=use_implicit_tls,
                timeout=self._connect_timeout,
            )
            await conn.connect()
            self._checked_out[id(conn)] = semaphore
            acquired_conn = True
            return conn
        finally:
            if not acquired_conn:
                semaphore.release()

    async def release(self, conn: "SMTP") -> None:
        """Return a healthy connection to the pool, or close it, and release the concurrency slot."""
        owner_sem = self._checked_out.pop(id(conn), None)
        if owner_sem is None:
            return
        try:
            # Wave 2 P2-10 (R1-12): Never return a connection bound to an old
            # event loop / superseded semaphore into the active idle pool.
            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None
            stale_loop = owner_sem is not self._semaphore or self._loop is not current_loop
            if stale_loop or not conn.is_connected or len(self._idle) >= self._max_idle:
                await _close_quietly(conn)
                return
            self._idle.append((conn, time.monotonic()))
        finally:
            owner_sem.release()

    async def discard(self, conn: "SMTP") -> None:
        """Close a connection without returning it to the pool and release the concurrency slot."""
        owner_sem = self._checked_out.pop(id(conn), None)
        try:
            await _close_quietly(conn)
        finally:
            if owner_sem is not None:
                owner_sem.release()

    async def close_all(self) -> None:
        """Close all idle connections currently held in the pool."""
        stale = list(self._idle)
        self._idle.clear()
        for conn, _released_at in stale:
            await _close_quietly(conn)


class SMTPProvider(EmailProvider):
    """SMTP email provider implementation."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str | None = None,
        password: SecretStr | None = None,
        use_tls: bool = True,
        from_email: str | None = None,
        from_name: str | None = None,
    ) -> None:
        """Initialize SMTP provider."""
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.use_tls = use_tls
        self.from_email = from_email
        self.from_name = from_name
        self._pool = _SMTPConnectionPool()

    async def send_email(self, message: EmailMessage) -> bool:
        """Send email via SMTP with circuit breaker protection."""
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        from email.utils import formataddr

        from src.app.core.logger import get_logger
        from src.app.core.security.jwt_service import subject_log_ref
        from src.app.core.utils.circuit_breaker import email_circuit

        logger = get_logger(__name__)

        # Check circuit breaker before attempting send.
        # D7: `is_closed` is True during the virtual HALF_OPEN, so every
        # concurrent send passed the gate and the recovering SMTP server
        # took the whole burst. The gate admits every send while CLOSED,
        # none while OPEN, and exactly ONE while HALF_OPEN (the probe). A
        # rejected send is not lost: the caller maps False to a failure and
        # the job is retried.
        allowed, probe_claimed = await email_circuit.allow_single_flight_with_claim()
        if not allowed:
            logger.warning("email_circuit_open_skipping", to_ref=subject_log_ref(message.to_email))
            return False

        try:
            # Prepare message
            msg = MIMEMultipart("alternative")

            from_email = message.from_email or self.from_email or ""
            from_name = message.from_name or self.from_name or ""

            # M11 (defense in depth): strip CR/LF from every header value to
            # prevent SMTP header injection via user-influenced fields.
            def _sanitize_header(value: str) -> str:
                return value.replace("\r", "").replace("\n", "")

            msg["From"] = formataddr((_sanitize_header(from_name), _sanitize_header(from_email)))
            msg["To"] = _sanitize_header(message.to_email)
            msg["Subject"] = _sanitize_header(message.subject)

            if message.reply_to:
                msg["Reply-To"] = _sanitize_header(message.reply_to)

            # Attach plain text content FIRST
            if message.text_content:
                text_part = MIMEText(message.text_content, "plain")
                msg.attach(text_part)

            # Attach HTML content LAST
            html_part = MIMEText(message.html_content, "html")
            msg.attach(html_part)

            # Attach attachments if provided
            if message.attachments:
                for attachment in message.attachments:
                    from email import encoders
                    from email.mime.base import MIMEBase

                    part = MIMEBase(attachment.content_type.split("/")[0], attachment.content_type.split("/")[1])
                    part.set_payload(attachment.content)
                    encoders.encode_base64(part)
                    safe_name = _sanitize_header(attachment.filename)
                    # Pass filename as a header param so the stdlib quotes /
                    # RFC 2231-encodes special characters instead of splicing raw.
                    part.add_header("Content-Disposition", "attachment", filename=safe_name)
                    msg.attach(part)

            # P2-D: send over a pooled connection — reuses the TCP+STARTTLS+AUTH
            # handshake across sends instead of re-handshaking per email.
            # A failed send discards the connection (unknown session state);
            # success returns it to the idle pool.
            conn = await self._pool.acquire(self)
            try:
                await conn.send_message(msg)
            except BaseException:  # noqa: BLE001 - deliberate: discard must run (including CancelledError) to return the semaphore permit, then re-raise
                # DELIBERATE (muse 22 triage + P0-C R0-30). Two things must both
                # happen, in order: a connection whose send failed or was cancelled
                # has UNKNOWN session state (a partial DATA command may have been
                # accepted), so it must never go back into the idle pool and its
                # semaphore permit must be returned; then the original error or
                # CancelledError must still propagate. Catching BaseException
                # guarantees discard runs on asyncio.CancelledError as well so
                # cancelled sends never leak pool permits and wedge email delivery.
                await self._pool.discard(conn)
                raise
            await self._pool.release(conn)

            # Record success with circuit breaker
            await email_circuit.record_success(probe_claimed)
            return True

        except Exception as e:  # noqa: BLE001 - deliberate: a failed email must not fail the request
            # DELIBERATE (muse 22 triage). This is the request-loop boundary
            # the module exists to provide: `send_email` returns a bool and its
            # callers (and `send_bulk_emails`, which loops over messages) treat
            # that bool as the whole outcome. What must NOT propagate is any
            # failure to deliver ONE message — a refused recipient, a
            # connection reset mid-send, a MIME build error on a malformed
            # attachment. Letting any of those escape would turn a
            # recoverable per-message failure into a 500 on an otherwise
            # successful request, and in the bulk loop would abandon every
            # message after the first bad one instead of counting it failed.
            # The failure is not lost: it is recorded on the circuit breaker
            # (so a genuinely broken provider opens) and logged, then mapped
            # to False. Broad is the correct width because a bespoke message
            # object can raise essentially anything from its own fields.
            await email_circuit.record_failure(e, probe_claimed)
            logger.error("Failed to send email", error=e)
            return False
        except BaseException:  # noqa: BLE001 - a cancelled send must release its HALF_OPEN probe before propagating
            # D6: a CANCELLED send is a BaseException, so the arm above
            # never runs and the HALF_OPEN probe slot would stay claimed.
            # Every later send would then be rejected for the whole
            # recovery window — the email circuit wedged by one cancelled
            # delivery. Only release a probe THIS send claimed: a send
            # admitted while CLOSED must not clear another caller's claim.
            if probe_claimed:
                email_circuit.release_probe(probe_claimed)
            raise

    async def send_bulk_emails(self, messages: list[EmailMessage]) -> dict:
        """Send multiple emails via SMTP."""
        success = 0
        failed = 0

        for message in messages:
            if await self.send_email(message):
                success += 1
            else:
                failed += 1

        return {"success": success, "failed": failed}


class InMemoryEmailProvider(EmailProvider):
    """In-memory email provider fake for hermetic testing and verification."""

    def __init__(self) -> None:
        """Initialize in-memory email store."""
        self.sent_messages: list[EmailMessage] = []
        self.should_fail: bool = False
        self.failure_exception: Exception | None = None

    async def send_email(self, message: EmailMessage) -> bool:
        """Record message in memory or simulate failure."""
        if self.should_fail:
            if self.failure_exception:
                raise self.failure_exception
            return False

        self.sent_messages.append(message)
        return True

    async def send_bulk_emails(self, messages: list[EmailMessage]) -> dict:
        """Record multiple messages in memory."""
        success = 0
        failed = 0
        for message in messages:
            if await self.send_email(message):
                success += 1
            else:
                failed += 1
        return {"success": success, "failed": failed}

    def clear(self) -> None:
        """Clear recorded messages and reset failure simulation flags."""
        self.sent_messages.clear()
        self.should_fail = False
        self.failure_exception = None

    @property
    def count(self) -> int:
        """Number of messages sent."""
        return len(self.sent_messages)

    @property
    def last_message(self) -> EmailMessage | None:
        """Most recently sent message."""
        return self.sent_messages[-1] if self.sent_messages else None

    def find_by_recipient(self, to_email: str) -> list[EmailMessage]:
        """Find sent messages by recipient email."""
        return [m for m in self.sent_messages if m.to_email == to_email]


_active_email_provider: EmailProvider | None = None
# P2-D: cached default provider so its connection pool survives across calls;
# a fresh SMTPProvider per call would re-handshake every email and defeat pooling.
_default_smtp_provider: EmailProvider | None = None


def get_email_provider() -> EmailProvider:
    """Get the active EmailProvider seam.

    Returns the explicitly configured provider if set.
    Otherwise resolves the default SMTPProvider from configuration.
    """
    global _active_email_provider, _default_smtp_provider
    if _active_email_provider is not None:
        return _active_email_provider

    if _default_smtp_provider is None:
        from src.app.core.config import settings

        _default_smtp_provider = SMTPProvider(
            host=settings.email.SMTP_HOST,
            port=settings.email.SMTP_PORT,
            username=settings.email.SMTP_USER,
            password=settings.email.SMTP_PASSWORD,
            use_tls=settings.email.SMTP_USE_TLS,
            from_email=settings.email.EMAIL_FROM_ADDRESS,
            from_name=settings.email.EMAIL_FROM_NAME,
        )
    return _default_smtp_provider


def set_email_provider(provider: EmailProvider | None) -> None:
    """Set the active EmailProvider seam (e.g. InMemoryEmailProvider for tests)."""
    global _active_email_provider
    _active_email_provider = provider


def reset_email_provider() -> None:
    """Reset the EmailProvider seam to default.

    P1 FIX (code-review): also drops the cached default SMTP provider (and
    its pooled connections) so credential rotation takes effect without a
    process restart. Previously only _active was cleared and _default lived
    forever with stale creds/pool.

    DELIBERATE boundary (muse 22 triage). Note the ordering: both globals are
    cleared BEFORE the guarded block, so by the time anything below can fail
    the reset has already succeeded. What remains is best-effort teardown of
    the old pool, and what must NOT propagate is its failure — a loop that is
    already closed, a provider object from a different event loop, a test
    fixture tearing down. Callers are test setup and the notification module's
    own reconfiguration; both need the seam reset to have taken effect, and
    neither can act on "the pool would not close". Raising would leave the
    caller believing the reset failed when the state it resets is already
    correct.
    """
    global _active_email_provider, _default_smtp_provider
    _active_email_provider = None
    default = _default_smtp_provider
    _default_smtp_provider = None
    if default is not None:
        try:
            pool = getattr(default, "_pool", None)
            if pool is not None and hasattr(pool, "close_all"):
                import asyncio

                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop is not None:
                    loop.create_task(pool.close_all())
        except Exception:  # noqa: BLE001 - deliberate: the reset already succeeded; pool close is best-effort
            pass
