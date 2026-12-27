"""Notification event dispatch helper.

Allows decoupled event-based notification requests without cross-module imports.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import UUID

from src.app.core.events import EventPriority, enqueue_outbox_event, event_bus
from src.app.core.logger import get_logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger(__name__)


def build_frontend_token_url(
    frontend_url: str | None,
    path: str,
    token: str,
    *,
    param: str = "token",
) -> str:
    """Assemble a frontend token link with normalized slashes and percent-encoded token (P0-C 42.2 / P1-15)."""
    base = (frontend_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("FRONTEND_URL is not configured; cannot build frontend token link")
    normalized_path = path if path.startswith("/") else f"/{path}"
    return f"{base}{normalized_path}?{param}={quote(token, safe='')}"


async def request_notification(
    to_email: str,
    template_name: str,
    context: dict[str, Any] | None = None,
    tenant_id: UUID | str | None = None,
    user_id: int | None = None,
    priority: EventPriority = EventPriority.NORMAL,
    *,
    actor_user_id: int | None = None,
    recipient_user_id: int | None = None,
    db: AsyncSession | None = None,
    idempotency_key: str | None = None,
) -> None:
    """Standardized entrypoint to dispatch a notification via transactional outbox or event bus.

    When ``db`` is supplied (P4.4.2 / P0-C 42.2), stages an ACID ``OutboxEvent``
    inside the caller's open transaction so the notification cannot be lost if
    Redis is down or if the transaction rolls back. Production callers MUST
    supply ``db``; omitting ``db`` falls back to direct ``event_bus.publish``
    for legacy compatibility and emits a structured warning.
    """
    payload: dict[str, Any] = {
        "to_email": to_email,
        "template_name": template_name,
        "context": context or {},
        "tenant_id": str(tenant_id) if tenant_id else None,
        "user_id": user_id,
    }
    if actor_user_id is not None:
        payload["actor_user_id"] = actor_user_id
    if recipient_user_id is not None:
        payload["recipient_user_id"] = recipient_user_id
    effective_priority = priority or EventPriority.NORMAL
    if db is not None:
        await enqueue_outbox_event(
            db,
            event_name="notification.request",
            payload=payload,
            tenant_id=tenant_id,
            priority=effective_priority,
            idempotency_key=idempotency_key,
        )
        return
    logger.warning(
        "notification_dispatched_without_outbox",
        template_name=template_name,
        tenant_id=payload["tenant_id"],
    )
    await event_bus.publish("notification.request", payload, priority=effective_priority)


__all__ = ["build_frontend_token_url", "request_notification"]
