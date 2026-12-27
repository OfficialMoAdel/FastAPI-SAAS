"""Regression tests for Round 2 Priority 0-A (Foundational Infrastructure).

Covers all 10 verified P0-A items from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 31.1: Separate cache (decode_responses=True) vs ARQ queue (False) pools + pool disconnect on shutdown
- 31.2: Dedicated redis_queue pool for ARQ + URL-encoded Redis/Postgres credentials
- 36.1: Timezone-aware UTC datetime in CRUDTokenBlacklist.get_active_tokens()
- 37.1: migrations/env.py URL building with special chars (%, @, #, :, /) and None password
- 37.2: sanitize_ip_for_db() protecting INET columns in audit_logs and magic_links
- 38.1: /api/v1/ready returns 503 (never 500) when Redis is unavailable
- 30.2: /api/v1/ready & core/health return "disabled" when Redis Cache/Queue disabled + propagate CancelledError
- 30.1: token_cache_circuit short-circuits without 4-RTT fallback + records failures in fused helpers
- 40.1: Lua bytes SHA1 decode, unconditional HDEL+ZREM, orphaned hash eviction, O(N) DLQ filter scripts
- 40.2: @circuit_breaker unconditional single-flight HALF_OPEN + synchronous release_probe on cancel
"""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import Response
from pydantic import SecretStr

from src.app.core import health, redis_provider, setup
from src.app.core.config.cache import RedisCacheSettings
from src.app.core.config.database import PostgresSettings
from src.app.core.config.services import RedisQueueSettings
from src.app.core.db.crud_token_blacklist import CRUDTokenBlacklist
from src.app.core.health import HealthResult, _settled, resolve_readiness_status
from src.app.core.security import token_blacklist_cache as tbc
from src.app.core.utils import cache as cache_module
from src.app.core.utils import queue as queue_module
from src.app.core.utils.circuit_breaker import CircuitBreaker, CircuitBreakerOpen, CircuitState, circuit_breaker
from src.app.core.utils.ip_utils import sanitize_ip_for_db
from src.app.core.utils.lua_manager import LuaScriptManager

# ---------------------------------------------------------------------------
# 31.1 & 31.2: Redis/ARQ pool separation, shutdown disconnect, credential quoting
# ---------------------------------------------------------------------------


def test_31_2_credential_url_encoding_cache_queue_and_postgres() -> None:
    """Passwords and usernames with @, #, %, :, /, spaces are percent-encoded safely."""
    special_pw = SecretStr("p@ss#word%100:a/b c")
    cache_cfg = RedisCacheSettings(
        REDIS_CACHE_HOST="cache.internal",
        REDIS_CACHE_PORT=6380,
        REDIS_CACHE_PASSWORD=special_pw,
    )
    queue_cfg = RedisQueueSettings(
        REDIS_QUEUE_HOST="queue.internal",
        REDIS_QUEUE_PORT=6381,
        REDIS_QUEUE_PASSWORD=special_pw,
    )
    pg_cfg = PostgresSettings(
        POSTGRES_USER="app@user:1",
        POSTGRES_PASSWORD=special_pw,
        POSTGRES_SERVER="pg.internal",
        POSTGRES_PORT=5432,
        POSTGRES_DB="saas",
    )
    pg_no_pw = PostgresSettings(
        POSTGRES_USER="app@user",
        POSTGRES_PASSWORD=None,
        POSTGRES_SERVER="pg.internal",
        POSTGRES_PORT=5432,
        POSTGRES_DB="saas",
    )

    assert cache_cfg.REDIS_CACHE_URL.startswith(
        "redis://:p%40ss%23word%25100%3Aa%2Fb%20c@cache.internal:6380"
    )
    assert queue_cfg.REDIS_QUEUE_URL == "redis://:p%40ss%23word%25100%3Aa%2Fb%20c@queue.internal:6381"
    assert pg_cfg.POSTGRES_URI == "app%40user%3A1:p%40ss%23word%25100%3Aa%2Fb%20c@pg.internal:5432/saas"
    assert pg_no_pw.POSTGRES_URI == "app%40user@pg.internal:5432/saas"


class TestRedisProviderPoolLifecycle:
    """Bypass conftest.mock_redis so real redis_provider pool seams are exercised."""

    @pytest.fixture(autouse=True)
    def mock_redis(self) -> None:
        return None

    @pytest.mark.asyncio
    async def test_31_1_shutdown_and_close_redis_cache_pool_disconnect_pools(self) -> None:
        """Both redis_provider.shutdown() and setup.close_redis_cache_pool() disconnect pools."""
        cache_pool = MagicMock()
        cache_pool.disconnect = AsyncMock()
        queue_pool = MagicMock()
        queue_pool.disconnect = AsyncMock()
        cache_client = MagicMock()
        cache_client.aclose = AsyncMock()
        arq_client = MagicMock()
        arq_client.close = AsyncMock()

        orig_shared = redis_provider._shared_pool
        orig_queue = redis_provider._queue_pool
        orig_cache_client = cache_module.client
        orig_cache_pool = cache_module.pool
        orig_arq_pool = queue_module.pool

        try:
            # 1. redis_provider.shutdown()
            redis_provider._shared_pool = cache_pool
            redis_provider._queue_pool = queue_pool
            cache_module.client = cache_client
            cache_module.pool = cache_pool
            queue_module.pool = arq_client

            await redis_provider.shutdown()

            cache_client.aclose.assert_awaited_once()
            arq_client.close.assert_awaited_once()
            cache_pool.disconnect.assert_awaited_once()
            queue_pool.disconnect.assert_awaited_once()
            assert redis_provider._shared_pool is None
            assert redis_provider._queue_pool is None

            # 2. setup.close_redis_cache_pool()
            cache_pool2 = MagicMock()
            cache_pool2.disconnect = AsyncMock()
            cache_client2 = MagicMock()
            cache_client2.aclose = AsyncMock()
            redis_provider._shared_pool = cache_pool2
            cache_module.client = cache_client2
            cache_module.pool = cache_pool2

            await setup.close_redis_cache_pool()

            cache_client2.aclose.assert_awaited_once()
            cache_pool2.disconnect.assert_awaited_once()
            assert redis_provider._shared_pool is None
        finally:
            redis_provider._shared_pool = orig_shared
            redis_provider._queue_pool = orig_queue
            cache_module.client = orig_cache_client
            cache_module.pool = orig_cache_pool
            queue_module.pool = orig_arq_pool

    @pytest.mark.asyncio
    async def test_31_2_create_arq_pool_targets_redis_queue_with_bytes_mode(self) -> None:
        """get_queue_pool() uses REDIS_QUEUE_URL with decode_responses=False."""
        orig_queue = redis_provider._queue_pool
        redis_provider._queue_pool = None
        mock_pool = MagicMock()
        mock_pool.disconnect = AsyncMock()

        try:
            with patch(
                "src.app.core.redis_provider.ConnectionPool.from_url",
                return_value=mock_pool,
            ) as mock_from_url:
                pool = await redis_provider.get_queue_pool()
                assert pool is mock_pool
                kwargs = mock_from_url.call_args.kwargs
                assert kwargs["decode_responses"] is False
                from src.app.core.config import settings

                assert mock_from_url.call_args.args[0] == settings.redis_queue.REDIS_QUEUE_URL
            await redis_provider.close_queue_pool()
            mock_pool.disconnect.assert_awaited_once()
        finally:
            redis_provider._queue_pool = orig_queue


# ---------------------------------------------------------------------------
# 36.1: Aware UTC timestamp in CRUDTokenBlacklist.get_active_tokens
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_36_1_get_active_tokens_binds_timezone_aware_utc_datetime() -> None:
    """get_active_tokens() must pass a tz-aware UTC datetime for TIMESTAMPTZ compatibility."""
    captured: list[object] = []

    class _FakeResult:
        def all(self) -> list[object]:
            return []

    class _FakeSession:
        async def execute(self, stmt: object) -> _FakeResult:
            captured.append(stmt)
            return _FakeResult()

    from src.app.core.db.token_blacklist import TokenBlacklist

    crud = CRUDTokenBlacklist(TokenBlacklist)
    await crud.get_active_tokens(_FakeSession(), limit=10)  # type: ignore[arg-type]
    assert len(captured) == 1
    compiled = captured[0].compile()  # type: ignore[attr-defined]
    dt_params = [v for v in compiled.params.values() if isinstance(v, datetime)]
    assert len(dt_params) == 1
    assert dt_params[0].tzinfo is UTC


# ---------------------------------------------------------------------------
# 37.1: migrations/env.py safe URL with % and None password
# ---------------------------------------------------------------------------


def test_37_1_alembic_config_escapes_percent_without_interpolation_error() -> None:
    """Percent-encoded credentials survive ConfigParser set_main_option & get_main_option."""
    from alembic.config import Config

    pg_cfg = PostgresSettings(
        POSTGRES_USER="user%1",
        POSTGRES_PASSWORD=SecretStr("p%ss@word#1"),
        POSTGRES_SERVER="localhost",
        POSTGRES_PORT=5432,
        POSTGRES_DB="testdb",
    )
    dsn = f"{pg_cfg.POSTGRES_ASYNC_PREFIX}{pg_cfg.POSTGRES_URI}"
    assert "%25" in dsn and "%40" in dsn and "%23" in dsn

    cfg = Config()
    cfg.set_main_option("sqlalchemy.url", dsn.replace("%", "%%"))
    assert cfg.get_main_option("sqlalchemy.url") == dsn

    # Verify src/migrations/env.py declares _build_database_url and uses create_async_engine
    spec = importlib.util.spec_from_file_location("_env_check", "src/migrations/env.py")
    assert spec is not None and spec.origin is not None
    with open(spec.origin, encoding="utf-8") as fh:
        source = fh.read()
    assert "def _build_database_url" in source
    assert "create_async_engine(" in source
    assert '.replace("%", "%%")' in source


# ---------------------------------------------------------------------------
# 37.2: INET column sanitization for audit_logs and magic_links
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_ip", "expected"),
    [
        (None, None),
        ("", None),
        ("unknown", None),
        ("testclient", None),
        ("not-an-ip", None),
        ("192.168.1.10", "192.168.1.10"),
        ("::ffff:10.0.0.5", "10.0.0.5"),
        ("2001:0db8:0000:0000:0000:0000:0000:0001", "2001:db8::1"),
    ],
)
def test_37_2_sanitize_ip_for_db(raw_ip: str | None, expected: str | None) -> None:
    assert sanitize_ip_for_db(raw_ip) == expected


@pytest.mark.asyncio
async def test_37_2_create_magic_link_sanitizes_unknown_ip() -> None:
    """MagicLink persistence must coerce 'unknown' / 'testclient' to None for INET safety."""
    from src.app.modules.auth.crud import create_magic_link

    added: list[object] = []
    fake_db = MagicMock()
    fake_db.add = lambda obj: added.append(obj)
    fake_db.commit = AsyncMock()
    fake_db.refresh = AsyncMock()

    link = await create_magic_link(
        fake_db,
        user_id=1,
        tenant_id=uuid4(),
        token="raw-token",
        action="login",
        ip_address="unknown",
    )
    assert link.ip_address is None
    assert added[0] is link


# ---------------------------------------------------------------------------
# 38.1 & 30.2: /api/v1/ready 503 (never 500), disabled Redis/Queue, CancelledError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_38_1_ready_endpoint_returns_503_not_500_when_redis_missing() -> None:
    """GET /api/v1/ready must not depend on async_get_redis() (which raised 500)."""
    from src.app.modules.health.router import ready

    response = Response()

    with (
        patch("src.app.core.health.check_database_health", new=AsyncMock(return_value=HealthResult(status="healthy"))),
        patch("src.app.core.redis_provider.get_redis", return_value=None),
        patch("src.app.core.utils.queue.pool", None),
    ):
        payload = await ready(response=response)

    assert response.status_code == 503
    assert payload.status == "degraded"
    assert payload.redis == "degraded"


@pytest.mark.asyncio
async def test_30_2_readiness_returns_healthy_when_redis_cache_and_queue_disabled() -> None:
    """Intentionally disabled Redis cache/queue report 'disabled' and resolve as ready (200)."""
    disabled_settings = SimpleNamespace(
        redis_cache=SimpleNamespace(REDIS_CACHE_ENABLED=False),
        redis_queue=SimpleNamespace(REDIS_QUEUE_ENABLED=False),
    )
    with (
        patch("src.app.core.config.settings", disabled_settings),
        patch("src.app.core.redis_provider.get_redis", return_value=None),
        patch("src.app.core.utils.queue.pool", None),
        patch("src.app.core.health.check_database_health", new=AsyncMock(return_value=HealthResult(status="healthy"))),
    ):
        db_res, redis_res, queue_res, _ = await health.collect_readiness_results(db=MagicMock())

    assert redis_res.status == "disabled"
    assert queue_res.status == "disabled"
    assert resolve_readiness_status(db_res, redis_res, queue_res, events_ready=True) == "healthy"


def test_30_2_settled_reraises_cancelled_error() -> None:
    """_settled() must propagate asyncio.CancelledError instead of masking it as unhealthy."""
    with pytest.raises(asyncio.CancelledError):
        _settled(asyncio.CancelledError())


# ---------------------------------------------------------------------------
# 30.1: token_cache_circuit short-circuit + record_failure in fused helpers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_30_1_is_token_blacklisted_short_circuits_without_redis_calls_when_denied() -> None:
    """When circuit denies admission, is_token_blacklisted must NOT invoke 4-RTT fallback."""
    mock_redis = AsyncMock()

    with (
        patch.object(tbc, "_get_available_redis_client_for_blacklist", return_value=(mock_redis, False)),
        patch.object(
            tbc.token_cache_circuit,
            "allow_single_flight_with_claim",
            new=AsyncMock(return_value=(False, None)),
        ),
        patch.object(tbc, "_is_token_blacklisted_fallback", new=AsyncMock()) as mock_fallback,
    ):
        assert await tbc.is_token_blacklisted("tok", jti="jti-1") is None
        mock_fallback.assert_not_awaited()

    with (
        patch.object(tbc, "_get_available_redis_client_for_blacklist", return_value=(mock_redis, True)),
        patch.object(
            tbc.token_cache_circuit,
            "allow_single_flight_with_claim",
            new=AsyncMock(return_value=(False, None)),
        ),
        patch.object(tbc, "_is_token_blacklisted_fallback", new=AsyncMock()) as mock_fallback,
    ):
        assert await tbc.is_token_blacklisted("tok", jti="jti-1") is True
        mock_fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_30_1_fused_helpers_record_circuit_failure_on_error() -> None:
    """check_refresh_preflight and check_blacklist_and_token_version must call record_failure."""
    mock_redis = AsyncMock()
    boom = RuntimeError("redis down")
    fake_mgr = MagicMock()
    fake_mgr.execute = AsyncMock(side_effect=boom)

    with (
        patch.object(tbc, "_get_available_redis_client_for_blacklist", return_value=(mock_redis, False)),
        patch.object(
            tbc.token_cache_circuit,
            "allow_single_flight_with_claim",
            new=AsyncMock(return_value=(True, 42)),
        ),
        patch.object(tbc.token_cache_circuit, "record_failure", new=AsyncMock()) as mock_record_failure,
        patch.object(tbc.token_cache_circuit, "release_probe"),
        patch.object(tbc, "get_lua_manager", return_value=fake_mgr),
    ):
        assert await tbc.check_refresh_preflight("jti-1", "vkey", "mkey") is None
        assert await tbc.check_blacklist_and_token_version("tok", "jti-1", "vkey") is None

    assert mock_record_failure.await_count == 2
    for call in mock_record_failure.await_args_list:
        assert call.args == (boom, 42)


# ---------------------------------------------------------------------------
# 40.1: Lua bytes SHA1 decode, ghost session cleanup, O(N) DLQ scripts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_40_1_lua_preload_decodes_bytes_sha1_without_mismatch_warning() -> None:
    """preload_scripts() must decode bytes SHA1 before comparing against script.sha1."""
    mgr = LuaScriptManager()
    script = mgr.get_script("token_blacklist_check")

    mock_redis = AsyncMock()
    mock_redis.script_load = AsyncMock(
        side_effect=lambda src: next(s.sha1.encode("ascii") for s in mgr._scripts.values() if s.source == src)
    )

    with patch("src.app.core.utils.lua_manager.logger") as mock_logger:
        results = await mgr.preload_scripts(mock_redis)

    assert results[script.name] is True
    mock_logger.warning.assert_not_called()


def test_40_1_lua_script_invariants() -> None:
    """Verify session_invalidate, session_register_with_eviction, and DLQ Lua script upgrades."""
    mgr = LuaScriptManager()

    inv_src = mgr.get_script("session_invalidate").source
    assert "HEXISTS" not in inv_src
    assert "HDEL" in inv_src and "ZREM" in inv_src

    reg_src = mgr.get_script("session_register_with_eviction").source
    assert "HKEYS" in reg_src

    pop_src = mgr.get_script("dlq_pop_filtered").source
    assert "LLEN" in pop_src and "LSET" in pop_src and "LREM', key, -1" in pop_src

    clear_src = mgr.get_script("dlq_clear_filtered").source
    assert "LREM" not in clear_src
    assert "RPUSH" in clear_src


# ---------------------------------------------------------------------------
# 40.2: @circuit_breaker single-flight HALF_OPEN & sync release_probe on cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_40_2_decorator_enforces_single_flight_half_open_even_when_flag_false() -> None:
    """CIRCUIT_BREAKER_USE_DOUBLE_CHECK=False must still enforce single-flight HALF_OPEN."""
    breaker = CircuitBreaker(name="p0a_40_2", failure_threshold=1, recovery_timeout=0.02, success_threshold=1)
    await breaker.record_failure(RuntimeError("boom"))
    await asyncio.sleep(0.03)
    assert breaker.state == CircuitState.HALF_OPEN

    started = asyncio.Event()
    gate = asyncio.Event()

    @circuit_breaker(breaker)
    async def probed() -> str:
        started.set()
        await gate.wait()
        return "ok"

    mock_settings = MagicMock()
    mock_settings.r1_unified.CIRCUIT_BREAKER_USE_DOUBLE_CHECK = False

    with patch("src.app.core.config.settings", mock_settings):
        task1 = asyncio.create_task(probed())
        await started.wait()
        with pytest.raises(CircuitBreakerOpen):
            await probed()
        gate.set()
        assert await task1 == "ok"


@pytest.mark.asyncio
async def test_40_2_decorator_uses_sync_release_probe_on_cancellation() -> None:
    """Cancelling a HALF_OPEN probe releases the lease synchronously without clear_probe_async."""
    breaker = CircuitBreaker(name="p0a_40_2_cancel", failure_threshold=1, recovery_timeout=0.02, success_threshold=1)
    await breaker.record_failure(RuntimeError("boom"))
    await asyncio.sleep(0.03)

    started = asyncio.Event()

    @circuit_breaker(breaker)
    async def hanging() -> None:
        started.set()
        await asyncio.sleep(10)

    with patch.object(breaker, "clear_probe_async", new=AsyncMock()) as mock_async_clear:
        task = asyncio.create_task(hanging())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    mock_async_clear.assert_not_awaited()
    assert breaker._probe_in_progress is False
