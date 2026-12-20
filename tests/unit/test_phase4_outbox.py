"""Behavioral & ACID durability verification suite for Phase 4.4.2 (PostgreSQL Transactional Outbox)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.core.db.database import Base
from src.app.core.events.notifications import request_notification
from src.app.core.events.outbox import (
    OutboxEvent,
    OutboxStatus,
    drain_outbox_batch,
    enqueue_outbox_event,
)
from src.app.core.events.priority import EventPriority
from src.app.core.worker.settings import WorkerSettings
from src.app.modules.tenants.models import Tenant


@pytest.fixture
async def outbox_session():
    """In-memory async SQLite session with Tenant and outbox_events tables."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        tenant = Tenant(name="Outbox Org", slug="outbox-org", is_active=True)
        session.add(tenant)
        await session.commit()
        await session.refresh(tenant)
        yield session, tenant

    await engine.dispose()


class TestP442TransactionalOutbox:
    @pytest.mark.asyncio
    async def test_rollback_discards_staged_outbox_event_atomically(self, outbox_session) -> None:
        """ACID guarantee: rolling back the business transaction rolls back the outbox row."""
        session, tenant = outbox_session
        await enqueue_outbox_event(
            session,
            event_name="billing.invoice.paid",
            payload={"invoice_id": "inv_123"},
            tenant_id=tenant.id,
        )
        await session.rollback()

        rows = list((await session.execute(select(OutboxEvent))).scalars().all())
        assert rows == [], "Outbox row must not survive a rolled-back business transaction"

    @pytest.mark.asyncio
    async def test_commit_and_drain_publishes_and_marks_published(self, outbox_session) -> None:
        session, tenant = outbox_session
        staged = await enqueue_outbox_event(
            session,
            event_name="webhook.trigger",
            payload={"event": "user.created", "user_id": 42},
            tenant_id=tenant.id,
            priority=EventPriority.CRITICAL,
            idempotency_key="wh:user.created:42",
        )
        await session.commit()

        # Idempotent re-enqueue returns existing row without creating a duplicate.
        dup = await enqueue_outbox_event(
            session,
            event_name="webhook.trigger",
            payload={"event": "user.created", "user_id": 42},
            tenant_id=tenant.id,
            idempotency_key="wh:user.created:42",
        )
        assert dup.id == staged.id

        delivered: list[tuple[str, dict, EventPriority]] = []

        async def _publisher(name: str, payload: dict, priority: EventPriority) -> None:
            delivered.append((name, payload, priority))

        result = await drain_outbox_batch(session, publisher=_publisher)
        assert result.claimed == 1
        assert result.published == 1
        assert result.retried == 0
        assert result.dead_lettered == 0
        assert len(delivered) == 1
        assert delivered[0][0] == "webhook.trigger"
        assert delivered[0][1]["user_id"] == 42
        assert delivered[0][1]["tenant_id"] == str(tenant.id)
        assert delivered[0][2] == EventPriority.CRITICAL

        await session.refresh(staged)
        assert staged.status == OutboxStatus.PUBLISHED.value
        assert staged.published_at is not None
        assert staged.attempts == 1
        assert staged.last_error is None

        # Second drain is a clean no-op.
        second = await drain_outbox_batch(session, publisher=_publisher)
        assert second.claimed == 0

    @pytest.mark.asyncio
    async def test_transient_failures_backoff_then_dead_letter_at_max_attempts(self, outbox_session) -> None:
        session, tenant = outbox_session
        t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
        row = await enqueue_outbox_event(
            session,
            event_name="notification.request",
            payload={"to_email": "a@example.com", "template_name": "welcome"},
            tenant_id=tenant.id,
            max_attempts=2,
        )
        row.next_attempt_at = t0
        await session.commit()

        async def _boom(name: str, payload: dict, priority: EventPriority) -> None:
            raise RuntimeError("redis temporarily unreachable")

        # Attempt 1 -> retried with +30s backoff
        res1 = await drain_outbox_batch(session, publisher=_boom, now=t0)
        assert (res1.claimed, res1.retried, res1.dead_lettered) == (1, 1, 0)
        await session.refresh(row)
        assert row.status == OutboxStatus.PENDING.value
        assert row.attempts == 1
        assert "redis temporarily unreachable" in (row.last_error or "")

        # Before backoff expires -> skipped
        res_early = await drain_outbox_batch(session, publisher=_boom, now=t0 + timedelta(seconds=10))
        assert res_early.claimed == 0

        # Attempt 2 (at max_attempts) -> terminally dead_lettered
        res2 = await drain_outbox_batch(session, publisher=_boom, now=t0 + timedelta(seconds=35))
        assert (res2.claimed, res2.retried, res2.dead_lettered) == (1, 0, 1)
        await session.refresh(row)
        assert row.status == OutboxStatus.DEAD_LETTERED.value
        assert row.attempts == 2

    @pytest.mark.asyncio
    async def test_request_notification_with_db_writes_outbox_without_touching_event_bus(
        self, outbox_session
    ) -> None:
        session, tenant = outbox_session
        with patch("src.app.core.events.notifications.event_bus.publish", new_callable=AsyncMock) as mock_pub:
            await request_notification(
                to_email="user@example.com",
                template_name="invitation",
                context={"token": "abc"},
                tenant_id=tenant.id,
                db=session,
                idempotency_key="invite:abc",
            )
            await session.commit()

        mock_pub.assert_not_awaited()
        rows = list((await session.execute(select(OutboxEvent))).scalars().all())
        assert len(rows) == 1
        assert rows[0].event_name == "notification.request"
        assert rows[0].payload["to_email"] == "user@example.com"
        assert rows[0].payload["template_name"] == "invitation"
        assert rows[0].idempotency_key == "invite:abc"

    def test_drain_outbox_events_task_registered_in_worker_functions_and_cron(self) -> None:
        fn_names = {getattr(f, "__name__", "") for f in WorkerSettings.functions}
        cron_names = {getattr(c.coroutine, "__name__", "") for c in WorkerSettings.cron_jobs}
        assert "drain_outbox_events_task" in fn_names
        assert "drain_outbox_events_task" in cron_names
