"""Backward-compatibility facade over ``src.app.core.observability`` (P4.3).

Bespoke Phase-0 telemetry instruments (``gc_pause``, ``loop_lag``,
``process_series``, ``void_conditions``, ``request_timer``, ``redis_commands``,
``app_config_manifest``, ``telemetry``) were retired in Phase 4.3 in favor of
standard OpenTelemetry + Prometheus instrumentation under
:mod:`src.app.core.observability`.
"""

from src.app.core.observability.metrics import (
    ApplicationMetrics,
    HistogramBuckets,
    R1UnifiedMetrics,
    get_metrics,
    get_r1_metrics,
    record_circuit_breaker_transition,
    record_event_idempotency,
    record_fail_open,
    record_passkey_query,
    record_rbac_cache_hit,
    record_rbac_cache_miss,
    record_session_eviction,
    record_tenant_l1_publish_failed,
    record_xfetch_latency,
    reset_metrics,
    reset_r1_metrics,
    update_circuit_breaker_state,
    update_db_pool_gauges,
    update_dlq_size,
)

__all__ = [
    "ApplicationMetrics",
    "HistogramBuckets",
    "R1UnifiedMetrics",
    "get_metrics",
    "get_r1_metrics",
    "record_circuit_breaker_transition",
    "record_event_idempotency",
    "record_fail_open",
    "record_passkey_query",
    "record_rbac_cache_hit",
    "record_rbac_cache_miss",
    "record_session_eviction",
    "record_tenant_l1_publish_failed",
    "record_xfetch_latency",
    "reset_metrics",
    "reset_r1_metrics",
    "update_circuit_breaker_state",
    "update_db_pool_gauges",
    "update_dlq_size",
]
