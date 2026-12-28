"""Pure, mypy-strict runtime timeout and SQL emission guards for Alembic migrations.

Kept separate from `src/migrations/env.py` so unit tests can import and verify
every timeout, transaction-boundary, and offline SQL branch directly without an
active Alembic `EnvironmentContext`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from sqlalchemy import text
from sqlalchemy.engine import Connection


def resolve_timeout_ms(
    x_args: Mapping[str, str],
    x_arg_name: str,
    default_ms: int,
) -> int:
    """Resolve timeout in ms from Alembic `-x <name>=<int>` or Pydantic settings."""
    raw = x_args.get(x_arg_name)
    if raw is None:
        return default_ms
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Alembic -x {x_arg_name} must be a non-negative integer, got {raw!r}") from exc
    if value < 0:
        raise ValueError(f"Alembic -x {x_arg_name} must be >= 0, got {value}")
    return value


def build_timeout_statements(lock_ms: int, stmt_ms: int) -> list[str]:
    """Return validated PostgreSQL session SET statements for non-zero timeouts."""
    if lock_ms < 0 or stmt_ms < 0:
        raise ValueError("Timeouts must be non-negative integers")
    stmts: list[str] = []
    if lock_ms > 0:
        stmts.append(f"SET lock_timeout = '{lock_ms}ms'")
    if stmt_ms > 0:
        stmts.append(f"SET statement_timeout = '{stmt_ms}ms'")
    return stmts


def apply_pg_timeouts(
    connection: Connection,
    *,
    lock_ms: int,
    stmt_ms: int,
) -> list[str]:
    """Apply session-level PostgreSQL timeouts and commit to clear SQLAlchemy 2.0 autobegin.

    Committing immediately ensures `connection.in_transaction()` is False before
    `context.configure(..., transaction_per_migration=True)` runs; otherwise
    Alembic treats the connection as externally transacted and `autocommit_block()`
    raises `AssertionError`.
    """
    if connection.dialect.name != "postgresql":
        return []
    stmts = build_timeout_statements(lock_ms, stmt_ms)
    if not stmts:
        return []
    for sql in stmts:
        connection.execute(text(sql))
    if connection.in_transaction():
        connection.commit()
    return stmts


def emit_offline_pg_timeouts(
    execute_fn: Callable[[str], None],
    *,
    lock_ms: int,
    stmt_ms: int,
) -> list[str]:
    """Emit PostgreSQL timeout SET statements at the top of offline `--sql` output."""
    stmts = build_timeout_statements(lock_ms, stmt_ms)
    for sql in stmts:
        execute_fn(sql)
    return stmts
