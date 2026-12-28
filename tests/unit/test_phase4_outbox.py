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
    get_outbox_health_snapshot,
    purge_dead_lettered_outbox_events,
)
from src.app.core.events.priority import EventPriority
from src.app.core.worker.functions import cleanup_published_outbox_events_task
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

    @pytest.mark.asyncio
    async def test_get_outbox_health_snapshot_reports_pending_stale_and_dead_lettered(self, outbox_session) -> None:
        session, tenant = outbox_session
        now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)

        empty = await get_outbox_health_snapshot(session, now=now)
        assert (empty.pending_count, empty.stale_pending_count, empty.dead_lettered_count) == (0, 0, 0)
        assert empty.oldest_pending_age_seconds is None

        fresh = await enqueue_outbox_event(
            session,
            event_name="user.created",
            payload={"user_id": 1},
            tenant_id=tenant.id,
        )
        stale = await enqueue_outbox_event(
            session,
            event_name="user.updated",
            payload={"user_id": 2},
            tenant_id=tenant.id,
        )
        dead = await enqueue_outbox_event(
            session,
            event_name="api_key.created",
            payload={"api_key_id": "k_1"},
            tenant_id=tenant.id,
        )
        published = await enqueue_outbox_event(
            session,
            event_name="user.deleted",
            payload={"user_id": 3},
            tenant_id=tenant.id,
        )
        await session.flush()

        fresh.created_at = now - timedelta(seconds=30)
        fresh.next_attempt_at = now + timedelta(seconds=30)
        stale.created_at = now - timedelta(seconds=600)
        stale.next_attempt_at = now - timedelta(seconds=400)
        dead.status = OutboxStatus.DEAD_LETTERED.value
        dead.created_at = now - timedelta(days=2)
        published.status = OutboxStatus.PUBLISHED.value
        published.published_at = now - timedelta(hours=1)
        await session.commit()

        snapshot = await get_outbox_health_snapshot(session, stale_after_seconds=300, now=now)
        assert snapshot.pending_count == 2
        assert snapshot.stale_pending_count == 1
        assert snapshot.dead_lettered_count == 1
        assert snapshot.oldest_pending_age_seconds == pytest.approx(600.0, abs=1.0)

        with pytest.raises(ValueError, match="stale_after_seconds must be >= 0"):
            await get_outbox_health_snapshot(session, stale_after_seconds=-1, now=now)

    @pytest.mark.asyncio
    async def test_purge_dead_lettered_outbox_events_respects_retention_and_status(self, outbox_session) -> None:
        session, tenant = outbox_session
        now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)

        old_dead = await enqueue_outbox_event(
            session, event_name="user.created", payload={"id": 1}, tenant_id=tenant.id
        )
        recent_dead = await enqueue_outbox_event(
            session, event_name="user.updated", payload={"id": 2}, tenant_id=tenant.id
        )
        old_pending = await enqueue_outbox_event(
            session, event_name="user.deleted", payload={"id": 3}, tenant_id=tenant.id
        )
        old_published = await enqueue_outbox_event(
            session, event_name="api_key.deleted", payload={"id": 4}, tenant_id=tenant.id
        )
        await session.flush()

        old_dead.status = OutboxStatus.DEAD_LETTERED.value
        old_dead.created_at = now - timedelta(days=45)
        recent_dead.status = OutboxStatus.DEAD_LETTERED.value
        recent_dead.created_at = now - timedelta(days=5)
        old_pending.status = OutboxStatus.PENDING.value
        old_pending.created_at = now - timedelta(days=45)
        old_published.status = OutboxStatus.PUBLISHED.value
        old_published.created_at = now - timedelta(days=45)
        old_published.published_at = now - timedelta(days=45)
        await session.commit()

        with pytest.raises(ValueError, match="retention_days must be >= 1"):
            await purge_dead_lettered_outbox_events(session, retention_days=0, now=now)

        removed = await purge_dead_lettered_outbox_events(session, retention_days=30, now=now, batch_size=10)
        assert removed == 1

        remaining_ids = {row.id for row in (await session.execute(select(OutboxEvent))).scalars().all()}
        assert old_dead.id not in remaining_ids
        assert remaining_ids == {recent_dead.id, old_pending.id, old_published.id}

    @pytest.mark.asyncio
    async def test_cleanup_task_purges_dead_lettered_and_warns_on_backlog(self, outbox_session) -> None:
        from contextlib import asynccontextmanager

        from src.app.core.events.outbox import OutboxHealthSnapshot

        session, _tenant = outbox_session

        @asynccontextmanager
        async def _fake_bypass(_reason: str):
            yield session

        snapshot = OutboxHealthSnapshot(
            pending_count=3,
            stale_pending_count=1,
            dead_lettered_count=2,
            oldest_pending_age_seconds=420.5,
        )
        with (
            patch("src.app.core.worker.functions.job_bypass_context", side_effect=_fake_bypass),
            patch(
                "src.app.core.events.outbox.purge_published_outbox_events",
                new_callable=AsyncMock,
                return_value=4,
            ) as mock_pub_purge,
            patch(
                "src.app.core.events.outbox.purge_dead_lettered_outbox_events",
                new_callable=AsyncMock,
                return_value=2,
            ) as mock_dlq_purge,
            patch(
                "src.app.core.events.outbox.get_outbox_health_snapshot",
                new_callable=AsyncMock,
                return_value=snapshot,
            ) as mock_snap,
            patch("src.app.core.worker.functions.logger") as mock_logger,
        ):
            summary = await cleanup_published_outbox_events_task({})

        assert mock_pub_purge.await_count == 1
        pub_args, pub_kwargs = mock_pub_purge.await_args
        assert pub_args == (session,)
        assert pub_kwargs["batch_size"] == 1000
        assert pub_kwargs["max_duration_seconds"] == 25.0

        assert mock_dlq_purge.await_count == 1
        dlq_args, dlq_kwargs = mock_dlq_purge.await_args
        assert dlq_args == (session,)
        assert dlq_kwargs["batch_size"] == 1000
        assert 5.0 <= dlq_kwargs["max_duration_seconds"] <= 45.0
        assert pub_kwargs["max_duration_seconds"] + dlq_kwargs["max_duration_seconds"] <= 70.0
        mock_snap.assert_awaited_once_with(session)
        mock_logger.warning.assert_called_once_with(
            "outbox_backlog_detected",
            pending_count=3,
            stale_pending_count=1,
            dead_lettered_count=2,
            oldest_pending_age_seconds=420.5,
        )
        assert "4 published" in summary
        assert "2 dead-lettered" in summary
        assert "stale_pending=1" in summary
        assert "dead_lettered=2" in summary

    @pytest.mark.asyncio
    async def test_outbox_health_snapshot_accepts_naive_now_utc(self, outbox_session) -> None:
        """F-06 regression: naive datetime `now` is normalized to UTC without TypeError."""
        session, tenant = outbox_session
        t0 = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
        row = await enqueue_outbox_event(
            session, event_name="user.created", payload={"user_id": 9}, tenant_id=tenant.id
        )
        await session.flush()
        row.created_at = t0 - timedelta(seconds=120)
        row.next_attempt_at = t0 - timedelta(seconds=120)
        await session.commit()

        naive_now = datetime(2026, 12, 27, 12, 0, 0)
        snapshot = await get_outbox_health_snapshot(session, stale_after_seconds=60, now=naive_now)
        assert snapshot.pending_count == 1
        assert snapshot.stale_pending_count == 1
        assert snapshot.oldest_pending_age_seconds == pytest.approx(120.0, abs=1.0)

    @pytest.mark.asyncio
    async def test_purge_outbox_does_not_delete_row_requeued_between_select_and_delete(self, outbox_session) -> None:
        """F-09 regression: DELETE predicate re-checks status so a re-queued row is never purged."""
        session, tenant = outbox_session
        now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
        row = await enqueue_outbox_event(
            session, event_name="user.created", payload={"id": 77}, tenant_id=tenant.id
        )
        await session.flush()
        row.status = OutboxStatus.DEAD_LETTERED.value
        row.created_at = now - timedelta(days=45)
        await session.commit()

        real_execute = session.execute
        call_count = 0

        async def _execute_with_requeue(stmt, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            res = await real_execute(stmt, *args, **kwargs)
            if call_count == 1:
                row.status = OutboxStatus.PENDING.value
                await session.flush()
            return res

        session.execute = _execute_with_requeue  # type: ignore[method-assign]
        removed = await purge_dead_lettered_outbox_events(session, retention_days=30, now=now, batch_size=10)
        session.execute = real_execute  # type: ignore[method-assign]

        assert removed == 0
        await session.refresh(row)
        assert row.status == OutboxStatus.PENDING.value

    @pytest.mark.asyncio
    async def test_cleanup_task_skips_dlq_purge_when_total_budget_exhausted(self, outbox_session) -> None:
        """F-07 regression: when published purge exhausts the 45s budget, DLQ purge is skipped."""
        from contextlib import asynccontextmanager

        from src.app.core.events.outbox import OutboxHealthSnapshot

        session, _tenant = outbox_session

        @asynccontextmanager
        async def _fake_bypass(_reason: str):
            yield session

        snapshot = OutboxHealthSnapshot(pending_count=0, stale_pending_count=0, dead_lettered_count=0)
        with (
            patch("src.app.core.worker.functions.job_bypass_context", side_effect=_fake_bypass),
            patch("src.app.core.worker.functions.time.monotonic", side_effect=[100.0, 146.5]),
            patch(
                "src.app.core.events.outbox.purge_published_outbox_events",
                new_callable=AsyncMock,
                return_value=10,
            ),
            patch(
                "src.app.core.events.outbox.purge_dead_lettered_outbox_events",
                new_callable=AsyncMock,
                return_value=0,
            ) as mock_dlq_purge,
            patch(
                "src.app.core.events.outbox.get_outbox_health_snapshot",
                new_callable=AsyncMock,
                return_value=snapshot,
            ) as mock_snap,
            patch("src.app.core.worker.functions.logger") as mock_logger,
        ):
            summary = await cleanup_published_outbox_events_task({})

        mock_dlq_purge.assert_not_awaited()
        mock_snap.assert_awaited_once_with(session)
        mock_logger.warning.assert_any_call(
            "outbox_dlq_purge_skipped_budget_exhausted",
            elapsed_seconds=46.5,
            total_budget_seconds=45.0,
        )
        assert "10 published and 0 dead-lettered" in summary
