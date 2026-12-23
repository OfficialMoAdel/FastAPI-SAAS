"""Stuck-notification outbox liveness checks and periodic recovery sweep (P4.2.1)."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from redis.exceptions import RedisError
from sqlalchemy import select
from structlog import get_logger

from src.app.modules.notifications.models import Notification, NotificationStatus

logger = get_logger(__name__)

# Outbox terminal-state & recovery bounds.
# NOTIFICATION_MAX_PENDING_AGE_HOURS is kept exported as the outer terminal
# ceiling / backward-compat constant; P0-C2 (18.2) lowers the recovery sweep
# cutoff to 10 minutes so time-sensitive auth emails (15-60m tokens) recover
# promptly instead of waiting 24 hours.
NOTIFICATION_MAX_PENDING_AGE_HOURS: int = 24
NOTIFICATION_RECOVERY_MIN_AGE_MINUTES: int = 10
NOTIFICATION_RECOVERY_BATCH_SIZE: int = 100
NOTIFICATION_MAX_RECOVERY_RETRIES: int = 3

ERROR_KIND_RECOVERY_EXHAUSTED: str = "recovery_window_exhausted"


def _svc_attr(name: str, default: Any) -> Any:
    mod = sys.modules.get("src.app.modules.notifications.service")
    return getattr(mod, name, default) if mod is not None else default


async def _notification_job_is_live(notification_id: UUID) -> bool:
    """Return whether the ARQ job for ``notification_id`` still exists in Redis.

    Returns False on Redis outage so the recovery sweep degrades conservatively
    to age-based bounds rather than leaking stuck rows indefinitely.
    """
    from arq.constants import job_key_prefix

    from src.app.core.utils.queue import pool as arq_pool

    log = _svc_attr("logger", logger)
    if arq_pool is None:
        return False
    try:
        return bool(await arq_pool.exists(job_key_prefix + str(notification_id)))
    except Exception as exc:
        log.warning(
            "notification_job_liveness_check_failed",
            notification_id=str(notification_id),
            error=str(exc),
        )
        return False


async def _notifications_jobs_live(notification_ids: Sequence[UUID]) -> dict[UUID, bool]:
    """Batch-check ARQ job liveness for a page of notifications in one Redis pipeline."""
    if not notification_ids:
        return {}

    from arq.constants import job_key_prefix

    from src.app.core.utils.queue import pool as arq_pool

    log = _svc_attr("logger", logger)
    single_check = _svc_attr("_notification_job_is_live", _notification_job_is_live)

    if arq_pool is None:
        return dict.fromkeys(notification_ids, False)

    keys = [job_key_prefix + str(notification_id) for notification_id in notification_ids]
    try:
        async with arq_pool.pipeline(transaction=False) as pipe:
            for key in keys:
                pipe.exists(key)
            results = await pipe.execute()
        if len(results) != len(keys):
            raise ValueError(f"pipeline answered {len(results)} EXISTS for {len(keys)} keys")
        return {
            notification_id: bool(live)
            for notification_id, live in zip(notification_ids, results, strict=True)
        }
    except Exception as exc:  # noqa: BLE001 - an outage degrades to the per-key check, never aborts the sweep
        log.warning("notification_job_liveness_batch_failed", keys=len(keys), error=str(exc))
        return {notification_id: await single_check(notification_id) for notification_id in notification_ids}


async def recover_stuck_notifications(ctx: dict[str, Any]) -> int:
    """ARQ periodic job: re-enqueue orphaned PENDING rows or sweep exhausted rows to FAILED.

    Leaves rows alone while their ARQ job key is still live. When the job is
    provably gone and persisted HTML ``body`` + retry budget remain, re-enqueues
    delivery (up to ``NOTIFICATION_MAX_RECOVERY_RETRIES``); otherwise marks the
    row terminally FAILED.
    """
    log = _svc_attr("logger", logger)
    min_age_minutes: int = _svc_attr(
        "NOTIFICATION_RECOVERY_MIN_AGE_MINUTES", NOTIFICATION_RECOVERY_MIN_AGE_MINUTES
    )
    batch_size: int = _svc_attr("NOTIFICATION_RECOVERY_BATCH_SIZE", NOTIFICATION_RECOVERY_BATCH_SIZE)
    max_retries: int = _svc_attr("NOTIFICATION_MAX_RECOVERY_RETRIES", NOTIFICATION_MAX_RECOVERY_RETRIES)
    batch_liveness = _svc_attr("_notifications_jobs_live", _notifications_jobs_live)

    reenqueued = 0
    swept_failed = 0
    cutoff_time = datetime.now(UTC) - timedelta(minutes=min_age_minutes)

    from src.app.core.db.database import get_db_context
    from src.app.core.db.rls import bypass_rls

    async with get_db_context() as db:
        async with bypass_rls(db, reason="Notification recovery sweep job"):
            stmt = (
                select(Notification)
                .where(
                    Notification.status == NotificationStatus.PENDING,
                    Notification.created_at < cutoff_time,
                )
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )

            result = await db.execute(stmt)
            notifications = result.scalars().all()
            from src.app.core.utils.queue import pool as arq_pool

            jobs_live = await batch_liveness([notification.id for notification in notifications])
            for notification in notifications:
                if jobs_live[notification.id]:
                    log.info(
                        "notification_recovery_skipped_job_still_live",
                        notification_id=str(notification.id),
                    )
                    continue

                persisted_body = getattr(notification, "body", None)
                current_retries = getattr(notification, "retry_count", None)
                if (
                    arq_pool is not None
                    and isinstance(persisted_body, str)
                    and bool(persisted_body)
                    and isinstance(current_retries, int)
                    and current_retries < max_retries
                ):
                    next_retry = current_retries + 1
                    try:
                        # P0-C2 (18.2): Unique per-retry _job_id avoids silent None
                        # returns when arq:result:{notification_id} is still cached
                        # for keep_result=3600. Verify return value and skip on
                        # transient Redis failures instead of falling through to FAILED.
                        job = await arq_pool.enqueue_job(
                            "send_email_task",
                            str(notification.id),
                            notification.to_email,
                            notification.subject,
                            persisted_body,
                            str(notification.tenant_id) if notification.tenant_id else None,
                            _job_id=f"{notification.id}:recovery:{next_retry}",
                        )
                        if job is None:
                            log.info(
                                "notification_recovery_already_queued",
                                notification_id=str(notification.id),
                                retry_count=current_retries,
                            )
                            continue
                        notification.retry_count = next_retry
                        reenqueued += 1
                        log.info(
                            "notification_recovery_reenqueued",
                            notification_id=str(notification.id),
                            retry_count=next_retry,
                        )
                        continue
                    except (RedisError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                        log.warning(
                            "notification_recovery_reenqueue_failed",
                            notification_id=str(notification.id),
                            error=str(exc),
                        )
                        continue

                notification.status = NotificationStatus.FAILED
                notification.error_message = "Recovery window exhausted"
                notification.error_kind = ERROR_KIND_RECOVERY_EXHAUSTED
                swept_failed += 1

            recovered = reenqueued + swept_failed
            if recovered > 0:
                await db.commit()

    if recovered > 0:
        log.info(
            "Recovered stuck notifications",
            count=recovered,
            reenqueued=reenqueued,
            swept_failed=swept_failed,
        )

    return recovered


__all__ = [
    "ERROR_KIND_RECOVERY_EXHAUSTED",
    "NOTIFICATION_MAX_PENDING_AGE_HOURS",
    "NOTIFICATION_MAX_RECOVERY_RETRIES",
    "NOTIFICATION_RECOVERY_BATCH_SIZE",
    "NOTIFICATION_RECOVERY_MIN_AGE_MINUTES",
    "_notification_job_is_live",
    "_notifications_jobs_live",
    "recover_stuck_notifications",
]
