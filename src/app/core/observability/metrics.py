"""Unified Prometheus-compatible application metrics (P4.3.1).

Consolidates application counters, gauges (including DB connection pool and DLQ
depth), and cumulative histograms in ``core/observability/metrics.py``.
"""

from __future__ import annotations

import threading
from bisect import bisect_left
from dataclasses import dataclass
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


@dataclass
class HistogramBuckets:
    """Histogram bucket configuration."""

    boundaries: tuple[float, ...] = (
        0.001,  # 1ms
        0.005,  # 5ms
        0.01,  # 10ms
        0.025,  # 25ms
        0.05,  # 50ms
        0.1,  # 100ms
        0.25,  # 250ms
        0.5,  # 500ms
        1.0,  # 1s
    )


# Severity ranking for r1_circuit_breaker_state (0=closed < 2=half_open < 1=open) (P2-1 + Wave 3 P3-14).
_BREAKER_STATE_SEVERITY: dict[float, int] = {0.0: 0, 2.0: 1, 1.0: 2}


def _normalize_breaker_label(breaker: str) -> str:
    """Bound dynamic ``family:detail`` breaker names (e.g. ``webhook:{id}``) to their fixed family (P2-1 + P3-14)."""
    family, sep, _detail = breaker.partition(":")
    if sep:
        return family or "default"
    return breaker or "default"


def _format_prom_labels(labels: tuple[tuple[str, str], ...]) -> str:
    """Format Prometheus label pairs with RFC-compliant escaping."""
    parts: list[str] = []
    for k, v in labels:
        escaped = v.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')
        parts.append(f'{k}="{escaped}"')
    return "{" + ",".join(parts) + "}"


class ApplicationMetrics:
    """Thread-safe in-memory Prometheus-format metrics registry for core platform telemetry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, float] = {
            "r1_event_idempotency_checks_total": 0,
            "r1_event_idempotency_duplicates_total": 0,
            "r1_session_evictions_total": 0,
            "r1_xfetch_cache_hits_total": 0,
            "r1_xfetch_cache_misses_total": 0,
            "r1_rbac_cache_hits_total": 0,
            "r1_rbac_cache_misses_total": 0,
            "r1_dlq_pushes_total": 0,
            "r1_dlq_trims_total": 0,
            "r1_passkey_queries_total": 0,
            "r1_circuit_breaker_opens_total": 0,
            "r1_circuit_breaker_closes_total": 0,
            "r1_lua_script_executions_total": 0,
            "r1_lua_script_fallbacks_total": 0,
            "r1_security_fail_open_total": 0,
            "r1_tenant_l1_publish_failed_total": 0,
        }

        self._gauges: dict[str, float] = {
            "r1_dlq_size": 0,
            "r1_dlq_size_pct": 0,
            "r1_circuit_breaker_state": 0,  # 0=closed, 1=open, 2=half-open
            "r1_session_active_count": 0,
            "db_pool_size": 0,
            "db_pool_checked_out": 0,
            "db_pool_overflow": 0,
            "db_pool_invalidated": 0,
        }

        _latency_boundaries = tuple(sorted(HistogramBuckets().boundaries))
        self._histograms: dict[str, dict[str, Any]] = {
            "r1_session_eviction_roundtrips": {
                "sum": 0.0,
                "count": 0,
                "buckets": {1: 0, 2: 0, 3: 0, 5: 0, 10: 0},
                "boundaries": (1, 2, 3, 5, 10),
            },
            "r1_xfetch_latency_seconds": {
                "sum": 0.0,
                "count": 0,
                "buckets": dict.fromkeys(HistogramBuckets().boundaries, 0),
                "boundaries": _latency_boundaries,
            },
            "r1_rbac_query_latency_seconds": {
                "sum": 0.0,
                "count": 0,
                "buckets": dict.fromkeys(HistogramBuckets().boundaries, 0),
                "boundaries": _latency_boundaries,
            },
            "r1_passkey_query_latency_seconds": {
                "sum": 0.0,
                "count": 0,
                "buckets": dict.fromkeys(HistogramBuckets().boundaries, 0),
                "boundaries": _latency_boundaries,
            },
        }

        # P1-D (40.3): Per-label series for multi-instance metrics (circuit breakers,
        # security fail-open operations) so distinct instances never overwrite each other.
        self._labeled_counters: dict[str, dict[tuple[tuple[str, str], ...], float]] = {
            "r1_circuit_breaker_opens_total": {},
            "r1_circuit_breaker_closes_total": {},
            "r1_security_fail_open_total": {},
        }
        self._labeled_gauges: dict[str, dict[tuple[tuple[str, str], ...], float]] = {
            "r1_circuit_breaker_state": {},
        }

    def inc_counter(self, name: str, value: float = 1.0) -> None:
        with self._lock:
            if name in self._counters:
                self._counters[name] += value
            else:
                logger.warning("unknown_counter", name=name)

    def inc_labeled_counter(self, name: str, labels: dict[str, str], value: float = 1.0) -> None:
        key = tuple(sorted((str(k), str(v)) for k, v in labels.items()))
        with self._lock:
            if name in self._counters:
                self._counters[name] += value
            series = self._labeled_counters.get(name)
            if series is not None:
                series[key] = series.get(key, 0.0) + value
            elif name not in self._counters:
                logger.warning("unknown_counter", name=name)

    def get_counter(self, name: str) -> float:
        with self._lock:
            return self._counters.get(name, 0.0)

    def get_labeled_counter(self, name: str, labels: dict[str, str]) -> float:
        key = tuple(sorted((str(k), str(v)) for k, v in labels.items()))
        with self._lock:
            return self._labeled_counters.get(name, {}).get(key, 0.0)

    def set_gauge(self, name: str, value: float) -> None:
        with self._lock:
            if name in self._gauges:
                self._gauges[name] = value
            else:
                logger.warning("unknown_gauge", name=name)

    def set_labeled_gauge(self, name: str, labels: dict[str, str], value: float) -> None:
        key = tuple(sorted((str(k), str(v)) for k, v in labels.items()))
        with self._lock:
            series = self._labeled_gauges.get(name)
            if series is not None:
                series[key] = value
                if name in self._gauges:
                    if name == "r1_circuit_breaker_state" and series:
                        self._gauges[name] = max(series.values(), key=lambda v: _BREAKER_STATE_SEVERITY.get(v, 3))
                    else:
                        self._gauges[name] = max(series.values()) if series else value
            elif name in self._gauges:
                self._gauges[name] = value
            else:
                logger.warning("unknown_gauge", name=name)

    def get_gauge(self, name: str) -> float:
        with self._lock:
            return self._gauges.get(name, 0.0)

    def get_labeled_gauge(self, name: str, labels: dict[str, str]) -> float:
        key = tuple(sorted((str(k), str(v)) for k, v in labels.items()))
        with self._lock:
            return self._labeled_gauges.get(name, {}).get(key, 0.0)

    def observe_histogram(self, name: str, value: float) -> None:
        """Record an observation in a cumulative Prometheus histogram (O(log B) bisect)."""
        with self._lock:
            hist = self._histograms.get(name)
            if hist is None:
                logger.warning("unknown_histogram", name=name)
                return

            boundaries: tuple[float, ...] = hist["boundaries"]
            if value != value:  # NaN — no bucket fires
                match_count = 0
            else:
                match_count = len(boundaries) - bisect_left(boundaries, value)

            hist["sum"] += value
            hist["count"] += 1
            buckets = hist["buckets"]
            for boundary in boundaries[len(boundaries) - match_count :]:
                buckets[boundary] += 1

    def get_histogram(self, name: str) -> dict[str, Any]:
        with self._lock:
            hist = self._histograms.get(name)
            if hist is None:
                return {}
            return {**hist, "buckets": dict(hist["buckets"])}

    def export_prometheus(self) -> str:
        """Export all counters, gauges, and histograms in Prometheus text exposition 0.0.4 format."""
        lines: list[str] = []

        with self._lock:
            for name, value in self._counters.items():
                lines.append(f"# TYPE {name} counter")
                labeled = self._labeled_counters.get(name)
                if labeled:
                    for labels, lval in sorted(labeled.items()):
                        lines.append(f"{name}{_format_prom_labels(labels)} {lval}")
                else:
                    lines.append(f"{name} {value}")

            for name, value in self._gauges.items():
                lines.append(f"# TYPE {name} gauge")
                labeled = self._labeled_gauges.get(name)
                if labeled:
                    for labels, lval in sorted(labeled.items()):
                        lines.append(f"{name}{_format_prom_labels(labels)} {lval}")
                else:
                    lines.append(f"{name} {value}")

            for name, data in self._histograms.items():
                lines.append(f"# TYPE {name} histogram")
                for boundary, count in sorted(data["buckets"].items()):
                    lines.append(f'{name}_bucket{{le="{boundary}"}} {count}')
                lines.append(f'{name}_bucket{{le="+Inf"}} {data["count"]}')
                lines.append(f"{name}_sum {data['sum']}")
                lines.append(f"{name}_count {data['count']}")

        # P2-3: Surface bounded logging queue drops in Prometheus output.
        from src.app.core.logger import get_dropped_log_records

        lines.append("# TYPE r1_dropped_log_records_total counter")
        lines.append(f"r1_dropped_log_records_total {get_dropped_log_records()}")

        return "\n".join(lines) + "\n"

    def get_all_metrics(self) -> dict[str, Any]:
        from src.app.core.logger import get_dropped_log_records

        with self._lock:
            counters = dict(self._counters)
            counters["r1_dropped_log_records_total"] = float(get_dropped_log_records())
            return {
                "counters": counters,
                "gauges": dict(self._gauges),
                "labeled_counters": {
                    name: {
                        _format_prom_labels(labels): lval
                        for labels, lval in sorted(series.items())
                    }
                    for name, series in self._labeled_counters.items()
                    if series
                },
                "labeled_gauges": {
                    name: {
                        _format_prom_labels(labels): lval
                        for labels, lval in sorted(series.items())
                    }
                    for name, series in self._labeled_gauges.items()
                    if series
                },
                "histograms": {
                    name: {
                        "sum": data["sum"],
                        "count": data["count"],
                        "mean": data["sum"] / data["count"] if data["count"] > 0 else 0,
                    }
                    for name, data in self._histograms.items()
                },
            }

    def reset(self) -> None:
        with self._lock:
            for name in self._counters:
                self._counters[name] = 0
            for name in self._gauges:
                self._gauges[name] = 0
            for series in self._labeled_counters.values():
                series.clear()
            for series in self._labeled_gauges.values():
                series.clear()
            for name in self._histograms:
                self._histograms[name]["sum"] = 0
                self._histograms[name]["count"] = 0
                for boundary in self._histograms[name]["buckets"]:
                    self._histograms[name]["buckets"][boundary] = 0


# Backward-compatible class alias
R1UnifiedMetrics = ApplicationMetrics

_metrics: ApplicationMetrics | None = None


def get_metrics() -> ApplicationMetrics:
    """Return the process-wide ``ApplicationMetrics`` singleton."""
    global _metrics
    if _metrics is None:
        _metrics = ApplicationMetrics()
    return _metrics


def reset_metrics() -> None:
    """Reset all metric values (for test isolation)."""
    if _metrics is not None:
        _metrics.reset()


# Backward-compatible aliases
get_r1_metrics = get_metrics
reset_r1_metrics = reset_metrics


def record_event_idempotency(is_duplicate: bool) -> None:
    metrics = get_metrics()
    metrics.inc_counter("r1_event_idempotency_checks_total")
    if is_duplicate:
        metrics.inc_counter("r1_event_idempotency_duplicates_total")


def record_session_eviction(roundtrips: int) -> None:
    metrics = get_metrics()
    metrics.inc_counter("r1_session_evictions_total")
    metrics.observe_histogram("r1_session_eviction_roundtrips", float(roundtrips))


def record_xfetch_latency(latency_seconds: float, is_hit: bool = True) -> None:
    metrics = get_metrics()
    if is_hit:
        metrics.inc_counter("r1_xfetch_cache_hits_total")
    else:
        metrics.inc_counter("r1_xfetch_cache_misses_total")
    metrics.observe_histogram("r1_xfetch_latency_seconds", latency_seconds)


def record_rbac_cache_hit() -> None:
    get_metrics().inc_counter("r1_rbac_cache_hits_total")


def record_rbac_cache_miss() -> None:
    get_metrics().inc_counter("r1_rbac_cache_misses_total")


def update_dlq_size(size: int, max_size: int = 10000) -> None:
    metrics = get_metrics()
    metrics.set_gauge("r1_dlq_size", float(size))
    metrics.set_gauge("r1_dlq_size_pct", (size / max_size) * 100 if max_size > 0 else 0)


def record_passkey_query(latency_seconds: float) -> None:
    metrics = get_metrics()
    metrics.inc_counter("r1_passkey_queries_total")
    metrics.observe_histogram("r1_passkey_query_latency_seconds", latency_seconds)


def update_circuit_breaker_state(state: str, breaker: str = "default") -> None:
    state_map = {"closed": 0, "open": 1, "half_open": 2}
    value = state_map.get(state.lower(), 0)
    bounded = _normalize_breaker_label(breaker)
    get_metrics().set_labeled_gauge("r1_circuit_breaker_state", {"breaker": bounded}, float(value))


def record_circuit_breaker_transition(to_state: str, breaker: str = "default") -> None:
    metrics = get_metrics()
    bounded = _normalize_breaker_label(breaker)
    if to_state == "open":
        metrics.inc_labeled_counter("r1_circuit_breaker_opens_total", {"breaker": bounded})
    elif to_state == "closed":
        metrics.inc_labeled_counter("r1_circuit_breaker_closes_total", {"breaker": bounded})
    update_circuit_breaker_state(to_state, breaker=bounded)


def record_tenant_l1_publish_failed() -> None:
    get_metrics().inc_counter("r1_tenant_l1_publish_failed_total")


def record_fail_open(operation: str) -> None:
    get_metrics().inc_labeled_counter("r1_security_fail_open_total", {"operation": operation or "unknown"})


def update_db_pool_gauges(
    *,
    pool_size: int,
    checked_out: int,
    overflow: int,
    invalidated: int,
) -> None:
    """Sync SQLAlchemy pool snapshot gauges into Prometheus metrics."""
    metrics = get_metrics()
    metrics.set_gauge("db_pool_size", float(pool_size))
    metrics.set_gauge("db_pool_checked_out", float(checked_out))
    metrics.set_gauge("db_pool_overflow", float(overflow))
    metrics.set_gauge("db_pool_invalidated", float(invalidated))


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
