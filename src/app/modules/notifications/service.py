"""Notification service coordinator & compatibility facade (P4.2.1).

Focused implementations live in sibling modules:
- :mod:`src.app.modules.notifications.templates` — Jinja2 sandbox, boot validation, override CRUD
- :mod:`src.app.modules.notifications.sender` — rate limiting, preferences, outbox enqueue, SMTP delivery
- :mod:`src.app.modules.notifications.recovery` — ARQ liveness checks and stuck-notification recovery sweep
"""

from __future__ import annotations

import asyncio  # noqa: F401 - re-exported for test seams
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.app.clients.notifications import EmailMessage, SMTPProvider, get_email_provider  # noqa: F401
from src.app.core.security.rate_policy import consume, window_reset_seconds  # noqa: F401
from src.app.core.utils.retry import with_retry  # noqa: F401
from src.app.modules.notifications import templates as _templates
from src.app.modules.notifications.models import EmailTemplateOverride, Notification, NotificationStatus
from src.app.modules.notifications.recovery import (  # noqa: F401
    ERROR_KIND_RECOVERY_EXHAUSTED,
    NOTIFICATION_MAX_PENDING_AGE_HOURS,
    NOTIFICATION_MAX_RECOVERY_RETRIES,
    NOTIFICATION_RECOVERY_BATCH_SIZE,
    NOTIFICATION_RECOVERY_MIN_AGE_MINUTES,
    _notification_job_is_live,
    _notifications_jobs_live,
    recover_stuck_notifications,
)
from src.app.modules.notifications.sender import (  # noqa: F401
    EMAIL_RATE_LIMIT_HOUR_WINDOW_SECONDS,
    EMAIL_RATE_LIMIT_MINUTE_WINDOW_SECONDS,
    EMAIL_RATE_LIMIT_PER_HOUR,
    EMAIL_RATE_LIMIT_PER_MINUTE,
    EMAIL_RETRY_DELAYS,
    ERROR_KIND_ENQUEUE_ERROR,
    ERROR_KIND_QUEUE_UNAVAILABLE,
    ERROR_KIND_RATE_LIMITED,
    ERROR_KIND_SEND_ERROR,
    _refusal_wait,
    check_email_rate_limit,
    create_and_enqueue_notification,
    get_notification_by_id,
    handle_notification_request_event,
    list_notifications,
    list_notifications_keyset,
    mark_notification_failed,
    mark_notification_sent,
    send_email_task,
    should_send_notification,
)
from src.app.modules.notifications.template_cache import (  # noqa: F401
    get_cached_template,
    invalidate_template_cache,
    store_cached_template,
)
from src.app.modules.notifications.templates import (  # noqa: F401
    _COMPILED_TEMPLATE_CACHE,
    _MAX_CACHED_TEMPLATES,
    AUTH_CRITICAL_TEMPLATES,
    REQUIRED_EMAIL_TEMPLATES,
    TEMPLATE_DIR,
    jinja_env,
    render_template_source,
    validate_override_content,
    validate_required_email_templates,
)

logger = get_logger(__name__)


class NotificationService:
    """Coordinator for email templates, rate-limited outbox enqueue, and history queries."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_template_content(self, tenant_id: UUID | None, template_name: str) -> tuple[str, str]:
        return await _templates.get_template_content(self.db, tenant_id, template_name)

    async def render_template(
        self, tenant_id: UUID | None, template_name: str, context: dict[str, Any]
    ) -> tuple[str, str]:
        subject, template_content = await self.get_template_content(tenant_id, template_name)
        return subject, render_template_source(template_content, context)

    async def _rate_limited(
        self, tenant_id: UUID | None, to_email: str, template_name: str | None = None
    ) -> tuple[str, int] | None:
        return await check_email_rate_limit(tenant_id, to_email, template_name)

    async def _create_and_enqueue(
        self,
        tenant_id: UUID | None,
        to_email: str,
        template_name: str,
        context: dict[str, Any],
        user_id: int | None = None,
    ) -> Notification:
        return await create_and_enqueue_notification(
            self.db, render_fn=self.render_template, tenant_id=tenant_id, to_email=to_email,
            template_name=template_name, context=context, user_id=user_id,
        )

    async def _accept_notification(
        self,
        tenant_id: UUID | None,
        to_email: str,
        template_name: str,
        context: dict[str, Any],
        user_id: int | None = None,
        *,
        actor_user_id: int | None = None,
        recipient_user_id: int | None = None,
    ) -> Notification | None:
        """Shared acceptance sequence (preferences -> rate limit -> outbox enqueue).

        P0-C (28.1): Separates ``actor_user_id`` (audit/history attribution on
        the ``Notification`` row) from ``recipient_user_id`` (the sole subject
        of preference and quiet-hour checks). Legacy callers passing only
        ``user_id`` retain self-notification semantics.
        """
        attribution_user_id = actor_user_id if actor_user_id is not None else user_id
        preference_user_id = (
            recipient_user_id if (recipient_user_id is not None or actor_user_id is not None) else user_id
        )

        if preference_user_id and template_name not in AUTH_CRITICAL_TEMPLATES:
            if not await self.should_send_notification(preference_user_id, template_name):
                logger.info(
                    "notification_skipped_by_user_preferences",
                    user_id=preference_user_id,
                    template_name=template_name,
                )
                return None

        refusal = await self._rate_limited(tenant_id, to_email, template_name)
        if refusal is not None:
            from src.app.shared.exceptions import RateLimitExceededError

            limit_reason, retry_after = refusal
            logger.warning(
                "notification_rate_limit_exceeded",
                tenant_id=str(tenant_id),
                reason=limit_reason,
                retry_after=retry_after,
            )
            notification = Notification(
                tenant_id=tenant_id,
                user_id=attribution_user_id,
                template_name=template_name,
                to_email=to_email,
                subject=f"Rate limited: {template_name}",
                status=NotificationStatus.FAILED,
            )
            notification.error_message = f"Rate limit exceeded: {limit_reason}"
            notification.error_kind = ERROR_KIND_RATE_LIMITED
            self.db.add(notification)
            await self.db.commit()
            raise RateLimitExceededError(f"Rate limit exceeded: {limit_reason}", retry_after=retry_after)

        return await self._create_and_enqueue(tenant_id, to_email, template_name, context, attribution_user_id)

    async def send_email(
        self,
        tenant_id: UUID | None,
        to_email: str,
        template_name: str,
        context: dict[str, Any],
        user_id: int | None = None,
        *,
        actor_user_id: int | None = None,
        recipient_user_id: int | None = None,
    ) -> Notification | None:
        return await self._accept_notification(
            tenant_id, to_email, template_name, context, user_id,
            actor_user_id=actor_user_id, recipient_user_id=recipient_user_id,
        )

    async def mark_sent(self, notification_id: UUID) -> None:
        await mark_notification_sent(self.db, notification_id)

    async def mark_failed(self, notification_id: UUID, error_message: str) -> None:
        await mark_notification_failed(self.db, notification_id, error_message)

    async def get_notifications(
        self,
        tenant_id: UUID,
        user_id: int | None = None,
        status: NotificationStatus | str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[Notification]]:
        return await list_notifications(
            self.db, tenant_id, user_id=user_id, status=status,
            start_date=start_date, end_date=end_date, limit=limit, offset=offset,
        )

    async def get_notifications_keyset(
        self,
        tenant_id: UUID,
        *,
        user_id: int | None = None,
        status: NotificationStatus | str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        return await list_notifications_keyset(
            self.db, tenant_id, user_id=user_id, status=status,
            start_date=start_date, end_date=end_date, cursor=cursor, limit=limit,
        )

    async def get_notification(
        self, notification_id: UUID, tenant_id: UUID, user_id: int | None = None
    ) -> Notification | None:
        return await get_notification_by_id(self.db, notification_id, tenant_id, user_id=user_id)

    async def should_send_notification(
        self, user_id: int, notification_type: str, current_time: datetime | None = None
    ) -> bool:
        return await should_send_notification(self.db, user_id, notification_type, current_time=current_time)

    async def list_template_overrides(
        self, tenant_id: UUID, limit: int = 100, offset: int = 0
    ) -> list[EmailTemplateOverride]:
        return await _templates.list_template_overrides(self.db, tenant_id, limit=limit, offset=offset)

    @staticmethod
    def _validate_override_content(template_name: str, content: str) -> None:
        validate_override_content(template_name, content)

    async def create_template_override(
        self, tenant_id: UUID, template_name: str, subject_override: str | None, content: str
    ) -> EmailTemplateOverride:
        return await _templates.upsert_template_override(
            self.db, tenant_id, template_name, subject_override, content
        )

    async def delete_template_override(self, tenant_id: UUID, template_name: str) -> bool:
        return await _templates.delete_template_override(self.db, tenant_id, template_name)
