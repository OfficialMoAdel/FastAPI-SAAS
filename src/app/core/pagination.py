"""Pagination utilities and constants for API endpoints.

This module provides standardized pagination defaults and helper functions
to ensure consistent pagination behavior across all API endpoints.

Usage:
    from src.app.core.pagination import PaginationParams, get_pagination_params

    @router.get("/items")
    async def list_items(pagination: PaginationParams = Depends(get_pagination_params)):
        offset = (pagination.page - 1) * pagination.per_page
        ...
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any
from uuid import UUID

from fastapi import Query

from src.app.core.config import settings
from src.app.core.pagination_keyset import (
    MAX_CURSOR_LENGTH as MAX_CURSOR_LENGTH,
)
from src.app.core.pagination_keyset import (
    _cursor_id_for_column as _cursor_id_for_column,
)
from src.app.core.pagination_keyset import (
    build_keyset_response as build_keyset_response,
)
from src.app.core.pagination_keyset import (
    coerce_cursor_id as coerce_cursor_id,
)
from src.app.core.pagination_keyset import (
    decode_keyset_cursor as decode_keyset_cursor,
)
from src.app.core.pagination_keyset import (
    encode_keyset_cursor as encode_keyset_cursor,
)
from src.app.core.pagination_keyset import (
    keyset_pagination_clause as keyset_pagination_clause,
)
from src.app.core.pagination_keyset import (
    paginate_keyset as paginate_keyset,
)
from src.app.shared.exceptions import UnprocessableRequestError

# L2: Centralized pagination constants
# Default: 20 items per page (balances UX and performance)
# Max: 100 items per page (prevents excessive memory/DB load)
DEFAULT_PER_PAGE: int = settings.app.PAGINATION_DEFAULT_PER_PAGE
MAX_PER_PAGE: int = settings.app.PAGINATION_MAX_PER_PAGE


# R1-02: deep OFFSET scans are O(offset) in PostgreSQL — the DB must read and
# discard every skipped row. The previous 1_000_000 cap allowed page=50000 with
# per_page=20 (OFFSET 999980), a full-table scan per request. Cap at 100_000
# (page 1000 x per_page 100) which still covers any realistic UI pagination
# while bounding worst-case scan cost. True cursor/keyset pagination for
# unbounded traversal is tracked separately (P2/P3).
MAX_OFFSET: int = 100_000
_MAX_OFFSET: int = MAX_OFFSET


def validate_offset_limit(
    offset: int,
    limit: int | None,
    *,
    allow_none_limit: bool = False,
) -> None:
    """Enforce pagination bounds at the service/CRUD boundary.

    Raises:
        UnprocessableRequestError: If ``offset`` is negative or exceeds
            ``MAX_OFFSET``, or if ``limit`` is missing (when not allowed),
            less than 1, or exceeds ``MAX_PER_PAGE``.
    """
    if offset < 0:
        raise UnprocessableRequestError(f"Pagination offset {offset} must be non-negative")
    if offset > MAX_OFFSET:
        raise UnprocessableRequestError(f"Pagination offset {offset} exceeds {MAX_OFFSET}")
    if limit is None:
        if not allow_none_limit:
            raise UnprocessableRequestError("Pagination limit is required")
        return
    if limit < 1 or limit > MAX_PER_PAGE:
        raise UnprocessableRequestError(f"Pagination limit {limit} must be between 1 and {MAX_PER_PAGE}")


@dataclass
class PaginationParams:
    """Standard pagination parameters for API endpoints.

    Attributes:
        page: Current page number (1-indexed)
        per_page: Number of items per page
    """

    page: int = 1
    per_page: int = DEFAULT_PER_PAGE

    def __post_init__(self) -> None:
        if self.page < 1:
            self.page = 1
        if self.per_page < 1:
            self.per_page = 1
        elif self.per_page > MAX_PER_PAGE:
            self.per_page = MAX_PER_PAGE
        if self.offset > _MAX_OFFSET:
            # P1-10 follow-on: a domain exception, not fastapi.HTTPException.
            # Carries 422, so the wire status is unchanged, but an HTTP
            # response object no longer escapes from core — this guard is
            # reachable from a query-string offset, and the ARQ worker has no
            # request in scope where an HTTPException would be unhandleable.
            raise UnprocessableRequestError(
                f"Pagination offset {self.offset} exceeds {_MAX_OFFSET}"
            )

    @property
    def offset(self) -> int:
        """Calculate offset for database queries (0-indexed)."""
        return max(0, (self.page - 1) * self.per_page)

    @property
    def limit(self) -> int:
        """Alias for per_page, commonly used in DB queries."""
        return self.per_page


def get_pagination_params(
    page: int = Query(default=1, ge=1, description="Page number"),
    per_page: int = Query(
        default=min(DEFAULT_PER_PAGE, MAX_PER_PAGE),
        ge=1,
        le=MAX_PER_PAGE,
        description=f"Items per page (max {MAX_PER_PAGE})",
    ),
) -> PaginationParams:
    """FastAPI dependency for standardized pagination parameters.

    Use this dependency to ensure consistent pagination across all endpoints.

    Example:
        @router.get("/users")
        async def list_users(pagination: PaginationParams = Depends(get_pagination_params)):
            offset = pagination.offset
            limit = pagination.limit
            users = await user_service.list(offset=offset, limit=limit)
            return users

    Args:
        page: Page number (1-indexed, validated >= 1)
        per_page: Items per page (validated 1 <= per_page <= MAX_PER_PAGE)

    Returns:
        PaginationParams instance with calculated offset/limit
    """
    params = PaginationParams(page=page, per_page=per_page)
    return params


@lru_cache(maxsize=16)
def pagination_dependency(
    default_per_page: int = DEFAULT_PER_PAGE,
) -> Callable[..., PaginationParams]:
    """Return a cached FastAPI pagination dependency with a custom default page size.

    Caching preserves function identity across calls so ``app.dependency_overrides``
    can target ``pagination_dependency(default_per_page=...)`` reliably. Values
    above ``MAX_PER_PAGE`` are clamped rather than raising at import time because
    ``PAGINATION_MAX_PER_PAGE`` is runtime-configurable.
    """
    if default_per_page < 1:
        raise ValueError(f"default_per_page must be >= 1, got {default_per_page}")
    effective_default = min(default_per_page, MAX_PER_PAGE)

    def _get_pagination_params(
        page: int = Query(default=1, ge=1, description="Page number"),
        per_page: int = Query(
            default=effective_default,
            ge=1,
            le=MAX_PER_PAGE,
            description=f"Items per page (max {MAX_PER_PAGE})",
        ),
    ) -> PaginationParams:
        return PaginationParams(page=page, per_page=per_page)

    _get_pagination_params.__name__ = f"get_pagination_params_{effective_default}"
    return _get_pagination_params


@dataclass(frozen=True)
class CursorPaginationParams:
    """Validated keyset (cursor) pagination parameters for ``/keyset`` routes."""

    cursor: str | None = None
    limit: int = DEFAULT_PER_PAGE
    decoded: tuple[datetime, int | UUID | str] | None = None


@lru_cache(maxsize=32)
def cursor_pagination_dependency(
    default_limit: int = DEFAULT_PER_PAGE,
    id_type: type[int] | type[UUID] | None = None,
) -> Callable[..., CursorPaginationParams]:
    """Return a cached FastAPI dependency for keyset cursor pagination.

    Validates ``cursor`` length (``<= MAX_CURSOR_LENGTH``), strict URL-safe
    base64 framing, timestamp syntax, and (when ``id_type`` is given) target PK
    type coercion at dependency-resolution time, translating ``ValueError``
    into domain ``UnprocessableRequestError`` (422) centrally so routers do not
    repeat ``try/except ValueError`` blocks.
    """
    if default_limit < 1:
        raise ValueError(f"default_limit must be >= 1, got {default_limit}")
    effective_default = min(default_limit, MAX_PER_PAGE)

    def _get_cursor_pagination_params(
        cursor: str | None = Query(
            default=None,
            max_length=MAX_CURSOR_LENGTH,
            description="Opaque next_cursor from the previous page",
        ),
        limit: int = Query(
            default=effective_default,
            ge=1,
            le=MAX_PER_PAGE,
            description=f"Page size (max {MAX_PER_PAGE})",
        ),
    ) -> CursorPaginationParams:
        decoded: tuple[datetime, int | UUID | str] | None = None
        if cursor is not None:
            try:
                created_at, raw_id = decode_keyset_cursor(cursor)
                coerced_id: int | UUID | str = (
                    coerce_cursor_id(raw_id, id_type) if id_type is not None else raw_id
                )
                decoded = (created_at, coerced_id)
            except ValueError as e:
                raise UnprocessableRequestError(str(e)) from e
        return CursorPaginationParams(cursor=cursor, limit=limit, decoded=decoded)

    type_label = id_type.__name__.lower() if id_type is not None else "any"
    _get_cursor_pagination_params.__name__ = f"get_cursor_pagination_params_{effective_default}_{type_label}"
    return _get_cursor_pagination_params


get_cursor_pagination_params: Callable[..., CursorPaginationParams] = cursor_pagination_dependency()


def build_paginated_response(
    items: list[Any],
    total: int,
    page: int,
    per_page: int,
) -> dict[str, Any]:
    """Build a standardized paginated response dictionary.

    This utility function eliminates duplicate pagination response construction
    across multiple routers.

    Args:
        items: List of items for the current page
        total: Total number of items across all pages
        page: Current page number (1-indexed)
        per_page: Number of items per page

    Returns:
        Dictionary with items and pagination metadata

    Example:
        @router.get("/items")
        async def list_items(pagination: PaginationParams = Depends(get_pagination_params)):
            result = await service.list_items(limit=pagination.limit, offset=pagination.offset)
            return build_paginated_response(
                items=result["data"],
                total=result["total_count"],
                page=pagination.page,
                per_page=pagination.per_page,
            )
    """
    return {
        "items": items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "has_next": page * per_page < total,
        "has_previous": page > 1,
    }
