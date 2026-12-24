"""SQL profiling middleware for non-production environments.

This module owns the single SQLAlchemy `before/after_cursor_execute` pair and
the per-request view.

`src/app/core/db/profiler.py` used to register a SECOND pair on the same
engine, gated by the same `QUERY_PROFILER_ENABLED` flag. Both were live at
once, so enabling profiling timed every query twice, logged each slow query
twice, and ran N+1 detection twice over the same statement. That is finding
`muse 12`.

The two modules were MERGED rather than collapsed, because they answer
different questions and only one of them survives per request:

  * this module — per-request `QueryStats` via a ContextVar, plus the
    `X-Query-Count` / `X-Query-Time` / `X-Slow-Queries` headers;
  * `core/db/profiler.py` — the CROSS-REQUEST tracker, which sees a pattern
    that no single request repeats but that recurs across every request in
    this process. Per-request counts are structurally blind to that, and it
    is what a connection-pool leak looks like.

So the single listener below feeds both: its own `QueryStats` when a request
is being tracked, and `track_global_query()` always. The cross-request view
is read with `core.db.profiler.get_query_stats()`.

SCOPE LIMIT: this listener lives on the HTTP path only. The ARQ worker's
engine is built by `core/db/database.py::_create_engine`, which no longer
wires profiling, so background-task queries are NOT observed by either
consumer. Cross-request means 'across web requests in this process', not
'across the web tier and the worker'.

Features:
- Logs queries exceeding configurable threshold (default 100ms)
- Tracks query count per request
- Identifies repeated identical queries (N+1 detection)
- Provides detailed timing breakdowns
- Only active in non-production environments
"""

import threading
import time
import weakref
from collections import defaultdict
from contextvars import ContextVar
from typing import Any

from fastapi import Request
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.app.core.config import EnvironmentOption, settings
from src.app.core.db.database import async_engine
from src.app.core.db.profiler import normalize_query_for_pattern, track_global_query
from src.app.core.logger import get_logger

logger = get_logger(__name__)

# Default configuration
DEFAULT_SLOW_QUERY_THRESHOLD_MS = 100  # Log queries slower than 100ms
DEFAULT_N_PLUS_1_THRESHOLD = 3  # Warn if same query executed >3 times
# P2-7: bound per-request query detail retention. QueryStats is
# ContextVar-scoped (freed per request) and the middleware is disabled in
# production, but a pathological request could still append unbounded detail
# rows. Recording stops at the cap; total_query_count keeps counting so the
# X-Query-Count header stays truthful.
MAX_QUERIES_RECORDED = 1000


class QueryStats:
    """Container for query statistics during a request."""

    def __init__(self) -> None:
        self.queries: list[dict[str, Any]] = []
        self.total_time_ms: float = 0.0
        self.total_query_count: int = 0  # P2-7: counts every query even past the record cap
        self.query_counts: dict[str, int] = defaultdict(int)
        self.slow_queries: list[dict[str, Any]] = []

    def add_query(self, statement: str, params: dict, duration_ms: float) -> None:
        """Record a query execution."""
        # Normalize for deduplication. Two passes, deliberately:
        #
        #  * whitespace collapse — the cheap part, and what the ``normalized``
        #    detail field shows a reader;
        #  * literal collapse — ``WHERE id = 1`` and ``WHERE id = 2`` are the
        #    SAME pattern and must bucket together, or N+1 detection misses the
        #    case it exists for.
        #
        # The literal pass used to live only in ``core/db/profiler.py``, whose
        # per-request tracker had no production caller — so the live detector
        # here bucketed by whitespace alone and counted an N+1 with varying
        # values as N distinct queries. Merging the normalisation into this,
        # the LIVE path, is what lets the dead tracker be deleted without
        # losing the capability.
        normalized = normalize_query_for_pattern(statement)

        query_info = {
            "statement": statement[:500],  # Truncate very long queries
            "normalized": " ".join(statement.split())[:200],
            "params": str(params)[:200] if params else None,
            "duration_ms": round(duration_ms, 2),
        }

        # P2-7: totals always accrue; per-query detail stops at
        # MAX_QUERIES_RECORDED so a pathological request cannot grow these
        # structures unboundedly. N+1/slow-query detection degrades
        # gracefully — it operates on the recorded prefix.
        self.total_query_count += 1
        self.total_time_ms += duration_ms
        if self.total_query_count > MAX_QUERIES_RECORDED:
            return
        self.queries.append(query_info)
        self.query_counts[normalized[:200]] += 1

        # Track slow queries separately
        threshold = settings.query_profiler.QUERY_PROFILER_SLOW_THRESHOLD_MS
        if duration_ms > threshold:
            self.slow_queries.append(query_info)


_query_stats_ctx: ContextVar[QueryStats | None] = ContextVar("query_stats_ctx", default=None)
# Per-ENGINE, not per-process. A module-level bool is the wrong granularity:
# the invariant is 'one listener pair per engine', so a second engine (a
# fresh test engine, a separately-configured replica pool) must be
# instrumented too, while the SAME engine must never be instrumented
# twice. A WeakSet keys that exactly and does not keep a disposed engine
# alive.
_profiler_instrumented: "weakref.WeakSet[Engine]" = weakref.WeakSet()
_profiler_lock = threading.Lock()


def _attach_global_listeners(engine: Engine) -> None:
    """Attach the listener pair to ``engine``, at most once per engine."""
    if engine in _profiler_instrumented:
        return
    with _profiler_lock:
        if engine in _profiler_instrumented:
            return

        @event.listens_for(engine, "before_cursor_execute")
        def before_execute(conn: Connection, cursor, statement, parameters, context, executemany):
            stats = _query_stats_ctx.get()
            if stats is not None:
                conn.info["middleware_query_start_time"] = time.perf_counter()

        @event.listens_for(engine, "after_cursor_execute")
        def after_execute(conn: Connection, cursor, statement, parameters, context, executemany):
            # This is the ONLY cursor-execute listener pair in the app (muse 12).
            # It feeds two consumers from one event:
            #   1. per-request QueryStats, via the ContextVar below;
            #   2. the CROSS-REQUEST tracker in core/db/profiler.py, which sees
            #      patterns that recur across requests and background tasks and
            #      that no single request's counts can detect.
            # The second one runs whether or not this request has a QueryStats,
            # because the interesting cases are exactly the ones where one
            # request looks fine.
            track_global_query(str(statement))

            stats = _query_stats_ctx.get()
            if stats is not None:
                start_time = conn.info.get("middleware_query_start_time")
                if start_time:
                    duration_ms = (time.perf_counter() - start_time) * 1000
                    if isinstance(parameters, dict):
                        safe_params = parameters
                    elif parameters:
                        safe_params = {"positional": list(parameters)}
                    else:
                        safe_params = {}
                    stats.add_query(
                        statement=str(statement),
                        params=safe_params,
                        duration_ms=duration_ms,
                    )

        _profiler_instrumented.add(engine)


class QueryProfilerMiddleware:
    """Middleware to profile SQL queries during request processing."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._engine: Engine | None = None

    def _profiler_active(self) -> bool:
        """Re-evaluated per request (P2): the flag is opt-in and
        live-tunable — the app singleton constructs this middleware once at
        import time, so the constructor snapshot must not pin the decision.
        Production always disables it regardless of the flag.
        """
        if settings.env.ENVIRONMENT == EnvironmentOption.PRODUCTION:
            return False
        return bool(settings.query_profiler.QUERY_PROFILER_ENABLED)

    def _get_engine(self) -> Engine | None:
        if self._engine is None:
            try:
                self._engine = async_engine.sync_engine
                if self._engine:
                    _attach_global_listeners(self._engine)
            except AttributeError:
                logger.debug("Could not access sync engine for query profiling")
                return None
        return self._engine

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._profiler_active():
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        engine = self._get_engine()
        if not engine:
            # Inject headers via send wrapper
            async def send_with_headers(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", []))
                    headers.append((b"x-query-count", b"0"))
                    headers.append((b"x-query-time", b"0"))
                    message["headers"] = headers
                await send(message)
            await self.app(scope, receive, send_with_headers)
            return

        stats = QueryStats()
        token = _query_stats_ctx.set(stats)
        start_time = time.perf_counter()

        try:
            # Inject profiling headers via send wrapper
            async def send_with_profiling(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", []))
                    headers.append((b"x-query-count", str(stats.total_query_count).encode()))
                    headers.append((b"x-query-time", str(round(stats.total_time_ms, 3)).encode()))
                    if stats.slow_queries:
                        headers.append((b"x-slow-queries", str(len(stats.slow_queries)).encode()))
                    message["headers"] = headers
                await send(message)

            await self.app(scope, receive, send_with_profiling)
        finally:
            total_time_ms = (time.perf_counter() - start_time) * 1000
            self._log_results(request, stats, total_time_ms)
            _query_stats_ctx.reset(token)

    def _log_results(self, request: Request, stats: QueryStats, total_time_ms: float) -> None:
        """Log query profiling results."""
        path = request.url.path
        method = request.method
        query_count = stats.total_query_count

        # P2-B (34.4): Skip logging for all health, readiness, and metrics endpoints
        # (including /api/v1/health, /api/v1/ready, /api/health, /api/metrics).
        from src.app.core.middleware_exempt import is_path_exempt

        if is_path_exempt(path, additional=frozenset({"/metrics", "/api/metrics", "/api/health"})):
            return

        if query_count == 0:
            return

        # Build log message
        log_parts = [
            f"method={method}",
            f"path={path}",
            f"queries={query_count}",
            f"query_time_ms={round(stats.total_time_ms, 2)}",
            f"total_time_ms={round(total_time_ms, 2)}",
        ]

        # Add database overhead percentage
        if total_time_ms > 0:
            db_percent = round((stats.total_time_ms / total_time_ms) * 100, 1)
            log_parts.append(f"db_time_pct={db_percent}%")

        # Detect N+1 issues
        n_plus_1_threshold = settings.query_profiler.QUERY_PROFILER_N_PLUS_1_THRESHOLD
        n_plus_1_queries = [(query, count) for query, count in stats.query_counts.items() if count > n_plus_1_threshold]

        if n_plus_1_queries:
            log_parts.append(f"n_plus_1_detected={len(n_plus_1_queries)}")

        # Log slow queries
        if stats.slow_queries:
            slow_count = len(stats.slow_queries)
            log_parts.append(f"slow_queries={slow_count}")

            # Log details of first few slow queries
            is_local = settings.env.ENVIRONMENT == EnvironmentOption.LOCAL
            for i, sq in enumerate(stats.slow_queries[:3], 1):
                # P2-B (34.4): Never log raw SQL params outside local dev so PII/secrets
                # bound to slow queries cannot leak into staging/production logs.
                detail = f"{sq['statement'][:80]}..."
                if sq.get("params"):
                    if is_local:
                        detail = f"{detail} params={sq['params']}"
                    else:
                        detail = f"{detail} params=<redacted>"
                log_parts.append(f"slow_{i}={sq['duration_ms']}ms: {detail}")

        # Determine log level based on severity
        if stats.slow_queries or n_plus_1_queries:
            logger.warning(" | ".join(log_parts))
        elif query_count > 20:  # Warn about chatty endpoints
            logger.warning(" | ".join(log_parts))
        else:
            logger.info(" | ".join(log_parts))

        # Detailed debug log for N+1 issues
        if n_plus_1_queries and settings.query_profiler.QUERY_PROFILER_DETAILED_LOGS:
            for query, count in sorted(n_plus_1_queries, key=lambda x: -x[1])[:3]:
                logger.warning("Potential N+1", count=count, query_snippet=query[:80])
