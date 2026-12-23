"""Regression tests for Priority 2 Batch 3 (items 1.3, 10.4, 13.4, 19.4)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

# =============================================================================
# [1.3] Webhook secret rotation fallback + grace=0 clear + retry tenant_id
# =============================================================================


class TestP2Batch3Webhooks:
    @pytest.mark.asyncio
    async def test_rotate_signing_secret_falls_back_to_legacy_secret_and_clears_on_zero_grace(self) -> None:
        from src.app.core.security.encryption import encrypt_data
        from src.app.modules.webhooks.models import WebhookEndpoint
        from src.app.modules.webhooks.service import WebhookService

        db = AsyncMock()
        svc = WebhookService(db)
        tid = uuid4()
        eid = uuid4()
        legacy_enc = encrypt_data("legacy_secret_value_for_webhook_rotation_test_1234")

        endpoint = WebhookEndpoint(
            tenant_id=tid,
            url="https://example.com/hook",
            event_type="test.event",
            secret=legacy_enc,
            signing_secret=None,
            is_active=True,
        )
        endpoint.id = eid

        res_mock = MagicMock()
        res_mock.scalar_one_or_none.return_value = endpoint
        db.execute = AsyncMock(return_value=res_mock)

        with patch.object(svc, "_invalidate_endpoints_cache", new=AsyncMock()):
            await svc.rotate_signing_secret(endpoint_id=eid, tenant_id=tid, grace_period_seconds=300)
            assert endpoint.old_signing_secret == legacy_enc
            assert endpoint.old_secret_expires_at is not None

            await svc.rotate_signing_secret(endpoint_id=eid, tenant_id=tid, grace_period_seconds=0)
            assert endpoint.old_signing_secret is None
            assert endpoint.old_secret_expires_at is None

    @pytest.mark.asyncio
    async def test_retry_delivery_passes_tenant_id_to_enqueue(self) -> None:
        from src.app.modules.webhooks.models import WebhookDeliveryStatus
        from src.app.modules.webhooks.service import WebhookService

        db = AsyncMock()
        svc = WebhookService(db)
        tid = uuid4()
        did = uuid4()
        delivery = MagicMock(id=did, tenant_id=tid, status=WebhookDeliveryStatus.FAILED)
        db.get = AsyncMock(return_value=delivery)

        with patch("src.app.modules.webhooks.delivery.enqueue", new=AsyncMock()) as mock_enqueue:
            await svc.retry_delivery(did)

        mock_enqueue.assert_awaited_once_with(did, tenant_id=tid)


# =============================================================================
# [10.4] StorageBackendError layer boundary & user_id=0 truthiness
# =============================================================================


class TestP2Batch3StorageBoundaryAndUserIdZero:
    def test_storage_backend_error_identity_preserved_across_layers(self) -> None:
        from src.app.clients.storage.errors import StorageBackendError as ClientBackendError
        from src.app.clients.storage.errors import StorageError as ClientStorageError
        from src.app.modules.storage.errors import StorageBackendError as ModuleBackendError
        from src.app.modules.storage.errors import StorageError as ModuleStorageError

        assert ClientBackendError is ModuleBackendError
        assert ClientStorageError is ModuleStorageError
        assert issubclass(ClientBackendError, ClientStorageError)

    @pytest.mark.asyncio
    async def test_list_files_filters_when_user_id_is_zero(self) -> None:
        from src.app.modules.storage.service import StorageService

        db = AsyncMock()
        svc = StorageService(db)
        tid = uuid4()
        captured_stmts: list[Any] = []

        async def _fake_exec(stmt: Any, **_kwargs: Any) -> Any:
            captured_stmts.append(stmt)
            res = MagicMock()
            res.all.return_value = []
            return res

        with (
            patch("src.app.modules.storage.service.execute_scoped", new=AsyncMock(side_effect=_fake_exec)),
            patch.object(svc, "_get_quota_stats", new=AsyncMock()) as mock_quota,
        ):
            out = await svc.list_files(tenant_id=tid, user_id=0)

        assert out["total"] == 0
        mock_quota.assert_not_awaited()
        assert len(captured_stmts) == 1
        sql_text = str(captured_stmts[0].compile(compile_kwargs={"literal_binds": True}))
        assert "user_id = 0" in sql_text


# =============================================================================
# [13.4] DLQ legacy unfiltered retry, lrem count check, fallback metric
# =============================================================================


class TestP2Batch3DlqAndEventBus:
    @pytest.mark.asyncio
    async def test_unfiltered_retry_decodes_legacy_and_preserves_corrupt_raw(self) -> None:
        from src.app.core.dead_letter import DeadLetterQueue

        fake_redis = AsyncMock()
        fake_redis.llen = AsyncMock(return_value=0)
        fake_redis.rpop = AsyncMock(side_effect=[b"job-1|send_email|timeout|1700000000.0", b"unparseable-raw-entry"])

        dlq = DeadLetterQueue(redis_client=fake_redis)
        legacy = await dlq.retry(source=None)
        assert legacy is not None
        assert legacy["job_id"] == "job-1"
        assert legacy["source"] == "legacy"

        preserved = await dlq.retry(source=None)
        assert preserved == {"raw": "unparseable-raw-entry", "source": "unknown"}

    @pytest.mark.asyncio
    async def test_clear_scan_counts_only_actual_lrem_removals(self) -> None:
        from src.app.core.dead_letter import DeadLetterQueue

        raw1 = '{"source": "event_bus", "job_id": "1"}'
        raw2 = '{"source": "event_bus", "job_id": "2"}'
        fake_redis = AsyncMock()
        fake_redis.lrange = AsyncMock(return_value=[raw1, raw2])
        # Second item was already removed concurrently by another worker (lrem -> 0)
        fake_redis.lrem = AsyncMock(side_effect=[1, 0])

        dlq = DeadLetterQueue(redis_client=fake_redis)
        cleared = await dlq._clear_scan(fake_redis, "event_bus")
        assert cleared == 1

    @pytest.mark.asyncio
    async def test_event_bus_fallback_idempotency_records_non_duplicate_metric(self) -> None:
        from src.app.core.events import bus as bus_module

        event_bus = bus_module.EventBus()
        fake_redis = AsyncMock()
        fake_redis.set = AsyncMock(return_value=True)
        event_bus.set_redis_client(fake_redis)

        with (
            patch.object(bus_module._pkg.settings.r1_unified, "EVENT_BUS_USE_LUA_IDEMPOTENCY", False),
            patch.object(bus_module._pkg, "record_event_idempotency") as mock_metric,
        ):
            is_dup = await event_bus._check_idempotency("evt-new-1")

        assert is_dup is False
        mock_metric.assert_called_once_with(is_duplicate=False)


# =============================================================================
# [19.4] Defensive .get() in _direct_insert_log
# =============================================================================


class TestP2Batch3AuditDirectInsert:
    @pytest.mark.asyncio
    async def test_direct_insert_log_accepts_minimal_payload_without_keyerror(self) -> None:
        from contextlib import asynccontextmanager

        from src.app.modules.audit_logs.models import AuditLog
        from src.app.modules.audit_logs.service import _direct_insert_log

        tid = uuid4()
        added: list[Any] = []
        fake_db = AsyncMock()
        fake_db.add = MagicMock(side_effect=added.append)
        fake_db.commit = AsyncMock()

        @asynccontextmanager
        async def _fake_session() -> Any:
            yield fake_db

        @asynccontextmanager
        async def _fake_bypass(*_args: Any, **_kwargs: Any) -> Any:
            yield

        with (
            patch("src.app.core.db.database.local_session", _fake_session),
            patch("src.app.core.db.rls.bypass_rls", _fake_bypass),
        ):
            await _direct_insert_log({"tenant_id": str(tid), "action": "user.login"})

        assert len(added) == 1
        row = added[0]
        assert isinstance(row, AuditLog)
        assert row.action == "user.login"
        assert row.entity_type is None
        assert row.entity_id is None
        assert row.details == {}
        assert row.ip_address is None
        assert row.user_agent is None
