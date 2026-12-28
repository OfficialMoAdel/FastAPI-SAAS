import asyncio
import sys
from logging.config import fileConfig
from typing import Any

import structlog
from alembic import context
from alembic.operations import ops
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

if context.is_offline_mode() and not structlog.is_configured():
    # Route import-time circuit-breaker / cache-warmer logs to stderr so `--sql`
    # stdout remains 100% valid PostgreSQL DDL/DML without clobbering callers
    # that already ran setup_logging().
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))

# Canonical model registry (A-M6): one import wires every model into
# Base.metadata for autogenerate — no per-module discovery loop.
import src.app.models  # noqa: F401
from src.app.core.config import settings
from src.app.core.db.database import Base
from src.app.core.db.token_blacklist import TokenBlacklist  # noqa: F401
from src.migrations.runtime_guards import (
    apply_pg_timeouts,
    emit_offline_pg_timeouts,
    resolve_timeout_ms,
)

# Debug: Print registered tables
# print("Registered tables:", Base.metadata.tables.keys())


def _build_database_url() -> str:
    """Build the URL-encoded async PostgreSQL DSN from grouped settings (P0-A 37.1)."""
    return f"{settings.postgres.POSTGRES_ASYNC_PREFIX}{settings.postgres.POSTGRES_URI}"


# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Escape '%' as '%%' for ConfigParser interpolation safety while online/offline
# runners pass _build_database_url() directly to SQLAlchemy / Alembic context.
config.set_main_option("sqlalchemy.url", _build_database_url().replace("%", "%%"))


if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

# PostgreSQL-specific indexes (functional lower(), GIN, partial WHERE, and
# DESC-ordered keyset composites) whose authoritative DDL lives in the
# migrations (01–08) and cannot be round-tripped identically by Alembic's
# default reflection comparator.
_PG_MANAGED_INDEXES: frozenset[str] = frozenset(
    {
        "idx_ai_chat_sessions_tenant_user_created",
        "idx_audit_details_gin",
        "idx_audit_logs_tenant_created_id",
        "idx_delivery_tenant_status_created",
        "idx_files_tenant_created",
        "idx_notifications_tenant_created_id",
        "idx_notifications_tenant_user_created",
        "idx_outbox_events_dead_lettered_created",
        "idx_user_preferences_preferences_gin",
        "idx_user_preferences_quiet_hours",
        "idx_user_tenant_active",
        "idx_users_lower_username",
        "idx_users_tenant_lower_email",
        "idx_webhook_deliveries_tenant_recent",
        "idx_webhook_delivery_created",
        "ix_rls_audit_log_timestamp",
        "ix_rls_audit_log_user_id",
        "ix_webhook_events_abandoned",
        "uq_billing_records_stripe_invoice",
        "uq_billing_records_stripe_refund",
        "uq_tenant_invitations_pending_tenant_email",
        "uq_tenant_memberships_user_default",
        "uq_tenants_lower_slug",
        "uq_user_email_tenant",
        "uq_user_username_tenant",
    }
)


def _include_object(
    obj: Any,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: Any,
) -> bool:
    if type_ == "index" and name in _PG_MANAGED_INDEXES:
        return False
    return True


def _is_comment_only_op(op_item: Any) -> bool:
    if isinstance(op_item, (ops.CreateTableCommentOp, ops.DropTableCommentOp)):
        return True
    if isinstance(op_item, ops.AlterColumnOp):
        has_structural_change = (
            op_item.modify_type is not None
            or op_item.modify_nullable is not None
            or op_item.modify_name is not None
            or op_item.modify_server_default is not False
        )
        return not has_structural_change and op_item.modify_comment is not False
    return False


def _filter_ops(op_list: list[Any]) -> list[Any]:
    filtered: list[Any] = []
    for item in op_list:
        if _is_comment_only_op(item):
            continue
        if isinstance(item, ops.ModifyTableOps):
            sub_ops = _filter_ops(list(item.ops))
            if sub_ops:
                item.ops = sub_ops
                filtered.append(item)
            continue
        filtered.append(item)
    return filtered


def _process_revision_directives(ctx: Any, revision: Any, directives: list[Any]) -> None:
    """Ignore non-structural table/column comments (e.g. RLS table comments from 08)."""
    for script in directives:
        for attr in ("upgrade_ops", "downgrade_ops"):
            op_container = getattr(script, attr, None)
            if op_container is not None:
                op_container.ops = _filter_ops(list(op_container.ops))


def _resolved_timeouts() -> tuple[int, int]:
    x_args = context.get_x_argument(as_dictionary=True)
    lock_ms = resolve_timeout_ms(x_args, "lock_timeout_ms", settings.postgres.ALEMBIC_LOCK_TIMEOUT_MS)
    stmt_ms = resolve_timeout_ms(x_args, "statement_timeout_ms", settings.postgres.ALEMBIC_STATEMENT_TIMEOUT_MS)
    return lock_ms, stmt_ms


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL and not an Engine, though an Engine is acceptable here as well.  By
    skipping the Engine creation we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the script output.
    """
    url = _build_database_url()
    lock_ms, stmt_ms = _resolved_timeouts()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        include_object=_include_object,
        process_revision_directives=_process_revision_directives,
        transaction_per_migration=True,
    )
    emit_offline_pg_timeouts(context.execute, lock_ms=lock_ms, stmt_ms=stmt_ms)

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    lock_ms, stmt_ms = _resolved_timeouts()
    apply_pg_timeouts(connection, lock_ms=lock_ms, stmt_ms=stmt_ms)
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=_include_object,
        process_revision_directives=_process_revision_directives,
        transaction_per_migration=True,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine and associate a connection with the context."""
    connectable = create_async_engine(
        _build_database_url(),
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    # asyncio already imported at top of file
    run_migrations_online()
