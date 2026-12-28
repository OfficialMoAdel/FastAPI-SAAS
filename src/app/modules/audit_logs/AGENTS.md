# Audit Logs Module - Agent Guidance

## Package identity

Immutable audit logging system for tracking all system actions with tenant isolation. Stores action history for compliance, security monitoring, and debugging. Uses PostgreSQL with JSONB for flexible details storage.

## Module structure

```
src/app/modules/audit_logs/
├── __init__.py           # Module exports (audit, AuditGuarantee, SYSTEM_TENANT_ID, AuditLogService)
├── trail.py              # Canonical typed audit() interface with auto-tenant & sanitizer
├── router.py             # FastAPI routes for log queries
├── service.py            # AuditLogService for querying + the single delivery writer (buffer_audit_log)
├── models.py             # AuditLog model (immutable)
└── schemas.py            # Pydantic schemas (AuditLogEventData, etc.)
```

## Immutable audit log

Audit logs are immutable — no UPDATE or DELETE:

```python
class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        insert_default=uuid7,
        server_default=text("gen_random_uuid()"),
        init=False,
    )
```

## Create audit log entry

Use `await audit(...)` from the module facade for feature audit events. It owns validation, attribution, sanitization, and delivery policy. `AuditLogService.create_log()` remains a low-level direct-write API used internally by exports:

```python
from src.app.modules.audit_logs import audit

await audit(
    action="user.created",
    entity_type="user",
    entity_id=user.id,
    details={"username": user.username},
)
```

## Log query with filters

Go through the service, which composes filters through the one `AuditFilter` + `_compose_filters` pair:

```python
logs, total = await AuditLogService(ctx.db).query_logs_with_total(
    tenant_id=ctx.tenant_id, user_id=user_id, action=action,
    entity_type=entity_type, entity_id=entity_id, start_date=start_date, end_date=end_date,
    limit=pagination.limit, offset=pagination.offset,
)
```

## Keyset pagination

`GET /api/v1/audit-logs/keyset` is the sibling of `GET /api/v1/audit-logs`: same filters, same fixed order (`created_at DESC, id DESC`), but each page costs one index seek instead of OFFSET's scan-and-discard.

```python
page = await AuditLogService(ctx.db).query_logs_keyset(
    tenant_id=ctx.tenant_id, action=action, entity_id=entity_id, cursor=pagination.cursor, limit=pagination.limit,
)
```

- Uses `Depends(cursor_pagination_dependency(id_type=UUID))` (`src/app/core/pagination.py`) for centralized `MAX_CURSOR_LENGTH` (`256`), strict base64, and `UUID` coercion into `422` (no router `try/except ValueError` boilerplate).
- Response schema is `AuditLogKeysetPage(BaseKeysetPage[AuditLogRead])`: no `total`, no page number — counting the remainder is the O(N) work keyset exists to avoid.
- `next_cursor` iff the page was full (`len(items) == limit`). A short page is the end of the listing.
- The seek is STRICT row-value tuple comparison (`(created_at, id) < (:c, :i)` via `src/app/core/pagination_keyset.py::keyset_pagination_clause`; both columns are `NOT NULL`).
- `id` is the UUIDv7 tie-breaker, so equal timestamps page deterministically.
- `entity_id` filter parity is exposed consistently across `GET /api/v1/audit-logs`, `GET /api/v1/audit-logs/keyset`, `GET /api/v1/audit-logs/export/count`, and `GET /api/v1/audit-logs/export` (`AuditExportCriteria` → `AuditFilter`).
- Served by `idx_audit_logs_tenant_created_id` (`tenant_id, created_at DESC, id DESC`).

## Stream audit exports

Use `await AuditLogService(db).stream_export(criteria, actor=user_id)` to obtain an async byte generator. The service owns counting, the 100,000-record limit, SQL ordering, cursor lifetime, projection, CSV/JSON/JSONL encoding, and export auditing. It rejects oversized exports before returning the generator.

Keep the database session open until consumption finishes. Stream failures propagate rather than returning a successful empty export. During graceful shutdown (`src/app/core/shutdown.py::is_draining()`), `GET /api/v1/audit-logs/export` rejects new requests pre-flight with `503` + `Retry-After: 5` before counting or inserting an `audit_logs.export` row; active `stream_export()` runs emit the format-appropriate `{"_export_error": true, "reason": "server_shutdown"}` sentinel (omitting the closing JSON `]`) and return cleanly so consumers never mistake a shutdown-interrupted stream for a complete snapshot.

```bash
uv run pytest tests/unit/modules/audit_logs/ tests/integration/modules/audit_logs/ tests/contract/test_audit_isolation.py
```

## Async audit delivery

The canonical `audit()` call awaits buffer acceptance or its database fallback. It does not publish to the event bus. Legacy event handlers adapt old publishers through the same seam using best-effort delivery.

## Delivery policy (AuditGuarantee)

Route feature audit writes through `await audit()` — it validates, sanitizes, stamps `created_at`, and delivers through one writer:

```python
from src.app.modules.audit_logs import AuditGuarantee, audit

await audit(
    action="user.created",
    entity_type="user",
    entity_id=user.id,
    details={"username": user.username},
    guarantee=AuditGuarantee.REQUIRED,
)
```

Delivery pipeline:
1. `trail.audit()` — tenant resolution, `LogSanitizer` sanitization, `AuditLogEventData` validation, `created_at` stamping.
2. `service.buffer_audit_log(payload)` — the ONE writer: Redis RPUSH+LTRIM (`audit_log_buffer`, newest MAXLEN=10000 kept) → on Redis failure, ONE fallback `_direct_insert_log(payload)` with its own `local_session()` that commits and propagates failures.

Guarantees:
- `AuditGuarantee.REQUIRED` — writer errors propagate to the caller (buffer acceptance or independent DB fallback commit; not crash-proof or transactional with business writes).
- `AuditGuarantee.BEST_EFFORT` — writer errors are logged and swallowed; cancellation still propagates.
- `guarantee=None` (default) — maps from `settings.auth.AUDIT_LOG_FAILURE_MODE`: `fail_closed` → REQUIRED, `fail_open` → BEST_EFFORT.

`REQUIRED` means the writer's buffer acceptance succeeded — not crash-proof persistence, and not atomicity with the caller's business writes. Design callers so a lost trail is a loud, countable event, never a silent gap.

Callers provide business facts only — no per-caller try/except, no fire-and-forget task machinery, no `priority=` parameter. The fire-and-forget event bus is off the canonical path. Legacy handlers remain as thin adapters calling `audit(..., guarantee=BEST_EFFORT)`.

Do not publish raw `event_bus.publish("audit.log", {...})` dicts, call `buffer_audit_log`/`_direct_insert_log` directly from feature code, or wrap `audit()` in caller-side swallow/re-raise logic — the failure policy lives once, at the seam.

## Touch points / key files

- Service: `src/app/modules/audit_logs/service.py` — `AuditLogService` and delivery writer
- Seam: `src/app/modules/audit_logs/trail.py` — `audit()` and `AuditGuarantee`
- Model: `src/app/modules/audit_logs/models.py` — immutable `AuditLog` model
- Router: `src/app/modules/audit_logs/router.py` — query endpoints at `/api/v1/audit-logs`

## Common gotchas

- Never update or delete audit logs
- Use the canonical `audit()` interface for typed, non-blocking audit logging — do not hand-build raw `event_bus.publish("audit.log", {...})` dicts
- Always filter by `tenant_id`
- Use dot-notation for actions (e.g., `user.created`, `post.updated`)
- Store relevant context in details JSONB
- Column widths are enforced by the column, not by the ORM — `user_agent` is `Text` in the model (no cap) but `String(500)` in migration; a long User-Agent can be rejected by the database with a 500. Fixed by widening the column to `sa.Text()`.

## Pre-PR checks

```bash
uv run pytest tests/test_audit.py -v
uv run mypy src/app/modules/audit_logs/
uv run ruff check src/app/modules/audit_logs/
uv run pytest tests/test_audit_decorator.py -v
```
