"""Regression tests for Priority 3 — LOW (items 4.3 and 6.3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

# =============================================================================
# [4.3] Friendly UUID(tenant_id) error, None tenant_id guard in recovery, and
#       flush_audit_logs_task multi-batch execution under bypass_rls (2.1)
# =============================================================================


class TestP3WorkerAndRecovery:
    @pytest.mark.asyncio
    async def test_deliver_webhook_task_malformed_tenant_id_raises_clear_value_error(self) -> None:
        from src.app.core.worker.functions import deliver_webhook_task

        with pytest.raises(ValueError, match=r"Invalid UUID format for tenant_id: 'not-a-uuid'"):
            await deliver_webhook_task(
                ctx={"job_id": "test-job-p3"},  # type: ignore[arg-type]
                delivery_id=str(uuid4()),
                tenant_id="not-a-uuid",
            )

    @pytest.mark.asyncio
    async def test_recover_stuck_deliveries_passes_none_when_tenant_id_is_none(self) -> None:
        from contextlib import asynccontextmanager

        from src.app.modules.webhooks.delivery import recover_stuck_deliveries

        did = uuid4()
        mock_db = AsyncMock()
        select_res = MagicMock()
        select_res.scalars.return_value.all.return_value = [SimpleNamespace(id=did, tenant_id=None)]
        update_res = MagicMock(rowcount=1)
        mock_db.execute = AsyncMock(side_effect=[select_res, update_res])
        mock_db.commit = AsyncMock()

        @asynccontextmanager
        async def _fake_db_ctx() -> Any:
            yield mock_db

        @asynccontextmanager
        async def _fake_bypass(*_args: Any, **_kwargs: Any) -> Any:
            yield

        fake_redis = AsyncMock()
        fake_redis.enqueue_job = AsyncMock(return_value=object())

        with (
            patch("src.app.modules.webhooks.delivery.get_db_context", _fake_db_ctx),
            patch("src.app.modules.webhooks.delivery.bypass_rls", _fake_bypass),
            patch("src.app.modules.webhooks.delivery._claim_recovery_locks", new=AsyncMock(return_value={did: "tok"})),
            patch("src.app.core.cache.client.cache_client.release_lock_if_owned", new=AsyncMock(return_value=True)),
        ):
            recovered = await recover_stuck_deliveries({"redis": fake_redis})

        assert recovered == 1
        fake_redis.enqueue_job.assert_awaited_once()
        assert fake_redis.enqueue_job.await_args.kwargs["tenant_id"] is None

    @pytest.mark.asyncio
    async def test_flush_audit_logs_task_multi_batch_preserves_rls_bypass_after_commits(self) -> None:
        from src.app.core.db.rls import restore_session_rls_on_begin
        from src.app.core.worker.functions import flush_audit_logs_task

        class _FakeSyncSession:
            def __init__(self) -> None:
                self.info: dict[str, Any] = {"rls_bypass": True}

        sync_session = _FakeSyncSession()
        exec_calls: list[tuple[str, Any]] = []

        class _FakePgConn:
            dialect = SimpleNamespace(name="postgresql")
            info: dict[str, Any] = {}

            def execute(self, stmt: Any, params: Any = None) -> None:
                exec_calls.append((str(stmt), params))

        fake_db = MagicMock()
        batch_counts = iter([100, 50, 0])

        async def _fake_flush(*, max_flush_per_run: int, db: Any) -> int:
            assert db is fake_db
            # Simulate SQLAlchemy starting a fresh transaction after each batch commit
            restore_session_rls_on_begin(sync_session, None, _FakePgConn())
            return next(batch_counts)

        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=fake_db)
        ctx.__aexit__ = AsyncMock(return_value=False)

        collabs = SimpleNamespace(
            audit_log_max_flush_per_run=500,
            flush_audit_log_buffer=_fake_flush,
        )

        with (
            patch("src.app.core.worker.functions.job_bypass_context", return_value=ctx),
            patch("src.app.core.worker.functions.require_feature_collaborators", return_value=collabs),
        ):
            msg = await flush_audit_logs_task({})

        assert msg == "Flushed 150 audit logs."
        # Every new transaction across the 3 batch iterations re-applied app.bypass_rls
        assert len(exec_calls) == 3
        assert all("app.bypass_rls" in sql for sql, _ in exec_calls)


# =============================================================================
# [6.3] Dormant circuit_error branch aligned with W4 FIX (no attempt increment)
# =============================================================================


class TestP3WebhookCircuitErrorBranch:
    @pytest.mark.asyncio
    async def test_circuit_error_defers_without_incrementing_attempt_count_or_marking_failed(self) -> None:
        from src.app.core.utils.circuit_breaker import CircuitBreakerOpen
        from src.app.modules.webhooks.delivery import _record_delivery_outcome
        from src.app.modules.webhooks.models import WebhookDeliveryStatus

        tid = uuid4()
        did = uuid4()
        delivery = SimpleNamespace(
            id=did,
            tenant_id=tid,
            attempt_count=5,  # Already at max attempts — must NOT flip to FAILED
            status=WebhookDeliveryStatus.PENDING,
            next_retry_at=None,
            response_body=None,
            error_message=None,
        )
        err = CircuitBreakerOpen("webhook:ep1", 30.0)

        before = datetime.now(UTC)
        scheduled = await _record_delivery_outcome(
            db=AsyncMock(),
            delivery=delivery,  # type: ignore[arg-type]
            breaker=AsyncMock(),
            probe_claimed=None,
            response=None,
            circuit_error=err,
            http_error=None,
        )

        assert delivery.attempt_count == 5
        assert delivery.status == WebhookDeliveryStatus.PENDING
        assert delivery.next_retry_at is not None
        assert delivery.next_retry_at >= before + timedelta(seconds=20)
        assert scheduled is not None
        assert scheduled[0] == did
        assert scheduled[1] >= 1
        assert scheduled[2] == tid
