"""Tenant-aware CRUD base class for automatic tenant isolation.

This module provides a TenantAwareCRUD class that extends FastCRUD
to automatically inject tenant_id filters into all database operations,
preventing cross-tenant data leakage.

Usage:
    from src.app.core.db.tenant_crud import TenantAwareCRUD

    class CRUDUser(TenantAwareCRUD[User, UserCreate, UserUpdate, ...]):
        pass

    crud_users = CRUDUser(User)
"""

# NOTE (P2-E): the ``type: ignore`` comments in this file are deliberate —
# FastCRUD's base methods are typed against non-tenant-generic signatures;
# these overrides narrow them for tenant-aware models and mypy cannot reconcile
# the variance without them.

import uuid
from typing import Any, TypeVar, cast

from fastcrud import FastCRUD
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.resilience.db_circuit_breaker import db_circuit_guard
from src.app.core.tenancy.context import (
    TenantContextError,  # noqa: F401 — re-exported; runtime raises
    get_current_tenant,  # noqa: F401 — legacy patch target retained for compatibility
)
from src.app.core.tenancy.scope import (
    ExplicitScope,
    Unscoped,
    resolve_effective_tenant,
)

ModelType = TypeVar("ModelType")
CreateSchemaType = TypeVar("CreateSchemaType", bound=BaseModel)
UpdateSchemaType = TypeVar("UpdateSchemaType", bound=BaseModel)
UpdateSchemaInternalType = TypeVar("UpdateSchemaInternalType", bound=BaseModel)
DeleteSchemaType = TypeVar("DeleteSchemaType", bound=BaseModel)
SelectSchemaType = TypeVar("SelectSchemaType", bound=BaseModel)




class TenantAwareCRUD[
    ModelType,
    CreateSchemaType: BaseModel,
    UpdateSchemaType: BaseModel,
    UpdateSchemaInternalType: BaseModel,
    DeleteSchemaType: BaseModel,
    SelectSchemaType: BaseModel,
](
    FastCRUD[
        ModelType,
        CreateSchemaType,
        UpdateSchemaType,
        UpdateSchemaInternalType,
        DeleteSchemaType,
        SelectSchemaType,
    ],
):
    """CRUD base class that automatically filters by tenant context.

    This class wraps FastCRUD operations to automatically inject the
    current tenant_id from the request context into all queries.

    The tenant context is set by TenantMiddleware at the start of each
    request and cleared in the finally block.

    Attributes
    ----------
        model: The SQLAlchemy model class this CRUD operates on.

    Example:
        >>> from src.app.core.db.tenant_crud import TenantAwareCRUD
        >>> crud = TenantAwareCRUD(User)
        >>> # This automatically filters by current tenant
        >>> users = await crud.get_multi(db)
    """

    def __init__(
        self, *args: Any, scope: ExplicitScope | None = None, **kwargs: Any
    ) -> None:
        """Bind an optional explicit ``scope`` (see :mod:`core.tenancy.scope`).

        ``scope=None`` (default) preserves legacy behavior: every operation
        resolves the request context and fails closed without one. A bound
        scope covers workers holding a tenant (``ExplicitTenant``) or
        documented system paths (``Unscoped``) — context still wins on
        mismatch. Prefer :func:`core.db.scoped.scoped_crud` over
        constructing this directly.
        """
        self._bound_scope = scope
        super().__init__(*args, **kwargs)

    def inject_tenant_filter(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Inject tenant_id from context.

        SECURITY FIX (M-4): Always override explicit tenant_id to prevent
        callers from bypassing tenant isolation.

        B1 FIX: the NO_TENANT sentinel (set by TenantMiddleware on exempt
        paths such as /api/v1/billing/webhook) is falsy but not None. The old
        `tenant is not None` check let it through and scoped queries to
        UUID(int=0), silently matching 0 rows for reads/updates while Stripe
        received a 200. Truthiness now rejects both None and the sentinel.

        B6-LEAK FIX: consume the escape hatch UNCONDITIONALLY. Previously it
        was only popped in the no-context branch, so when tenant context WAS
        present the flag stayed in kwargs and reached FastCRUD, whose column
        introspection rejected it (ValueError: Invalid column '_allow_unscoped').
        """
        from src.app.core.logger import get_logger

        _m = getattr(self, "model", None)
        _mn = getattr(_m, "__name__", type(self).__name__) if _m else type(self).__name__

        allow_unscoped = kwargs.pop("_allow_unscoped", False) is True
        # B1/T10: caller-supplied tenant_id kwargs never survive — the
        # resolver decides the scope; a mismatch is logged, not honored.
        caller_tenant_id = kwargs.pop("tenant_id", None)

        bound = getattr(self, "_bound_scope", None)
        if bound is not None:
            scope: ExplicitScope | None = bound
        elif allow_unscoped:
            scope = Unscoped(reason=f"legacy-_allow_unscoped:{_mn}")
        else:
            scope = None
        resolved = resolve_effective_tenant(scope, model_name=_mn)

        if caller_tenant_id is not None:
            if resolved is not None:
                # str-compared: a caller holding the id as str must not warn
                # against the canonicalized context UUID. (A bound-scope
                # mismatch is additionally warned inside the resolver —
                # a duplicate line in a contradictory triple beats silence.)
                if str(caller_tenant_id) != str(resolved):
                    get_logger(__name__).warning(
                        "tenant_id_override_blocked",
                        requested=str(caller_tenant_id),
                        context=str(resolved),
                    )
            else:
                get_logger(__name__).warning(
                    "tenant_id_kwarg_ignored_without_context",
                    model=_mn,
                    requested=str(caller_tenant_id),
                )
        if resolved is None:
            return kwargs
        return {"tenant_id": resolved, **kwargs}

    def _resolve_write_tenant(self, operation: str) -> uuid.UUID:
        """Resolve the tenant for a write through the canonical scope decision.

        Reads may use the documented ``Unscoped`` escape hatch, but writes must
        never create or re-parent rows without a tenant. An explicit tenant
        scope is valid for workers; request context still wins on mismatch.
        """
        model = getattr(self, "model", None)
        model_name = getattr(model, "__name__", type(self).__name__)
        bound_scope = getattr(self, "_bound_scope", None)
        if isinstance(bound_scope, Unscoped):
            raise TenantContextError(
                f"Tenant-scoped {operation} cannot use an unscoped scope"
            )

        tenant_id = resolve_effective_tenant(bound_scope, model_name=model_name)
        if tenant_id is None:
            raise TenantContextError(
                f"Tenant-scoped {operation} executed without an active tenant context"
            )
        if isinstance(tenant_id, uuid.UUID):
            return tenant_id
        if isinstance(tenant_id, str):
            try:
                return uuid.UUID(tenant_id)
            except (ValueError, TypeError) as exc:
                raise ValueError(
                    f"Invalid tenant_id format: {tenant_id!r}. Must be a valid UUID."
                ) from exc
        raise ValueError(f"Invalid tenant_id type: {type(tenant_id).__name__}. Must be a UUID.")

    async def create(self, db: AsyncSession, object: CreateSchemaType | dict[str, Any], **kwargs: Any) -> Any:
        """Create a new record, automatically injecting tenant_id from context.

        Supports all FastCRUD keyword arguments via **kwargs (e.g., commit, schema_to_select).

        Args:
            db: The database session.
            object: The creation data.
            **kwargs: Additional FastCRUD keyword arguments.

        Returns
        -------
            The created model instance or selected schema.
        """
        tenant_id = self._resolve_write_tenant("create")

        # Inject tenant_id if not already present, or overwrite if maliciously provided
        if isinstance(object, dict):
            # Ensure we don't mutate the original dictionary
            object = dict(object)
            object["tenant_id"] = tenant_id
            # FastCRUD.create requires a Pydantic model, not a raw dict.
            # Convert the dict to the configured CreateSchemaType so the
            # documented `object: CreateSchemaType | dict` contract holds.
            create_schema = getattr(self, "create_schema", None)
            if create_schema is None:
                raise TypeError(
                    f"{type(self).__name__} received a dict for `create` but has "
                    "no `create_schema` configured. Pass a Pydantic model instead, "
                    "or set `create_schema` on the CRUD class."
                )
            object = create_schema(**object)
        elif isinstance(object, BaseModel):
            # P2-1 (2.2): Use model_copy instead of in-place attribute mutation so
            # frozen=True Pydantic schemas work and caller objects are not mutated.
            if hasattr(object, "tenant_id"):
                object = object.model_copy(update={"tenant_id": tenant_id})
            elif hasattr(self.model, "tenant_id"):
                # P0-C (39.1): Fail clearly when a Pydantic CreateSchema omits
                # tenant_id for a tenant-scoped ORM model rather than crashing
                # deep inside SQLAlchemy kw_only construction.
                raise TypeError(
                    f"{type(object).__name__} must declare 'tenant_id' for tenant-scoped "
                    f"model {self.model.__name__}"
                )

        async with db_circuit_guard():
            return await super().create(db, object, **kwargs)  # type: ignore[arg-type]

    async def get(self, db: AsyncSession, **kwargs: Any) -> dict | None:  # type: ignore[override]
        """Get a single record, filtered by tenant context.

        Args:
            db: The database session.
            **kwargs: Filter criteria for the query.

        Returns
        -------
            The record as a dict if found, None otherwise.
        """
        kwargs = self.inject_tenant_filter(kwargs)
        async with db_circuit_guard():
            return cast(dict[Any, Any] | None, await super().get(db, **kwargs))

    async def get_multi(self, db: AsyncSession, **kwargs: Any) -> dict:  # type: ignore[override]
        """Get multiple records, filtered by tenant context.

        Args:
            db: The database session.
            **kwargs: Filter and pagination criteria.

        Returns
        -------
            A dict containing the records and pagination info.
        """
        kwargs = self.inject_tenant_filter(kwargs)
        async with db_circuit_guard():
            return cast(dict[Any, Any], await super().get_multi(db, **kwargs))

    async def get_joined(self, db: AsyncSession, **kwargs: Any) -> dict | None:  # type: ignore[override]
        """Get a single record with joins, filtered by tenant context."""
        kwargs = self.inject_tenant_filter(kwargs)
        async with db_circuit_guard():
            return cast(dict[Any, Any] | None, await super().get_joined(db, **kwargs))

    async def get_multi_joined(self, db: AsyncSession, **kwargs: Any) -> dict:  # type: ignore[override]
        """Get multiple records with joins, filtered by tenant context."""
        kwargs = self.inject_tenant_filter(kwargs)
        async with db_circuit_guard():
            return cast(dict[Any, Any], await super().get_multi_joined(db, **kwargs))

    async def exists(self, db: AsyncSession, **kwargs: Any) -> bool:  # type: ignore[override]
        """Check if a record exists, filtered by tenant context.

        Args:
            db: The database session.
            **kwargs: Filter criteria for the query.

        Returns
        -------
            True if a matching record exists, False otherwise.
        """
        kwargs = self.inject_tenant_filter(kwargs)
        async with db_circuit_guard():
            return await super().exists(db, **kwargs)

    async def count(self, db: AsyncSession, **kwargs: Any) -> int:  # type: ignore[override]
        """Count records, filtered by tenant context.

        Args:
            db: The database session.
            **kwargs: Filter criteria for the query.

        Returns
        -------
            The count of matching records.
        """
        kwargs = self.inject_tenant_filter(kwargs)
        async with db_circuit_guard():
            return await super().count(db, **kwargs)

    async def update(  # type: ignore[override]
        self, db: AsyncSession, object: UpdateSchemaType | dict[str, Any], **kwargs: Any
    ) -> dict | SelectSchemaType | None:
        """Update records, filtered by tenant context.

        Tenant re-point fix (M7): payload tenant_id would re-parent row in SET.
        WHERE is tenant-scoped but payload still needs stripping/coercion.

        Returns
        -------
            FastCRUD's return value for this call, forwarded unchanged:
            ``None`` when no ``return_columns`` / ``return_as_model`` is asked
            for (the common case, and what every current caller relies on);
            otherwise the updated row as a ``dict``, or as ``SelectSchemaType``
            with ``return_as_model=True``; or ``{"data": [...]}`` under
            ``allow_multiple``.

        A filter that matches nothing is NOT reported as ``None`` —
            FastCRUD's pre-flight count raises ``NoResultFound`` (and
            ``MultipleResultsFound`` on an ambiguous non-``allow_multiple``
            match) before any write is attempted. Callers must not read
            ``None`` as "no such row": it means "no return was requested".

        History: this method used to be annotated ``-> None`` and swallow the
        base class's return. That silently dropped the row (and the
        matched-rows signal) for any caller that had opted into
        ``return_columns``/``schema_to_select``, while advertising a narrower
        type than the base it overrides — a Liskov violation that made a
        lossy call site look type-safe. The wrapper's job is tenant
        enforcement, not value suppression, so the base value is now
        forwarded verbatim. Callers written against the old ``None`` contract
        are unaffected: FastCRUD already returned ``None`` for them.
        """
        tenant_id = self._resolve_write_tenant("update")

        # M7: strip/forbid payload tenant_id rewrite
        if isinstance(object, dict) and "tenant_id" in object:
            object = {k: v for k, v in object.items() if k != "tenant_id"}
        elif isinstance(object, BaseModel) and hasattr(object, "tenant_id"):
            try:
                object = object.model_copy(update={"tenant_id": tenant_id})
            except (AttributeError, ValueError, TypeError, ValidationError) as e:
                # Fail closed — never proceed with an uncoerced payload that
                # may still carry attacker tenant_id in the SET clause.
                raise TenantContextError(f"Cannot enforce tenant on update payload: {e}") from e
        kwargs = self.inject_tenant_filter(kwargs)
        async with db_circuit_guard():
            # cast: the FastCRUD overload set resolves to Any here; the
            # signature above restates that union for callers.
            return cast(dict[Any, Any] | SelectSchemaType | None, await super().update(db, object, **kwargs))

    async def delete(self, db: AsyncSession, **kwargs: Any) -> None:  # type: ignore[override]
        """Soft delete records, filtered by tenant context.

        Args:
            db: The database session.
            **kwargs: Filter criteria for the delete.
        """
        if kwargs.pop("_allow_unscoped", False) is True:
            raise TenantContextError("Tenant-scoped delete cannot use _allow_unscoped=True")
        self._resolve_write_tenant("delete")
        kwargs = self.inject_tenant_filter(kwargs)
        async with db_circuit_guard():
            await super().delete(db, **kwargs)

    async def db_delete(self, db: AsyncSession, **kwargs: Any) -> None:  # type: ignore[override]
        """Hard delete records, filtered by tenant context.

        Args:
            db: The database session.
            **kwargs: Filter criteria for the delete.
        """
        if kwargs.pop("_allow_unscoped", False) is True:
            raise TenantContextError("Tenant-scoped db_delete cannot use _allow_unscoped=True")
        self._resolve_write_tenant("db_delete")
        kwargs = self.inject_tenant_filter(kwargs)
        async with db_circuit_guard():
            await super().db_delete(db, **kwargs)
