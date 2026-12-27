"""ARQ worker settings (composition root).

See WorkerSettings docstring below for runtime tuning; this module header
documents the two composition-root duties this file owns (A-M3):

1. **Model registration**: ``import src.app.models`` is the single point that
   registers every SQLAlchemy model (A-M6). The worker runs jobs that query
   tenant-scoped tables before any web request has touched the registry, so
   it must complete the mapper registry itself — an unresolved forward
   reference would raise ``InvalidRequestError`` on the first job query.

2. **Function registration**: ``WorkerSettings.functions`` below is the single
   explicit registry, and it is the *whole* registry — there is no discovery
   path. A previous per-module ``ARQ_FUNCTIONS``/``ARQ_CRONJOBS`` scan walked
   every ``src.app.modules.*`` package for optional declaration lists; no
   module ever declared one, so the machinery had no adapter and the only
   test of it had to inject a fake to have anything to observe. Adding a task
   means adding it here, and ``functions.assert_all_jobs_registered`` fails
   worker startup when an enqueued name is missing from this list (the B8 bug
   class: enqueued-but-never-registered).
"""

from dotenv import load_dotenv

load_dotenv()

from typing import Any

from arq.connections import RedisSettings
from arq.constants import default_queue_name
from arq.cron import cron

from src.app.core.config import settings
from src.app.core.events import process_event_handler
from src.app.core.events.arq_adapter import deserialize_job, serialize_job
from src.app.core.worker.functions import (
    cleanup_expired_idempotency_keys_task,
    cleanup_expired_tokens_task,
    cleanup_leaked_webhook_lock,
    cleanup_published_outbox_events_task,
    deliver_webhook_task,
    drain_outbox_events_task,
    flush_audit_logs_task,
    migrate_sessions_task,
    shutdown,
    startup,
)
from src.app.core.worker.registry import registered_feature_tasks
from src.app.models import *  # noqa: F401,F403 -- single model-registration point (A-M6)

# The worker composition root, imported for the side effect of registering the
# feature background tasks this worker runs. Core may not name them (H-5), and
# the ARQ CLI loads WorkerSettings by dotted path, so the supply has to happen
# on import rather than on a call the composition root makes first. This is the
# same core -> app shape as the src.app.models import above.
from src.app.worker import *  # noqa: F401,F403 -- worker composition root (A-M3)

# The core-owned half of the worker registry. Feature-owned tasks arrive as a
# registered batch instead; see src/app/worker.py and core/worker/registry.py.
CORE_TASKS: tuple[Any, ...] = (
    deliver_webhook_task,
    drain_outbox_events_task,
    migrate_sessions_task,
    flush_audit_logs_task,
    process_event_handler,  # FIXED: Was missing - handles async event bus events
    cleanup_leaked_webhook_lock,  # B8: was enqueued but never defined/registered
    cleanup_expired_tokens_task,
    cleanup_published_outbox_events_task,
    cleanup_expired_idempotency_keys_task,
)

REDIS_QUEUE_HOST = settings.redis_queue.REDIS_QUEUE_HOST
REDIS_QUEUE_PORT = settings.redis_queue.REDIS_QUEUE_PORT


class WorkerSettings:
    """ARQ worker settings with orjson serialization.

    Uses orjson instead of pickle for:
    - 2-5x faster serialization
    - Smaller payload sizes
    - Eliminating pickle security vulnerabilities

    Scaling recommendations:
    - Low load: 1 worker, max_jobs=10
    - Medium load: 2-3 workers, max_jobs=10 each
    - High load: 4-5 workers, max_jobs=10 each
    """

    # The one explicit registry: the core tasks below, plus the feature batch
    # registered by src.app.worker. Adding a core task means adding it here;
    # adding a feature task means adding it there. Either way
    # assert_all_jobs_registered (core/worker/functions.py) fails worker
    # startup if an enqueued name is missing from the combined list.
    _feature = registered_feature_tasks()
    functions = [
        *CORE_TASKS,
        *(task.fn for task in _feature),
    ]
    # NOTE: arq 0.26.x has no multi-queue support — a worker polls exactly one
    # zset (queue_name). EventPriority.LOW events are enqueued to
    # f"{default_queue_name}_low_priority" (see events/bus.py) and are consumed
    # by the SECOND worker process described below
    # (LowPriorityWorkerSettings). Unknown settings-class attributes (e.g. a
    # `queues` list) are silently dropped by arq's get_kwargs, so declaring
    # them here has no effect.
    redis_settings = RedisSettings(
        host=settings.redis_queue.REDIS_QUEUE_HOST,
        port=settings.redis_queue.REDIS_QUEUE_PORT,
        password=(
            settings.redis_queue.REDIS_QUEUE_PASSWORD.get_secret_value()
            if settings.redis_queue.REDIS_QUEUE_PASSWORD
            else None
        ),
    )
    on_startup = startup
    on_shutdown = shutdown
    # K6 FIX: False disabled graceful shutdown - SIGTERM killed workers mid-job,
    # losing popped jobs until key expiry. arq's signal handling defers in-flight
    # jobs and exits cleanly.
    handle_signals = True

    # Cron jobs for periodic tasks (with job-specific timeouts where needed)
    cron_jobs = [
        # Flush audit logs every 30 seconds for low-latency batching (60s timeout for high-volume flushes)
        #
        # The 30s interval is deliberately SHORTER than the 60s timeout: a slow
        # flush can outlive one tick, so two flushes can run at once. That is
        # safe, and the reason is recorded here rather than left implicit —
        # the drain in audit_logs/service.py is LRANGE + LTRIM inside one
        # `client.pipeline()`, which defaults to transaction=True (MULTI/EXEC).
        # The read and the trim are therefore indivisible and concurrent
        # flushes partition the buffer rather than double-reading it. Verified
        # by tests/unit/modules/audit_logs/test_flush_concurrency.py, which
        # fails (4 drained / 2 distinct) if the drain is ever switched to
        # transaction=False.
        #
        # A failed DB insert re-pushes the batch to the head of the list, so an
        # overlapping or failed flush loses no audit records.
        cron(flush_audit_logs_task, second={0, 30}, run_at_startup=True, timeout=60),
        # P4.4.2: Drain PostgreSQL transactional outbox every 10s for durable event delivery
        cron(drain_outbox_events_task, second={0, 10, 20, 30, 40, 50}, run_at_startup=True, timeout=60),
        # Cleanup expired tokens from blacklist ZSET every hour
        cron(cleanup_expired_tokens_task, minute=0, timeout=30),
        # P0-7: Purge published transactional outbox rows older than retention window daily
        cron(cleanup_published_outbox_events_task, hour=3, minute=30, timeout=60),
        # Purge expired HTTP idempotency_keys rows daily in bounded batches
        cron(cleanup_expired_idempotency_keys_task, hour=3, minute=45, timeout=60),
        # The feature batch carries its own schedules, so no feature task is
        # named here a second time.
        *(cron(task.fn, **task.schedule) for task in _feature if task.schedule),
    ]

    # Concurrency and timeout settings (configurable via environment)
    # max_jobs: DB_POOL_SIZE is workers × 10, leave 50% for web requests
    #
    # Measured baseline for the "size ARQ against the pool" question
    # (nrgi.2, 2026-09-30). At defaults: ARQ_WORKERS=1 × ARQ_MAX_JOBS=10 = 10
    # worker connections, plus DB_WORKERS=1 × (DB_POOL_SIZE=20 +
    # DB_MAX_OVERFLOW=10) = 30 for the web tier, for an aggregate of 40
    # against POSTGRES_MAX_CONNECTIONS=100 — 40% used, 60 free. Pool
    # exhaustion is NOT reachable at the shipped defaults, so no number here
    # was changed. The invariant is already enforced rather than left to
    # this comment: config/database.py raises when pool+overflow exceeds
    # max_connections, and warns on the cross-process aggregate (workers +
    # ARQ) once it passes 90%. Retune only if that warning fires.
    #
    # job_timeout: 5 minutes default, override per-job as needed
    # keep_result: 1 hour retention prevents memory leak
    # max_tries: Retry failed jobs 3 times (exponential backoff: 10s, 60s, 360s)
    max_jobs = settings.arq.ARQ_MAX_JOBS
    job_timeout = settings.arq.ARQ_JOB_TIMEOUT
    job_completion_wait = settings.arq.ARQ_JOB_COMPLETION_WAIT
    keep_result = settings.arq.ARQ_KEEP_RESULT
    max_tries = settings.arq.ARQ_MAX_TRIES

    # Wave 2 P2-18 (R2-35 / R2-39 / R2-40): Responsive 30s health-check TTL
    # (instead of ARQ's 3600s default) and explicit key isolation per worker role.
    health_check_interval = 30
    health_check_key = "arq:health-check"

    job_serializer = staticmethod(serialize_job)
    job_deserializer = staticmethod(deserialize_job)


class LowPriorityWorkerSettings:
    """ARQ worker settings for the LOW-priority queue.

    arq 0.26 polls exactly ONE queue per worker process, and
    ``EventPriority.LOW`` events are enqueued to
    ``f"{default_queue_name}_low_priority"`` (``core/events/arq_adapter.py``).
    Without a worker pointed at that queue they are enqueued and never
    consumed — a silent loss of every LOW-priority event. Run this as a SECOND
    process alongside the primary worker::

        arq src.app.core.worker.settings.LowPriorityWorkerSettings

    The attributes below MIRROR :class:`WorkerSettings` instead of inheriting
    from it: arq's ``get_kwargs`` reads ``settings_cls.__dict__``, which holds
    only the attributes defined on the class itself — an inherited attribute
    would be dropped and the worker would start with no functions at all.
    ``tests/unit/core/worker/test_low_priority_worker.py`` fails if the mirror
    ever misses an option.

    ``cron_jobs`` is empty on purpose: the cron schedules (webhook recovery,
    notification recovery, audit-log flush) belong to the primary worker, and
    running them in a second worker would execute them twice.
    """

    queue_name = f"{default_queue_name}_low_priority"
    functions = WorkerSettings.functions
    redis_settings = WorkerSettings.redis_settings
    on_startup = WorkerSettings.on_startup
    on_shutdown = WorkerSettings.on_shutdown
    handle_signals = WorkerSettings.handle_signals
    max_jobs = WorkerSettings.max_jobs
    job_timeout = WorkerSettings.job_timeout
    job_completion_wait = WorkerSettings.job_completion_wait
    keep_result = WorkerSettings.keep_result
    max_tries = WorkerSettings.max_tries
    health_check_interval = WorkerSettings.health_check_interval
    health_check_key = "arq:health-check:low_priority"
    job_serializer = staticmethod(serialize_job)
    job_deserializer = staticmethod(deserialize_job)
    cron_jobs: list[Any] = []
