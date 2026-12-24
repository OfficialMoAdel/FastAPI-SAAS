"""Database connection pool metrics for observability.

Tracks SQLAlchemy connection pool health:
- Active connections
- Idle connections
- Pool overflow usage
- Connection checkout/checkin events
"""

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import event

from src.app.core.logger import get_logger

logger = get_logger(__name__)


def _safe_pool_int(pool: Any, attr: str, default: int = 0) -> int:
    """Safely read an integer metric from a SQLAlchemy pool (NullPool-safe, P2-B 34.4)."""
    val = getattr(pool, attr, None)
    if callable(val):
        try:
            val = val()
        except (AttributeError, TypeError, ValueError, RuntimeError):
            return default
    return int(val) if isinstance(val, int) else default


@dataclass
class PoolMetrics:
    """Connection pool metrics snapshot."""

    pool_size: int = 0
    checked_out: int = 0
    checked_in: int = 0
    overflow: int = 0
    invalidated: int = 0

    # Event counters (since startup)
    total_checkouts: int = 0
    total_checkins: int = 0
    total_connections: int = 0
    total_invalidations: int = 0

    def get_snapshot(self) -> dict[str, int]:
        """Get a dictionary snapshot of current metrics."""
        return {
            "pool_size": self.pool_size,
            "checked_out": self.checked_out,
            "checked_in": self.checked_in,
            "overflow": self.overflow,
            "total_checkouts": self.total_checkouts,
            "total_checkins": self.total_checkins,
            "total_connections": self.total_connections,
            "total_invalidations": self.total_invalidations,
        }


# Global metrics instance
_metrics = PoolMetrics()


def get_pool_metrics() -> PoolMetrics:
    """Get current connection pool metrics."""
    return _metrics


def _sync_pool_gauges() -> None:
    from src.app.core.observability.metrics import update_db_pool_gauges

    update_db_pool_gauges(
        pool_size=_metrics.pool_size,
        checked_out=_metrics.checked_out,
        overflow=_metrics.overflow,
        invalidated=_metrics.invalidated,
    )


def setup_pool_metrics(engine: Any) -> None:
    """Setup event listeners to track pool metrics (idempotent & NullPool-safe, P2-B 34.4).

    Args:
        engine: SQLAlchemy engine instance
    """
    pool = engine.pool
    if getattr(pool, "_pool_metrics_attached", None) is True:
        return
    pool._pool_metrics_attached = True

    # Get initial pool configuration (NullPool has no size() / _max_overflow)
    _metrics.pool_size = _safe_pool_int(pool, "size")
    _sync_pool_gauges()

    @event.listens_for(pool, "checkout")
    def on_checkout(dbapi_conn: Any, connection_record: Any, connection_proxy: Any) -> None:
        """Track connection checkout from pool."""
        _metrics.total_checkouts += 1
        _metrics.checked_out = _safe_pool_int(pool, "checkedout")
        _metrics.overflow = _safe_pool_int(pool, "overflow")
        _sync_pool_gauges()

        if logger.is_enabled_for(logging.DEBUG):
            logger.debug(
                "db_connection_checkout",
                checked_out=_metrics.checked_out,
                overflow=_metrics.overflow,
            )

    @event.listens_for(pool, "checkin")
    def on_checkin(dbapi_conn: Any, connection_record: Any) -> None:
        """Track connection checkin to pool."""
        _metrics.total_checkins += 1
        _metrics.checked_in = _safe_pool_int(pool, "checkedin")
        _metrics.checked_out = _safe_pool_int(pool, "checkedout")
        _metrics.overflow = _safe_pool_int(pool, "overflow")
        _sync_pool_gauges()

        if logger.is_enabled_for(logging.DEBUG):
            logger.debug(
                "db_connection_checkin",
                checked_in=_metrics.checked_in,
                overflow=_metrics.overflow,
            )

    @event.listens_for(pool, "connect")
    def on_connect(dbapi_conn: Any, connection_record: Any) -> None:
        """Track new connection creation."""
        _metrics.total_connections += 1
        if logger.is_enabled_for(logging.DEBUG):
            logger.debug(
                "db_connection_created",
                total=_metrics.total_connections,
            )

    @event.listens_for(pool, "invalidate")
    def on_invalidate(dbapi_conn: Any, connection_record: Any, exception: Any) -> None:
        """Track connection invalidation."""
        _metrics.total_invalidations += 1
        _metrics.invalidated += 1
        _sync_pool_gauges()
        logger.warning(
            "db_connection_invalidated",
            reason=str(exception) if exception else "manual",
            total_invalidations=_metrics.total_invalidations,
        )

    logger.info(
        "pool_metrics_initialized",
        pool_size=_safe_pool_int(pool, "size"),
        max_overflow=_safe_pool_int(pool, "_max_overflow"),
    )


def log_pool_status(engine: Any) -> dict[str, int]:
    """Log and return current pool status.

    Args:
        engine: SQLAlchemy engine instance

    Returns
    -------
        Dictionary with pool status
    """
    pool = engine.pool

    # Update current pool state metrics before returning
    _metrics.pool_size = _safe_pool_int(pool, "size")
    _metrics.checked_out = _safe_pool_int(pool, "checkedout")
    _metrics.checked_in = _safe_pool_int(pool, "checkedin")
    _metrics.overflow = _safe_pool_int(pool, "overflow")

    status = _metrics.get_snapshot()

    logger.info(
        "pool_status",
        size=status["pool_size"],
        checked_out=status["checked_out"],
        checked_in=status["checked_in"],
        overflow=status["overflow"],
    )

    return status
