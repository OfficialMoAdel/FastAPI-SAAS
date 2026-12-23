"""Regression tests for P1 Batch 4 (1.2, 6.1, 4.1, 4.2, 13.3)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from arq.worker import Retry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.core import events as events_pkg
from src.app.core.db.database import Base
from src.app.core.events.outbox import (
    OUTBOX_DEFAULT_BATCH_SIZE,
    OUTBOX_DEFAULT_MAX_DURATION_SECONDS,
    OutboxEvent,
    OutboxStatus,
    drain_outbox_batch,
    enqueue_outbox_event,
)
from src.app.core.events.worker import process_event_handler
from src.app.core.utils.circuit_breaker import CircuitState
from src.app.modules.tenants.models import Tenant
from src.app.modules.webhooks.delivery import (
    _defer_for_open_circuit,
    recover_stuck_deliveries,
)
from src.app.modules.webhooks.service import handle_webhook_trigger_event

# ---------------------------------------------------------------------------
# 1.2: Atomic guarded claim UPDATE + commit BEFORE enqueue, bucketed _job_id & None check
# ---------------------------------------------------------------------------


class TestP1412WebhookRecoveryAtomicity:
    @pytest.mark.asyncio
    async def test_claims_and_commits_before_enqueue_and_uses_bucketed_job_id(self) -> None:
        order: list[str] = []
        delivery = SimpleNamespace(id=uuid4(), tenant_id=uuid4())

        select_res = MagicMock()
        select_res.scalars.return_value.all.return_value = [delivery]
        update_res = MagicMock()
        update_res.rowcount = 1
        captured_update_sql: list[str] = []

        async def _execute(stmt: Any) -> Any:
            if getattr(stmt, "is_update", False):
                order.append("update")
                captured_update_sql.append(str(stmt.compile()))
                return update_res
            return select_res

        async def _commit() -> None:
            order.append("commit")

        async def _enqueue(*args: Any, **kwargs: Any) -> Any:
            order.append("enqueue")
            return MagicMock()

        db = AsyncMock()
        db.execute.side_effect = _execute
        db.commit.side_effect = _commit
        redis = AsyncMock()
        redis.enqueue_job.side_effect = _enqueue

        @asynccontextmanager
        async def _db_ctx():
            yield db

        @asynccontextmanager
        async def _bypass(_db: Any, reason: str):
            yield _db

        cache = AsyncMock()
        cache.client = None

        with (
            patch("src.app.modules.webhooks.delivery.get_db_context", _db_ctx),
            patch("src.app.modules.webhooks.delivery.bypass_rls", _bypass),
            patch("src.app.core.cache.client.cache_client", cache),
        ):
            recovered = await recover_stuck_deliveries({"redis": redis})

        assert recovered == 1
        assert order == ["update", "commit", "enqueue"]
        assert "status" in captured_update_sql[0].lower()
        assert "coalesce" in captured_update_sql[0].lower()
        job_id = redis.enqueue_job.await_args.kwargs["_job_id"]
        assert job_id.startswith(f"recover_webhook_{delivery.id}_")
        assert job_id != f"recover_webhook_{delivery.id}"

    @pytest.mark.asyncio
    async def test_skips_enqueue_when_guarded_update_loses_race_or_arq_returns_none(self) -> None:
        d1 = SimpleNamespace(id=uuid4(), tenant_id=uuid4())
        d2 = SimpleNamespace(id=uuid4(), tenant_id=uuid4())

        select_res = MagicMock()
        select_res.scalars.return_value.all.return_value = [d1, d2]
        lost_race = MagicMock(rowcount=0)
        won_race = MagicMock(rowcount=1)
        update_outcomes = iter([lost_race, won_race])

        async def _execute(stmt: Any) -> Any:
            if getattr(stmt, "is_update", False):
                return next(update_outcomes)
            return select_res

        db = AsyncMock()
        db.execute.side_effect = _execute
        redis = AsyncMock()
        # ARQ returns None for d2 (already queued in this 5m bucket) -> recovered must stay 0.
        redis.enqueue_job = AsyncMock(return_value=None)

        @asynccontextmanager
        async def _db_ctx():
            yield db

        @asynccontextmanager
        async def _bypass(_db: Any, reason: str):
            yield _db

        cache = AsyncMock()
        cache.client = None

        with (
            patch("src.app.modules.webhooks.delivery.get_db_context", _db_ctx),
            patch("src.app.modules.webhooks.delivery.bypass_rls", _bypass),
            patch("src.app.core.cache.client.cache_client", cache),
        ):
            recovered = await recover_stuck_deliveries({"redis": redis})

        assert recovered == 0
        # Only d2 (which won the DB claim) attempted enqueue; d1 never enqueued.
        redis.enqueue_job.assert_awaited_once()
        assert redis.enqueue_job.await_args.kwargs["delivery_id"] == str(d2.id)


# ---------------------------------------------------------------------------
# 6.1: HALF_OPEN probe-in-flight deferral uses jittered 5-15s wait instead of 1s loop
# ---------------------------------------------------------------------------


class TestP1461HalfOpenProbeDeferral:
    def test_half_open_probe_in_flight_defers_5_to_17s_instead_of_1s(self) -> None:
        import time

        delivery = SimpleNamespace(next_retry_at=None, response_body=None)
        breaker = SimpleNamespace(
            state=CircuitState.HALF_OPEN,
            recovery_timeout=60.0,
            last_failure_time=time.time() - 120.0,
        )

        delay = _defer_for_open_circuit(delivery, breaker, uuid4())

        assert delay >= 5
        assert delay <= 17
        assert delivery.next_retry_at is not None
        assert "half-open" in (delivery.response_body or "").lower()


# ---------------------------------------------------------------------------
# 4.1: handle_webhook_trigger_event binds PostgreSQL RLS via job_tenant_context
# ---------------------------------------------------------------------------


class TestP1441WebhookTriggerRlsContext:
    @pytest.mark.asyncio
    async def test_handle_webhook_trigger_event_uses_job_tenant_context(self) -> None:
        tenant_id = uuid4()
        bound_ids: list[Any] = []
        fake_db = AsyncMock()

        @asynccontextmanager
        async def _fake_job_tenant_ctx(tid: Any):
            bound_ids.append(tid)
            yield fake_db

        with (
            patch("src.app.core.worker.rls_context.job_tenant_context", _fake_job_tenant_ctx),
            patch("src.app.modules.webhooks.service.WebhookService.trigger_webhooks", AsyncMock()) as trigger_spy,
        ):
            await handle_webhook_trigger_event(
                {
                    "tenant_id": str(tenant_id),
                    "event_type": "invoice.paid",
                    "payload": {"amount": 4900},
                }
            )

        assert bound_ids == [tenant_id]
        trigger_spy.assert_awaited_once_with(tenant_id, "invoice.paid", {"amount": 4900})


# ---------------------------------------------------------------------------
# 4.2: Runtime AttributeError inside event handler retries instead of instant DLQ
# ---------------------------------------------------------------------------


class TestP1442EventWorkerAttributeErrorRetry:
    @pytest.mark.asyncio
    async def test_runtime_attribute_error_inside_handler_retries_instead_of_permanent_dlq(self) -> None:
        async def _buggy_handler(data: dict[str, Any]) -> None:
            raise AttributeError("'NoneType' object has no attribute 'get'")

        stub_module = SimpleNamespace(handler=_buggy_handler)
        with (
            patch("importlib.import_module", return_value=stub_module),
            patch.object(events_pkg.event_bus, "add_to_dlq", AsyncMock()) as dlq_spy,
        ):
            with pytest.raises(Retry):
                await process_event_handler({"job_try": 1}, "evt.test", "tests.stub", "handler", {})

        dlq_spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_handler_attribute_on_module_still_dead_letters_immediately(self) -> None:
        stub_module = SimpleNamespace()  # no 'missing_handler' attribute
        with (
            patch("importlib.import_module", return_value=stub_module),
            patch.object(events_pkg.event_bus, "add_to_dlq", AsyncMock()) as dlq_spy,
        ):
            await process_event_handler({"job_try": 1}, "evt.test", "tests.stub", "missing_handler", {})

        dlq_spy.assert_awaited_once()
        assert "Permanent Error" in dlq_spy.await_args.kwargs["error"]


# ---------------------------------------------------------------------------
# 13.3: Smaller outbox batch size & wall-clock budget commits early before ARQ timeout
# ---------------------------------------------------------------------------


class TestP14133OutboxBatchAndTimeBudget:
    def test_outbox_defaults_are_bounded_below_arq_60s_timeout(self) -> None:
        assert OUTBOX_DEFAULT_BATCH_SIZE <= 20
        assert 0 < OUTBOX_DEFAULT_MAX_DURATION_SECONDS < 60.0

    @pytest.mark.asyncio
    async def test_drain_outbox_stops_at_wall_clock_budget_and_commits_processed_rows(self) -> None:
        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with maker() as session:
                tenant = Tenant(name="Budget Org", slug="budget-org", is_active=True)
                session.add(tenant)
                await session.commit()
                await session.refresh(tenant)

                t0 = datetime.now(UTC) - timedelta(seconds=5)
                for i in range(4):
                    row = await enqueue_outbox_event(
                        session,
                        event_name="webhook.trigger",
                        payload={"idx": i},
                        tenant_id=tenant.id,
                    )
                    row.next_attempt_at = t0
                await session.commit()

                published_indices: list[int] = []

                async def _slow_publish(name: str, payload: dict[str, Any], priority: Any) -> None:
                    published_indices.append(payload["idx"])
                    await asyncio.sleep(0.05)

                # Tight 0.03s budget: row 0 publishes (takes 0.05s), then loop breaks
                # cleanly before row 1 and commits row 0 as PUBLISHED.
                res = await drain_outbox_batch(
                    session,
                    batch_size=10,
                    publisher=_slow_publish,
                    max_duration_seconds=0.03,
                )

                assert res.claimed == 1
                assert res.published == 1
                assert len(published_indices) == 1

                rows = list((await session.execute(select(OutboxEvent))).scalars().all())
                statuses = [r.status for r in rows]
                assert statuses.count(OutboxStatus.PUBLISHED.value) == 1
                assert statuses.count(OutboxStatus.PENDING.value) == 3
        finally:
            await engine.dispose()
