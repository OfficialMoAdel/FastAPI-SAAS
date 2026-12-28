# API Pagination

This guide describes the standardized pagination patterns enforced across `@fastapi` (`src/app/core/pagination.py` and `src/app/core/pagination_keyset.py`).

All `GET` list endpoints under `src/app/modules/` and `src/app/api/` are checked statically by the AST guard in `tests/unit/core/test_pagination_domain_error.py`. Raw `page`/`per_page`/`items_per_page`/`page_size` parameters or uncapped `offset`/`skip`/`limit` parameters fail CI.

---

## Architecture Overview

* **Typed query parameters (no generic `filter[...]`/`sort=...` string DSL):** Keep strongly typed FastAPI/Pydantic query parameters per endpoint so OpenAPI schemas stay accurate, unindexed sort columns cannot be injected, and composite B-Tree indexes remain usable.
* **Offset pagination (default for page-jump UIs):** Uses `Depends(get_pagination_params)` (default `20` items) or cached `Depends(pagination_dependency(default_per_page=...))` for endpoints with custom v1 defaults (`10`, `50`, `100`). Enforces `MAX_PER_PAGE` (`100`) and `MAX_OFFSET` (`100_000`) — overflowing values return `422`, never PostgreSQL `int64` `500`.
* **Keyset (cursor) pagination (sibling `/keyset` routes for high-volume append-only streams):** Uses `Depends(cursor_pagination_dependency(id_type=UUID))` with SQL row-value tuple comparison `(created_at, id) < (:c, :i)` for $O(\text{limit})$ B-Tree seeks regardless of depth.
* **Deterministic ordering:** Every paginated SQL query carries an explicit `ORDER BY` with a primary-key tie-breaker (`created_at DESC, id DESC`, or primary-key fallback via `fetch_page_with_total`).

---

## Offset Pagination (Standard List Endpoints)

Use `get_pagination_params` (default `20` per page) or `pagination_dependency(default_per_page=...)` (cached with `@lru_cache` so `app.dependency_overrides` continues to work):

```python
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from src.app.api.deps import RequestContextDep
from src.app.core.pagination import (
    PaginationParams,
    build_paginated_response,
    get_pagination_params,
    pagination_dependency,
)
from src.app.modules._base import BaseList, BaseRead

router = APIRouter(prefix="/items", tags=["items"])


class ItemRead(BaseRead):
    name: str


class ItemList(BaseList[ItemRead]):
    pass


@router.get("", response_model=ItemList)
async def list_items(
    ctx: RequestContextDep,
    is_active: bool | None = Query(default=None, description="Filter by active status"),
    pagination: Annotated[PaginationParams, Depends(get_pagination_params)],
) -> Any:
    result = await ItemService(ctx.db).list_items(
        offset=pagination.offset,
        limit=pagination.limit,
        is_active=is_active,
    )
    return build_paginated_response(
        items=result["data"],
        total=result["total_count"],
        page=pagination.page,
        per_page=pagination.per_page,
    )
```

For an endpoint that preserves a non-20 v1 default (for example `10`, `50`, or `100`), pass the cached factory:

```python
pagination: Annotated[PaginationParams, Depends(pagination_dependency(default_per_page=50))]
```

### Standard Offset Response Envelope

```json
{
  "items": [
    {
      "id": 1,
      "name": "Example",
      "created_at": "2026-12-28T12:00:00Z",
      "updated_at": null
    }
  ],
  "total": 150,
  "page": 1,
  "per_page": 20,
  "has_next": true,
  "has_previous": false
}
```

### Service Layer: Single-Round-Trip `fetch_page_with_total`

Prefer `fetch_page_with_total` (`src/app/modules/_base/service.py`) over `crud.get_multi(..., return_total_count=True)`. It fetches the page and `total_count` in **one** SQL round-trip using `COUNT(*) OVER()` (falling back to `COUNT(*)` only on out-of-range empty pages), enforces `MAX_OFFSET` via `validate_offset_limit`, and defaults to the SQLAlchemy `Table` primary key when `sort_columns` is omitted:

```python
from src.app.modules._base.service import fetch_page_with_total

result = await fetch_page_with_total(
    crud_items,
    self.db,
    offset=offset,
    limit=limit,
    sort_columns=["created_at", "id"],
    sort_orders=["desc", "desc"],
    schema_to_select=ItemRead,
    is_active=True,
)
```

For manual SQLAlchemy `select(...)` services (outside FastCRUD), call `validate_offset_limit(offset, limit)` (`src/app/core/pagination.py`) and always include a primary-key tie-breaker in `.order_by(...)`:

```python
from src.app.core.pagination import validate_offset_limit

validate_offset_limit(offset, limit)
stmt = (
    select(Notification, func.count().over().label("total"))
    .order_by(Notification.created_at.desc(), Notification.id.desc())
    .limit(limit)
    .offset(offset)
)
```

### Legacy `offset`/`skip` Endpoints

When preserving legacy `offset`/`limit` or `skip`/`limit` v1 query parameter names, always cap both bounds with the shared constants:

```python
from fastapi import Query
from src.app.core.pagination import MAX_OFFSET, MAX_PER_PAGE

limit: int = Query(100, ge=1, le=MAX_PER_PAGE, description="Page size")
offset: int = Query(0, ge=0, le=MAX_OFFSET, description="Page offset")
```

---

## Keyset (Cursor) Pagination

For high-volume append-only tables (`audit_logs`, and EXPLAIN-verified hot streams), expose a sibling `/keyset` route alongside the offset endpoint.

> **Route declaration order:** Always declare `@router.get("/keyset", ...)` **before** UUID path-parameter routes such as `/{id}`, otherwise FastAPI captures `"keyset"` as a UUID and returns `422`.

```python
from uuid import UUID

from fastapi import Depends

from src.app.core.pagination import (
    CursorPaginationParams,
    build_keyset_response,
    cursor_pagination_dependency,
    paginate_keyset,
)
from src.app.modules._base import BaseKeysetPage


class AuditLogKeysetPage(BaseKeysetPage[AuditLogRead]):
    pass


@router.get("/keyset", response_model=AuditLogKeysetPage)
async def list_audit_logs_keyset(
    ctx: RequestContextDep,
    pagination: CursorPaginationParams = Depends(cursor_pagination_dependency(id_type=UUID)),
) -> AuditLogKeysetPage:
    page = await AuditLogService(ctx.db).query_logs_keyset(
        tenant_id=ctx.tenant_id,
        cursor=pagination.cursor,
        limit=pagination.limit,
    )
    return AuditLogKeysetPage(**page)
```

Inside the service:

```python
stmt, _decoded = paginate_keyset(stmt, AuditLog.created_at, AuditLog.id, cursor, limit)
rows = list((await execute_scoped(stmt, db=self.db, model=AuditLog, scope=scope)).unique().scalars().all())
return build_keyset_response(
    rows,
    limit,
    get_created_at=lambda row: row.created_at,
    get_id=lambda row: row.id,
)
```

### Keyset Contract & Invariants

* **SQL row-value seek:** `keyset_pagination_clause` emits `(created_at, id) < (:c, :i)` for a single composite B-Tree seek on `(tenant_id, created_at DESC, id DESC)`.
* **`NOT NULL` requirement:** Both `created_at` and `id` MUST be `nullable=False`; SQL row-value comparison against `NULL` evaluates to `UNKNOWN` and silently drops rows.
* **Centralized 422 validation:** `cursor_pagination_dependency(id_type=...)` enforces `MAX_CURSOR_LENGTH` (`256`), strict URL-safe base64, ISO timestamp parsing, and `UUID` / signed `int64` coercion before the service runs — malformed or wrong-table cursors return `422`, never `500`.
* **`has_next` contract:** `paginate_keyset` fetches `limit + 1` rows in the same single index scan and `build_keyset_response` slices to `limit`, so `has_next` / `next_cursor` are exact with zero empty follow-up hop on exact-multiple final pages (and no `total` count is computed).

---

## Error Responses (`422`)

| Failure Source | Status | Envelope Shape |
| :--- | :---: | :--- |
| `Query(...)` bound violation (`page=0`, `per_page=1000`, `offset > MAX_OFFSET`, `len(cursor) > 256`) | `422` | `{"error": {"code": "VALIDATION_ERROR", "details": {"fields": [...]}, ...}}` |
| Domain guard (`PaginationParams` offset `> MAX_OFFSET`, `validate_offset_limit`, malformed/wrong-type keyset cursor) | `422` | Standard `UnprocessableRequestError` error envelope (no `details.fields`) |

---

## Related Documentation

* **[Database CRUD](../database/crud.md)** — `TenantAwareCRUD`, `execute_scoped`, and service patterns
* **[API Exceptions](exceptions.md)** — Domain exception hierarchy and central HTTP translation
* **[Pagination Hardening Spec](../../specs/pagination-hardening-and-keyset-plan.md)** — Architectural decisions, endpoint inventory, and EXPLAIN-gated index policy
