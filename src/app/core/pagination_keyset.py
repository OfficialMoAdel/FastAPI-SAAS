"""Pure (FastAPI-free) keyset (cursor) pagination primitives.

Kept separate from ``src/app/core/pagination.py`` so this module remains 100%
framework-free (preserving ``src/.importlinter``'s
``forbidden-core-raising-http-objects`` contract) while keeping
``core/pagination.py`` focused on FastAPI dependencies and offset parameters.

All public symbols are re-exported from ``src.app.core.pagination``.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import tuple_
from sqlalchemy.sql import ColumnElement, Select

#: Maximum accepted length (characters) for an opaque keyset cursor token.
MAX_CURSOR_LENGTH: int = 256

_INT64_MIN: int = -(1 << 63)
_INT64_MAX: int = (1 << 63) - 1
_URLSAFE_B64_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")


def encode_keyset_cursor(created_at: datetime, id: int | str | UUID) -> str:
    """Encode a ``(created_at, id)`` keyset position into an opaque cursor.

    The cursor is the URL-safe base64 of ``"<iso-created-at>|<id>"``. It is
    opaque to clients (no format contract to maintain) while staying cheap to
    decode server-side. Used with ``decode_keyset_cursor`` and
    ``keyset_pagination_clause`` for constant-cost pagination — see
    ``paginate_keyset``.
    """
    raw = f"{created_at.isoformat()}|{id}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def decode_keyset_cursor(cursor: str) -> tuple[datetime, int | str]:
    """Decode an opaque keyset cursor back to ``(created_at, id)``.

    Enforces ``len(cursor) <= MAX_CURSOR_LENGTH`` and strict URL-safe base64
    characters so malformed tokens cannot smuggle non-base64 noise through
    ``base64.urlsafe_b64decode``.

    The id comes back as an ``int`` when it is all ASCII digits and as a
    ``str`` otherwise, because the cursor is opaque and carries no type.
    UUID-id tables therefore receive a string here; ``coerce_cursor_id`` /
    ``keyset_pagination_clause`` coerces it to the target column's Python type
    before it is bound.

    Raises:
        ValueError: If the cursor exceeds ``MAX_CURSOR_LENGTH``, is not strict
            URL-safe base64, is malformed, or contains an unparsable timestamp
            — callers should surface 422.
    """
    if not cursor or len(cursor) > MAX_CURSOR_LENGTH or not _URLSAFE_B64_RE.fullmatch(cursor):
        raise ValueError(f"Malformed keyset cursor: {cursor[:32]!r}")
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        created_at_str, sep, id_str = raw.rpartition("|")
        if sep != "|" or not id_str:
            raise ValueError("Missing delimiter or empty id in keyset cursor")
        created_at = datetime.fromisoformat(created_at_str)
        if created_at.tzinfo is None:
            # Normalize naive timestamps (e.g. SQLite-backed rows) to UTC so
            # asyncpg TIMESTAMPTZ bindings never raise DataError.
            created_at = created_at.replace(tzinfo=UTC)
        # P1-C (30.3): Require ASCII digits so non-ASCII Unicode digits like "²"
        # never crash int() outside the try block.
        row_id: int | str = int(id_str) if (id_str.isascii() and id_str.isdigit()) else id_str
    except (ValueError, UnicodeDecodeError, binascii.Error) as e:
        raise ValueError(f"Malformed keyset cursor: {cursor[:32]!r}") from e
    return created_at, row_id


def coerce_cursor_id(row_id: int | str | UUID, target_type: type[Any]) -> Any:
    """Coerce a decoded cursor id to ``target_type`` with strict bounds checks.

    For ``int`` primary keys, rejects booleans and values outside signed 64-bit
    integer bounds so oversized numeric tokens surface as 422 instead of
    PostgreSQL ``asyncpg.DataError`` (500). For ``UUID`` primary keys, rejects
    non-UUID strings and integer IDs (which raise ``AttributeError`` inside
    ``uuid.UUID(<int>)``) as ``ValueError``.
    """
    if target_type is int:
        if isinstance(row_id, bool):
            raise ValueError(f"Malformed keyset cursor id: {row_id!r}")
        if isinstance(row_id, int):
            coerced_int = row_id
        elif isinstance(row_id, str):
            try:
                coerced_int = int(row_id)
            except ValueError as e:
                raise ValueError(f"Malformed keyset cursor id: {row_id!r}") from e
        else:
            raise ValueError(f"Malformed keyset cursor id: {row_id!r}")
        if coerced_int < _INT64_MIN or coerced_int > _INT64_MAX:
            raise ValueError(f"Malformed keyset cursor id: {row_id!r}")
        return coerced_int

    if target_type is UUID:
        if isinstance(row_id, UUID):
            return row_id
        if not isinstance(row_id, str):
            raise ValueError(f"Malformed keyset cursor id: {row_id!r}")
        try:
            return UUID(row_id)
        except (TypeError, ValueError, AttributeError) as e:
            raise ValueError(f"Malformed keyset cursor id: {row_id!r}") from e

    if isinstance(row_id, target_type):
        return row_id
    try:
        return target_type(row_id)
    except (TypeError, ValueError, AttributeError) as e:
        raise ValueError(f"Malformed keyset cursor id: {row_id!r}") from e


def _cursor_id_for_column(id_col: Any, row_id: int | str | UUID) -> Any:
    """Coerce a decoded cursor id to the id column's own Python type.

    The cursor is opaque, so ``decode_keyset_cursor`` cannot tell a ``UUID``
    id (``audit_logs``, ``notifications``, ``webhook_deliveries``) from an
    integer one. The COLUMN knows, so the source of truth is
    ``id_col.type.python_type`` rather than a per-call parameter: a ``PGUUID``
    column has to be bound with a ``uuid.UUID``, and binding the decoded string
    raises at execute time.

    A value that cannot be coerced means the cursor did not come from this
    table, which is a malformed-cursor error (422), not a 500.
    """
    try:
        python_type = id_col.type.python_type
    except (AttributeError, NotImplementedError):  # exotic/custom column type
        return row_id
    return coerce_cursor_id(row_id, python_type)


def keyset_pagination_clause(
    created_at_col: Any,
    id_col: Any,
    cursor: tuple[datetime, int | str | UUID],
) -> ColumnElement[bool]:
    """Build the strict-keyset WHERE clause for ``(created_at DESC, id DESC)`` paging.

    Emits a SQL row-value tuple comparison ``(created_at, id) < (:c, :i)`` so
    PostgreSQL executes a single composite B-Tree range seek on
    ``(tenant_id, created_at DESC, id DESC)`` in O(limit) instead of OFFSET's
    O(offset) scan-and-discard.

    Contract invariant:
        Both ``created_at_col`` and ``id_col`` MUST be ``NOT NULL``
        (``nullable=False``). In SQL three-valued logic, row-value comparison
        against ``NULL`` evaluates to ``UNKNOWN`` and silently omits rows.
    """
    created_at, decoded_id = cursor
    row_id = _cursor_id_for_column(id_col, decoded_id)
    return tuple_(created_at_col, id_col) < tuple_(created_at, row_id)


def build_keyset_response(
    items: list[Any],
    limit: int,
    *,
    get_created_at: Callable[[Any], datetime],
    get_id: Callable[[Any], Any],
) -> dict[str, Any]:
    """Build the response envelope for a keyset-paginated page.

    Unlike offset pages, a keyset page carries no ``total`` (counting the
    remaining set is exactly the O(N) cost keyset avoids) and no ``page``
    number. ``paginate_keyset`` fetches ``limit + 1`` rows in the same index
    scan so ``has_next`` is exact (``len(items) > limit``) and exact-multiple
    final pages never trigger an extra empty HTTP hop.
    """
    has_more = len(items) > limit
    page_items = items[:limit]
    return {
        "items": page_items,
        "next_cursor": (
            encode_keyset_cursor(get_created_at(page_items[-1]), get_id(page_items[-1]))
            if has_more and page_items
            else None
        ),
        "has_next": has_more,
        "limit": limit,
    }


def paginate_keyset(
    stmt: Select,
    created_at_col: Any,
    id_col: Any,
    cursor: str | None,
    limit: int,
) -> tuple[Select, tuple[datetime, int | str] | None]:
    """Apply keyset (cursor) pagination to a SQLAlchemy ``Select`` (P-M2).

    This is the shared helper for constant-cost pagination on high-volume
    tenant tables where OFFSET pages degrade to O(offset) scans (the audit
    trail alone reaches the 100k-row depth cap). It complements the existing
    offset machinery (``PaginationParams`` / ``get_pagination_params`` /
    ``build_paginated_response``) rather than replacing it: keyset pages
    cannot jump to an arbitrary page, so UIs that need page numbers keep
    using offset, while infinite-scroll and export-style iteration move here.

    Contract:
    - Sort order is fixed: ``created_at DESC, id DESC`` (id is the
      deterministic tie-breaker for equal timestamps, mirroring the
      audit_logs ordering at ``modules/audit_logs/service.py``).
    - Both ``created_at_col`` and ``id_col`` MUST be ``NOT NULL``.
    - ``cursor`` is an opaque base64 token from a previous page's
      ``next_cursor`` (see ``encode_keyset_cursor``); ``None`` starts at
      the newest row.
    - ``limit`` is the page size; callers should reuse ``MAX_PER_PAGE``.

    Args:
        stmt: The tenant-scoped ``Select`` to paginate (filters already
            applied — the keyset clause composes onto them).
        created_at_col: The model's non-null ``created_at`` column attribute.
        id_col: The model's non-null primary key column attribute (tie-breaker).
        cursor: Opaque cursor from the previous page, or None for page one.
        limit: Page size (rows per page).

    Returns:
        Tuple of (paginated statement, decoded cursor or None): the caller
        executes the statement and passes the resulting rows through
        ``build_keyset_response`` to produce the response envelope. The
        decoded cursor is returned for observability/logging only —
        ``build_keyset_response`` re-derives the next cursor from the page's
        last row.

    Raises:
        ValueError: If ``cursor`` is malformed (surface as 422 to clients).

    Adoption sites (each keeps its offset endpoint for page-jump UIs and gains
    a sibling ``/keyset`` endpoint as traffic and EXPLAIN benchmarks warrant):
    1. ``modules/audit_logs/service.py`` ``query_logs_keyset`` + ``GET /audit-logs/keyset`` (ADOPTED)
    2. ``modules/notifications`` list paths (EXPLAIN-gated Phase 4 target)
    3. ``modules/webhooks`` delivery list paths (EXPLAIN-gated Phase 4 target)
    """
    decoded: tuple[datetime, int | str] | None = None
    if cursor is not None:
        decoded = decode_keyset_cursor(cursor)
        stmt = stmt.where(keyset_pagination_clause(created_at_col, id_col, decoded))
    stmt = stmt.order_by(created_at_col.desc(), id_col.desc()).limit(limit + 1)
    return stmt, decoded


__all__ = [
    "MAX_CURSOR_LENGTH",
    "_cursor_id_for_column",
    "build_keyset_response",
    "coerce_cursor_id",
    "decode_keyset_cursor",
    "encode_keyset_cursor",
    "keyset_pagination_clause",
    "paginate_keyset",
]
