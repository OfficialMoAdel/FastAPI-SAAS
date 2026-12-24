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
from collections.abc import Callable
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


def _safe_instrument(target: str, fn: Callable[[], None]) -> bool:
    """Invoke a third-party OTel instrumentor without letting one failure abort startup."""
    try:
        fn()
        return True
    except Exception as exc:
        logger.warning("opentelemetry_instrumentation_failed", target=target, error=str(exc))
        return False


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

    # P1-D (34.2): Check idempotency guard BEFORE instantiating TracerProvider
    # or BatchSpanProcessor so repeated calls never leak background exporter threads.
    if _active_provider is not None:
        logger.debug("opentelemetry_already_initialized", service_name=service_name)
        return ObservabilityReport(
            enabled=True,
            sdk_available=True,
            service_name=service_name,
            otlp_endpoint=otlp_endpoint,
            instrumented=(),
            skipped=(),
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
        already_instrumented = bool(getattr(getattr(app, "state", None), "_otel_instrumented", False))
        if already_instrumented:
            instrumented.append("fastapi")
        else:
            fastapi_mod = _try_import("opentelemetry.instrumentation.fastapi")
            if fastapi_mod is not None and hasattr(fastapi_mod, "FastAPIInstrumentor"):
                fastapi_inst = fastapi_mod.FastAPIInstrumentor

                def _inst_fastapi() -> None:
                    fastapi_inst.instrument_app(app)
                    if hasattr(app, "state"):
                        app.state._otel_instrumented = True

                (instrumented if _safe_instrument("fastapi", _inst_fastapi) else skipped).append("fastapi")
            else:
                skipped.append("fastapi")

    if getattr(obs, "OTEL_INSTRUMENT_SQLALCHEMY", True) and sqlalchemy_engine is not None:
        sa_mod = _try_import("opentelemetry.instrumentation.sqlalchemy")
        if sa_mod is not None and hasattr(sa_mod, "SQLAlchemyInstrumentor"):
            sa_inst_cls = sa_mod.SQLAlchemyInstrumentor
            sync_engine = getattr(sqlalchemy_engine, "sync_engine", sqlalchemy_engine)
            (
                instrumented
                if _safe_instrument("sqlalchemy", lambda: sa_inst_cls().instrument(engine=sync_engine))
                else skipped
            ).append("sqlalchemy")
        else:
            skipped.append("sqlalchemy")

    if getattr(obs, "OTEL_INSTRUMENT_REDIS", True):
        redis_mod = _try_import("opentelemetry.instrumentation.redis")
        if redis_mod is not None and hasattr(redis_mod, "RedisInstrumentor"):
            redis_inst_cls = redis_mod.RedisInstrumentor
            (
                instrumented
                if _safe_instrument("redis", lambda: redis_inst_cls().instrument())
                else skipped
            ).append("redis")
        else:
            skipped.append("redis")

    if getattr(obs, "OTEL_INSTRUMENT_HTTPX", True):
        httpx_mod = _try_import("opentelemetry.instrumentation.httpx")
        if httpx_mod is not None and hasattr(httpx_mod, "HTTPXClientInstrumentor"):
            httpx_inst_cls = httpx_mod.HTTPXClientInstrumentor
            (
                instrumented
                if _safe_instrument("httpx", lambda: httpx_inst_cls().instrument())
                else skipped
            ).append("httpx")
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


def instrument_fastapi_app(settings_obj: Any, app: Any) -> bool:
    """Attach ``FastAPIInstrumentor`` before lifespan starts (Starlette forbids add_middleware after start)."""
    obs = getattr(settings_obj, "observability", None)
    if obs is None or not getattr(obs, "OTEL_ENABLED", False) or not getattr(obs, "OTEL_INSTRUMENT_FASTAPI", True):
        return False
    if app is None or getattr(getattr(app, "state", None), "_otel_instrumented", False):
        return False
    mod = _try_import("opentelemetry.instrumentation.fastapi")
    if mod is None or not hasattr(mod, "FastAPIInstrumentor"):
        return False
    def _inst_fastapi_pre() -> None:
        mod.FastAPIInstrumentor.instrument_app(app)
        if hasattr(app, "state"):
            app.state._otel_instrumented = True

    return _safe_instrument("fastapi", _inst_fastapi_pre)


def shutdown_opentelemetry() -> None:
    """Flush and shut down the active OpenTelemetry ``TracerProvider`` if initialized."""
    global _active_provider
    provider = _active_provider
    _active_provider = None
    if provider is not None and hasattr(provider, "shutdown"):
        try:
            provider.shutdown()
        except Exception as exc:
            logger.warning("opentelemetry_shutdown_failed", error=str(exc))


__all__ = [
    "ObservabilityReport",
    "instrument_fastapi_app",
    "setup_opentelemetry",
    "shutdown_opentelemetry",
]
