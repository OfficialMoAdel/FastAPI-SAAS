"""Audit logging service for tracking system actions."""

import asyncio
import csv
import io
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import UUID

import orjson
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.app.core.db.database import get_db_context
from src.app.core.db.scoped import execute_scoped, stream_scoped
from src.app.core.json_utils import json_dumps
from src.app.core.pagination import build_keyset_response, paginate_keyset, validate_offset_limit
from src.app.core.shutdown import get_shutdown_event, is_draining
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.core.utils import cache as redis_cache
from src.app.core.utils.ip_utils import sanitize_ip_for_db
from src.app.modules.audit_logs.models import AuditLog
from src.app.modules.audit_logs.schemas import AuditExportCriteria
from src.app.modules.audit_logs.trail import AuditGuarantee, audit, system_tenant_id
from src.app.shared.exceptions import ValidationError

if TYPE_CHECKING:
    pass


# A13: export ceiling lives with the service that enforces it (was in router).
EXPORT_MAX_RECORDS = 100_000
_EXPORT_COLUMNS = (
    "id", "action", "user_id", "entity_type", "entity_id", "details", "ip_address", "user_agent", "created_at",
)


_EXPORT_DRAIN_SENTINEL = object()


async def _iter_export_rows_until_draining(
    rows_iter: AsyncIterator[Any],
) -> AsyncGenerator[Any]:
    """Yield streamed DB rows until exhaustion or shutdown drain (wakes mid-fetch)."""
    shutdown_event = get_shutdown_event()

    async def _next_row() -> Any:
        return await anext(rows_iter)

    shutdown_task: asyncio.Task[bool] = asyncio.create_task(shutdown_event.wait())
    try:
        while True:
            if is_draining() or shutdown_event.is_set():
                yield _EXPORT_DRAIN_SENTINEL
                return

            next_row_task: asyncio.Task[Any] = asyncio.create_task(_next_row())
            try:
                done, _ = await asyncio.wait(
                    {next_row_task, shutdown_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not next_row_task.done():
                    next_row_task.cancel()
                    await asyncio.gather(next_row_task, return_exceptions=True)

            if shutdown_task in done and next_row_task not in done:
                yield _EXPORT_DRAIN_SENTINEL
                return

            try:
                row = next_row_task.result()
            except StopAsyncIteration:
                return

            if is_draining():
                yield _EXPORT_DRAIN_SENTINEL
                return
            yield row
    finally:
        if not shutdown_task.done():
            shutdown_task.cancel()
            await asyncio.gather(shutdown_task, return_exceptions=True)
        aclose = getattr(rows_iter, "aclose", None)
        if callable(aclose):
            await aclose()


def _export_record(log: AuditLog) -> dict[str, Any]:
    return {
        "id": str(log.id),
        "action": log.action,
        "user_id": str(log.user_id) if log.user_id is not None else None,
        "entity_type": log.entity_type,
        "entity_id": str(log.entity_id) if log.entity_id else None,
        "details": log.details,
        "ip_address": log.ip_address,
        "user_agent": log.user_agent,
        "created_at": log.created_at.isoformat() if log.created_at else None,
    }


def _csv_cell(value: str | None) -> str:
    if not value:
        return ""
    # Inspect significant text without removing whitespace from the exported cell.
    trigger = value.lstrip()[:1]
    unsafe = value[0] in ("\t", "\r") or trigger in ("=", "+", "-", "@", "|", "%")
    return f"'{value}" if unsafe else value


class AuditFilter(NamedTuple):
    """Audit-log filter value object.

    Public because ``AuditLogService.export_count`` takes one: the export-count
    endpoint composes the same filter the export path uses instead of reaching
    into a private shape of this module.

    ``entity_id`` is the one predicate the export surface does not expose; it
    defaults to ``None`` (no filter) so the export call sites did not change
    when the list readers started sharing this object.
    """

    action: str | None
    user_id: int | None
    entity_type: str | None
    start_date: datetime | None
    end_date: datetime | None
    entity_id: str | None = None


def _compose_filters(stmt, f: AuditFilter):
    """A13: single source of truth for audit-log list/export filters.

    Every reader (offset list, offset list with total, keyset list, export
    and export count) attaches its predicates here, so a filter can never
    behave differently on one surface than on another.
    """
    if f.action is not None:
        stmt = stmt.where(AuditLog.action == f.action)
    if f.user_id is not None:
        stmt = stmt.where(AuditLog.user_id == f.user_id)
    if f.entity_type is not None:
        stmt = stmt.where(AuditLog.entity_type == f.entity_type)
    if f.entity_id is not None:
        stmt = stmt.where(AuditLog.entity_id == f.entity_id)
    if f.start_date:
        stmt = stmt.where(AuditLog.created_at >= f.start_date)
    if f.end_date:
        stmt = stmt.where(AuditLog.created_at <= f.end_date)
    return stmt


logger = get_logger(__name__)

# Audit log batching configuration
AUDIT_LOG_BUFFER_KEY = "audit_log_buffer"
AUDIT_LOG_DEAD_LETTER_KEY = "audit_log_dead_letter"
AUDIT_LOG_BATCH_SIZE = 100
AUDIT_LOG_MAX_FLUSH_PER_RUN = 1000
# P2: bound the Redis buffer so a stalled flusher cannot grow it unbounded.
# LTRIM keeps the newest MAXLEN entries (tail, where buffer_audit_log appends);
# the flusher's head-side window (:414) is the opposite end, so both coexist.
AUDIT_LOG_BUFFER_MAXLEN = 10000


class AuditLogService:
    """Service for creating and querying audit logs."""

    def __init__(self, db: AsyncSession) -> None:
        """Initialize audit log service.

        Args:
            db: Database session
        """
        self.db = db

    async def list_actions(self, tenant_id) -> list[str]:
        """A13: unique action types for a tenant (was inline in router)."""
        result = await execute_scoped(
            select(AuditLog.action).distinct(),
            db=self.db,
            model=AuditLog,
            scope=ExplicitTenant(tenant_id=tenant_id, reason="audit:list_actions"),
        )
        return sorted(result.scalars().all())

    async def get_log(self, log_id: UUID, tenant_id: UUID) -> AuditLog | None:
        """Get a single audit log entry by ID scoped to tenant."""
        stmt = select(AuditLog).where(AuditLog.id == log_id)
        result = await execute_scoped(
            stmt,
            db=self.db,
            model=AuditLog,
            scope=ExplicitTenant(tenant_id=tenant_id, reason="audit:get_log"),
        )
        return result.scalar_one_or_none()
    async def export_count(self, tenant_id, f: AuditFilter) -> int:
        """A13: count of rows matching the export filter."""
        stmt = _compose_filters(select(func.count()).select_from(AuditLog), f)
        result = await execute_scoped(
            stmt,
            db=self.db,
            model=AuditLog,
            scope=ExplicitTenant(tenant_id=tenant_id, reason="audit:export_count"),
        )
        count: int = result.scalar_one()
        return int(count)

    async def stream_export(self, criteria: AuditExportCriteria, actor: int) -> AsyncGenerator[bytes]:
        """Validate and record an export before returning its lazy byte stream.

        The caller must keep the session open while consuming the stream and
        close the generator if consumption stops early. The export event records
        an accepted request, not successful download completion.

        The tenant is resolved ONCE here (request context wins; a mismatching
        criteria.tenant_id raises) and that single value scopes the count, the
        export audit event, and the streamed rows — never three independent
        resolutions. ``record_count`` is the preflight count, not a snapshot
        guarantee: concurrent writes can change the streamed rows.

        Rows that fail mid-stream serialization yield a format-appropriate
        ``_export_error`` sentinel row before the original error propagates, so
        a truncated export is always self-describing and never a silent
        success. Exports are best-effort snapshots, not transactional dumps.

        P2: a long export pins one DB connection/cursor for the whole download;
        run exports with a statement timeout and avoid concurrent exports per
        worker. The yield_per=1000 server-side cursor is intentional — it keeps
        memory bounded while preserving a consistent read.
        """
        from src.app.core.tenancy.context import get_current_tenant

        # P1: single effective tenant — criterion() lets an active context
        # silently win over an explicit argument, so resolve explicitly and
        # fail loudly on mismatch instead of scoping count/event/stream apart.
        effective_tenant = criteria.tenant_id
        ctx_tenant = get_current_tenant()
        ctx_id = ctx_tenant.tenant_id if ctx_tenant and ctx_tenant.tenant_id else None
        if ctx_id is not None:
            if ctx_id != criteria.tenant_id:
                raise ValidationError(
                    f"Export tenant mismatch: criteria {criteria.tenant_id} != context {ctx_id}",
                )
            effective_tenant = ctx_id
        filters = AuditFilter(
            action=criteria.action,
            user_id=criteria.user_id,
            entity_type=criteria.entity_type,
            entity_id=criteria.entity_id,
            start_date=criteria.start_date,
            end_date=criteria.end_date,
        )
        count = await self.export_count(effective_tenant, filters)
        if count > EXPORT_MAX_RECORDS:
            raise ValidationError(
                f"Export exceeds maximum of {EXPORT_MAX_RECORDS} records. "
                f"Found {count} records. Use date filtering to reduce the export size.",
            )

        export_log = await self.create_log(
            tenant_id=effective_tenant,
            user_id=actor,
            action="audit_logs.export",
            entity_type="audit_log",
            entity_id=None,
            details={"format": criteria.format, "record_count": count},
        )
        # F16: read the id while the session is still open (post-commit attribute
        # access issues a refresh SELECT; after the session closes it raises
        # DetachedInstanceError). The WHERE below must use this plain value.
        export_id = export_log.id
        stmt = (
            _compose_filters(select(AuditLog), filters)
            .where(AuditLog.id != export_id)
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
            .limit(EXPORT_MAX_RECORDS)
            .execution_options(yield_per=1000)
        )
        export_format = criteria.format

        def _emit_export_sentinel(
            output: io.StringIO,
            writer: Any,
            marker: dict[str, Any],
            first: bool,
        ) -> bytes:
            """Serialize a self-describing truncation/error sentinel row for CSV, JSONL, or JSON exports."""
            if export_format == "csv":
                output.seek(0)
                output.truncate(0)
                writer.writerow(["", "_export_error", "", "", "", json_dumps(marker, as_str=True), "", "", ""])
                return output.getvalue().encode("utf-8")
            if export_format == "jsonl":
                return json_dumps(marker) + b"\n"
            return (b"" if first else b",\n") + json_dumps(marker)

        async def generate() -> AsyncGenerator[bytes]:
            async with stream_scoped(
                stmt,
                db=self.db,
                model=AuditLog,
                scope=ExplicitTenant(tenant_id=effective_tenant, reason="audit:stream_export"),
            ) as result:
                output = io.StringIO()
                writer = csv.writer(output)
                if export_format == "csv":
                    writer.writerow(_EXPORT_COLUMNS)
                    yield output.getvalue().encode("utf-8")
                    output.seek(0)
                    output.truncate(0)
                elif export_format == "json":
                    yield b"[\n"
                first = True
                async for log in _iter_export_rows_until_draining(aiter(result.scalars())):
                    if log is _EXPORT_DRAIN_SENTINEL:
                        logger.warning(
                            "audit_export_interrupted_by_shutdown",
                            tenant_id=str(effective_tenant),
                            export_format=export_format,
                        )
                        marker = {"_export_error": True, "reason": "server_shutdown"}
                        yield _emit_export_sentinel(output, writer, marker, first)
                        # Deliberately return WITHOUT emitting JSON closing "\n]" so consumers
                        # never mistake a shutdown-interrupted export for a complete snapshot.
                        return
                    try:
                        record = _export_record(log)
                        if export_format == "csv":
                            record["details"] = json_dumps(log.details, as_str=True) if log.details else ""
                            writer.writerow([_csv_cell(record[column]) for column in _EXPORT_COLUMNS])
                            yield output.getvalue().encode("utf-8")
                            output.seek(0)
                            output.truncate(0)
                        elif export_format == "jsonl":
                            yield json_dumps(record) + b"\n"
                        else:
                            yield (b"" if first else b",\n") + json_dumps(record)
                    except Exception as exc:
                        # P2: a mid-stream serialization failure must never read
                        # as a clean export — emit a sentinel row describing the
                        # skipped record, then propagate so the truncation is loud.
                        logger.warning(
                            "audit_export_row_failed",
                            error_type=type(exc).__name__,
                            log_action=getattr(log, "action", None),
                        )
                        marker = {"_export_error": True}
                        yield _emit_export_sentinel(output, writer, marker, first)
                        raise
                    first = False
                if export_format == "json":
                    yield b"\n]"

        return generate()

    async def create_log(
        self,
        tenant_id: UUID,
        action: str,
        entity_type: str | None = None,
        entity_id: str | None = None,
        user_id: int | None = None,
        details: dict[str, Any] | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> AuditLog:
        """Create an audit log entry.

        Args:
            tenant_id: Tenant ID (UUID FK)
            action: Action performed (e.g., "user.created", "post.updated")
            entity_type: Type of entity affected (e.g., "user", "post")
            entity_id: ID of the affected entity
            user_id: ID of user who performed the action (integer FK)
            details: Additional context as JSON
            ip_address: IP address of the request
            user_agent: User agent string

        Returns
        -------
            Created audit log entry
        """
        log_entry = AuditLog(
            tenant_id=tenant_id,
            user_id=user_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            details=details or {},
            ip_address=sanitize_ip_for_db(ip_address),
            user_agent=user_agent,
        )

        self.db.add(log_entry)
        await self.db.commit()
        # Note: refresh() removed - caller discards return value, no server-generated fields needed

        logger.info(
            "audit_log_created",
            audit_id=str(log_entry.id),
            tenant_id=str(tenant_id),
            action=action,
            entity_type=entity_type,
        )

        return log_entry

    async def query_logs(
        self,
        tenant_id: UUID,
        user_id: int | None = None,  # FIX: Changed from UUID to int to match model
        action: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditLog]:
        """Query audit logs with filters.

        P2-5: Uses joinedload to prevent N+1 queries when accessing user relationship.

        Args:
            tenant_id: Tenant ID (required for multi-tenancy)
            user_id: Filter by user ID (int, matches user.id FK)
            action: Filter by action name
            entity_type: Filter by entity type
            entity_id: Filter by entity ID
            start_date: Filter logs after this date
            end_date: Filter logs before this date
            limit: Maximum number of results
            offset: Number of results to skip

        Returns
        -------
            List of audit log entries with eager-loaded user data
        """
        # AuditLogRead does not project nested user fields; avoid unnecessary LEFT OUTER JOIN
        validate_offset_limit(offset, limit)
        query = _compose_filters(
            select(AuditLog),
            AuditFilter(
                action=action,
                user_id=user_id,
                entity_type=entity_type,
                start_date=start_date,
                end_date=end_date,
                entity_id=entity_id,
            ),
        )

        # P2-5: tie-breaker on id so equal created_at values order deterministically
        query = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit).offset(offset)

        result = await execute_scoped(
            query,
            db=self.db,
            model=AuditLog,
            scope=ExplicitTenant(tenant_id=tenant_id, reason="audit:query_logs"),
        )
        return list(result.unique().scalars().all())

    async def query_logs_keyset(
        self,
        tenant_id: UUID,
        *,
        user_id: int | None = None,
        action: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Keyset (cursor) page of audit logs — the deep-traversal sibling.

        Constant cost per page: the ``(created_at, id)`` seek is served by
        ``idx_audit_logs_tenant_created_id`` (``tenant_id, created_at DESC,
        id DESC``), so row 500_000 costs what row 1 costs. ``query_logs`` /
        ``query_logs_with_total`` stay for page-jump UIs; this one is for
        infinite scroll and export-style iteration, and therefore returns NO
        ``total`` and NO page number (counting the remainder is the exact O(N)
        work keyset exists to avoid).

        Ordering is fixed ``created_at DESC, id DESC``; ``id`` is the UUIDv7
        tie-breaker that keeps equal timestamps deterministic. The tenant
        predicate is applied by ``execute_scoped`` (RLS-independent), and the
        filters compose onto the seek clause through the same ``AuditFilter``
        the offset reader uses.

        Args:
            tenant_id: Tenant scope for the page.
            user_id: Filter by acting user id.
            action: Filter by action name.
            entity_type: Filter by entity type.
            entity_id: Filter by entity id.
            start_date: Only rows at/after this timestamp.
            end_date: Only rows at/before this timestamp.
            cursor: Opaque ``next_cursor`` from the previous page, or None for
                the newest page.
            limit: Page size.

        Returns:
            ``{"items", "next_cursor", "has_next", "limit"}`` — ``items`` are
            ``AuditLog`` rows (the router serializes them through
            ``AuditLogRead``).

        Raises:
            ValueError: If ``cursor`` is malformed — callers surface 422.
        """
        validate_offset_limit(0, limit)
        stmt = _compose_filters(
            select(AuditLog),
            AuditFilter(
                action=action,
                user_id=user_id,
                entity_type=entity_type,
                entity_id=entity_id,
                start_date=start_date,
                end_date=end_date,
            ),
        )
        stmt, _decoded = paginate_keyset(stmt, AuditLog.created_at, AuditLog.id, cursor, limit)

        result = await execute_scoped(
            stmt,
            db=self.db,
            model=AuditLog,
            scope=ExplicitTenant(tenant_id=tenant_id, reason="audit:query_logs_keyset"),
        )
        logs = list(result.unique().scalars().all())
        return build_keyset_response(
            logs,
            limit,
            get_created_at=lambda log: log.created_at,
            get_id=lambda log: log.id,
        )

    async def query_logs_with_total(
        self,
        tenant_id: UUID,
        user_id: int | None = None,
        action: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[AuditLog], int]:
        """R1-04: fetch a page of logs and the total count in ONE query.

        ``COUNT(*) OVER ()`` is evaluated over the filtered set before
        LIMIT/OFFSET, so the page and the total come back in a single
        round-trip. This replaces the previous count_logs + query_logs pair;
        running those concurrently via asyncio.gather on one AsyncSession is
        not safe, so the window function is the correct consolidation.
        """
        validate_offset_limit(offset, limit)
        total_col = func.count().over().label("total")
        filters = AuditFilter(
            action=action,
            user_id=user_id,
            entity_type=entity_type,
            start_date=start_date,
            end_date=end_date,
            entity_id=entity_id,
        )
        query = _compose_filters(select(AuditLog, total_col), filters)

        # P2-5: tie-breaker on id so equal created_at values order deterministically
        query = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit).offset(offset)

        result = await execute_scoped(
            query,
            db=self.db,
            model=AuditLog,
            scope=ExplicitTenant(tenant_id=tenant_id, reason="audit:query_logs_with_total"),
        )
        rows: Any = result.unique().all()
        if rows:
            total = int(rows[0][1])
            logs = [row[0] for row in rows]
            return logs, total
        if offset == 0:
            return [], 0
        # Out-of-range page: window function yields no rows, so total is
        # unavailable. Fall back to a cheap COUNT so pagination metadata stays
        # truthful (total must reflect the filtered set even when the page is empty).
        count_query = _compose_filters(select(func.count()).select_from(AuditLog), filters)
        count_result = await execute_scoped(
            count_query,
            db=self.db,
            model=AuditLog,
            scope=ExplicitTenant(tenant_id=tenant_id, reason="audit:query_logs_with_total"),
        )
        return [], count_result.scalar_one()

    async def get_audit_logs_for_tenant_async(
        self,
        tenant_id: UUID,
        user_id: int | None = None,  # FIX: Changed from UUID to int to match model
        action: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditLog]:
        """Get audit logs for a specific tenant in background context."""
        async with get_db_context() as background_db:
            bg_service = AuditLogService(background_db)
            return await bg_service.query_logs(
                tenant_id=tenant_id,
                user_id=user_id,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                start_date=start_date,
                end_date=end_date,
                limit=limit,
                offset=offset,
            )


async def buffer_audit_log(log_data: dict[str, Any]) -> None:
    """Await buffer acceptance, falling back once to an independent DB commit.

    Only canonical, validated audit payloads should reach this writer. Neither
    this function nor its fallback uses or commits a caller's business session.
    """
    client = redis_cache.client
    if client is None:
        logger.warning("audit_log_redis_unavailable", action="direct_insert")
        await _direct_insert_log(log_data)
        return

    try:
        pipe = client.pipeline()
        pipe.rpush(AUDIT_LOG_BUFFER_KEY, orjson.dumps(log_data))
        pipe.ltrim(AUDIT_LOG_BUFFER_KEY, -AUDIT_LOG_BUFFER_MAXLEN, -1)
        await pipe.execute()  # type: ignore[misc]
    except RedisError as exc:
        logger.warning("audit_log_buffer_failed", error_type=type(exc).__name__, action="fallback_direct")
        await _direct_insert_log(log_data)


async def _direct_insert_log(log_data: dict[str, Any]) -> None:
    """Commit a validated audit payload in an owned session; propagate failures.

    The session is opened inside ``bypass_rls(...)``: this is a system-level
    write on behalf of a background flush, not a tenant-scoped request, and
    ``audit_logs`` is RLS-enabled and FORCEd with
    ``WITH CHECK (tenant_id = auth.current_tenant_id())``
    (migration 08_enable_rls_policies). With no tenant bound,
    ``auth.current_tenant_id()`` is NULL and the insert is rejected — so the
    fallback would drop the record it exists to preserve.

    This mirrors the sibling ``flush_audit_log_buffer`` (whose docstring
    already required the caller's bypass session) and the recovery sweeps in
    ``modules/notifications/service.py:911``.

    Failures propagate: ``audit()`` applies the recorder's BEST_EFFORT
    delivery guarantee, so a raise here is what makes the loss loud instead
    of silent.
    """
    from src.app.core.db.database import local_session
    from src.app.core.db.rls import bypass_rls

    # Use the session context directly: get_db_context logs exception tracebacks
    # that can include SQL parameters. Audit failures are logged safely at audit().
    async with local_session() as db:
        async with bypass_rls(db, reason="Audit log direct-insert fallback"):
            # F14: explicit required-field validation — a malformed payload must
            # fail as a loud ValueError here, not as a KeyError mid-construct.
            tenant_id_val = log_data.get("tenant_id")
            if tenant_id_val is None:
                raise ValueError("audit payload missing required 'tenant_id'")
            try:
                user_id = int(log_data["user_id"]) if log_data.get("user_id") is not None else None
            except (ValueError, TypeError):
                user_id = None
            action_val = log_data.get("action")
            if not action_val:
                raise ValueError("audit payload missing required 'action'")
            raw_entity_id = log_data.get("entity_id")
            raw_details = log_data.get("details")
            log_entry = AuditLog(
                tenant_id=UUID(str(tenant_id_val)),
                user_id=user_id,
                action=str(action_val),
                entity_type=log_data.get("entity_type"),
                entity_id=str(raw_entity_id) if raw_entity_id is not None else None,
                details=raw_details if raw_details is not None else {},
                ip_address=sanitize_ip_for_db(log_data.get("ip_address")),
                user_agent=log_data.get("user_agent"),
            )
            # F14 (cont.): created_at is stamped by trail.audit(), but a direct caller
            # must not KeyError — fall back to now instead of crashing REQUIRED.
            created_at_raw = log_data.get("created_at")
            log_entry.created_at = (
                datetime.fromisoformat(created_at_raw) if created_at_raw else datetime.now(UTC)
            )
            db.add(log_entry)
            await db.commit()


async def flush_audit_log_buffer(max_flush_per_run: int | None = None, db: AsyncSession | None = None) -> int:
    """Flush buffered audit logs to database in batch.

    Atomically retrieves and removes logs from Redis, then bulk inserts to DB.
    Should be called periodically by a background worker.

    Args:
        max_flush_per_run: Maximum number of logs to flush in this run.
                           If None, uses AUDIT_LOG_MAX_FLUSH_PER_RUN config.
        db: Database session to use. If None, creates a new one.
            CRITICAL: Pass the session from job_bypass_context to ensure RLS bypass.

    Returns:
        Number of logs flushed
    """
    client = redis_cache.client
    if client is None:
        return 0

    if max_flush_per_run is None:
        max_flush_per_run = AUDIT_LOG_MAX_FLUSH_PER_RUN

    # Determine how many logs to retrieve (min of batch size and max flush limit)
    flush_limit = min(AUDIT_LOG_BATCH_SIZE, max_flush_per_run)
    if flush_limit <= 0:
        return 0

    # Atomically read and trim the bounded buffer window in a single pipeline.
    async with client.pipeline() as pipe:
        pipe.lrange(AUDIT_LOG_BUFFER_KEY, 0, flush_limit - 1)
        pipe.ltrim(AUDIT_LOG_BUFFER_KEY, flush_limit, -1)
        results = await pipe.execute()
    logs_data = results[0] if results else []
    if not logs_data:
        return 0

    if not isinstance(logs_data, list):
        logs_data = [logs_data]

    # Keep raw payloads until they are inserted or accepted by quarantine.
    log_dicts = []
    valid_payloads = []
    rejected_payloads = []
    for raw_data in logs_data:
        try:
            data = orjson.loads(raw_data)
            if not isinstance(data, dict):
                raise ValueError("Audit payload must be an object")
            tenant_id_val = (
                UUID(str(data["tenant_id"]))
                if data.get("tenant_id") is not None
                else system_tenant_id(reason="audit.flush_missing_tenant_id")
            )

            user_id_val = None
            if data.get("user_id") is not None:
                try:
                    user_id_val = int(data["user_id"])
                except (ValueError, TypeError):
                    user_id_val = None

            log_dict = {
                "tenant_id": tenant_id_val,
                "action": data["action"],
                "entity_type": data.get("entity_type"),
                "entity_id": str(data["entity_id"]) if data.get("entity_id") is not None else None,
                "user_id": user_id_val,
                "details": data.get("details", {}),
                "ip_address": sanitize_ip_for_db(data.get("ip_address")),
                "user_agent": data.get("user_agent"),
            }
            if data.get("created_at"):
                log_dict["created_at"] = datetime.fromisoformat(data["created_at"])
            log_dicts.append(log_dict)
            valid_payloads.append(raw_data)
        except (ValueError, TypeError, KeyError) as exc:
            rejected_payloads.append(raw_data)
            logger.error("audit_log_parse_failed", error_type=type(exc).__name__, error=str(exc))

    if rejected_payloads:
        try:
            await client.rpush(AUDIT_LOG_DEAD_LETTER_KEY, *rejected_payloads)  # type: ignore[misc]
            # F15: bound the DLQ like the normal path bounds the buffer (:466) —
            # without this, a poison-payload flood grows the list without limit.
            await client.ltrim(AUDIT_LOG_DEAD_LETTER_KEY, -AUDIT_LOG_BUFFER_MAXLEN, -1)  # type: ignore[misc]
        except RedisError:
            # Quarantine did not accept the records: restore the entire window.
            await client.lpush(AUDIT_LOG_BUFFER_KEY, *reversed(logs_data))  # type: ignore[misc]
            raise
        logger.error("audit_logs_quarantined", count=len(rejected_payloads), key=AUDIT_LOG_DEAD_LETTER_KEY)

    if not log_dicts:
        return 0

    # Helper to perform bulk insert
    async def _perform_bulk_insert(session: AsyncSession) -> str:
        try:
            from sqlalchemy import insert

            await session.execute(insert(AuditLog).values(log_dicts))
            await session.commit()
            logger.info("audit_logs_flushed", count=len(log_dicts))
            return "ok"
        except Exception as e:
            logger.error("audit_log_flush_failed", error=str(e), count=len(log_dicts))
            try:
                await session.rollback()
            except (SQLAlchemyError, OSError, RuntimeError) as rollback_err:
                logger.error("audit_log_flush_rollback_failed", error=str(rollback_err))
            return "data_error" if _is_audit_data_error(e) else "transient_error"

    flushed_count: int | None
    if db:
        flushed_count = await _execute_flush_with_isolation(
            db, _perform_bulk_insert, log_dicts, valid_payloads, client
        )
    else:
        from src.app.core.db.database import get_db_context

        async with get_db_context() as session:
            flushed_count = await _execute_flush_with_isolation(
                session, _perform_bulk_insert, log_dicts, valid_payloads, client
            )

    if flushed_count is None:
        # Re-push failed entries back to Redis to prevent data loss
        try:
            async with client.pipeline() as repush_pipe:
                # LPUSH reverses arguments; reverse the batch to restore FIFO.
                # Never trim here: every entry has already been accepted.
                repush_pipe.lpush(AUDIT_LOG_BUFFER_KEY, *reversed(valid_payloads))
                await repush_pipe.execute()
            logger.warning(
                "audit_logs_repushed_after_failure",
                count=len(valid_payloads),
            )
        except Exception as repush_err:
            logger.critical(
                "audit_log_repush_failed_data_loss",
                error=str(repush_err),
                lost_count=len(valid_payloads),
            )
        return 0

    # Log if we hit the flush limit (compare against flush_limit, not max_flush_per_run;
    # log_entries.len can never exceed flush_limit = min(BATCH_SIZE, max_flush_per_run))
    # BUG FIX: Previously compared against max_flush_per_run, so the warning would never
    # fire when AUDIT_LOG_BATCH_SIZE < max_flush_per_run.
    if len(log_dicts) >= flush_limit:
        remaining: int = await client.llen(AUDIT_LOG_BUFFER_KEY)  # type: ignore[misc]
        logger.warning(
            "audit_log_flush_limit_reached",
            flushed=flushed_count,
            limit=max_flush_per_run,
            remaining=remaining,
        )

    return flushed_count


async def _execute_flush_with_isolation(
    session: AsyncSession,
    bulk_insert: Callable[[AsyncSession], Awaitable[str]],
    log_dicts: list[dict[str, Any]],
    valid_payloads: list[Any],
    client: Any,
) -> int | None:
    """Run bulk insert on ``session`` and fall back to savepoint isolation on deterministic data errors."""
    status = await bulk_insert(session)
    if status == "ok":
        return len(log_dicts)
    if status == "data_error":
        return await _isolate_poison_audit_rows(session, log_dicts, valid_payloads, client)
    return None


def _is_audit_data_error(exc: BaseException) -> bool:
    """Return True for deterministic DB constraint/data errors (poison rows), False for outages.

    P0-C (R0-32): ``StatementError`` is the superclass of ``DBAPIError`` (which
    includes ``InterfaceError``, ``InternalError``, ``OperationalError``, etc.).
    Treat only ``IntegrityError`` / ``DataError`` and pure non-DBAPI
    ``StatementError`` (SQLAlchemy bind/parameter errors) as deterministic
    poison-row errors so transient driver/connection failures are repushed
    intact instead of being quarantined to the DLQ.
    """
    from sqlalchemy.exc import (
        DataError,
        DBAPIError,
        IntegrityError,
        NotSupportedError,
        ProgrammingError,
        StatementError,
    )

    # Wave 2 P2-9 (R1-54): Deterministic constraint/data/schema errors quarantine
    # to DLQ; transient connection/operational/internal errors repush intact.
    if isinstance(exc, IntegrityError | DataError | ProgrammingError | NotSupportedError):
        return True
    if isinstance(exc, DBAPIError):
        return False
    return isinstance(exc, StatementError)


async def _isolate_poison_audit_rows(
    session: AsyncSession,
    log_dicts: list[dict[str, Any]],
    valid_payloads: list[Any],
    client: Any,
) -> int | None:
    """Binary-split a failed audit batch via savepoints to commit valid rows and quarantine poison rows.

    Returns the number of valid rows committed, or ``None`` if a transient DB/Redis
    outage prevented isolation (signalling the caller to repush the batch intact).
    """
    from sqlalchemy import insert

    poison_payloads: list[Any] = []
    inserted_rows = 0

    async def _insert_slice(
        rows: list[dict[str, Any]],
        raws: list[Any],
    ) -> None:
        nonlocal inserted_rows
        if not rows:
            return
        try:
            async with session.begin_nested():
                await session.execute(insert(AuditLog).values(rows))
            inserted_rows += len(rows)
            return
        except SQLAlchemyError as row_err:
            if not _is_audit_data_error(row_err):
                raise
            if len(rows) == 1:
                poison_payloads.append(raws[0])
                logger.error(
                    "audit_log_poison_row_quarantined",
                    error_type=type(row_err).__name__,
                    error=str(row_err)[:500],
                )
                return
        mid = len(rows) // 2
        await _insert_slice(rows[:mid], raws[:mid])
        await _insert_slice(rows[mid:], raws[mid:])

    try:
        await _insert_slice(log_dicts, valid_payloads)
        if inserted_rows > 0:
            await session.commit()
    except SQLAlchemyError as err:
        logger.error("audit_log_poison_isolation_aborted", error=str(err))
        # P0-C (R0-22) + Wave 2 P2-9 (R1-55): Always roll back the outer transaction,
        # guarding rollback itself so a dead connection still returns None and lets
        # the caller repush the trimmed Redis batch intact.
        try:
            await session.rollback()
        except (SQLAlchemyError, OSError, RuntimeError) as rollback_err:
            logger.error("audit_log_poison_isolation_rollback_failed", error=str(rollback_err))
        return None

    if poison_payloads:
        try:
            redis_any: Any = client
            await redis_any.rpush(AUDIT_LOG_DEAD_LETTER_KEY, *poison_payloads)
            await redis_any.ltrim(AUDIT_LOG_DEAD_LETTER_KEY, -AUDIT_LOG_BUFFER_MAXLEN, -1)
            logger.error(
                "audit_logs_poison_rows_quarantined",
                quarantined=len(poison_payloads),
                flushed=inserted_rows,
                key=AUDIT_LOG_DEAD_LETTER_KEY,
            )
        except RedisError as err:
            logger.critical(
                "audit_log_poison_dlq_write_failed",
                error=str(err),
                quarantined_lost=len(poison_payloads),
            )
    elif inserted_rows > 0:
        logger.info("audit_logs_flushed", count=inserted_rows)

    return inserted_rows


# Event handler for audit logs
async def handle_audit_log_event(data: dict[str, Any]) -> None:
    """Adapt legacy bus payloads through canonical validation and delivery.

    The adapter is best-effort; bus publication itself is not a REQUIRED audit.
    """
    await audit(
        action=data.get("action") or "unknown",
        tenant_id=data.get("tenant_id"),
        user_id=data.get("user_id"),
        entity_type=data.get("entity_type"),
        entity_id=data.get("entity_id"),
        resource_type=data.get("resource_type"),
        resource_id=data.get("resource_id"),
        details=data.get("details"),
        ip_address=data.get("ip_address"),
        user_agent=data.get("user_agent"),
        guarantee=AuditGuarantee.BEST_EFFORT,
    )


async def handle_login_issued_event(data: dict[str, Any]) -> None:
    """Adapt successful login facts without changing their tenant attribution."""
    channel = data.get("channel")
    user_id = data.get("user_id")
    if not channel or user_id is None:
        logger.warning("login_issued_event_invalid_payload", has_channel=bool(channel), has_user_id=user_id is not None)
        return

    details: dict[str, Any] = {
        "username": data.get("username"),
        "email": data.get("email"),
        "channel": channel,
        "success": True,
    }
    if data.get("provider"):
        details["provider"] = data["provider"]

    if channel == "sso":
        action = "auth.sso_login"
    elif channel == "refresh":
        action = "auth.token_refreshed"
    else:
        action = "auth.login"

    await audit(
        action=action,
        tenant_id=data.get("tenant_id"),
        user_id=user_id,
        entity_type="user",
        entity_id=user_id,
        details=details,
        ip_address=data.get("ip_address"),
        user_agent=data.get("user_agent"),
        guarantee=AuditGuarantee.BEST_EFFORT,
        use_tenant_context=False,
    )
