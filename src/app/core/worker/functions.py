import asyncio
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any
from uuid import UUID

from arq.worker import Worker
from sqlalchemy import text

# uvloop is deliberately not initialized here at import time to prevent globally
# overriding the web server's event loop policy silently.
# Centralized logging configured via src/app/core/logger.py (structlog)
from src.app.core.logger import get_logger
from src.app.core.utils.job_wrapper import monitor_job
from src.app.core.worker.registry import require_feature_collaborators
from src.app.core.worker.rls_context import job_bypass_context, job_tenant_context

logger = get_logger(__name__)


# -------- background tasks --------
@monitor_job("sample_background_task")
async def sample_background_task(ctx: Worker, name: str, tenant_id: UUID | str | None = None) -> str:
    await asyncio.sleep(5)
    return f"Task {name} is complete!"


@monitor_job("deliver_webhook_task")
async def deliver_webhook_task(ctx: Worker, delivery_id: UUID | str, tenant_id: UUID | str | None = None) -> str:
    """Background task to deliver a webhook.

    Note: delivery_id may be str after orjson deserialization (UUID → str → str).
    When tenant_id is passed as a job arg, skips the extra DB session lookup.
    """
    # Convert string to UUID if needed (orjson deserializes UUID as string)
    if isinstance(delivery_id, str):
        # BUG FIX: Wrap UUID conversion to provide a clear error on malformed input.
        # Previously, a bare ValueError from UUID() would surface with no context.
        try:
            delivery_id = UUID(delivery_id)
        except ValueError as e:
            raise ValueError(
                f"Invalid UUID format for delivery_id: {delivery_id!r}. "
                "Expected a valid UUID string (e.g. '550e8400-e29b-41d4-a716-446655440000')."
            ) from e

    # Use tenant_id from job arg if available (saves 1 DB session),
    # otherwise fall back to DB lookup for backward compatibility
    if tenant_id is not None:
        if isinstance(tenant_id, str):
            # P3 (4.3): Wrap UUID(tenant_id) with a clear error matching delivery_id.
            try:
                tenant_id = UUID(tenant_id)
            except ValueError as e:
                raise ValueError(
                    f"Invalid UUID format for tenant_id: {tenant_id!r}. "
                    "Expected a valid UUID string (e.g. '550e8400-e29b-41d4-a716-446655440000')."
                ) from e
    else:
        # Fallback: lookup tenant_id from delivery record (legacy path)
        async with job_bypass_context("Fetching tenant_id for webhook delivery") as db:
            db_result = await db.execute(
                text("SELECT tenant_id FROM webhook_deliveries WHERE id = :id"),
                {"id": str(delivery_id)},
            )
            row = db_result.fetchone()
            if not row:
                raise ValueError(f"Webhook delivery {delivery_id} not found")
            tenant_id = row[0]

    # Now process with proper tenant context
    async with job_tenant_context(tenant_id) as db:
        try:
            await require_feature_collaborators().deliver(db, delivery_id)
            return f"Webhook {delivery_id} delivered."
        except Exception as e:
            logger.error(f"Failed to deliver webhook {delivery_id}: {e}")
            raise


@monitor_job("migrate_sessions_task")
async def migrate_sessions_task(ctx: Worker) -> str:
    """Background task to migrate sessions to hash format."""
    from src.app.core.security.session_manager import session_manager

    logger.info("Starting session migration task")
    try:
        count = await session_manager.migrate_to_hash()
        return f"Migrated {count} users to hash format."
    except Exception as e:
        logger.error(f"Session migration failed: {e}")
        raise


@monitor_job("flush_audit_logs_task")
async def flush_audit_logs_task(ctx: dict) -> str:
    """Periodic task to flush buffered audit logs to database.

    Should be scheduled as a cron job (every 10-60 seconds).
    Drains the Redis buffer completely in batches of 100, up to MAX_FLUSH_PER_RUN per run.

    System task - requires RLS bypass.
    """
    collaborators = require_feature_collaborators()
    max_flush_per_run = collaborators.audit_log_max_flush_per_run
    flush_audit_log_buffer = collaborators.flush_audit_log_buffer

    logger.info("Starting audit log flush task")
    total = 0

    async with job_bypass_context("Flushing audit logs to database") as db:
        try:
            # Drain buffer with limit per run to prevent long-running tasks
            while total < max_flush_per_run:
                remaining = max_flush_per_run - total
                # Pass the session to ensure RLS bypass works correctly
                count = await flush_audit_log_buffer(max_flush_per_run=remaining, db=db)
                if count == 0:
                    break
                total += count
        except Exception as e:
            logger.error(f"Failed to flush audit logs: {e}")
            raise

    return f"Flushed {total} audit logs."


# -------- base functions --------
@monitor_job("drain_outbox_events_task")
async def drain_outbox_events_task(ctx: dict) -> str:
    """Periodic ARQ relay draining PostgreSQL transactional outbox rows (P4.4.2)."""
    from src.app.core.events.outbox import drain_outbox_batch

    async with job_bypass_context("Draining transactional outbox") as db:
        result = await drain_outbox_batch(db)
    if result.claimed > 0:
        logger.info(
            "outbox_batch_drained",
            claimed=result.claimed,
            published=result.published,
            retried=result.retried,
            dead_lettered=result.dead_lettered,
        )
    return (
        f"Drained outbox: claimed={result.claimed}, published={result.published}, "
        f"retried={result.retried}, dead_lettered={result.dead_lettered}"
    )


@monitor_job("cleanup_published_outbox_events_task")
async def cleanup_published_outbox_events_task(ctx: dict) -> str:
    """Periodic ARQ task purging aged terminal outbox rows and reporting backlog health."""
    from src.app.core.events.outbox import (
        get_outbox_health_snapshot,
        purge_dead_lettered_outbox_events,
        purge_published_outbox_events,
    )

    # Share a 45s wall-clock budget across both purges so the combined run plus
    # get_outbox_health_snapshot always completes well within the 60s ARQ cron timeout.
    total_budget_seconds = 45.0
    published_budget_seconds = 25.0
    started = time.monotonic()

    async with job_bypass_context("Purging terminal outbox events and checking backlog health") as db:
        removed_published = await purge_published_outbox_events(
            db,
            batch_size=1000,
            max_duration_seconds=published_budget_seconds,
        )
        elapsed = time.monotonic() - started
        remaining_budget_seconds = round(total_budget_seconds - elapsed, 3)
        if remaining_budget_seconds <= 0.0:
            removed_dead_lettered = 0
            logger.warning(
                "outbox_dlq_purge_skipped_budget_exhausted",
                elapsed_seconds=round(elapsed, 3),
                total_budget_seconds=total_budget_seconds,
            )
        else:
            removed_dead_lettered = await purge_dead_lettered_outbox_events(
                db,
                batch_size=1000,
                max_duration_seconds=remaining_budget_seconds,
            )
        snapshot = await get_outbox_health_snapshot(db)
    if removed_published > 0:
        logger.info("outbox_published_rows_purged", removed=removed_published)
    if removed_dead_lettered > 0:
        logger.info("outbox_dead_lettered_rows_purged", removed=removed_dead_lettered)
    if snapshot.dead_lettered_count > 0 or snapshot.stale_pending_count > 0:
        logger.warning(
            "outbox_backlog_detected",
            pending_count=snapshot.pending_count,
            stale_pending_count=snapshot.stale_pending_count,
            dead_lettered_count=snapshot.dead_lettered_count,
            oldest_pending_age_seconds=snapshot.oldest_pending_age_seconds,
        )
    return (
        f"Purged {removed_published} published and {removed_dead_lettered} dead-lettered outbox events "
        f"(pending={snapshot.pending_count}, stale_pending={snapshot.stale_pending_count}, "
        f"dead_lettered={snapshot.dead_lettered_count})."
    )


@monitor_job("cleanup_expired_idempotency_keys_task")
async def cleanup_expired_idempotency_keys_task(ctx: dict[str, Any]) -> str:
    """Periodic ARQ task purging expired idempotency_keys rows."""
    from src.app.core.config import settings
    from src.app.core.idempotency.store import IdempotencyStore

    async with job_bypass_context("Daily cleanup of expired idempotency_keys rows") as db:
        removed = await IdempotencyStore.purge_expired(
            db,
            batch_size=settings.idempotency.IDEMPOTENCY_CLEANUP_BATCH_SIZE,
        )
    if removed > 0:
        logger.info("idempotency_cleanup_purged", removed=removed)
    return f"Purged {removed} expired idempotency keys."


@monitor_job("cleanup_expired_tokens_task")
async def cleanup_expired_tokens_task(ctx: dict) -> str:
    """Periodic task to remove expired tokens from Redis blacklist ZSET.

    Prevents unbounded memory growth of the token:blacklist sorted set.
    """
    from src.app.core.security.token_blacklist_cache import remove_expired_tokens

    try:
        removed = await remove_expired_tokens()
        if removed > 0:
            logger.info("Cleaned up expired tokens from blacklist", count=removed)
        return f"Removed {removed} expired tokens."
    except Exception as e:
        logger.error("Failed to cleanup expired tokens", error=str(e))
        raise


@monitor_job("cleanup_leaked_webhook_lock")
async def cleanup_leaked_webhook_lock(ctx: Worker, event_id: str, lock_token: str | None = None) -> str:
    """B8: release a webhook idempotency lock whose release path failed.

    ``_release_webhook_event_lock`` enqueues this when a leg of the release
    FAILED. Previously this function was enqueued but never defined or
    registered, so the orphaned WebhookEvent row permanently lost the event
    (every retry rejected as already_processed).

    F10: the lock token comes with the job. Without it the Redis leg was
    skipped outright (there is nothing to compare against) and the DB leg
    ran WITHOUT the ``claimed_by`` predicate — so the cleanup could remove
    ANOTHER delivery's claim while leaving its own behind. The job also
    used to swallow every error and report success, so the claim outlived
    the job that was supposed to clear it.

    Raises:
        RuntimeError: the claim was not released. arq retries the job and
            the monitoring records the failure instead of a false success.
    """
    release_lock = require_feature_collaborators().release_webhook_event_lock

    released = await release_lock(event_id, lock_token=lock_token, escalate=False)
    if not released:
        raise RuntimeError(f"Leaked webhook lock for {event_id} was not released")
    logger.info("Leaked webhook lock cleaned up", event_id=event_id)
    return f"Released lock for {event_id}"


async def startup(ctx: Worker) -> None:
    """Initialize the worker-process runtime.

    First order of business: every job name the web process enqueues must
    be registered here (B8 bug class guard). A missing registration is a
    hard failure — the job would never run.
    """
    # S-36: logging is configured in `src/app/worker.py` at MODULE IMPORT, not
    # here. Doing it in this startup hook was too late: `src/app/worker.py`
    # imports every handler module at module scope, and each binds
    # `logger = get_logger(__name__)` at import time. `setup_logging` uses
    # `cache_logger_on_first_use=True`, so those loggers had already bound to
    # the DEFAULT processor chain — no SanitizingProcessor — by the time this
    # hook ran. Job logs are exactly where tokens/emails/DSNs appear, so the
    # redaction is the whole point.
    from src.app.core.shutdown import reset_draining

    reset_draining()

    missing = assert_all_jobs_registered()
    if missing:
        raise RuntimeError(
            f"Worker misconfigured: jobs enqueued by the web process are not registered: {missing}. "
            "Add them to WorkerSettings.functions (core/worker/settings.py)."
        )

    # The feature task batch must be populated before the worker starts: an
    # empty batch would start a worker that silently never sends magic links or
    # email, and never recovers stuck jobs.
    from src.app.core.worker.registry import (
        ensure_feature_collaborators_registered,
        ensure_feature_tasks_registered,
    )

    ensure_feature_tasks_registered()
    ensure_feature_collaborators_registered()

    # The RLS bypass recorder must be wired in the worker too, not just the
    # web process. The worker is the ONLY process that runs
    # job_bypass_context, and audit.py's gate exists precisely so a missing
    # recorder is a boot failure rather than a silently unaudited bypass.
    from src.app.core.worker.audit import ensure_bypass_recorder_registered

    ensure_bypass_recorder_registered()

    # The web process gates on these two (composition.py); the worker did
    # not, and relied on `from src.app.models import *` in
    # core/worker/settings.py registering them as an import side effect.
    # That is a silent fallback for required config: delete that one import
    # and every worker job raises TenantContextError at REQUEST time with
    # no boot signal. Gating here makes the dependency explicit and turns a
    # missing registration into a startup failure. The star import is kept
    # (it is also what feeds src.app.worker), but it is no longer load-
    # bearing for correctness.
    from src.app.core.rbac.models import ensure_permission_graph_registered
    from src.app.core.tenancy.models import ensure_tenant_model_registered

    ensure_tenant_model_registered()
    ensure_permission_graph_registered()

    from src.app.core.config import settings
    from src.app.core.container import CoreBindings, WorkerContainer, set_active_container
    from src.app.core.db.database import get_async_engine
    from src.app.core.rbac.models import require_permission_graph
    from src.app.core.redis_provider import create_arq_pool, create_cache_client
    from src.app.core.tenancy.models import require_tenant_model
    from src.app.core.worker.audit import require_bypass_recorder
    from src.app.core.worker.registry import registered_feature_tasks

    redis_client: Any = None
    arq_pool: Any = None
    if settings.redis_cache.REDIS_CACHE_ENABLED or settings.redis_queue.REDIS_QUEUE_ENABLED:
        # P1-#3: construction lives in the provider — no raw
        # ``redis.asyncio.Redis(...)`` here (the last escape hatch).
        redis_client = await create_cache_client()

        # Event bus: handlers + Redis client (DLQ persistence) + ARQ queue so
        # NORMAL/LOW events published inside jobs are queued, not dropped.
        from src.app.core.events import event_bus

        event_bus.set_redis_client(redis_client)
        if settings.arq.ARQ_ENABLED:
            arq_pool = await create_arq_pool()
            event_bus.set_arq_queue(arq_pool)

        event_bus.register_all_handlers()

        # Session manager needs the shared client for Lua-based registry ops.
        from src.app.core.security.session_manager import session_manager

        session_manager.set_redis_client(redis_client)

    worker_container = WorkerContainer(
        settings=settings,
        bindings=CoreBindings(
            tenant_model=require_tenant_model(),
            permission_graph=require_permission_graph(),
            bypass_recorder=require_bypass_recorder(),
        ),
        feature_tasks=registered_feature_tasks(),
        feature_collaborators=require_feature_collaborators(),
        db_engine=get_async_engine(),
        redis_client=redis_client,
        arq_pool=arq_pool,
    )
    worker_container.validate_bindings()
    container_token = set_active_container(worker_container)
    if isinstance(ctx, dict):
        ctx["container"] = worker_container
        ctx["_container_token"] = container_token

    logger.info("Worker Started")


async def shutdown(ctx: Worker) -> None:
    """Tear down the worker runtime in reverse dependency order."""
    from src.app.core.config import settings
    from src.app.core.container import reset_active_container
    from src.app.core.db.database import dispose_engines
    from src.app.core.events import reset_event_bus
    from src.app.core.logger import shutdown_logging
    from src.app.core.redis_provider import shutdown as shutdown_clients
    from src.app.core.security.session_manager import session_manager
    from src.app.core.shutdown import mark_draining
    from src.app.core.utils.background_task import drain_background_tasks
    from src.app.core.worker.registry import require_feature_collaborators

    async def _run_async_teardown(label: str, fn: Callable[[], Awaitable[Any]]) -> None:
        try:
            await fn()
        except Exception as e:  # noqa: BLE001 - teardown must not mask exit
            logger.warning(f"Worker {label} failed", error=str(e))

    def _run_sync_teardown(
        label: str,
        fn: Callable[[], Any],
        *,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - teardown must not mask exit
            if on_error is not None:
                on_error(e)
            else:
                logger.warning(f"Worker {label} failed", error=str(e))

    def _report_logging_teardown_error(exc: Exception) -> None:
        msg = f"Worker logging shutdown failed: {exc}"
        if logging.lastResort is not None:
            logging.lastResort.handle(
                logging.LogRecord(
                    name=__name__,
                    level=logging.WARNING,
                    pathname=__file__,
                    lineno=0,
                    msg=msg,
                    args=(),
                    exc_info=None,
                )
            )
        else:
            print(msg, file=sys.stderr)

    async def _close_webhook_http() -> None:
        await require_feature_collaborators().close_webhook_http_client()

    # 0. Flip the process-wide draining flag so database.py's
    #    `engine_created_while_draining` guard covers worker teardown too.
    mark_draining()

    # 1. Drain fire-and-forget tasks spawned inside jobs (e.g., webhooks/delivery.py:168)
    #    while DB, Redis, and outbound HTTP clients are still open.
    await _run_async_teardown(
        "background task drain",
        partial(drain_background_tasks, timeout=settings.app.SHUTDOWN_BG_TASK_TIMEOUT_SECONDS),
    )

    # 2. Close outbound HTTP clients owned by feature modules (e.g., webhooks)
    await _run_async_teardown("webhook HTTP client shutdown", _close_webhook_http)

    # 3. Reset active container, session manager binding, and event bus
    if isinstance(ctx, dict):
        token = ctx.pop("_container_token", None)
        if token is not None:
            try:
                reset_active_container(token)
            except ValueError as e:
                logger.warning("Worker container reset failed", error=str(e))
        ctx.pop("container", None)

    _run_sync_teardown("session_manager reset", session_manager.reset_redis_client)
    _run_sync_teardown("event-bus reset", reset_event_bus)

    # 4. Dispose main + audit SQLAlchemy engines
    await _run_async_teardown("database engine disposal", dispose_engines)

    # 5. Disconnect Redis cache & ARQ queue pools
    await _run_async_teardown("redis shutdown", shutdown_clients)

    logger.info("Worker end")

    # 6. Flush buffered structlog QueueListener records last (isolated via stderr/lastResort
    #    so a logging teardown error never re-enqueues into the stopping QueueHandler or masks exit).
    _run_sync_teardown("logging shutdown", shutdown_logging, on_error=_report_logging_teardown_error)


# Job names the web process enqueues at RUNTIME via enqueue_job (verified
# by test_enqueued_names_cover_the_known_enqueue_sites). Cron-scheduled
# tasks are deliberately NOT listed — they are registered via cron_jobs and
# never enqueued. The worker must have every listed name registered in
# WorkerSettings.functions; the startup assertion makes a miss a hard
# failure instead of the B8 bug class (enqueued but never defined).
ENQUEUED_JOB_NAMES: frozenset[str] = frozenset(
    {
        "process_event_handler",
        "deliver_webhook_task",
        "cleanup_leaked_webhook_lock",
        "send_email_task",
    }
)


def assert_all_jobs_registered(functions: list[Any] | dict[str, Any] | None = None) -> list[str]:
    """Verify every runtime-enqueued job name is registered on the worker.

    Returns the sorted list of missing names (empty = healthy). Called from
    worker startup; also directly testable without a live worker.
    Accepts either ARQ's function-object list (names via ``__name__``) or
    a pre-built name->function mapping.
    """
    if functions is None:
        from src.app.core.worker.settings import WorkerSettings

        functions = list(WorkerSettings.functions)
    if isinstance(functions, dict):
        registered = set(functions)
    else:
        registered = {getattr(fn, "__name__", str(fn)) for fn in functions}
    missing = sorted(ENQUEUED_JOB_NAMES - registered)
    if missing:
        logger.error(
            "enqueued_jobs_missing_from_worker_registration",
            missing=missing,
            hint="Add the task function to WorkerSettings.functions in core/worker/settings.py",
        )
    return missing
