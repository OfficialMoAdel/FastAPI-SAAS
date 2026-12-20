"""Standardized OpenTelemetry and Prometheus observability settings (P4.3.1)."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ObservabilitySettings(BaseSettings):
    """Configuration for OpenTelemetry tracing and Prometheus metrics."""

    model_config = SettingsConfigDict(env_prefix="", extra="ignore")

    # OpenTelemetry tracing (opt-in; zero overhead when disabled or SDK absent)
    OTEL_ENABLED: bool = Field(
        default=False,
        description="Enable OpenTelemetry TracerProvider and auto-instrumentation.",
    )
    OTEL_SERVICE_NAME: str = Field(
        default="fastapi-saas",
        description="OpenTelemetry resource service.name attribute.",
    )
    OTEL_EXPORTER_OTLP_ENDPOINT: str | None = Field(
        default=None,
        description="OTLP/HTTP or OTLP/gRPC collector endpoint (e.g. http://localhost:4318/v1/traces).",
    )
    OTEL_SAMPLE_RATIO: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="TraceIdRatioBased head-sampling ratio (0.0 to 1.0).",
    )
    OTEL_INSTRUMENT_FASTAPI: bool = True
    OTEL_INSTRUMENT_SQLALCHEMY: bool = True
    OTEL_INSTRUMENT_REDIS: bool = True
    OTEL_INSTRUMENT_HTTPX: bool = True

    # Prometheus metrics scraping
    PROMETHEUS_ENABLED: bool = Field(
        default=True,
        description="Expose Prometheus-compatible metrics on /api/metrics.",
    )


__all__ = ["ObservabilitySettings"]
