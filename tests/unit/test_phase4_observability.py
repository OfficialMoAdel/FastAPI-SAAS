"""Behavioral verification suite for Phase 4.3 (OpenTelemetry + Prometheus consolidation)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.app.core import monitoring as legacy_monitoring
from src.app.core import observability
from src.app.core.config import Settings
from src.app.core.observability.instrumentation import (
    ObservabilityReport,
    setup_opentelemetry,
    shutdown_opentelemetry,
)
from src.app.core.observability.metrics import (
    ApplicationMetrics,
    get_metrics,
    reset_metrics,
    update_db_pool_gauges,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestP43ObservabilityPackageConsolidation:
    def test_observability_exposes_metrics_tracing_and_instrumentation(self) -> None:
        assert observability.get_metrics is get_metrics
        assert observability.get_r1_metrics is get_metrics
        assert legacy_monitoring.get_r1_metrics is get_metrics
        assert legacy_monitoring.R1UnifiedMetrics is ApplicationMetrics
        assert callable(observability.setup_opentelemetry)
        assert callable(observability.shutdown_opentelemetry)
        assert callable(observability.trace_span)

    def test_observability_settings_replace_dead_telemetry_settings(self) -> None:
        assert "observability" in Settings.model_fields
        assert "telemetry" not in Settings.model_fields

    def test_bespoke_telemetry_modules_retired_from_core_monitoring(self) -> None:
        mon_dir = REPO_ROOT / "src" / "app" / "core" / "monitoring"
        for retired in (
            "gc_pause.py",
            "loop_lag.py",
            "process_series.py",
            "void_conditions.py",
            "request_timer.py",
            "app_config_manifest.py",
            "redis_commands.py",
            "telemetry.py",
        ):
            assert not (mon_dir / retired).exists(), f"core/monitoring/{retired} should be retired"

    def test_db_pool_gauges_exported_in_prometheus_text_and_dead_attack_counters_removed(self) -> None:
        reset_metrics()
        update_db_pool_gauges(pool_size=20, checked_out=3, overflow=1, invalidated=0)
        prom_text = get_metrics().export_prometheus()

        assert "db_pool_size 20.0" in prom_text
        assert "db_pool_checked_out 3.0" in prom_text
        assert "db_pool_overflow 1.0" in prom_text
        assert "r1_attack_subset_compiled_total" not in prom_text
        assert "r1_attack_scan_pool_failure_total" not in prom_text


class TestP43OpenTelemetryBootstrap:
    def test_disabled_by_default_returns_noop_report(self) -> None:
        cfg = SimpleNamespace(
            observability=SimpleNamespace(
                OTEL_ENABLED=False,
                OTEL_SERVICE_NAME="test-svc",
                OTEL_EXPORTER_OTLP_ENDPOINT=None,
            )
        )
        report = setup_opentelemetry(cfg)
        assert report == ObservabilityReport(
            enabled=False,
            sdk_available=False,
            service_name="test-svc",
            otlp_endpoint=None,
            instrumented=(),
            skipped=(),
        )

    def test_enabled_without_sdk_degrades_gracefully(self) -> None:
        cfg = SimpleNamespace(
            observability=SimpleNamespace(
                OTEL_ENABLED=True,
                OTEL_SERVICE_NAME="test-svc",
                OTEL_EXPORTER_OTLP_ENDPOINT="http://otel:4318/v1/traces",
            )
        )
        with patch("src.app.core.observability.instrumentation._try_import", return_value=None):
            report = setup_opentelemetry(cfg)
        assert report.enabled is True
        assert report.sdk_available is False
        assert report.skipped == ("sdk",)

    def test_enabled_with_mocked_sdk_instruments_all_four_targets_and_shuts_down(self) -> None:
        fake_provider = MagicMock()
        fake_sdk_trace = SimpleNamespace(TracerProvider=MagicMock(return_value=fake_provider))
        fake_sdk_resources = SimpleNamespace(Resource=SimpleNamespace(create=MagicMock(return_value="res")))
        fake_sdk_export = SimpleNamespace(BatchSpanProcessor=MagicMock(return_value="proc"))
        fake_sdk_sampling = SimpleNamespace(TraceIdRatioBased=MagicMock(return_value="sampler"))
        fake_otlp = SimpleNamespace(OTLPSpanExporter=MagicMock(return_value="exporter"))

        fastapi_inst = SimpleNamespace(instrument_app=MagicMock())
        sa_inst = MagicMock()
        redis_inst = MagicMock()
        httpx_inst = MagicMock()

        modules = {
            "opentelemetry.sdk.trace": fake_sdk_trace,
            "opentelemetry.sdk.resources": fake_sdk_resources,
            "opentelemetry.sdk.trace.export": fake_sdk_export,
            "opentelemetry.sdk.trace.sampling": fake_sdk_sampling,
            "opentelemetry.exporter.otlp.proto.http.trace_exporter": fake_otlp,
            "opentelemetry.instrumentation.fastapi": SimpleNamespace(FastAPIInstrumentor=fastapi_inst),
            "opentelemetry.instrumentation.sqlalchemy": SimpleNamespace(
                SQLAlchemyInstrumentor=MagicMock(return_value=sa_inst)
            ),
            "opentelemetry.instrumentation.redis": SimpleNamespace(
                RedisInstrumentor=MagicMock(return_value=redis_inst)
            ),
            "opentelemetry.instrumentation.httpx": SimpleNamespace(
                HTTPXClientInstrumentor=MagicMock(return_value=httpx_inst)
            ),
        }

        cfg = SimpleNamespace(
            observability=SimpleNamespace(
                OTEL_ENABLED=True,
                OTEL_SERVICE_NAME="saas-prod",
                OTEL_EXPORTER_OTLP_ENDPOINT="http://collector:4318/v1/traces",
                OTEL_SAMPLE_RATIO=0.5,
                OTEL_INSTRUMENT_FASTAPI=True,
                OTEL_INSTRUMENT_SQLALCHEMY=True,
                OTEL_INSTRUMENT_REDIS=True,
                OTEL_INSTRUMENT_HTTPX=True,
            )
        )
        fake_app = object()
        fake_engine = SimpleNamespace(sync_engine="sync-eng")

        with (
            patch(
                "src.app.core.observability.instrumentation._try_import",
                side_effect=lambda name: modules.get(name),
            ),
            patch("opentelemetry.trace.set_tracer_provider") as set_tp,
        ):
            report = setup_opentelemetry(cfg, app=fake_app, sqlalchemy_engine=fake_engine)
            shutdown_opentelemetry()

        assert report.enabled is True
        assert report.sdk_available is True
        assert report.instrumented == ("fastapi", "sqlalchemy", "redis", "httpx")
        assert report.skipped == ()
        set_tp.assert_called_once_with(fake_provider)
        fake_provider.add_span_processor.assert_called_once_with("proc")
        fastapi_inst.instrument_app.assert_called_once_with(fake_app)
        sa_inst.instrument.assert_called_once_with(engine="sync-eng")
        redis_inst.instrument.assert_called_once_with()
        httpx_inst.instrument.assert_called_once_with()
        fake_provider.shutdown.assert_called_once_with()
