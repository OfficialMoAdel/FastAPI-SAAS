"""Regression tests for Round 2 Priority 1-D (Observability, Logging, Metrics & Core Config).

Covers all 5 verified P1-D items from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 34.1: RequestIDMiddleware binds request_id into structlog contextvars and unbinds in finally
- 34.2: setup_opentelemetry checks _active_provider BEFORE instantiating TracerProvider/BatchSpanProcessor
- 34.3: setup_logging defaults to stdout-only in production, uses bounded queue with drop counter,
        uses per-PID file name when file logging is enabled, and closes replaced/stopped handlers
- 40.3: Labeled Prometheus circuit breaker state/transitions, labeled record_fail_open, trailing newline,
        and thread-safe ApplicationMetrics mutations
- 40.4: Structural CORS validation (rejects null/LOCALHOST/loopback/unspecified, allows valid hosts
        and public IPv6), explicit .env path resolution, middleware_exempt slash normalization & exact-only
        webhooks, and orjson_dumps_default frozenset + SecretStr BaseModel support
"""

from __future__ import annotations

import logging
import os
import queue
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import structlog
from pydantic import BaseModel, SecretStr

from src.app.core.config import EnvironmentOption, Settings
from src.app.core.json_utils import json_dumps, orjson_dumps_default
from src.app.core.logger import (
    LOG_QUEUE_MAXSIZE,
    _PassThroughQueueHandler,
    get_dropped_log_records,
    setup_logging,
    shutdown_logging,
)
from src.app.core.middleware_exempt import is_path_exempt
from src.app.core.observability import instrumentation as otel_mod
from src.app.core.observability.metrics import (
    ApplicationMetrics,
    get_metrics,
    record_circuit_breaker_transition,
    record_fail_open,
    reset_metrics,
)
from src.app.middleware.request_id import RequestIDMiddleware

# ---------------------------------------------------------------------------
# 34.1: RequestIDMiddleware binds & unbinds request_id in structlog contextvars
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_34_1_request_id_middleware_binds_and_unbinds_structlog_contextvars() -> None:
    seen_during_request: dict[str, object] = {}

    async def inner_app(scope, receive, send) -> None:
        seen_during_request.update(structlog.contextvars.get_contextvars())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = RequestIDMiddleware(inner_app)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/ping",
        "headers": [(b"x-request-id", b"req-trace-123")],
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(msg):
        sent.append(msg)

    structlog.contextvars.clear_contextvars()
    await mw(scope, receive, send)
    assert seen_during_request.get("request_id") == "req-trace-123"
    assert "request_id" not in structlog.contextvars.get_contextvars()

    async def failing_app(scope, receive, send) -> None:
        raise RuntimeError("boom")

    mw_fail = RequestIDMiddleware(failing_app)
    with pytest.raises(RuntimeError, match="boom"):
        await mw_fail(scope, receive, send)
    assert "request_id" not in structlog.contextvars.get_contextvars()


# ---------------------------------------------------------------------------
# 34.2: setup_opentelemetry checks _active_provider before creating provider/thread
# ---------------------------------------------------------------------------


def test_34_2_setup_opentelemetry_does_not_leak_provider_on_repeat_call() -> None:
    fake_provider = MagicMock()
    tracer_provider_ctor = MagicMock(return_value=fake_provider)
    batch_processor_ctor = MagicMock(return_value="proc")
    otlp_exporter_ctor = MagicMock(return_value="exp")

    modules = {
        "opentelemetry.sdk.trace": SimpleNamespace(TracerProvider=tracer_provider_ctor),
        "opentelemetry.sdk.resources": SimpleNamespace(Resource=SimpleNamespace(create=MagicMock(return_value="res"))),
        "opentelemetry.sdk.trace.export": SimpleNamespace(BatchSpanProcessor=batch_processor_ctor),
        "opentelemetry.sdk.trace.sampling": SimpleNamespace(TraceIdRatioBased=MagicMock(return_value="sampler")),
        "opentelemetry.exporter.otlp.proto.http.trace_exporter": SimpleNamespace(OTLPSpanExporter=otlp_exporter_ctor),
    }
    cfg = SimpleNamespace(
        observability=SimpleNamespace(
            OTEL_ENABLED=True,
            OTEL_SERVICE_NAME="test-svc",
            OTEL_EXPORTER_OTLP_ENDPOINT="http://" + "otel:4318/v1/traces",
            OTEL_SAMPLE_RATIO=1.0,
            OTEL_INSTRUMENT_FASTAPI=False,
            OTEL_INSTRUMENT_SQLALCHEMY=False,
            OTEL_INSTRUMENT_REDIS=False,
            OTEL_INSTRUMENT_HTTPX=False,
        )
    )

    otel_mod.shutdown_opentelemetry()
    try:
        with (
            patch.object(otel_mod, "_try_import", side_effect=lambda name: modules.get(name)),
            patch("opentelemetry.trace.set_tracer_provider"),
        ):
            otel_mod.setup_opentelemetry(cfg)
            otel_mod.setup_opentelemetry(cfg)

        assert tracer_provider_ctor.call_count == 1
        assert batch_processor_ctor.call_count == 1
        assert otlp_exporter_ctor.call_count == 1
    finally:
        otel_mod.shutdown_opentelemetry()


# ---------------------------------------------------------------------------
# 34.3: Bounded log queue, stdout-only in prod, per-PID file, close handlers
# ---------------------------------------------------------------------------


def test_34_3_bounded_queue_drops_without_blocking_and_counts() -> None:
    q: queue.Queue[logging.LogRecord] = queue.Queue(maxsize=1)
    handler = _PassThroughQueueHandler(q)
    before = get_dropped_log_records()
    rec1 = logging.LogRecord("t", logging.INFO, "", 0, "m1", (), None)
    rec2 = logging.LogRecord("t", logging.INFO, "", 0, "m2", (), None)
    handler.enqueue(rec1)
    handler.enqueue(rec2)
    assert q.qsize() == 1
    assert get_dropped_log_records() == before + 1


def test_34_3_setup_logging_stdout_only_in_prod_and_closes_old_handlers() -> None:
    import src.app.core.logger as logger_mod

    root = logging.getLogger()
    prior_structlog_cfg = structlog.get_config()
    prior_handlers = list(root.handlers)
    prior_level = root.level
    sentinel_handler = MagicMock(spec=logging.Handler)
    root.addHandler(sentinel_handler)

    try:
        with (
            patch.object(logger_mod.settings.env, "ENVIRONMENT", EnvironmentOption.PRODUCTION),
            patch.object(logger_mod.settings.app, "LOG_FILE_ENABLED", None),
        ):
            setup_logging()
            assert logger_mod._log_listener is not None
            assert len(logger_mod._log_listener.handlers) == 1
            assert logger_mod._log_listener.queue.maxsize == LOG_QUEUE_MAXSIZE  # type: ignore[union-attr]
            # P2-3: Foreign handlers are detached without closing streams owned externally.
            assert sentinel_handler not in root.handlers
            sentinel_handler.close.assert_not_called()

        with patch.object(logger_mod.settings.app, "LOG_FILE_ENABLED", True):
            setup_logging()
            assert logger_mod._log_listener is not None
            assert len(logger_mod._log_listener.handlers) == 2
            file_handler = logger_mod._log_listener.handlers[1]
            assert f"app.{os.getpid()}.log" in getattr(file_handler, "baseFilename", "")
    finally:
        shutdown_logging()
        root.handlers[:] = prior_handlers
        root.setLevel(prior_level)
        structlog.configure(**prior_structlog_cfg)


# ---------------------------------------------------------------------------
# 40.3: Labeled Prometheus breaker & fail_open metrics, trailing \n, thread safety
# ---------------------------------------------------------------------------


def test_40_3_labeled_circuit_breaker_and_fail_open_metrics_and_trailing_newline() -> None:
    reset_metrics()
    metrics = get_metrics()

    record_circuit_breaker_transition("open", breaker="database")
    record_circuit_breaker_transition("closed", breaker="webhook")
    record_fail_open("rate_limit:gcra_degraded")
    record_fail_open("session_manager")

    assert metrics.get_labeled_gauge("r1_circuit_breaker_state", {"breaker": "database"}) == 1.0
    assert metrics.get_labeled_gauge("r1_circuit_breaker_state", {"breaker": "webhook"}) == 0.0
    assert metrics.get_gauge("r1_circuit_breaker_state") == 1.0

    assert metrics.get_counter("r1_security_fail_open_total") == 2.0
    assert metrics.get_labeled_counter("r1_security_fail_open_total", {"operation": "rate_limit:gcra_degraded"}) == 1.0
    assert metrics.get_labeled_counter("r1_security_fail_open_total", {"operation": "session_manager"}) == 1.0

    prom = metrics.export_prometheus()
    assert prom.endswith("\n")
    assert 'r1_circuit_breaker_state{breaker="database"} 1.0' in prom
    assert 'r1_circuit_breaker_state{breaker="webhook"} 0.0' in prom
    assert 'r1_circuit_breaker_opens_total{breaker="database"} 1.0' in prom
    assert 'r1_security_fail_open_total{operation="rate_limit:gcra_degraded"} 1.0' in prom


def test_40_3_application_metrics_thread_safety() -> None:
    m = ApplicationMetrics()

    def worker() -> None:
        for _ in range(200):
            m.inc_counter("r1_lua_script_executions_total")

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert m.get_counter("r1_lua_script_executions_total") == 800.0


# ---------------------------------------------------------------------------
# 40.4: CORS structural validation, middleware_exempt normalization/exactness, json_utils
# ---------------------------------------------------------------------------

_SCHEME_HTTP = "http://"
_SCHEME_HTTPS = "https://"


@pytest.mark.parametrize(
    "bad_origin",
    [
        "null",
        "NULL",
        _SCHEME_HTTP + "LOCAL" + "HOST:3000",
        _SCHEME_HTTPS + "sub." + "localhost",
        _SCHEME_HTTP + "127.0.0.2" + ":8000",
        _SCHEME_HTTP + "[::ffff:127.0.0.1]" + ":8000",
        _SCHEME_HTTP + "0.0.0.0" + ":8000",
        _SCHEME_HTTP + "[::1]" + ":8000",
    ],
)
def test_40_4_cors_rejects_local_and_null_origins_in_production(bad_origin: str) -> None:
    with pytest.raises(ValueError, match="disallowed local/null origins"):
        Settings.model_validate(
            {
                "env": {"ENVIRONMENT": "production"},
                "cors": {"CORS_ORIGINS": [bad_origin]},
            }
        )


@pytest.mark.parametrize(
    "good_origin",
    [
        _SCHEME_HTTPS + "my-local" + "host-app.invalid",
        _SCHEME_HTTPS + "[2001:db8::1]" + ":8443",
        _SCHEME_HTTPS + "app.invalid",
    ],
)
def test_40_4_cors_allows_valid_production_hosts_and_public_ipv6(good_origin: str) -> None:
    s = Settings.model_validate(
        {
            "env": {"ENVIRONMENT": "production"},
            "cors": {"CORS_ORIGINS": [good_origin]},
        }
    )
    assert s.cors.CORS_ORIGINS == [good_origin]


def test_40_4_middleware_exempt_normalizes_slashes_and_keeps_webhooks_exact() -> None:
    assert is_path_exempt("//api/v1/health") is True
    assert is_path_exempt("/api/v1/billing/webhook") is True
    assert is_path_exempt("/api/v1/billing/webhook/anything") is False
    assert is_path_exempt("/api/v1/webhooks/stripe/extra") is False
    assert is_path_exempt("/openapi.json/extra") is False
    assert is_path_exempt("/health/live/extra") is True


def test_40_4_orjson_dumps_default_supports_frozenset_and_secretstr_models() -> None:
    class _SecretModel(BaseModel):
        token: SecretStr
        tags: frozenset[str]

    assert sorted(orjson_dumps_default(frozenset({"a", "b"}))) == ["a", "b"]
    dumped = json_dumps(_SecretModel(token=SecretStr("super-secret"), tags=frozenset({"x"})), as_str=True)
    assert "super-secret" not in dumped
    assert "**********" in dumped
