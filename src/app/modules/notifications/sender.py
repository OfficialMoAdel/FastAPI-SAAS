"""Email notification rate limiting, preference checks, outbox enqueue, and SMTP delivery (P4.2.1)."""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, time
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.app.clients.notifications import EmailMessage, get_email_provider
from src.app.core.db.scoped import execute_scoped
from src.app.core.pagination import (
    build_keyset_response,
    decode_keyset_cursor,
    keyset_pagination_clause,
    paginate_keyset,
    validate_offset_limit,
)
from src.app.core.security.rate_policy import consume, window_reset_seconds
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.core.utils.retry import with_retry
from src.app.core.utils.retry_policy import retry_delay
from src.app.modules.notifications.models import Notification, NotificationStatus
from src.app.modules.notifications.templates import AUTH_CRITICAL_TEMPLATES
from src.app.modules.tiers.entitlement import DEFAULT_ENTITLEMENT as _DEFAULT_QUOTA

logger = get_logger(__name__)

# Worker-level retry backoff ladder for send_email_task (indexed by job_try - 1).
EMAIL_RETRY_DELAYS: tuple[int, ...] = (10, 60, 360)

# Per-tier entitlement email limits (default tier values kept as module constants).
EMAIL_RATE_LIMIT_PER_MINUTE: int = _DEFAULT_QUOTA.emails_per_minute
EMAIL_RATE_LIMIT_MINUTE_WINDOW_SECONDS: int = _DEFAULT_QUOTA.email_minute_window_seconds
EMAIL_RATE_LIMIT_PER_HOUR: int = _DEFAULT_QUOTA.emails_per_hour
EMAIL_RATE_LIMIT_HOUR_WINDOW_SECONDS: int = _DEFAULT_QUOTA.email_hour_window_seconds

# Stable machine-readable failure classifications stored on Notification.error_kind.
ERROR_KIND_RATE_LIMITED: str = "rate_limited"
ERROR_KIND_ENQUEUE_ERROR: str = "enqueue_error"
ERROR_KIND_QUEUE_UNAVAILABLE: str = "queue_unavailable"
ERROR_KIND_SEND_ERROR: str = "send_error"


def _svc_attr(name: str, default: Any) -> Any:
    mod = sys.modules.get("src.app.modules.notifications.service")
    return getattr(mod, name, default) if mod is not None else default


def _refusal_wait(retry_after: int, period: int) -> int:
    """Seconds to wait after a GCRA rate-limit refusal (fallback to window reset if 0)."""
    if retry_after > 0:
        return int(retry_after)
    return window_reset_seconds(period)


async def check_email_rate_limit(
    tenant_id: UUID | None,
    to_email: str,
    template_name: str | None = None,
) -> tuple[str, int] | None:
    """Check minute and hourly email budgets (auth-critical templates use a dedicated bucket)."""
    consume_fn = _svc_attr("consume", consume)
    log = _svc_attr("logger", logger)
    per_min: int = _svc_attr("EMAIL_RATE_LIMIT_PER_MINUTE", EMAIL_RATE_LIMIT_PER_MINUTE)
    min_window: int = _svc_attr(
        "EMAIL_RATE_LIMIT_MINUTE_WINDOW_SECONDS", EMAIL_RATE_LIMIT_MINUTE_WINDOW_SECONDS
    )
    per_hour: int = _svc_attr("EMAIL_RATE_LIMIT_PER_HOUR", EMAIL_RATE_LIMIT_PER_HOUR)
    hour_window: int = _svc_attr("EMAIL_RATE_LIMIT_HOUR_WINDOW_SECONDS", EMAIL_RATE_LIMIT_HOUR_WINDOW_SECONDS)

    bucket = "auth" if template_name in AUTH_CRITICAL_TEMPLATES else "general"
    if tenant_id:
        rate_limit_key_min = f"notif:min:{bucket}:{tenant_id}"
        rate_limit_key_hour = f"notif:hour:{bucket}:{tenant_id}"
    else:
        # P1-6 (18.4): Normalize email to lowercase so case variations share one bucket.
        normalized_email = to_email.strip().lower()
        rate_limit_key_min = f"notif:min:{bucket}:global:{normalized_email}"
        rate_limit_key_hour = f"notif:hour:{bucket}:global:{normalized_email}"

    # P1-6 (18.4): Check minute quota BEFORE hourly quota so rejected retries
    # during a per-minute throttle do not drain the hourly budget.
    is_limited_min, _, retry_after_min, _ = await consume_fn(rate_limit_key_min, per_min, min_window)
    if is_limited_min:
        log.warning("notification_rate_limit_exceeded_min", tenant_id=str(tenant_id), bucket=bucket)
        return (f"{per_min} emails per minute", _refusal_wait(retry_after_min, min_window))

    is_limited_hour, _, retry_after_hour, _ = await consume_fn(rate_limit_key_hour, per_hour, hour_window)
    if is_limited_hour:
        log.warning("notification_rate_limit_exceeded_hour", tenant_id=str(tenant_id), bucket=bucket)
        return (f"{per_hour} emails per hour", _refusal_wait(retry_after_hour, hour_window))
    return None


async def create_and_enqueue_notification(
    db: AsyncSession,
    *,
    render_fn: Callable[[UUID | None, str, dict[str, Any]], Awaitable[tuple[str, str]]],
    tenant_id: UUID | None,
    to_email: str,
    template_name: str,
    context: dict[str, Any],
    user_id: int | None = None,
) -> Notification:
    """Render template, persist PENDING outbox row (with HTML body for recovery), and enqueue ARQ job."""
    log = _svc_attr("logger", logger)
    notif_cls = _svc_attr("Notification", Notification)
    subject, html_content = await render_fn(tenant_id, template_name, context)

    notification: Notification = notif_cls(
        tenant_id=tenant_id,
        user_id=user_id,
        template_name=template_name,
        to_email=to_email,
        subject=subject,
        body=html_content,
        status=NotificationStatus.PENDING,
    )
    db.add(notification)
    await db.commit()
    await db.refresh(notification)

    from src.app.core.utils.queue import pool as arq_pool

    if arq_pool:
        try:
            # Deterministic _job_id=str(notification.id) lets recovery prove job liveness in Redis.
            job = await arq_pool.enqueue_job(
                "send_email_task",
                str(notification.id),
                to_email,
                subject,
                html_content,
                str(tenant_id) if tenant_id else None,
                _job_id=str(notification.id),
            )
            if job is None:
                log.info("email_already_queued", notification_id=str(notification.id), template=template_name)
            else:
                log.info("email_queued", notification_id=str(notification.id), template=template_name)
        except Exception as e:
            # P0-C2 (18.2): Keep transient enqueue failures PENDING (with error_kind
            # recorded for diagnostics) so recover_stuck_notifications rescues them
            # once Redis/ARQ recovers instead of permanently abandoning them as FAILED.
            log.error("failed_to_enqueue_email_task", notification_id=str(notification.id), error=str(e))
            notification.status = NotificationStatus.PENDING
            notification.error_message = f"Enqueue error: {e}"
            notification.error_kind = ERROR_KIND_ENQUEUE_ERROR
            await db.commit()
    else:
        log.warning("arq_queue_not_available", notification_id=str(notification.id))
        notification.status = NotificationStatus.PENDING
        notification.error_message = "ARQ queue not available"
        notification.error_kind = ERROR_KIND_QUEUE_UNAVAILABLE
        await db.commit()

    return notification


async def should_send_notification(
    db: AsyncSession,
    user_id: int,
    notification_type: str,
    current_time: datetime | None = None,
) -> bool:
    """Check user notification preferences (enabled toggle, disabled types, quiet hours)."""
    from src.app.modules.user_preferences.models import UserPreferences

    log = _svc_attr("logger", logger)
    now = current_time or datetime.now(UTC)

    result = await db.execute(select(UserPreferences).where(UserPreferences.user_id == user_id))
    prefs = result.scalar_one_or_none()
    if not prefs:
        return True

    if not prefs.email_notifications_enabled:
        log.debug("email_notifications_disabled", user_id=user_id, notification_type=notification_type)
        return False

    if notification_type in (prefs.disabled_notification_types or []):
        log.debug("notification_type_disabled", user_id=user_id, notification_type=notification_type)
        return False

    if prefs.quiet_hours_enabled and prefs.quiet_hours_start and prefs.quiet_hours_end:
        try:
            start_time = time.fromisoformat(prefs.quiet_hours_start)
            end_time = time.fromisoformat(prefs.quiet_hours_end)
            # P1-6 (18.3): Convert current timestamp to the user's configured
            # timezone (stored in prefs.preferences["timezone"]).
            eval_now = now
            raw_prefs = getattr(prefs, "preferences", None)
            tz_name = raw_prefs.get("timezone") if isinstance(raw_prefs, dict) else None
            if isinstance(tz_name, str) and tz_name.strip() and tz_name.strip().upper() != "UTC":
                try:
                    tz_obj = ZoneInfo(tz_name.strip())
                    if eval_now.tzinfo is None:
                        eval_now = eval_now.replace(tzinfo=UTC)
                    eval_now = eval_now.astimezone(tz_obj)
                except (ZoneInfoNotFoundError, ValueError):
                    log.warning("invalid_quiet_hours_timezone", user_id=user_id, timezone=tz_name)

            current_time_only = eval_now.time()
            # P1-6 (18.3): Equal start/end means a zero-length window (never
            # block 100% of notifications via the overnight else-branch).
            if start_time == end_time:
                in_quiet_hours = False
            elif start_time < end_time:
                in_quiet_hours = start_time <= current_time_only < end_time
            else:
                in_quiet_hours = current_time_only >= start_time or current_time_only < end_time
            if in_quiet_hours:
                log.debug(
                    "quiet_hours_active",
                    user_id=user_id,
                    notification_type=notification_type,
                    quiet_hours_start=prefs.quiet_hours_start,
                    quiet_hours_end=prefs.quiet_hours_end,
                )
                return False
        except ValueError as e:
            log.warning(
                "invalid_quiet_hours_format",
                user_id=user_id,
                start=prefs.quiet_hours_start,
                end=prefs.quiet_hours_end,
                error=str(e),
            )
    return True


async def mark_notification_sent(db: AsyncSession, notification_id: UUID) -> None:
    """Mark notification SENT and scrub persisted HTML body so sensitive links do not linger."""
    notification = await db.get(Notification, notification_id)
    if notification:
        notification.status = NotificationStatus.SENT
        notification.sent_at = datetime.now(UTC)
        notification.body = None
        # P2 (R0-06): Clear transient enqueue error fields once delivery succeeds.
        notification.error_message = None
        notification.error_kind = None
        await db.commit()


async def mark_notification_failed(db: AsyncSession, notification_id: UUID, error_message: str) -> None:
    """Mark notification terminally FAILED with ``ERROR_KIND_SEND_ERROR``."""
    notification = await db.get(Notification, notification_id)
    if notification:
        notification.status = NotificationStatus.FAILED
        notification.error_message = error_message
        notification.error_kind = ERROR_KIND_SEND_ERROR
        await db.commit()


async def list_notifications(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    user_id: int | None = None,
    status: NotificationStatus | str | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[int, list[Notification]]:
    """Query paginated notification history scoped to ``tenant_id``."""
    validate_offset_limit(offset, limit)
    total_col = func.count().over().label("total")
    query = select(Notification, total_col)

    enum_status = None
    if status is not None and status != "":
        try:
            enum_status = status if isinstance(status, NotificationStatus) else NotificationStatus(status)
            query = query.where(Notification.status == enum_status)
        except ValueError:
            return 0, []
    if user_id is not None:
        query = query.where(Notification.user_id == user_id)
    if start_date:
        query = query.where(Notification.created_at >= start_date)
    if end_date:
        query = query.where(Notification.created_at <= end_date)

    query = query.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit).offset(offset)
    result = await execute_scoped(
        query,
        db=db,
        model=Notification,
        scope=ExplicitTenant(tenant_id, reason="legacy-criterion:Notification"),
    )
    rows: Any = result.unique().all()
    if rows:
        return int(rows[0][1]), [row[0] for row in rows]
    if offset == 0:
        return 0, []

    count_query = select(func.count()).select_from(Notification)
    if user_id is not None:
        count_query = count_query.where(Notification.user_id == user_id)
    if enum_status is not None:
        count_query = count_query.where(Notification.status == enum_status)
    if start_date:
        count_query = count_query.where(Notification.created_at >= start_date)
    if end_date:
        count_query = count_query.where(Notification.created_at <= end_date)
    total_result = await execute_scoped(
        count_query,
        db=db,
        model=Notification,
        scope=ExplicitTenant(tenant_id, reason="legacy-criterion:Notification"),
    )
    return total_result.scalar_one(), []


async def list_notifications_keyset(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    user_id: int | None = None,
    status: NotificationStatus | str | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Query one keyset-paginated page of notifications scoped to ``tenant_id``."""
    validate_offset_limit(0, limit)
    query = select(Notification)

    if status is not None and status != "":
        try:
            enum_status = status if isinstance(status, NotificationStatus) else NotificationStatus(status)
            query = query.where(Notification.status == enum_status)
        except ValueError:
            if cursor is not None:
                keyset_pagination_clause(Notification.created_at, Notification.id, decode_keyset_cursor(cursor))
            return build_keyset_response(
                [],
                limit,
                get_created_at=lambda n: n.created_at,
                get_id=lambda n: n.id,
            )
    if user_id is not None:
        query = query.where(Notification.user_id == user_id)
    if start_date:
        query = query.where(Notification.created_at >= start_date)
    if end_date:
        query = query.where(Notification.created_at <= end_date)

    stmt, _decoded = paginate_keyset(query, Notification.created_at, Notification.id, cursor, limit)
    result = await execute_scoped(
        stmt,
        db=db,
        model=Notification,
        scope=ExplicitTenant(tenant_id, reason="notifications:list_keyset"),
    )
    rows = list(result.unique().scalars().all())
    return build_keyset_response(
        rows,
        limit,
        get_created_at=lambda n: n.created_at,
        get_id=lambda n: n.id,
    )


async def get_notification_by_id(
    db: AsyncSession,
    notification_id: UUID,
    tenant_id: UUID,
    user_id: int | None = None,
) -> Notification | None:
    """Fetch a single notification scoped to ``tenant_id`` (and optionally ``user_id``)."""
    query = select(Notification).where(Notification.id == notification_id)
    if user_id is not None:
        query = query.where(Notification.user_id == user_id)
    result = await execute_scoped(
        query,
        db=db,
        model=Notification,
        scope=ExplicitTenant(tenant_id, reason="legacy-criterion:Notification"),
    )
    return result.scalar_one_or_none()


def html_to_plain_text(html_content: str) -> str:
    """Convert rendered HTML email into a clean plaintext alternative preserving links (P1-E 42.3)."""
    import html as html_lib
    import re

    # Drop <style> and <script> blocks entirely
    text = re.sub(r"<(style|script)\b[^>]*>.*?</\1>", "", html_content, flags=re.IGNORECASE | re.DOTALL)
    # Preserve hyperlinks as "label (url)" unless label already equals url
    def _replace_anchor(match: re.Match[str]) -> str:
        href = match.group(1).strip()
        label = re.sub(r"<[^>]+>", "", match.group(2)).strip()
        if not label or label == href:
            return href
        return f"{label} ({href})"

    text = re.sub(
        r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        _replace_anchor,
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    # Turn block boundaries and line breaks into newlines
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(p|div|li|h[1-6]|tr)>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_lib.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    non_empty = [line for line in lines if line]
    return "\n".join(non_empty)


async def send_email_task(
    ctx: dict[str, Any],
    notification_id: str,
    to_email: str,
    subject: str,
    html_content: str,
    tenant_id: str | None = None,
) -> None:
    """ARQ worker task delivering an email via SMTP with transport + worker-level retries."""
    from src.app.core.db.database import async_session_maker
    from src.app.core.db.rls import rls_context
    from src.app.modules.notifications import NotificationService

    log = _svc_attr("logger", logger)
    provider_factory = _svc_attr("get_email_provider", get_email_provider)
    retry_fn = _svc_attr("with_retry", with_retry)
    service_cls = _svc_attr("NotificationService", NotificationService)

    async with async_session_maker() as db:

        async def _run_with_context() -> None:
            service = service_cls(db)
            provider = provider_factory()
            message = EmailMessage(
                to_email=to_email,
                subject=subject,
                html_content=html_content,
                text_content=html_to_plain_text(html_content),
            )

            try:
                async def _send_with_check() -> bool:
                    result = await provider.send_email(message)
                    if not result:
                        # Identify row by notification_id only (no recipient PII in DLQ text).
                        raise RuntimeError(f"EmailProvider failed to send notification {notification_id}")
                    return bool(result)

                await retry_fn(
                    fn=_send_with_check,
                    max_attempts=3,
                    delay_seconds=1.0,
                    backoff_factor=2.0,
                    exceptions=(RuntimeError, OSError, ConnectionError, TimeoutError),
                )

                await service.mark_sent(UUID(notification_id))
                log.info("email_sent_success", notification_id=notification_id)

            except Exception as e:
                from arq.worker import Retry

                from src.app.core.config import settings

                job_try: int = ctx.get("job_try", 1)
                max_tries = settings.arq.ARQ_MAX_TRIES
                delay = retry_delay(EMAIL_RETRY_DELAYS, job_try, max_tries=max_tries)

                if delay is None:
                    log.error(
                        "email_send_failed",
                        notification_id=notification_id,
                        error=str(e),
                        job_try=job_try,
                        max_tries=max_tries,
                        exc_info=True,
                    )
                    await service.mark_failed(UUID(notification_id), str(e))
                    raise

                log.warning(
                    "email_send_retry_scheduled",
                    notification_id=notification_id,
                    error=str(e),
                    job_try=job_try,
                    max_tries=max_tries,
                    retry_in_seconds=delay,
                )
                raise Retry(defer=delay) from e

        try:
            if tenant_id:
                async with rls_context(db, tenant_id):
                    await _run_with_context()
            else:
                await _run_with_context()
        except Exception:
            raise


async def handle_notification_request_event(data: dict[str, Any]) -> None:
    """Event-bus entry point for ``notification.request`` — shares acceptance sequence with ``send_email``."""
    from src.app.modules.notifications import NotificationService

    log = _svc_attr("logger", logger)
    service_cls = _svc_attr("NotificationService", NotificationService)

    to_email = data.get("to_email")
    template_name = data.get("template_name")
    if not to_email or not template_name:
        log.warning("notification_request_missing_data", data=data)
        return

    tenant_id_str = data.get("tenant_id")
    tenant_id: UUID | None = None
    if tenant_id_str:
        try:
            tenant_id = UUID(str(tenant_id_str))
        except (ValueError, TypeError) as e:
            log.warning("invalid_tenant_id_in_notification_request", tenant_id=tenant_id_str, error=str(e))
            return

    user_id = data.get("user_id")
    actor_user_id = data.get("actor_user_id")
    recipient_user_id = data.get("recipient_user_id")
    context = data.get("context", {})

    from src.app.shared.exceptions import RateLimitExceededError

    try:
        from src.app.core.db.database import local_session
        from src.app.core.db.rls import rls_context

        async with local_session() as db:
            if tenant_id:
                ctx_mgr: Any = rls_context(db, str(tenant_id))
            else:
                from contextlib import nullcontext

                ctx_mgr = nullcontext()

            async with ctx_mgr:
                service = service_cls(db)
                if actor_user_id is None and recipient_user_id is None:
                    await service._accept_notification(tenant_id, to_email, template_name, context, user_id)
                else:
                    await service._accept_notification(
                        tenant_id,
                        to_email,
                        template_name,
                        context,
                        user_id,
                        actor_user_id=actor_user_id,
                        recipient_user_id=recipient_user_id,
                    )

    except RateLimitExceededError:
        # Permanent refusal: FAILED outbox row already committed; acknowledge without ARQ retry.
        log.info(
            "notification_request_rate_limited_not_retried",
            tenant_id=str(tenant_id) if tenant_id else None,
        )
        return

    except Exception as e:
        log.error("failed_to_process_notification_request", error=str(e), exc_info=True)
        raise


__all__ = [
    "EMAIL_RATE_LIMIT_HOUR_WINDOW_SECONDS",
    "EMAIL_RATE_LIMIT_MINUTE_WINDOW_SECONDS",
    "EMAIL_RATE_LIMIT_PER_HOUR",
    "EMAIL_RATE_LIMIT_PER_MINUTE",
    "EMAIL_RETRY_DELAYS",
    "ERROR_KIND_ENQUEUE_ERROR",
    "ERROR_KIND_QUEUE_UNAVAILABLE",
    "ERROR_KIND_RATE_LIMITED",
    "ERROR_KIND_SEND_ERROR",
    "_refusal_wait",
    "check_email_rate_limit",
    "create_and_enqueue_notification",
    "get_notification_by_id",
    "handle_notification_request_event",
    "html_to_plain_text",
    "list_notifications",
    "mark_notification_failed",
    "mark_notification_sent",
    "send_email_task",
    "should_send_notification",
]
