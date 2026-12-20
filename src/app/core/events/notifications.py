"""Notification event dispatch helper.

Allows decoupled event-based notification requests without cross-module imports.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from src.app.core.events import EventPriority, enqueue_outbox_event, event_bus

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def request_notification(
    to_email: str,
    template_name: str,
    context: dict[str, Any] | None = None,
    tenant_id: UUID | str | None = None,
    user_id: int | None = None,
    priority: EventPriority = EventPriority.NORMAL,
    *,
    db: AsyncSession | None = None,
    idempotency_key: str | None = None,
) -> None:
    """Standardized entrypoint to dispatch a notification via transactional outbox or event bus.

    When ``db`` is supplied (P4.4.2), stages an ACID ``OutboxEvent`` inside the
    caller's open transaction so the notification cannot be lost if Redis is
    down or if the transaction rolls back. When ``db`` is omitted, publishes
    directly to ``event_bus`` for backward compatibility.
    """
    payload: dict[str, Any] = {
        "to_email": to_email,
        "template_name": template_name,
        "context": context or {},
        "tenant_id": str(tenant_id) if tenant_id else None,
        "user_id": user_id,
    }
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
    await event_bus.publish("notification.request", payload, priority=effective_priority)


__all__ = ["request_notification"]
