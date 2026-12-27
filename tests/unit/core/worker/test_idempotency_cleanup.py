"""Unit tests for ARQ daily idempotency_keys cleanup cron registration and execution."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app.core.config import settings
from src.app.core.worker.functions import ENQUEUED_JOB_NAMES, cleanup_expired_idempotency_keys_task
from src.app.core.worker.settings import CORE_TASKS, LowPriorityWorkerSettings, WorkerSettings


def test_cleanup_expired_idempotency_keys_task_registration() -> None:
    core_names = {getattr(fn, "__name__", str(fn)) for fn in CORE_TASKS}
    fn_names = {getattr(fn, "__name__", str(fn)) for fn in WorkerSettings.functions}
    cron_map = {getattr(c.coroutine, "__name__", str(c.coroutine)): c for c in WorkerSettings.cron_jobs}

    assert "cleanup_expired_idempotency_keys_task" in core_names
    assert "cleanup_expired_idempotency_keys_task" in fn_names
    assert "cleanup_expired_idempotency_keys_task" in cron_map
    assert "cleanup_expired_idempotency_keys_task" not in ENQUEUED_JOB_NAMES
    assert LowPriorityWorkerSettings.cron_jobs == []

    cron_job = cron_map["cleanup_expired_idempotency_keys_task"]
    assert cron_job.hour == 3
    assert cron_job.minute == 45
    assert cron_job.timeout_s == 60


@pytest.mark.asyncio
async def test_cleanup_expired_idempotency_keys_task_runs_under_bypass_rls() -> None:
    fake_db = MagicMock()
    recorded_reasons: list[str] = []

    @asynccontextmanager
    async def _fake_bypass(reason: str):
        recorded_reasons.append(reason)
        yield fake_db

    with (
        patch("src.app.core.worker.functions.job_bypass_context", side_effect=_fake_bypass),
        patch(
            "src.app.core.idempotency.store.IdempotencyStore.purge_expired",
            new=AsyncMock(return_value=7),
        ) as mock_purge,
    ):
        result = await cleanup_expired_idempotency_keys_task({})

    assert result == "Purged 7 expired idempotency keys."
    assert recorded_reasons == ["Daily cleanup of expired idempotency_keys rows"]
    mock_purge.assert_awaited_once_with(
        fake_db,
        batch_size=settings.idempotency.IDEMPOTENCY_CLEANUP_BATCH_SIZE,
    )
