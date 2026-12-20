"""OpenTelemetry SDK bootstrap and auto-instrumentation wiring (P4.3.1).

Supports FastAPI, SQLAlchemy, Redis, and HTTPX auto-instrumentors when
``settings.observability.OTEL_ENABLED`` is True and the optional
``[observability]`` packages (``opentelemetry-sdk``, instrumentors) are
installed. Never imports ``fastapi`` directly (preserving H-5/P1-10 contracts)
and degrades cleanly to a no-op when disabled or when optional SDK packages are
absent.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_active_provider: Any = None


@dataclass(frozen=True, slots=True)
class ObservabilityReport:
    """Outcome summary returned by :func:`setup_opentelemetry`."""

    enabled: bool
    sdk_available: bool
    service_name: str
    otlp_endpoint: str | None = None
    instrumented: tuple[str, ...] = field(default_factory=tuple)
    skipped: tuple[str, ...] = field(default_factory=tuple)


def _try_import(module_path: str) -> Any | None:
    try:
        return importlib.import_module(module_path)
    except (ImportError, ValueError):
        return None


def setup_opentelemetry(
    settings_obj: Any,
    *,
    app: Any | None = None,
    sqlalchemy_engine: Any | None = None,
) -> ObservabilityReport:
    """Configure OpenTelemetry ``TracerProvider``, OTLP exporter, and auto-instrumentors."""
    global _active_provider

    obs = getattr(settings_obj, "observability", None)
    service_name = getattr(obs, "OTEL_SERVICE_NAME", "fastapi-saas") if obs is not None else "fastapi-saas"
    otlp_endpoint = getattr(obs, "OTEL_EXPORTER_OTLP_ENDPOINT", None) if obs is not None else None
    enabled = bool(getattr(obs, "OTEL_ENABLED", False)) if obs is not None else False

    if not enabled:
        return ObservabilityReport(
            enabled=False,
            sdk_available=False,
            service_name=service_name,
            otlp_endpoint=otlp_endpoint,
        )

    sdk_trace = _try_import("opentelemetry.sdk.trace")
    sdk_resources = _try_import("opentelemetry.sdk.resources")
    sdk_export = _try_import("opentelemetry.sdk.trace.export")
    sdk_sampling = _try_import("opentelemetry.sdk.trace.sampling")
    if sdk_trace is None or sdk_resources is None or sdk_export is None:
        logger.warning(
            "otel_sdk_not_installed",
            service_name=service_name,
            hint="Install optional extra: uv pip install -e '.[observability]'",
        )
        return ObservabilityReport(
            enabled=True,
            sdk_available=False,
            service_name=service_name,
            otlp_endpoint=otlp_endpoint,
            skipped=("sdk",),
        )

    from opentelemetry import trace

    sample_ratio = float(getattr(obs, "OTEL_SAMPLE_RATIO", 1.0))
    sampler = (
        sdk_sampling.TraceIdRatioBased(sample_ratio)
        if sdk_sampling is not None and hasattr(sdk_sampling, "TraceIdRatioBased")
        else None
    )
    resource = sdk_resources.Resource.create({"service.name": service_name})
    provider = (
        sdk_trace.TracerProvider(resource=resource, sampler=sampler)
        if sampler is not None
        else sdk_trace.TracerProvider(resource=resource)
    )

    if otlp_endpoint:
        otlp_mod = _try_import("opentelemetry.exporter.otlp.proto.http.trace_exporter")
        if otlp_mod is not None and hasattr(otlp_mod, "OTLPSpanExporter"):
            exporter = otlp_mod.OTLPSpanExporter(endpoint=otlp_endpoint)
            provider.add_span_processor(sdk_export.BatchSpanProcessor(exporter))
        else:
            logger.warning("otel_otlp_exporter_not_installed", endpoint=otlp_endpoint)

    trace.set_tracer_provider(provider)
    _active_provider = provider

    instrumented: list[str] = []
    skipped: list[str] = []

    if getattr(obs, "OTEL_INSTRUMENT_FASTAPI", True) and app is not None:
        mod = _try_import("opentelemetry.instrumentation.fastapi")
        if mod is not None and hasattr(mod, "FastAPIInstrumentor"):
            mod.FastAPIInstrumentor.instrument_app(app)
            instrumented.append("fastapi")
        else:
            skipped.append("fastapi")

    if getattr(obs, "OTEL_INSTRUMENT_SQLALCHEMY", True) and sqlalchemy_engine is not None:
        mod = _try_import("opentelemetry.instrumentation.sqlalchemy")
        if mod is not None and hasattr(mod, "SQLAlchemyInstrumentor"):
            sync_engine = getattr(sqlalchemy_engine, "sync_engine", sqlalchemy_engine)
            mod.SQLAlchemyInstrumentor().instrument(engine=sync_engine)
            instrumented.append("sqlalchemy")
        else:
            skipped.append("sqlalchemy")

    if getattr(obs, "OTEL_INSTRUMENT_REDIS", True):
        mod = _try_import("opentelemetry.instrumentation.redis")
        if mod is not None and hasattr(mod, "RedisInstrumentor"):
            mod.RedisInstrumentor().instrument()
            instrumented.append("redis")
        else:
            skipped.append("redis")

    if getattr(obs, "OTEL_INSTRUMENT_HTTPX", True):
        mod = _try_import("opentelemetry.instrumentation.httpx")
        if mod is not None and hasattr(mod, "HTTPXClientInstrumentor"):
            mod.HTTPXClientInstrumentor().instrument()
            instrumented.append("httpx")
        else:
            skipped.append("httpx")

    logger.info(
        "opentelemetry_initialized",
        service_name=service_name,
        otlp_endpoint=otlp_endpoint,
        instrumented=instrumented,
        skipped=skipped,
    )
    return ObservabilityReport(
        enabled=True,
        sdk_available=True,
        service_name=service_name,
        otlp_endpoint=otlp_endpoint,
        instrumented=tuple(instrumented),
        skipped=tuple(skipped),
    )


def shutdown_opentelemetry() -> None:
    """Flush and shut down the active OpenTelemetry ``TracerProvider`` if initialized."""
    global _active_provider
    provider = _active_provider
    _active_provider = None
    if provider is not None and hasattr(provider, "shutdown"):
        try:
            provider.shutdown()
        except (RuntimeError, OSError, TimeoutError, ValueError) as exc:
            logger.warning("opentelemetry_shutdown_failed", error=str(exc))


__all__ = [
    "ObservabilityReport",
    "setup_opentelemetry",
    "shutdown_opentelemetry",
]
