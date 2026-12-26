"""Regression tests for OCR Audit Wave P1 Batch 2 (Data Integrity, Storage, RLS, Outbox, GDPR & Cache)."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.clients.billing.stripe import StripeGateway, _stripe_api_key_cache
from src.app.clients.storage.azure_storage import AzureBlobStorage
from src.app.core.db.rls import bypass_rls
from src.app.core.events.outbox import OutboxStatus, drain_outbox_batch
from src.app.core.security.verification import _check_db_fallback
from src.app.core.tenancy.cache import (
    _L1_TENANT_CACHE,
    _L1_TENANT_NEGATIVE,
    _L1_TENANT_PARSED,
    _tenant_l1_seam,
    publish_tenant_l1_invalidation,
)
from src.app.core.tenancy.resolver import resolve_tenant_by_slug
from src.app.lifecycle import _start_permission_catalog_reconcile
from src.app.modules.ai.models import AIChatMessage, AIChatSession
from src.app.modules.api_keys.schemas import APIKeyCreate
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.audit_logs.models import AuditLog
from src.app.modules.billing.webhook.dispatch import EVENT_HANDLERS
from src.app.modules.billing.webhook.handlers.refunds import handle_refund_updated
from src.app.modules.billing.webhook.locks import SubscriptionRef
from src.app.modules.notifications.recovery import _notifications_jobs_live
from src.app.modules.tenants.gdpr_service import GDPRService
from src.app.modules.tenants.models import Tenant
from src.app.modules.users.models import User

# ---------------------------------------------------------------------------
# P1 (R1-03 + R1-15 + R1-39): AzureBlobStorage validation, SAS safe_path, real size
# ---------------------------------------------------------------------------


class TestP1AzureBlobStorageHardening:
    @pytest.mark.parametrize(
        "bad_path",
        ["", "/abs/x", "\\win", "a\\..\\b", "tenants//x", "a/../b", "..", "."],
    )
    def test_r1_03_validate_blob_path_rejects_traversal_backslashes_and_double_slashes(self, bad_path: str) -> None:
        with pytest.raises(ValueError, match="Invalid blob path"):
            AzureBlobStorage._validate_blob_path(bad_path)

    def test_r1_03_and_r1_15_normalizes_dot_segment_and_signs_sas_with_safe_path(self) -> None:
        assert AzureBlobStorage._validate_blob_path("tenants/1/./file.bin") == "tenants/1/file.bin"

    @pytest.mark.asyncio
    async def test_r1_15_get_url_passes_normalized_safe_path_to_generate_blob_sas(self) -> None:
        storage = AzureBlobStorage(connection_string="AccountName=acct;AccountKey=a2V5;", container_name="files")
        blob_client = MagicMock(url="https://acct.blob.core.windows.net/files/tenants/1/file.bin")
        container = MagicMock()
        container.get_blob_client.return_value = blob_client

        with (
            patch.object(storage, "_get_container_client", AsyncMock(return_value=container)),
            patch("src.app.clients.storage.azure_storage.generate_blob_sas", return_value="sig=ok") as sas_mock,
        ):
            url = await storage.get_url("tenants/1/./file.bin")

        assert url.endswith("?sig=ok")
        assert sas_mock.call_args.kwargs["blob_name"] == "tenants/1/file.bin"
        container.get_blob_client.assert_called_once_with("tenants/1/file.bin")

    @pytest.mark.asyncio
    async def test_r1_39_upload_returns_none_when_zero_bytes_streamed_for_nonzero_declared_size(self) -> None:
        storage = AzureBlobStorage(connection_string="AccountName=acct;AccountKey=a2V5;", container_name="files")
        blob_client = MagicMock()

        async def _consume(stream: Any, **_kwargs: Any) -> None:
            async for _chunk in stream:
                pass

        blob_client.upload_blob = AsyncMock(side_effect=_consume)
        container = MagicMock()
        container.get_blob_client.return_value = blob_client

        class _DrainedDeclaredFile:
            size = 128

            def read(self, _n: int = -1) -> bytes:
                return b""

        with patch.object(storage, "_get_container_client", AsyncMock(return_value=container)):
            res = await storage.upload(_DrainedDeclaredFile(), "tenants/1/empty.bin", "application/octet-stream")  # type: ignore[arg-type]

        assert res.success is True
        assert res.size is None


# ---------------------------------------------------------------------------
# P1 (R0-02): bypass_rls restores prev_user_id on depth-0 exit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_02_bypass_rls_restores_outer_rls_user_id_at_depth_zero() -> None:
    session = MagicMock()
    session.info = {"rls_user_id": "outer-user-7"}
    session.in_transaction = MagicMock(return_value=True)
    conn = AsyncMock()
    conn.closed = False
    conn.dialect = SimpleNamespace(name="postgresql")
    conn.info = {}
    session.connection = AsyncMock(return_value=conn)

    with (
        patch("src.app.core.db.rls.ensure_rls_session_listener"),
        patch("src.app.core.db.rls._write_bypass_audit", AsyncMock()),
    ):
        async with bypass_rls(session, reason="inner admin query", user_id="inner-admin"):
            assert session.info["rls_user_id"] == "inner-admin"
            assert session.info["rls_bypass_depth"] == 1

    assert session.info.get("rls_bypass") is None
    assert session.info.get("rls_bypass_depth") is None
    assert session.info["rls_user_id"] == "outer-user-7"


# ---------------------------------------------------------------------------
# P1 (R0-18): Outbox drain overwrites stale _outbox_id with authoritative row.id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_18_drain_outbox_overwrites_stale_outbox_id_in_payload() -> None:
    row_id = uuid4()
    row = SimpleNamespace(
        id=row_id,
        tenant_id=uuid4(),
        event_name="user.updated",
        payload={"_outbox_id": "stale-prior-id", "user_id": 1},
        priority="NORMAL",
        idempotency_key=None,
        attempts=0,
        max_attempts=5,
        status=OutboxStatus.PENDING.value,
        next_attempt_at=datetime.now(UTC) - timedelta(seconds=5),
        published_at=None,
        last_error=None,
        updated_at=None,
    )
    exec_result = MagicMock()
    exec_result.scalars.return_value.all.return_value = [row]
    db = AsyncMock()
    db.execute = AsyncMock(return_value=exec_result)

    observed: list[dict[str, Any]] = []

    async def _pub(_event_name: str, payload: dict[str, Any], _priority: Any) -> None:
        observed.append(dict(payload))

    res = await drain_outbox_batch(db, publisher=_pub)
    assert res.published == 1
    assert observed[0]["_outbox_id"] == str(row_id)


# ---------------------------------------------------------------------------
# P1 (R0-19): Notification recovery liveness checks retry-scoped job keys
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_19_notifications_jobs_live_checks_recovery_retry_key() -> None:
    nid_live_recovery = uuid4()
    nid_dead = uuid4()
    probed_keys: list[str] = []

    class _FakePipe:
        async def __aenter__(self) -> _FakePipe:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        def exists(self, key: str) -> None:
            probed_keys.append(key)

        async def execute(self) -> list[int]:
            return [1 if ":recovery:1" in k else 0 for k in probed_keys]

    fake_pool = MagicMock()
    fake_pool.pipeline = MagicMock(return_value=_FakePipe())

    with patch("src.app.core.utils.queue.pool", fake_pool):
        live_map = await _notifications_jobs_live(
            [nid_live_recovery, nid_dead],
            retry_counts={nid_live_recovery: 1, nid_dead: 1},
        )

    assert live_map[nid_live_recovery] is True
    assert any(f"{nid_live_recovery}:recovery:1" in k for k in probed_keys)


# ---------------------------------------------------------------------------
# P1 (R0-23): API key post-commit cache warm-up failure never fails key creation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_23_api_key_creation_succeeds_even_if_post_commit_warmup_db_fails() -> None:
    tenant_id = uuid4()
    db = AsyncMock()
    # 1st execute: duplicate name check -> None; 2nd execute (post-commit warm-up): raises OperationalError
    dup_res = MagicMock()
    dup_res.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(side_effect=[dup_res, OperationalError("SELECT", {}, Exception("db blip"))])
    db.add = MagicMock()
    db.commit = AsyncMock()

    async def _refresh(obj: Any) -> None:
        obj.id = 99
        obj.created_at = datetime.now(UTC)
        obj.valid_from = None

    db.refresh = AsyncMock(side_effect=_refresh)

    svc = APIKeyService(db)
    fake_cache = MagicMock()
    fake_cache.client = MagicMock()
    fake_cache.set = AsyncMock()

    with (
        patch("src.app.modules.api_keys.service.cache_client", fake_cache),
        patch("src.app.modules.api_keys.service.audit", AsyncMock()),
        patch("src.app.core.events.event_bus.publish", AsyncMock()),
    ):
        resp = await svc.create_api_key(
            user_id=10,
            tenant_id=tenant_id,
            api_key_data=APIKeyCreate(name="ci-key", scopes=["read"]),
        )

    assert resp.id == 99
    assert resp.key  # One-time secret returned despite post-commit warm-up error


# ---------------------------------------------------------------------------
# P1 (R0-09): StripeGateway skips DB query for non-UUID tenant_id -> global key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_09_stripe_gateway_skips_db_lookup_for_non_uuid_tenant_id() -> None:
    _stripe_api_key_cache.clear()
    db = AsyncMock()
    gw = StripeGateway(db=db)
    exec_spy = AsyncMock()

    with (
        patch("src.app.core.db.scoped.execute_scoped", exec_spy),
        patch("src.app.clients.billing.stripe.settings.billing.STRIPE_SECRET_KEY", "sk_test_global_fallback"),
    ):
        key_str = await gw.get_api_key(tenant_id="not-a-valid-uuid")
        key_int = await gw.get_api_key(tenant_id=12345)  # type: ignore[arg-type]

    assert key_str == "sk_test_global_fallback"
    assert key_int == "sk_test_global_fallback"
    exec_spy.assert_not_awaited()


# ---------------------------------------------------------------------------
# P1 (R1-46): refund.updated handler registered & records succeeded async refunds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_46_refund_updated_registered_and_records_succeeded_refund_idempotently() -> None:
    assert EVENT_HANDLERS.get("refund.updated") == "handle_refund_updated"

    tenant_id = uuid4()
    sub_ref = SubscriptionRef(tenant_id=tenant_id, user_id=7, subscription_id=3)
    fake_db = AsyncMock()
    empty_delta_res = MagicMock()
    empty_delta_res.scalars.return_value.all.return_value = []
    fake_db.execute = AsyncMock(return_value=empty_delta_res)

    @asynccontextmanager
    async def _fake_tenant_ctx(_tid: Any):
        yield fake_db

    create_spy = AsyncMock()
    exists_spy = AsyncMock(side_effect=[False, True])

    succeeded_event: Any = {
        "id": "evt_ref_1",
        "type": "refund.updated",
        "data": {
            "object": {
                "id": "re_async_1",
                "status": "succeeded",
                "amount": 1500,
                "currency": "usd",
                "payment_intent": "pi_async_1",
                "charge": "ch_async_1",
            }
        },
    }
    pending_event: Any = {
        "id": "evt_ref_0",
        "type": "refund.updated",
        "data": {"object": {"id": "re_async_1", "status": "pending", "amount": 1500, "payment_intent": "pi_async_1"}},
    }

    with (
        patch(
            "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
            AsyncMock(return_value=(sub_ref, tenant_id)),
        ),
        patch("src.app.modules.billing.webhook.job_tenant_context", _fake_tenant_ctx),
        patch("src.app.modules.billing.webhook.crud_billing_records.exists", exists_spy),
        patch("src.app.modules.billing.webhook.crud_billing_records.create", create_spy),
    ):
        await handle_refund_updated(pending_event)
        create_spy.assert_not_awaited()

        await handle_refund_updated(succeeded_event)
        create_spy.assert_awaited_once()
        created_obj = create_spy.await_args.kwargs["object"]
        assert created_obj.stripe_refund_id == "re_async_1"
        assert created_obj.amount_cents == -1500
        assert created_obj.status == "refunded"

        # Duplicate redelivery is skipped cleanly
        await handle_refund_updated(succeeded_event)
        create_spy.assert_awaited_once()


# ---------------------------------------------------------------------------
# P1 (R0-17 + R1-68): GDPR scrubs target-user AuditLog rows & deletes AIChatMessage explicitly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_17_and_r1_68_gdpr_erasure_deletes_chat_messages_and_scrubs_target_audit_rows(
    db_session: AsyncSession,
) -> None:
    @asynccontextmanager
    async def _noop_bypass(session: AsyncSession, *_args: Any, **_kwargs: Any):
        yield session

    tenant = Tenant(name="GDPR Org", slug=f"gdpr-{uuid4().hex[:8]}", is_active=True)
    db_session.add(tenant)
    await db_session.flush()

    admin = User(
        name="Admin Actor",
        username=f"admin_{uuid4().hex[:6]}",
        email=f"admin_{uuid4().hex[:6]}@gdpr.invalid",
        hashed_password="x",
        tenant_id=tenant.id,
        is_active=True,
    )
    subject = User(
        name="Erased Subject",
        username=f"subject_{uuid4().hex[:6]}",
        email=f"subject_{uuid4().hex[:6]}@gdpr.invalid",
        hashed_password="x",
        tenant_id=tenant.id,
        is_active=True,
    )
    db_session.add_all([admin, subject])
    await db_session.flush()

    chat_session = AIChatSession(tenant_id=tenant.id, user_id=subject.id, title="Private Chat", model="gemma3")
    db_session.add(chat_session)
    await db_session.flush()
    chat_msg = AIChatMessage(
        tenant_id=tenant.id,
        session_id=chat_session.id,
        role="user",
        content="My secret medical note",
    )
    db_session.add(chat_msg)

    # Audit log authored by ADMIN where SUBJECT is the target (invitation / admin action)
    target_audit = AuditLog(
        tenant_id=tenant.id,
        user_id=admin.id,
        action="tenant.invitation.created",
        entity_type="tenant_invitation",
        entity_id="inv-1",
        ip_address="198.51.100.1",
        user_agent="AdminBrowser/1.0",
        details={"invitee_email": subject.email, "actor_note": "invited by admin"},
    )
    db_session.add(target_audit)
    await db_session.commit()

    svc = GDPRService(db_session)
    with (
        patch("src.app.modules.tenants.gdpr_service.bypass_rls", _noop_bypass),
        patch("src.app.modules.tenants.gdpr_service.invalidate_user_sessions", AsyncMock()),
        patch("src.app.modules.tenants.gdpr_service.invalidate_user_permissions_cache", AsyncMock()),
        patch("src.app.modules.tenants.gdpr_service.audit", AsyncMock()),
    ):
        await svc.anonymize_user(user_id=subject.id, tenant_id=tenant.id, actor_user_id=admin.id)

    # R1-68: AIChatMessage explicitly deleted even on SQLite (no PRAGMA foreign_keys=ON)
    remaining_msgs = (
        await db_session.execute(select(AIChatMessage).where(AIChatMessage.session_id == chat_session.id))
    ).scalars().all()
    assert remaining_msgs == []

    # R0-17: Target user's email inside admin-authored audit log is scrubbed, while admin IP stays intact
    refreshed_audit = (await db_session.execute(select(AuditLog).where(AuditLog.id == target_audit.id))).scalar_one()
    assert refreshed_audit.details is not None
    assert refreshed_audit.details["invitee_email"] == "[REDACTED]"
    assert refreshed_audit.details["actor_note"] == "invited by admin"
    assert refreshed_audit.ip_address == "198.51.100.1"


# ---------------------------------------------------------------------------
# P1 (R1-01 + R1-37): Poisoned L2 tenant key purged + normalized L1 Pub/Sub
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_01_poisoned_l2_reserved_payload_deleted_and_falls_through_to_db() -> None:
    slug = f"real-org-{uuid4().hex[:6]}"
    _L1_TENANT_CACHE.clear()
    _L1_TENANT_NEGATIVE.clear()
    _L1_TENANT_PARSED.clear()

    poisoned_json = json.dumps({"id": str(UUID(int=0)), "slug": "system", "name": "System", "is_active": True})

    fake_pipe = MagicMock()
    fake_pipe.exists = MagicMock()
    fake_pipe.get = MagicMock()
    fake_pipe.execute = AsyncMock(return_value=[0, poisoned_json])

    fake_redis = MagicMock()
    fake_redis.pipeline = MagicMock(return_value=fake_pipe)
    fake_redis.delete = AsyncMock(return_value=1)
    fake_redis.setex = AsyncMock()

    real_tid = uuid4()
    real_tenant_row = SimpleNamespace(id=real_tid, slug=slug, name="Real Org", is_active=True)

    @asynccontextmanager
    async def _fake_session_factory():
        s = AsyncMock()
        s.connection = AsyncMock(return_value=MagicMock(dialect=SimpleNamespace(name="sqlite")))
        res = MagicMock()
        res.scalar_one_or_none.return_value = real_tenant_row
        s.execute = AsyncMock(return_value=res)
        yield s

    ctx = await resolve_tenant_by_slug(slug, session_factory=_fake_session_factory, redis_client=fake_redis)

    assert ctx is not None
    assert ctx.tenant_id == real_tid
    assert slug not in _L1_TENANT_NEGATIVE
    deleted_keys = [call.args[0] for call in fake_redis.delete.await_args_list if call.args]
    assert f"tenant:slug:{slug}" in deleted_keys


@pytest.mark.asyncio
async def test_r1_37_tenant_l1_invalidation_normalizes_both_publish_and_remote_handle() -> None:
    _L1_TENANT_CACHE.clear()
    _L1_TENANT_CACHE["acme"] = {"id": str(uuid4()), "slug": "acme", "name": "Acme", "is_active": True}

    fake_redis = AsyncMock()
    fake_redis.publish = AsyncMock()
    with patch("src.app.core.tenancy.cache.get_redis", return_value=fake_redis):
        await publish_tenant_l1_invalidation("  ACME  ")
    fake_redis.publish.assert_awaited_once_with("tenant:l1_invalidate", "acme")

    # Remote handler also normalizes un-normalized payloads
    _tenant_l1_seam.handle("  ACME  ")
    assert "acme" not in _L1_TENANT_CACHE


# ---------------------------------------------------------------------------
# P1 (R1-53): Unreachable Redis during startup lock still reconciles permissions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_53_permission_catalog_reconciles_when_redis_lock_is_unreachable() -> None:
    fake_redis = AsyncMock()
    fake_redis.set = AsyncMock(side_effect=RedisConnectionError("Redis down"))

    @asynccontextmanager
    async def _fake_local_session():
        yield AsyncMock()

    reconcile_mock = AsyncMock(return_value=SimpleNamespace(stale=[]))

    with (
        patch("src.app.lifecycle.cache.client", fake_redis),
        patch("src.app.core.db.database.local_session", _fake_local_session),
        patch("src.app.modules.rbac.catalog.reconcile_permission_catalog", reconcile_mock),
    ):
        await _start_permission_catalog_reconcile()

    reconcile_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# P1 (R0-25): Singleflight entry stays registered while shielded task is still running
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_25_cancelled_waiter_does_not_evict_running_singleflight_task() -> None:
    from src.app.core.security import jwt_service as js

    js._db_fallback_cache.clear()
    js._in_flight_db_checks.clear()

    started = asyncio.Event()
    gate = asyncio.Event()
    db_calls = 0

    @asynccontextmanager
    async def _fake_local_session():
        yield AsyncMock()

    @asynccontextmanager
    async def _fake_rls(_session: Any, _tid: str):
        yield _session

    async def _slow_exists(*_args: Any, **_kwargs: Any) -> bool:
        nonlocal db_calls
        db_calls += 1
        started.set()
        await gate.wait()
        return True

    with (
        patch("src.app.core.db.database.local_session", _fake_local_session),
        patch("src.app.core.db.rls.rls_context", _fake_rls),
        patch("src.app.core.security.jwt_service.crud_token_blacklist.exists", side_effect=_slow_exists),
    ):
        waiter1 = asyncio.create_task(_check_db_fallback("jti-r025", "tok-r025", tenant_id=str(uuid4())))
        await started.wait()

        # Cancel waiter1 while the shared DB query is still running
        waiter1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter1

        # Entry MUST remain in _in_flight_db_checks so waiter2 joins the SAME task
        assert "jti-r025" in js._in_flight_db_checks
        waiter2 = asyncio.create_task(_check_db_fallback("jti-r025", "tok-r025", tenant_id=str(uuid4())))
        await asyncio.sleep(0)

        gate.set()
        assert await waiter2 is True
        await asyncio.sleep(0)

    assert db_calls == 1
    assert "jti-r025" not in js._in_flight_db_checks
