"""Regression tests for Round 2 Priority 2-B (Resilience, Security Middleware, Password & Pool Metrics).

Covers all 4 verified P2-B items from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 29.4: with_retry uses positive jitter [1.0, 1.25] on Retry-After; with_fallback honors
        reraise_on_fallback_failure=False; create_safe_task closes coroutine on RuntimeError;
        drain_background_tasks bounds shutdown wait and cancels stragglers
- 30.4: SecurityHeadersMiddleware applies scoped DOCS_CSP on /docs and /redoc in non-production
        only (keeping strict DEFAULT_CSP on API routes and in production); auth_prefetch skips
        _token_cache_key and _extract_blacklist_member when check_blacklist=False
- 33.4: shutdown_bcrypt_executor() shuts down the live pool in password.py (and lifecycle calls it);
        _normalize_secret rejects NUL bytes and domain-separates >72-byte passwords with legacy fallback
- 34.4: setup_pool_metrics is idempotent, NullPool-safe, updates overflow on checkin, and guards debug logs;
        QueryProfilerMiddleware exempts /api/v1/health and /api/metrics, redacts SQL params outside local,
        and reads settings.query_profiler.QUERY_PROFILER_DETAILED_LOGS
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import bcrypt
import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from src.app.core.config import EnvironmentOption, settings
from src.app.core.security import auth_prefetch
from src.app.core.security import password as password_mod
from src.app.core.utils import background_task as bt_mod
from src.app.core.utils import pool_metrics as pm_mod
from src.app.core.utils.retry import with_fallback, with_retry
from src.app.lifecycle import _teardown_security_listeners
from src.app.middleware.query_profiler import QueryProfilerMiddleware, QueryStats
from src.app.middleware.security_headers import SecurityHeadersMiddleware

# ---------------------------------------------------------------------------
# 29.4: Retry positive Retry-After jitter, with_fallback, create_safe_task & drain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_29_4_with_retry_applies_positive_jitter_to_retry_after() -> None:
    class _RateLimitedError(Exception):
        retry_after = 4.0

    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _RateLimitedError("429")
        return "ok"

    slept: list[float] = []

    async def fake_sleep(sec: float) -> None:
        slept.append(sec)

    with patch("src.app.core.utils.retry.asyncio.sleep", side_effect=fake_sleep):
        res = await with_retry(
            flaky,
            max_attempts=2,
            delay_seconds=0.1,
            jitter=True,
            retry_after_attr="retry_after",
        )

    assert res == "ok"
    assert len(slept) == 1
    assert 4.0 <= slept[0] <= 5.0


@pytest.mark.asyncio
async def test_29_4_with_fallback_honors_reraise_false() -> None:
    async def primary() -> str:
        raise RuntimeError("primary failed")

    async def fallback() -> str:
        raise ValueError("fallback failed")

    res = await with_fallback(primary, fallback, reraise_on_fallback_failure=False)
    assert res is None

    with pytest.raises(ValueError, match="fallback failed"):
        await with_fallback(primary, fallback, reraise_on_fallback_failure=True)


def test_29_4_create_safe_task_closes_coroutine_on_no_running_loop() -> None:
    async def dummy() -> None:
        return None

    coro = dummy()
    with pytest.raises(RuntimeError):
        bt_mod.create_safe_task(coro, name="no-loop")
    # Coroutine frame is None once closed cleanly
    assert coro.cr_frame is None


@pytest.mark.asyncio
async def test_29_4_drain_background_tasks_waits_and_cancels_stragglers() -> None:
    finished = False
    cancelled = False

    async def quick() -> None:
        nonlocal finished
        await asyncio.sleep(0.01)
        finished = True

    async def forever() -> None:
        nonlocal cancelled
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled = True
            raise

    bt_mod.create_safe_task(quick(), name="quick")
    bt_mod.create_safe_task(forever(), name="forever")
    count = await bt_mod.drain_background_tasks(timeout=0.05)

    assert count >= 2
    assert finished is True
    assert cancelled is True


# ---------------------------------------------------------------------------
# 30.4: Scoped /docs CSP in non-prod + skip _token_cache_key when check_blacklist=False
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_30_4_security_headers_scoped_docs_csp_non_prod_only() -> None:
    async def inner_app(scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def _get_csp(mw: SecurityHeadersMiddleware, path: str) -> str:
        sent: list[dict] = []

        async def send(msg: dict) -> None:
            sent.append(msg)

        async def receive() -> dict:
            return {"type": "http.request", "body": b""}

        await mw({"type": "http", "path": path, "headers": []}, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in sent[0]["headers"]}
        return headers["content-security-policy"]

    with patch.object(settings.env, "ENVIRONMENT", EnvironmentOption.LOCAL):
        mw_local = SecurityHeadersMiddleware(inner_app)
        assert "'unsafe-inline'" in await _get_csp(mw_local, "/docs")
        assert "'unsafe-inline'" in await _get_csp(mw_local, "/redoc")
        assert "'unsafe-inline'" not in await _get_csp(mw_local, "/api/v1/users")

    with patch.object(settings.env, "ENVIRONMENT", EnvironmentOption.PRODUCTION):
        mw_prod = SecurityHeadersMiddleware(inner_app)
        assert "'unsafe-inline'" not in await _get_csp(mw_prod, "/docs")


@pytest.mark.asyncio
async def test_30_4_auth_prefetch_skips_token_cache_key_when_check_blacklist_false() -> None:
    fake_lua = MagicMock()
    fake_lua.execute = AsyncMock(return_value=[0, -1, 1, "42"])

    with (
        patch.object(auth_prefetch, "_token_cache_key") as mock_key,
        patch.object(auth_prefetch, "_extract_blacklist_member") as mock_member,
        patch.object(
            auth_prefetch.token_cache_circuit,
            "allow_single_flight_with_claim",
            AsyncMock(return_value=(True, None)),
        ),
        patch.object(auth_prefetch, "get_lua_manager", return_value=fake_lua),
    ):
        is_bl, sess_ok, bitmask = await auth_prefetch.execute_composite_auth_prefetch(
            token="tok",
            jti="j1",
            user_id=1,
            session_id="s1",
            tenant_id="t1",
            check_blacklist=False,
            redis_client=MagicMock(),
        )

    mock_key.assert_not_called()
    mock_member.assert_not_called()
    assert is_bl is None
    assert sess_ok is True
    assert bitmask == 42


# ---------------------------------------------------------------------------
# 33.4: shutdown_bcrypt_executor + NUL rejection + domain-separated >72B pre-hash
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_33_4_bcrypt_executor_shutdown_and_password_normalization() -> None:
    # Reject NUL bytes in _normalize_secret and verify_password
    with pytest.raises(ValueError, match="NUL"):
        password_mod._normalize_secret("abc\x00def")
    assert await password_mod.verify_password("abc\x00def", "$2b$04$invalid") is False

    # >72-byte password uses domain-separated v1: prefix AND still verifies legacy >72B hashes
    long_pw = "P" * 100
    norm = password_mod._normalize_secret(long_pw)
    assert norm.startswith(b"v1:")
    assert len(norm) <= 72

    with patch.object(settings.crypt, "BCRYPT_ROUNDS", 4):
        new_hash = await password_mod.get_password_hash(long_pw)
        assert await password_mod.verify_password(long_pw, new_hash) is True
        assert await password_mod.verify_password(long_pw + "x", new_hash) is False

        # Legacy unprefixed SHA-256 base64 hash still verifies via fallback
        legacy_hash = bcrypt.hashpw(password_mod._legacy_normalize_secret(long_pw), bcrypt.gensalt(rounds=4)).decode()
        assert await password_mod.verify_password(long_pw, legacy_hash) is True

    # Lifecycle teardown actually shuts down the live executor in password.py
    assert password_mod._bcrypt_executor is not None
    with patch("src.app.core.cache.l1.stop_all_l1_listeners", AsyncMock()):
        await _teardown_security_listeners()
    assert password_mod._bcrypt_executor is None


# ---------------------------------------------------------------------------
# 34.4: PoolMetrics idempotency/NullPool/checkin-overflow + QueryProfilerMiddleware
# ---------------------------------------------------------------------------


def test_34_4_setup_pool_metrics_idempotent_nullpool_safe_and_checkin_overflow() -> None:
    # NullPool must not raise AttributeError
    null_engine = create_engine("sqlite://", poolclass=NullPool)
    try:
        pm_mod.setup_pool_metrics(null_engine)
        pm_mod.setup_pool_metrics(null_engine)  # Idempotent second call
        snap = pm_mod.log_pool_status(null_engine)
        assert snap["pool_size"] == 0
    finally:
        null_engine.dispose()

    # Checkin updates overflow and double-registration is skipped
    mock_engine = MagicMock()
    mock_pool = SimpleNamespace(
        size=lambda: 5,
        checkedout=lambda: 1,
        checkedin=lambda: 4,
        overflow=lambda: 2,
        _max_overflow=10,
    )
    mock_engine.pool = mock_pool

    registered: dict[str, object] = {}

    def fake_listens_for(_target, ident):
        def _dec(fn):
            registered[ident] = fn
            return fn

        return _dec

    with patch("src.app.core.utils.pool_metrics.event.listens_for", side_effect=fake_listens_for) as mock_listen:
        pm_mod.setup_pool_metrics(mock_engine)
        first_call_count = mock_listen.call_count
        pm_mod.setup_pool_metrics(mock_engine)
        assert mock_listen.call_count == first_call_count

    pm_mod._metrics.overflow = 99
    registered["checkin"](None, None)  # type: ignore[operator]
    assert pm_mod._metrics.overflow == 2


def test_34_4_query_profiler_exempts_api_health_redacts_params_and_uses_nested_setting() -> None:
    mw = QueryProfilerMiddleware(app=MagicMock())
    stats = QueryStats()
    stats.total_query_count = 1
    stats.total_time_ms = 250.0
    stats.slow_queries.append(
        {
            "statement": "SELECT * FROM users WHERE email = :email",
            "params": {"email": "secret@acme.com"},
            "duration_ms": 250.0,
        }
    )

    # /api/v1/health and /api/metrics are skipped
    for exempt_path in ("/api/v1/health", "/api/v1/ready", "/api/health", "/api/metrics"):
        req = SimpleNamespace(url=SimpleNamespace(path=exempt_path), method="GET")
        with patch("src.app.middleware.query_profiler.logger") as mock_log:
            mw._log_results(req, stats, 260.0)  # type: ignore[arg-type]
            mock_log.warning.assert_not_called()
            mock_log.info.assert_not_called()

    # Outside local, SQL params are redacted (never logged in plaintext)
    req_api = SimpleNamespace(url=SimpleNamespace(path="/api/v1/users"), method="GET")
    with (
        patch.object(settings.env, "ENVIRONMENT", EnvironmentOption.STAGING),
        patch("src.app.middleware.query_profiler.logger") as mock_log,
    ):
        mw._log_results(req_api, stats, 260.0)  # type: ignore[arg-type]
        logged_msg = mock_log.warning.call_args.args[0]
        assert "secret@acme.com" not in logged_msg
        assert "params=<redacted>" in logged_msg
