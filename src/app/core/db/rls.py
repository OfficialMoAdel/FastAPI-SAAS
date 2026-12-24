"""
RLS (Row Level Security) helper module for context management.

Provides helper functions and context managers for setting/clearing RLS session
variables in PostgreSQL connections to enforce tenant isolation at the database level.

SQLite Compatibility:
    All functions detect SQLite dialect and skip set_config calls gracefully.
    RLS is a PostgreSQL-only feature; SQLite tests run without RLS enforcement.
"""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any, TypeVar

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from src.app.core.logger import get_logger
from src.app.core.tenancy.context import get_current_tenant

logger = get_logger(__name__)

# RLS session variable names (P3.3.2: dead app.current_user_id GUC removed)
RLS_TENANT_VAR = "app.current_tenant_id"
RLS_BYPASS_VAR = "app.bypass_rls"

import re

for _var in [RLS_TENANT_VAR, RLS_BYPASS_VAR]:
    if not re.match(r"^[a-zA-Z0-9_.]+$", _var):
        raise ValueError(f"Invalid RLS variable name (potential SQLi vector): {_var}")

# Type variable for decorator
F = TypeVar("F", bound=Callable[..., Any])


class RLSAuditFailureError(RuntimeError):
    """Raised when the mandatory RLS bypass audit-log INSERT fails (Q-M9).

    Typed successor of the generic ``RuntimeError`` raised from
    :func:`bypass_rls` when the compliance audit row cannot be written —
    an attacker able to force audit failure must not gain a silent RLS
    bypass. Callers (e.g. tenant middleware) catch THIS class instead of
    string-matching ``"audit log failure" in str(e)``.
    """


def _is_sqlite(connection: Any) -> bool:
    """Check if the connection is using SQLite dialect."""
    try:
        return bool(connection.dialect.name == "sqlite")
    except Exception:
        return False


def mark_rls_dirty(connection: AsyncConnection | Connection) -> None:
    """Flag the pooled connection's record info as RLS-dirty.

    MUST be called BEFORE the GUC mutation it guards (fail-safe ordering):
    if the mutation then fails, the flag stays set and the next checkout
    re-asserts — an extra SELECT, never a stale-GUC skip.

    Accepts either an ``AsyncConnection`` (reads ``sync_connection.info``) or a
    synchronous SQLAlchemy ``Connection`` (reads ``connection.info``, as passed
    to ORM ``after_begin`` listeners).

    The flag (and the skip that reads it) only exists when the underlying info
    container is a real dict, which is exactly when ``restore_rls_context`` can
    observe it: the skip requires ``info["rls_tenant"] == <real tenant str>``,
    a comparison test doubles (MagicMock ``.info``) can never satisfy. Non-dict
    info is therefore left untouched — the checkout degrades to always-restore.

    This is the escape hatch for code OUTSIDE this module: any raw SQL
    that changes ``app.current_tenant_id`` / ``app.current_user_id`` /
    ``app.bypass_rls`` on a pooled connection must call this, or the
    checkout skip can carry that stale scope into the next request.
    """
    sync_conn = getattr(connection, "sync_connection", None)
    record_info = sync_conn.info if sync_conn is not None else getattr(connection, "info", None)
    if isinstance(record_info, dict):
        record_info["rls_dirty"] = True


def _get_session_info(session: Any) -> dict[str, Any] | None:
    """Return the session's real ``info`` dict, or ``None`` for non-dict test doubles."""
    info = getattr(session, "info", None)
    if isinstance(info, dict):
        return info
    sync_session = getattr(session, "sync_session", None)
    sync_info = getattr(sync_session, "info", None) if sync_session is not None else None
    return sync_info if isinstance(sync_info, dict) else None


def _is_connection_closed(connection: Any) -> bool:
    """Return True only when ``connection.closed`` is explicitly True (safe with MagicMock)."""
    return getattr(connection, "closed", False) is True


async def _resolve_active_connection(
    session: AsyncSession,
    initial_connection: AsyncConnection,
) -> AsyncConnection | None:
    """Resolve an open connection for RLS teardown without opening a new transaction.

    After ``commit()`` or ``rollback()`` inside ``rls_context`` / ``bypass_rls``,
    ``initial_connection`` is closed and returned to the pool (already marked
    ``rls_dirty`` so the next checkout re-asserts fail-closed):

    - If the session is no longer in a transaction (``in_transaction() is False``),
      return ``None`` so teardown never opens a fresh pooled transaction.
    - If ``initial_connection`` is still open, reuse it directly.
    - Otherwise, a subsequent query opened a new transaction on a fresh connection;
      fetch that active connection via ``await session.connection()`` so its GUCs
      are cleared before returning control to the caller.
    """
    in_txn_fn = getattr(session, "in_transaction", None)
    if callable(in_txn_fn) and in_txn_fn() is False:
        return None
    if not _is_connection_closed(initial_connection):
        return initial_connection
    return await session.connection()


def restore_session_rls_on_begin(
    session: Session,
    transaction: SessionTransaction,
    connection: Connection,
) -> None:
    """Re-apply session-scoped RLS context/bypass whenever a new transaction begins.

    P0-A (2.1): SQLAlchemy closes and returns the pooled connection on ``commit()``
    or ``rollback()``. When a later query inside the same ``bypass_rls()`` or
    ``rls_context()`` block checks out a connection, ``restore_rls_context`` resets
    ``app.bypass_rls`` to ``''`` (fail-closed) and applies only the ambient
    ContextVar tenant. This synchronous ``after_begin`` listener runs inside
    SQLAlchemy's async greenlet and re-asserts the active ``session.info`` RLS
    overrides on the new transaction's connection.
    """
    session_info = _get_session_info(session)
    if not session_info:
        return

    has_bypass = bool(session_info.get("rls_bypass"))
    tenant_id = session_info.get("rls_tenant_id")
    if not has_bypass and not tenant_id:
        return

    if _is_sqlite(connection):
        return

    # Fail-safe ordering: flag pooled connection dirty BEFORE mutating GUCs so
    # the next checkout re-asserts fail-closed instead of taking the 0-RTT skip.
    mark_rls_dirty(connection)

    if has_bypass and tenant_id:
        connection.execute(
            text(
                f"SELECT set_config('{RLS_TENANT_VAR}', :tenant_id, false), "
                f"set_config('{RLS_BYPASS_VAR}', 'true', false)"
            ),
            {"tenant_id": str(tenant_id)},
        )
    elif has_bypass:
        connection.execute(text(f"SELECT set_config('{RLS_BYPASS_VAR}', 'true', false)"))
    else:
        connection.execute(
            text(f"SELECT set_config('{RLS_TENANT_VAR}', :tenant_id, false)"),
            {"tenant_id": str(tenant_id)},
        )


def ensure_rls_session_listener() -> None:
    """Idempotently attach ``restore_session_rls_on_begin`` to ORM ``Session``."""
    if not event.contains(Session, "after_begin", restore_session_rls_on_begin):
        event.listen(Session, "after_begin", restore_session_rls_on_begin)


def restore_rls_context(dbapi_connection: Any, connection_record: Any, connection_proxy: Any) -> None:
    """Restores RLS context when a connection is acquired from the pool.

    This is necessary because PostgreSQL `set_config` with `is_local=True`
    is transaction-scoped. By hooking into the pool checkout event with an async callback,
    we can set a session-level config (`is_local=False`) that persists across all
    transactions on this connection checkout, until it is returned to the pool and checked out again.

    SECURITY: ``set_config`` runs on every checkout UNLESS the dirty-flag
    skip fires: ``connection_record.info["rls_tenant"]`` already equals this
    checkout's tenant AND ``info["rls_dirty"]`` is unset. The skip is safe
    because session-level GUCs persist on a pooled connection across
    checkouts, and every out-of-listener GUC mutation in this module
    (``set_rls_context``, ``clear_rls_context``, ``bypass_rls`` set) marks
    ``info["rls_dirty"]`` BEFORE mutating (fail-safe ordering: a failed
    mutation leaves the flag set, forcing re-assertion). A same-tenant skip
    shortcut therefore cannot carry a stale ``app.bypass_rls`` or tenant GUC
    into the next checkout. Re-asserting the tenant and clearing bypass/user
    on every non-skipped checkout is the fail-closed invariant.
    NOTE: the no-tenant branch never skips — an UNSET GUC (fresh pooled
    connection) reads as NULL while an asserted-empty GUC reads as '', and
    ``current_setting(..., true)`` NULL-vs-'' semantics differ per policy.
    Unauthenticated/no-tenant checkouts are low-volume; the tenant branch
    (every authed request) is where the skip pays.

    The skip's safety depends on every GUC mutation being flagged. The
    mutations inside this module do that (fail-safe ordering: mark BEFORE
    mutate). Code OUTSIDE this module that changes the GUCs with raw SQL
    must call :func:`mark_rls_dirty` — otherwise this skip can carry that
    stale scope into the next request on the same connection.
    """
    tenant = get_current_tenant()
    tenant_id = str(tenant.id) if tenant else None

    async def _do_restore(conn: Any) -> None:
        try:
            # We use is_local=false so the config persists for the entire connection checkout.
            # When the connection is returned to the pool and checked out by another request,
            # this event will fire again and overwrite it.
            record_info = connection_record.info if connection_record is not None else {}
            if tenant_id:
                if not record_info.get("rls_dirty") and record_info.get("rls_tenant") == tenant_id:
                    # P2 RLS dirty-flag skip: this pooled connection already
                    # asserts this tenant's GUCs (set by a previous checkout's
                    # restore) and no out-of-listener mutation happened since
                    # (set/clear/bypass all mark rls_dirty first). 0 RTT.
                    return
                await conn.execute(
                    f"SELECT set_config('{RLS_TENANT_VAR}', $1, false), "
                    f"set_config('{RLS_BYPASS_VAR}', '', false)",
                    tenant_id,
                )
                if connection_record is not None:
                    connection_record.info["rls_tenant"] = tenant_id
                    connection_record.info.pop("rls_dirty", None)
            else:
                # No tenant context at pool checkout. Reset ALL RLS vars to empty so a
                # previous connection's tenant context cannot leak into this checkout
                # (fail-closed).
                #
                # F-14 POLICY DECISION: this record is DEBUG, not WARNING.
                # The reset is the fail-closed behaviour and is unconditional;
                # the log line only reports that a tenant-less checkout
                # happened. Emitting it at WARNING made every unauthenticated
                # DB-touching route (health, login, refresh, password reset)
                # pay the full structlog processor chain -- merge_contextvars,
                # TimeStamper, UnicodeDecoder, the sampler and the per-field
                # regex SanitizingProcessor -- on the EVENT LOOP, before the
                # QueueHandler could move the I/O off it. A login burst
                # produced one such record per DB checkout, which both cost
                # CPU and buried real warnings.
                #
                # This is deliberately NOT an isomorphism claim: it changes
                # observable log output. It is a policy call, made explicitly
                # (see the report's F-14), and the SECURITY signal is
                # unchanged -- an operator who wants these records sets the
                # logger to DEBUG. The genuine security failure path below
                # still logs at CRITICAL and still raises.
                logger.debug(
                    "restore_rls_context: no tenant context at pool checkout; resetting RLS vars to empty (fail-closed)"
                )
                await conn.execute(
                    f"SELECT set_config('{RLS_TENANT_VAR}', '', false), "
                    f"set_config('{RLS_BYPASS_VAR}', '', false)"
                )
                if connection_record is not None:
                    connection_record.info.pop("rls_tenant", None)
        except Exception as e:
            # SECURITY FIX: Log heavily and raise.
            # SQLite does not support set_config and will fail here safely.
            if _is_sqlite(dbapi_connection):
                return

            logger.critical(
                "CRITICAL SECURITY FAILURE: Failed to restore RLS context in event listener",
                error=str(e),
                tenant_id=tenant_id,
                exc_info=True,
            )
            raise

    # Invoke the async function in the synchronous checkout event
    dbapi_connection.run_async(_do_restore)


async def set_rls_context(
    connection: AsyncConnection,
    tenant_id: str,
    user_id: str | None = None,
) -> None:
    """
    Set RLS context variables in the database session.

    P2-2: Optimized to use single roundtrip for all context variables.

    Args:
        connection: Database connection
        tenant_id: Tenant UUID to set as current tenant
        user_id: Optional user UUID to set as current user

    Raises:
        Exception: If setting context fails (fail-closed)
    """
    # SQLite does not support set_config - skip silently
    if _is_sqlite(connection):
        logger.debug("Skipping RLS context set (SQLite)")
        return

    # P2 RLS dirty flag (fail-safe ordering: mark BEFORE mutating, so a
    # failed set leaves the next checkout re-asserting instead of skipping).
    mark_rls_dirty(connection)

    try:
        # P3.3.2: Only app.current_tenant_id is read by RLS policies (dead
        # app.current_user_id GUC removed). ``user_id`` kwarg kept for signature compat.
        await connection.execute(
            text(f"SELECT set_config('{RLS_TENANT_VAR}', :tenant_id, false)"),
            {"tenant_id": tenant_id},
        )
        logger.debug("RLS context set", tenant_id=tenant_id)

    except Exception as e:
        logger.error(
            "Failed to set RLS context",
            tenant_id=tenant_id,
            user_id=user_id,
            error=str(e),
        )
        raise


async def clear_rls_context(connection: AsyncConnection) -> None:
    """
    Clear RLS context variables from the database session.

    P2-2: Optimized to use single roundtrip for all reset operations.

    Args:
        connection: Database connection

    Note:
        Fails closed - raises on failure to prevent cross-tenant data leakage
    """
    # SQLite does not support set_config - skip silently
    if _is_sqlite(connection):
        logger.debug("Skipping RLS context clear (SQLite)")
        return

    # P2 RLS dirty flag (fail-safe ordering: mark BEFORE mutating).
    mark_rls_dirty(connection)

    try:
        # P2-2 / P3.3.2: Single roundtrip to reset active RLS variables
        await connection.execute(
            text(f"""
                SELECT
                    set_config('{RLS_TENANT_VAR}', '', false),
                    set_config('{RLS_BYPASS_VAR}', '', false)
            """)
        )
        logger.debug("RLS context cleared")

    except Exception as e:
        # Fail closed - connection must be discarded to prevent cross-tenant data leakage
        logger.critical("CRITICAL: Failed to clear RLS context - discarding connection", error=str(e))
        raise


@asynccontextmanager
async def rls_context(
    session: AsyncSession,
    tenant_id: str,
    user_id: str | None = None,
) -> AsyncGenerator[AsyncSession]:
    """
    Context manager that sets RLS context for the duration of the block.

    Args:
        session: Database session
        tenant_id: Tenant UUID to set as current tenant
        user_id: Optional user UUID to set as current user

    Yields:
        The same session with RLS context set

    Example:
        async with rls_context(session, tenant_id="abc-123") as session:
            # All queries in this block are filtered by tenant
            posts = await session.execute(select(Post))
    """
    ensure_rls_session_listener()
    connection = await session.connection()
    session_info = _get_session_info(session)
    prev_tenant_id = session_info.get("rls_tenant_id") if session_info is not None else None
    prev_user_id = session_info.get("rls_user_id") if session_info is not None else None

    try:
        # Store in session info for restoration upon new transactions (after_begin)
        if session_info is not None:
            session_info["rls_tenant_id"] = tenant_id
            session_info["rls_user_id"] = user_id

        # Set RLS context
        await set_rls_context(connection, tenant_id, user_id)
        yield session

    except Exception:
        # Let the upstream context manager (async_get_db) handle the rollback
        # to avoid "current transaction is aborted" errors when calling RESET
        # on a failed transaction or attempting double rollbacks.
        raise

    finally:
        # Restore outer context if nested, otherwise clear stored session info
        if session_info is not None:
            if prev_tenant_id is not None:
                session_info["rls_tenant_id"] = prev_tenant_id
            else:
                session_info.pop("rls_tenant_id", None)
            if prev_user_id is not None:
                session_info["rls_user_id"] = prev_user_id
            else:
                session_info.pop("rls_user_id", None)

        # T4 FIX + P0-A (2.1): the initial connection may have been closed by an
        # in-block commit(), or the transaction may be aborted (caller raised).
        # Clear only when an active transaction/connection exists; connections
        # already returned to the pool carry rls_dirty and are reset on checkout.
        try:
            active_conn = await _resolve_active_connection(session, connection)
            if active_conn is not None:
                if prev_tenant_id is not None:
                    await set_rls_context(active_conn, str(prev_tenant_id), prev_user_id)
                elif session_info is not None and session_info.get("rls_bypass"):
                    if not _is_sqlite(active_conn):
                        mark_rls_dirty(active_conn)
                        await active_conn.execute(text(f"SELECT set_config('{RLS_TENANT_VAR}', '', false)"))
                else:
                    await clear_rls_context(active_conn)
        except Exception as clear_err:  # noqa: BLE001
            logger.error("Failed to clear RLS context during rls_context teardown", error=str(clear_err))


async def _write_bypass_audit(user_id: str | None, reason: str) -> None:
    """Write the RLS bypass audit row on a DEDICATED audit engine (P0.3 / T2).

    Uses ``get_audit_engine()`` (a tiny isolated pool without the RLS checkout
    listener) so a caller holding a main-pool connection inside ``bypass_rls``
    can never self-deadlock under pool saturation, and commits independently so
    the compliance trail survives request-scoped rollbacks.

    P0.3 FIX: ``rls_audit_log.user_id`` is ``VARCHAR(100)`` (migration
    07_observability). Previously this helper coerced digit strings to Python
    ``int``, which asyncpg rejects with ``DataError`` against a ``VARCHAR``
    column. Values are now normalized to ``str`` capped at 100 characters.
    """
    from src.app.core.db.database import get_audit_engine

    audit_user_id: str | None = None
    if user_id is not None:
        normalized = str(user_id).strip()
        if normalized:
            audit_user_id = normalized[:100]

    audit_engine = get_audit_engine()
    async with audit_engine.connect() as audit_conn:
        await audit_conn.execute(
            text("""
                INSERT INTO rls_audit_log (user_id, reason, timestamp, ip_address)
                VALUES (:user_id, :reason, NOW(), :ip_address)
            """),
            {
                "user_id": audit_user_id,
                "reason": reason,
                "ip_address": None,  # Will be populated by trigger if available
            },
        )
        await audit_conn.commit()


@asynccontextmanager
async def bypass_rls(
    session: AsyncSession,
    reason: str,
    user_id: str | None = None,
) -> AsyncGenerator[AsyncSession]:
    """
    Context manager that bypasses RLS for admin operations.

    CRITICAL: All RLS bypasses are logged to audit trail BEFORE enabling the
    bypass GUC on the connection (P0.3).

    Args:
        session: Database session
        reason: Required reason for bypassing RLS (for audit)
        user_id: Optional user ID performing the bypass

    Yields:
        The same session with RLS bypass enabled

    Example:
        async with bypass_rls(session, reason="Admin data export", user_id="admin-123"):
            # Queries can access all tenant data
            all_posts = await session.execute(select(Post))
    """
    if not reason:
        raise ValueError("Reason is required for RLS bypass (audit trail)")

    ensure_rls_session_listener()
    connection = await session.connection()

    # SQLite does not support set_config - skip bypass silently
    if _is_sqlite(connection):
        logger.debug("Skipping RLS bypass (SQLite)")
        yield session
        return

    # P2 RLS dirty flag (fail-safe ordering: mark BEFORE the bypass SET;
    # the finally-clear deliberately leaves the flag set — any bypass during
    # a checkout forces the next checkout to re-assert fail-closed).
    mark_rls_dirty(connection)

    session_info = _get_session_info(session)
    prev_user_id = session_info.get("rls_user_id") if session_info is not None else None
    depth_incremented = False
    bypass_applied = False
    try:
        # P0.3 / T2 FIX: Write the mandatory audit row on the dedicated audit
        # engine BEFORE enabling app.bypass_rls on the caller's connection.
        # If the audit write fails, the bypass GUC is never set at all.
        try:
            await _write_bypass_audit(user_id, reason)
        except Exception as audit_error:
            # SECURITY FIX: Audit log failure MUST be fatal. If an attacker can force
            # the audit log insertion to fail, they could bypass RLS silently.
            logger.error(
                "Failed to create RLS bypass audit log (FATAL)",
                user_id=user_id,
                reason=reason,
                error=str(audit_error),
            )
            # Re-raise to abort the RLS bypass (Q-M9: typed, not string-matched)
            raise RLSAuditFailureError(f"RLS bypass aborted due to audit log failure: {audit_error}") from audit_error

        # P0-A (2.1 / 11.2): Track re-entrant bypass depth in session.info so
        # nested bypass_rls blocks (e.g. update_member -> _clear_other_defaults)
        # do not strip the outer bypass on inner exit, and after_begin restores
        # app.bypass_rls across multi-commit loops.
        if session_info is not None:
            current_depth = int(session_info.get("rls_bypass_depth", 0))
            session_info["rls_bypass_depth"] = current_depth + 1
            session_info["rls_bypass"] = True
            session_info["rls_user_id"] = user_id
            depth_incremented = True
        elif hasattr(session, "info"):
            # Preserve exact dict-like write contract for MagicMock(spec=AsyncSession) test doubles.
            session.info["rls_bypass"] = True
            session.info["rls_user_id"] = user_id
        elif hasattr(session, "sync_session"):
            session.sync_session.info["rls_bypass"] = True
            session.sync_session.info["rls_user_id"] = user_id

        # Set bypass flag.
        # K4/T3 FIX: use a SESSION-level setting (is_local=false). With
        # transaction-local 'true', the first COMMIT inside a multi-batch
        # operation silently dropped app.bypass_rls and every later batch
        # failed closed. Session-level is safe: bypass_rls' finally clears it
        # when depth returns to 0, after_begin re-applies across commits, and
        # restore_rls_context resets it to '' on every pool checkout.
        await connection.execute(text(f"SELECT set_config('{RLS_BYPASS_VAR}', 'true', false)"))
        bypass_applied = True

        # Log bypass event (CRITICAL for security audit)
        logger.warning(
            "RLS bypass enabled",
            reason=reason,
            user_id=user_id,
            extra={"security_event": "rls_bypass"},
        )

        yield session

    finally:
        should_clear_guc = bypass_applied
        if session_info is not None and depth_incremented:
            remaining_depth = max(0, int(session_info.get("rls_bypass_depth", 1)) - 1)
            if remaining_depth > 0:
                session_info["rls_bypass_depth"] = remaining_depth
                if prev_user_id is not None:
                    session_info["rls_user_id"] = prev_user_id
                else:
                    session_info.pop("rls_user_id", None)
                should_clear_guc = False
            else:
                session_info.pop("rls_bypass_depth", None)
                session_info.pop("rls_bypass", None)
                # P1 (R0-02): Restore outer rls_user_id (e.g. from enclosing rls_context)
                # when returning to depth 0 instead of unconditionally discarding it.
                if prev_user_id is not None:
                    session_info["rls_user_id"] = prev_user_id
                else:
                    session_info.pop("rls_user_id", None)
        elif session_info is None:
            if hasattr(session, "info"):
                session.info.pop("rls_bypass", None)
                session.info.pop("rls_user_id", None)
            elif hasattr(session, "sync_session"):
                session.sync_session.info.pop("rls_bypass", None)
                session.sync_session.info.pop("rls_user_id", None)

        if should_clear_guc:
            try:
                active_conn = await _resolve_active_connection(session, connection)
                if active_conn is not None:
                    mark_rls_dirty(active_conn)
                    # K4/T3 FIX: clear at session level to match the session-level set.
                    await active_conn.execute(text(f"SELECT set_config('{RLS_BYPASS_VAR}', '', false)"))
                    logger.debug("RLS bypass cleared")
            except Exception as e:
                logger.warning("Failed to clear RLS bypass", error=str(e))


async def get_current_tenant_id(connection: AsyncConnection) -> str | None:
    """
    Get the current tenant ID from the session context.

    Args:
        connection: Database connection

    Returns:
        Current tenant ID or None if not set
    """
    # SQLite does not support current_setting
    if _is_sqlite(connection):
        return None
    try:
        result = await connection.execute(text("SELECT current_setting(:t_var, true)"), {"t_var": RLS_TENANT_VAR})
        tenant_id = result.scalar()
        return tenant_id if tenant_id else None
    except Exception as e:
        logger.warning("Failed to get current tenant ID", error=str(e))
        return None


async def verify_rls_enabled(connection: AsyncConnection, table_name: str) -> bool:
    """
    Verify that RLS is enabled on a table.

    Args:
        connection: Database connection
        table_name: Name of the table to check

    Returns:
        True if RLS is enabled, False otherwise
    """
    try:
        result = await connection.execute(
            text(
                """
                SELECT relrowsecurity
                FROM pg_class
                WHERE relname = :table_name
                """
            ),
            {"table_name": table_name},
        )
        row = result.fetchone()
        return bool(row[0]) if row else False
    except Exception as e:
        logger.error(
            "Failed to verify RLS status",
            table_name=table_name,
            error=str(e),
        )
        return False


async def list_rls_policies(connection: AsyncConnection, table_name: str) -> list[dict[str, Any]]:
    """
    List all RLS policies on a table.

    Args:
        connection: Database connection
        table_name: Name of the table

    Returns:
        List of policy dictionaries with name, command, and definition
    """
    try:
        result = await connection.execute(
            text(
                """
                SELECT policyname, cmd, qual, with_check
                FROM pg_policies
                WHERE tablename = :table_name
                """
            ),
            {"table_name": table_name},
        )
        policies = []
        for row in result:
            policies.append(
                {
                    "name": row[0],
                    "command": row[1],
                    "using": row[2],
                    "with_check": row[3],
                }
            )
        return policies
    except Exception as e:
        logger.error(
            "Failed to list RLS policies",
            table_name=table_name,
            error=str(e),
        )
        return []


__all__ = [
    "RLS_TENANT_VAR",
    "RLS_BYPASS_VAR",
    "RLSAuditFailureError",
    "ensure_rls_session_listener",
    "mark_rls_dirty",
    "restore_rls_context",
    "restore_session_rls_on_begin",
    "set_rls_context",
    "clear_rls_context",
    "rls_context",
    "bypass_rls",
    "get_current_tenant_id",
    "verify_rls_enabled",
    "list_rls_policies",
]
