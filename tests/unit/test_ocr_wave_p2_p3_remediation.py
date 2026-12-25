"""Regression tests for Wave P2/P3 (P2-1 through P2-8, P3-1 through P3-6)."""

from __future__ import annotations

import asyncio
import logging
import queue
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import structlog
from pydantic import ValidationError as PydanticValidationError

from src.app.core.config import Settings, settings
from src.app.core.logger import _stop_listener_safely
from src.app.core.observability.metrics import (
    ApplicationMetrics,
    record_circuit_breaker_transition,
    reset_metrics,
)
from src.app.core.resilience.db_circuit_breaker import db_circuit_guard
from src.app.core.resilience.registry import CircuitBreakerRegistry
from src.app.core.runtime import StartupPhase, compose_phases
from src.app.core.utils.circuit_breaker import CircuitBreaker, CircuitState
from src.app.core.utils.retry import with_fallback
from src.app.middleware.request_id import RequestIDMiddleware
from src.app.modules.ai.anthropic_provider import AnthropicProvider
from src.app.modules.ai.openai_provider import OpenAIProvider
from src.app.modules.auth.models import PASSWORD_RESET_TOKEN_VALID_MINUTES, PasswordResetToken
from src.app.modules.notifications import sender as notif_sender
from src.app.modules.notifications import templates as notif_templates
from src.app.modules.storage.admin import StorageAdminService, close_tenant_cached_providers
from src.app.modules.storage.schemas import StorageProviderType as SchemaProviderType
from src.app.modules.storage.schemas import StorageSettingsUpdate
from src.app.modules.tenants.schemas import SLUG_PATTERN, TenantCreate

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# P2-1: Bounded breaker labels, severity ranking, deep histogram copy, JSON labeled metrics
# ---------------------------------------------------------------------------


def test_p2_1_metrics_cardinality_severity_histogram_copy_and_json_export() -> None:
    reset_metrics()
    m = ApplicationMetrics()

    # Severity: open(1.0) must beat half_open(2.0) and closed(0.0)
    m.set_labeled_gauge("r1_circuit_breaker_state", {"breaker": "database"}, 1.0)
    m.set_labeled_gauge("r1_circuit_breaker_state", {"breaker": "webhook"}, 2.0)
    assert m.get_gauge("r1_circuit_breaker_state") == 1.0

    # Deep copy on get_histogram prevents external mutation of internal buckets
    h1 = m.get_histogram("r1_rbac_query_latency_seconds")
    first_bucket = next(iter(h1["buckets"]))
    h1["buckets"][first_bucket] = 9999
    h2 = m.get_histogram("r1_rbac_query_latency_seconds")
    assert h2["buckets"][first_bucket] == 0

    # JSON export includes labeled_counters, labeled_gauges & r1_dropped_log_records_total
    all_metrics = m.get_all_metrics()
    assert "labeled_gauges" in all_metrics
    assert "r1_circuit_breaker_state" in all_metrics["labeled_gauges"]
    assert "r1_dropped_log_records_total" in all_metrics["counters"]

    # Dynamic webhook:{scope} breakers collapse to bounded "webhook" label
    record_circuit_breaker_transition("open", breaker="webhook:ep-1")
    record_circuit_breaker_transition("open", breaker="webhook:ep-2")
    prom = m.export_prometheus()
    assert "r1_dropped_log_records_total" in prom
    from src.app.core.observability.metrics import get_metrics

    global_prom = get_metrics().export_prometheus()
    assert 'breaker="webhook:ep-1"' not in global_prom
    assert 'breaker="webhook"' in global_prom


# ---------------------------------------------------------------------------
# P2-2: DB circuit breaker business error releases probe synchronously; reset_all snapshot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_2_db_circuit_business_error_releases_probe_and_reset_all_mutation_safe() -> None:
    breaker = CircuitBreaker(name="p2_db", failure_threshold=1, recovery_timeout=0.01)
    await breaker.record_failure(RuntimeError("down"))
    await asyncio.sleep(0.02)

    with (
        patch("src.app.core.resilience.db_circuit_breaker.db_circuit", breaker),
        pytest.raises(ValueError, match="business"),
    ):
        async with db_circuit_guard():
            raise ValueError("business")

    # Probe lease must be released immediately after business error
    assert breaker._probe_in_progress is False
    assert breaker.state == CircuitState.HALF_OPEN

    # reset_all iterates snapshot safely even if a new breaker registers mid-loop
    reg = CircuitBreakerRegistry()
    b1 = CircuitBreaker(name="b1", failure_threshold=1)
    reg.register("b1", b1)
    orig_reset = b1.reset_async

    async def _reset_and_mutate() -> None:
        await orig_reset()
        if "b2" not in reg._breakers:
            reg.register("b2", CircuitBreaker(name="b2", failure_threshold=1))

    b1.reset_async = _reset_and_mutate  # type: ignore[method-assign]
    count = await reg.reset_all(broadcast=False)
    assert count >= 1


# ---------------------------------------------------------------------------
# P2-3: Bounded QueueListener stop on full queue does not raise queue.Full
# ---------------------------------------------------------------------------


def test_p2_3_stop_listener_safely_drains_full_queue() -> None:
    q: queue.Queue[logging.LogRecord] = queue.Queue(maxsize=1)
    q.put_nowait(logging.LogRecord("t", logging.INFO, "", 0, "msg", (), None))

    listener = MagicMock()
    listener.queue = q
    calls = 0

    def _stop() -> None:
        nonlocal calls
        calls += 1
        q.put_nowait(None)  # type: ignore[arg-type]

    listener.stop.side_effect = _stop
    _stop_listener_safely(listener)
    assert calls == 2


# ---------------------------------------------------------------------------
# P2-4: compose_phases completes all teardowns on CancelledError before re-raising
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_4_compose_phases_runs_all_teardowns_despite_cancelled_error() -> None:
    ran: list[str] = []

    async def noop_start() -> None:
        pass

    async def cancel_stop() -> None:
        ran.append("stop:b")
        raise asyncio.CancelledError()

    async def good_stop() -> None:
        ran.append("stop:a")

    async def good_tail() -> None:
        ran.append("tail")

    phases = [
        StartupPhase("a", noop_start, good_stop),
        StartupPhase("b", noop_start, cancel_stop),
    ]
    with pytest.raises(asyncio.CancelledError):
        async with compose_phases(phases, tail=(good_tail,)):
            pass

    assert ran == ["stop:b", "stop:a", "tail"]


# ---------------------------------------------------------------------------
# P2-4 & P2-5: Storage switch to LOCAL without creds & broadcast on SDK close error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_5_storage_switch_to_local_without_credentials_clears_cloud_fields() -> None:
    db = AsyncMock()
    tid = uuid4()
    service = StorageAdminService(db)
    current = SimpleNamespace(
        tenant_id=tid,
        provider="s3",
        bucket_name="my-bucket",
        region="us-east-1",
        credentials_encrypted=b"enc-s3-creds",
        max_file_size_mb=10,
        allowed_file_types=None,
        max_file_count=100,
        storage_quota_bytes=1024,
        updated_at=datetime.now(UTC),
    )
    update = StorageSettingsUpdate(provider=SchemaProviderType.LOCAL)
    with (
        patch.object(service, "get_settings_or_raise", AsyncMock(return_value=current)),
        patch("src.app.modules.storage.admin.close_tenant_cached_providers", AsyncMock()) as mock_close,
    ):
        updated = await service.update_settings(tid, update)

    assert updated.provider == "local"
    assert updated.credentials_encrypted is not None
    decrypted = service._decrypt_credentials(updated)
    assert str(tid) in decrypted["base_path"]
    assert decrypted.get("base_url") == "/files"
    provider = service.get_provider_for_settings(updated)
    assert provider is not None
    assert updated.bucket_name is None
    assert updated.region is None
    mock_close.assert_awaited_once()

    # Broadcast still fires even if provider.close() raises a botocore ClientError
    from botocore.exceptions import ClientError

    from src.app.modules.storage import admin as storage_admin

    bad_provider = MagicMock()
    bad_provider.close = AsyncMock(
        side_effect=ClientError({"Error": {"Code": "InternalError", "Message": "err"}}, "Close")
    )
    storage_admin._PROVIDER_CACHE[(tid, None)] = bad_provider
    with patch.object(storage_admin._storage_provider_channel, "publish", AsyncMock()) as mock_pub:
        await close_tenant_cached_providers(tid, broadcast=True)
    mock_pub.assert_awaited_once_with(str(tid))


# ---------------------------------------------------------------------------
# P2-6 & P2-7: Consecutive hyphen slug pattern & trailing-dot / inet_aton CORS guard
# ---------------------------------------------------------------------------


def test_p2_6_and_p2_7_slug_pattern_and_cors_normalization() -> None:
    assert SLUG_PATTERN.match("acme-corp") is not None
    assert SLUG_PATTERN.match("foo--bar") is None
    with pytest.raises(PydanticValidationError):
        TenantCreate(name="Bad", slug="foo--bar")

    for bad_origin in ("http://localhost.:3000", "http://127.1:3000", "http://2130706433:3000"):
        with pytest.raises(ValueError, match="disallowed local/null origins"):
            Settings.model_validate({"env": {"ENVIRONMENT": "production"}, "cors": {"CORS_ORIGINS": [bad_origin]}})


# ---------------------------------------------------------------------------
# P2-8: CI least-privilege permissions & --no-editable in Dockerfiles
# ---------------------------------------------------------------------------


def test_p2_8_ci_permissions_and_docker_no_editable() -> None:
    for wf in (".github/workflows/security-supply-chain.yml", ".github/workflows/tests.yml"):
        text = (REPO_ROOT / wf).read_text(encoding="utf-8")
        assert "permissions:\n  contents: read" in text
    for df in ("Dockerfile", "scripts/production_with_nginx/Dockerfile"):
        text = (REPO_ROOT / df).read_text(encoding="utf-8")
        assert "uv sync --frozen --no-dev --no-editable" in text


# ---------------------------------------------------------------------------
# P3-1 to P3-5: with_fallback, RequestID restoration, AI pool limits, auth/notif polish
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_1_to_p3_5_polish_and_contracts() -> None:
    # P3-1: with_fallback returns None cleanly when reraise_on_fallback_failure=False
    async def _boom() -> str:
        raise RuntimeError("fail")

    res = await with_fallback(_boom, _boom, reraise_on_fallback_failure=False)
    assert res is None

    # P3-2: RequestIDMiddleware restores prior outer request_id binding
    async def _inner_app(scope, receive, send) -> None:
        assert structlog.contextvars.get_contextvars()["request_id"] == "inner-id"

    mw = RequestIDMiddleware(_inner_app)
    with structlog.contextvars.bound_contextvars(request_id="outer-id"):
        scope = {"type": "http", "method": "GET", "path": "/ok", "headers": [(b"x-request-id", b"inner-id")]}
        await mw(scope, AsyncMock(), AsyncMock())
        assert structlog.contextvars.get_contextvars()["request_id"] == "outer-id"

    # P3-3: OpenAI & Anthropic providers honor settings.ai.AI_MAX_CONNECTIONS
    with patch.object(settings.ai, "AI_MAX_CONNECTIONS", 42):
        oa = OpenAIProvider(api_key="sk-test")
        c_oa = oa._get_client()
        assert c_oa._transport._pool._max_connections == 42  # type: ignore[attr-defined]
        await oa.close()

        an = AnthropicProvider(api_key="sk-ant")
        c_an = an._get_client()
        assert c_an._transport._pool._max_connections == 42  # type: ignore[attr-defined]
        await an.close()

    # P3-4: Shared PASSWORD_RESET_TOKEN_VALID_MINUTES constant
    tok = PasswordResetToken(user_id=1, tenant_id=uuid4())
    delta_min = (tok.expires_at - datetime.now(UTC)).total_seconds() / 60.0
    assert abs(delta_min - PASSWORD_RESET_TOKEN_VALID_MINUTES) < 1.0

    # P3-5: Explicit __all__ exports
    assert "html_to_plain_text" in notif_sender.__all__
    assert "validate_subject_override" in notif_templates.__all__
