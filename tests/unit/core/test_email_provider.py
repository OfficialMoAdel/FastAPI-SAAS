import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr

from src.app.clients.notifications import EmailAttachment, EmailMessage, SMTPProvider


@pytest.fixture
def smtp_provider():
    return SMTPProvider(
        host="smtp.example.com",
        port=587,
        username="user",
        password=SecretStr("pass"),
        use_tls=True,
        from_email="noreply@example.com",
        from_name="Test App",
    )


@pytest.fixture
def email_message():
    return EmailMessage(
        to_email="test@example.com",
        subject="Test Subject",
        html_content="<p>Hello World</p>",
        text_content="Hello World",
        reply_to="support@example.com",
        attachments=[EmailAttachment(filename="test.txt", content=b"hello", content_type="text/plain")],
    )


@pytest.fixture
def mock_smtp_cls():
    """Patch the SMTP class the pool constructs (P2-D pooled send path)."""
    with patch("aiosmtplib.SMTP") as cls:
        instance = cls.return_value
        instance.is_connected = True
        instance.send_message = AsyncMock()
        instance.connect = AsyncMock()
        instance.starttls = AsyncMock()
        instance.noop = AsyncMock()
        instance.quit = AsyncMock()
        yield cls


@pytest.mark.asyncio
async def test_send_email_success(smtp_provider, email_message, mock_smtp_cls):
    with patch("src.app.core.utils.circuit_breaker.email_circuit") as mock_circuit:
        mock_circuit.is_closed = True
        # D7: the gate is the single-flight one: every send while CLOSED,
        # exactly one while HALF_OPEN.
        mock_circuit.allow_single_flight_with_claim = AsyncMock(return_value=(True, False))
        mock_circuit.record_success = AsyncMock()

        result = await smtp_provider.send_email(email_message)

        assert result is True
        instance = mock_smtp_cls.return_value
        # P2-D + P0-C2 (18.1): TLS/timeout configured on SMTP() so connect()
        # negotiates STARTTLS before AUTH with no duplicate manual starttls().
        smtp_kwargs = mock_smtp_cls.call_args.kwargs
        assert smtp_kwargs["start_tls"] is True
        assert smtp_kwargs["use_tls"] is False
        assert smtp_kwargs["timeout"] == 15.0
        instance.connect.assert_awaited_once()
        instance.starttls.assert_not_awaited()
        instance.send_message.assert_awaited_once()
        # Healthy connection returned to the pool, not closed
        instance.quit.assert_not_awaited()
        mock_circuit.record_success.assert_awaited_once()

        # Verify message construction
        msg = instance.send_message.call_args[0][0]
        assert msg["To"] == "test@example.com"
        assert msg["Subject"] == "Test Subject"
        assert msg["From"] == "Test App <noreply@example.com>"
        assert msg["Reply-To"] == "support@example.com"


@pytest.mark.asyncio
async def test_send_email_pools_connection(smtp_provider, email_message, mock_smtp_cls):
    """P2-D: consecutive sends reuse one connection (one handshake)."""
    with patch("src.app.core.utils.circuit_breaker.email_circuit") as mock_circuit:
        mock_circuit.is_closed = True
        # D7: the gate is the single-flight one: every send while CLOSED,
        # exactly one while HALF_OPEN.
        mock_circuit.allow_single_flight_with_claim = AsyncMock(return_value=(True, False))
        mock_circuit.record_success = AsyncMock()

        assert await smtp_provider.send_email(email_message) is True
        assert await smtp_provider.send_email(email_message) is True

        instance = mock_smtp_cls.return_value
        assert mock_smtp_cls.call_count == 1
        instance.connect.assert_awaited_once()
        assert instance.send_message.await_count == 2


@pytest.mark.asyncio
async def test_send_email_failure_discards_connection(smtp_provider, email_message, mock_smtp_cls):
    with patch("src.app.core.utils.circuit_breaker.email_circuit") as mock_circuit:
        mock_circuit.is_closed = True
        # D7: the gate is the single-flight one: every send while CLOSED,
        # exactly one while HALF_OPEN.
        mock_circuit.allow_single_flight_with_claim = AsyncMock(return_value=(True, False))
        mock_circuit.record_failure = AsyncMock()
        mock_smtp_cls.return_value.send_message.side_effect = Exception("SMTP Error")

        result = await smtp_provider.send_email(email_message)

        assert result is False
        instance = mock_smtp_cls.return_value
        # Failed send must NOT return the connection to the pool
        instance.quit.assert_awaited_once()
        mock_circuit.record_failure.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_email_pool_drops_stale_loop_connections(smtp_provider, email_message, mock_smtp_cls):
    """P2-D: connections are loop-bound — a new loop must not reuse them."""
    with patch("src.app.core.utils.circuit_breaker.email_circuit") as mock_circuit:
        mock_circuit.is_closed = True
        # D7: the gate is the single-flight one: every send while CLOSED,
        # exactly one while HALF_OPEN.
        mock_circuit.allow_single_flight_with_claim = AsyncMock(return_value=(True, False))
        mock_circuit.record_success = AsyncMock()
        await smtp_provider.send_email(email_message)
        instance = mock_smtp_cls.return_value
        instance.quit.reset_mock()

        # Simulate an event-loop change (worker restart / new pytest loop)
        stale_loop = asyncio.new_event_loop()
        stale_loop.close()
        smtp_provider._pool._loop = stale_loop

        await smtp_provider.send_email(email_message)

        # Stale idle connection closed, fresh handshake for the new loop
        instance.quit.assert_awaited_once()
        assert mock_smtp_cls.call_count == 2


@pytest.mark.asyncio
async def test_send_email_circuit_open(smtp_provider, email_message):
    with patch("src.app.core.utils.circuit_breaker.email_circuit") as mock_circuit:
        mock_circuit.is_closed = False
        mock_circuit.allow_single_flight_with_claim = AsyncMock(return_value=(False, False))

        result = await smtp_provider.send_email(email_message)
        assert result is False


@pytest.mark.asyncio
async def test_send_email_circuit_open_redacts_recipient(smtp_provider, email_message):
    """The circuit-open warning carries a peppered reference, never the raw
    recipient address. Assert on the logger call itself rather than captured
    output: setup_logging() drains records through a background QueueListener
    thread, so capsys/caplog capture is timing-dependent and tests the logging
    config rather than this code path."""
    from src.app.core.security.jwt_service import subject_log_ref

    expected_ref = subject_log_ref("test@example.com")
    mock_logger = MagicMock()

    with (
        patch("src.app.core.utils.circuit_breaker.email_circuit") as mock_circuit,
        patch("src.app.core.logger.get_logger", return_value=mock_logger),
    ):
        mock_circuit.is_closed = False
        mock_circuit.allow_single_flight_with_claim = AsyncMock(return_value=(False, False))
        result = await smtp_provider.send_email(email_message)

    assert result is False
    mock_logger.warning.assert_called_once_with("email_circuit_open_skipping", to_ref=expected_ref)
    call_str = str(mock_logger.warning.call_args)
    assert "test@example.com" not in call_str


@pytest.mark.asyncio
async def test_send_bulk_emails(smtp_provider):
    with patch.object(smtp_provider, "send_email", new_callable=AsyncMock) as mock_send:
        mock_send.side_effect = [True, False, True]

        messages = [
            EmailMessage(to_email="1@test.com", subject="T", html_content="H"),
            EmailMessage(to_email="2@test.com", subject="T", html_content="H"),
            EmailMessage(to_email="3@test.com", subject="T", html_content="H"),
        ]

        result = await smtp_provider.send_bulk_emails(messages)

        assert result == {"success": 2, "failed": 1}
        assert mock_send.call_count == 3


def test_get_email_provider_caches_default_instance():
    """P2-D: default provider is a cached singleton so its pool persists."""
    from src.app.clients.notifications import smtp as smtp_module

    smtp_module._default_smtp_provider = None
    try:
        first = smtp_module.get_email_provider()
        second = smtp_module.get_email_provider()
        assert first is second
        assert isinstance(first, SMTPProvider)
    finally:
        smtp_module._default_smtp_provider = None


@pytest.mark.asyncio
async def test_d7_only_one_send_is_admitted_while_half_open(smtp_provider, email_message, mock_smtp_cls):
    """D7: `is_closed` is True during the virtual HALF_OPEN.

    Every concurrent send therefore passed the gate and the recovering
    SMTP server took the whole burst. The gate now admits exactly ONE send
    while HALF_OPEN — the probe. The rejected send is not lost: the caller
    maps False to a failure and the job is retried.
    """
    import time

    from src.app.core.utils.circuit_breaker import CircuitBreaker, CircuitState

    breaker = CircuitBreaker(name="email-half-open", failure_threshold=1, recovery_timeout=60.0)
    await breaker.record_failure(RuntimeError("smtp down"))
    breaker._last_failure_time = time.monotonic() - 120
    assert breaker.state == CircuitState.HALF_OPEN

    # The first send must still be IN FLIGHT when the second one arrives —
    # that is the overlap the gate exists to bound.
    async def _slow_send(*args, **kwargs):
        await asyncio.sleep(0.05)

    mock_smtp_cls.return_value.send_message = AsyncMock(side_effect=_slow_send)

    with patch("src.app.core.resilience.breakers.email_circuit", breaker):
        results = await asyncio.gather(
            smtp_provider.send_email(email_message),
            smtp_provider.send_email(email_message),
        )

    assert results.count(True) == 1
    assert results.count(False) == 1
    # The probe slot is released once the admitted send reports its outcome.
    assert breaker._probe_in_progress is False
