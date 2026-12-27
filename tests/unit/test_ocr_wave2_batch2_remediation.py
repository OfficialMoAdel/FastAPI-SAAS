"""Regression tests for Unified OCR Remediation Plan — Wave 2 Batch 2 (P2-8 through P2-15)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from redis.exceptions import ResponseError
from sqlalchemy.exc import IntegrityError, NotSupportedError, OperationalError, ProgrammingError

from src.app.api.v1.admin.circuit_breakers import reset_circuit_breaker
from src.app.clients.notifications.smtp import _SMTPConnectionPool
from src.app.core.cache.client import CacheClient, cache_client
from src.app.core.rbac import dependencies as rbac_deps
from src.app.core.resilience import registry as reg_mod
from src.app.core.utils.cache import tenant_index as tenant_index_mod
from src.app.core.utils.circuit_breaker import CircuitBreaker, CircuitState
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.audit_logs.service import _is_audit_data_error, _isolate_poison_audit_rows
from src.app.modules.billing.webhook.handlers.refunds import handle_refund_updated
from src.app.modules.billing.webhook.locks import SubscriptionRef

# ---------------------------------------------------------------------------
# P2-8 (R1-43 / R1-44 / R1-53 / R1-10): Stripe handle_refund_updated hardening
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_8_refund_updated_validates_id_currency_owner_and_delta_dedup() -> None:
    # 1. Missing refund_id fails closed
    ev_no_id: Any = {
        "id": "evt_1",
        "type": "refund.updated",
        "data": {"object": {"status": "succeeded", "amount": 500, "currency": "eur", "payment_intent": "pi_1"}},
    }
    with patch(
        "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
        AsyncMock(),
    ) as owner_spy:
        await handle_refund_updated(ev_no_id)
        owner_spy.assert_not_awaited()

    # 2. Missing currency fails closed (never guesses "usd")
    ev_no_curr: Any = {
        "id": "evt_2",
        "type": "refund.updated",
        "data": {"object": {"id": "re_2", "status": "succeeded", "amount": 500, "payment_intent": "pi_1"}},
    }
    with patch(
        "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
        AsyncMock(),
    ) as owner_spy:
        await handle_refund_updated(ev_no_curr)
        owner_spy.assert_not_awaited()

    # 3. Missing owner raises ValueError so Stripe retries instead of silently losing refund
    ev_missing_owner: Any = {
        "id": "evt_3",
        "type": "refund.updated",
        "data": {
            "object": {
                "id": "re_3",
                "status": "succeeded",
                "amount": 500,
                "currency": "eur",
                "payment_intent": "pi_unseen",
            }
        },
    }
    with (
        patch(
            "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
            AsyncMock(return_value=(None, None)),
        ),
        pytest.raises(ValueError, match="Could not resolve billing owner"),
    ):
        await handle_refund_updated(ev_missing_owner)

    # 4. Already delta-booked refund row skips duplicate insert
    tid = uuid4()
    sub_ref = SubscriptionRef(tenant_id=tid, user_id=5, subscription_id=9)
    fake_db = AsyncMock()

    @asynccontextmanager
    async def _fake_ctx(_t: Any):
        yield fake_db

    from src.app.modules.billing.models import BillingRecord

    delta_row = BillingRecord(
        tenant_id=tid,
        user_id=5,
        user_subscription_id=9,
        stripe_payment_intent_id="pi_unseen",
        stripe_invoice_id=None,
        stripe_refund_id=None,
        amount_cents=-500,
        currency="eur",
        status="refunded",
        description="Refund processed for charge ch_1",
    )
    delta_res = MagicMock()
    delta_res.scalars.return_value.all.return_value = [delta_row]
    create_spy = AsyncMock()
    with (
        patch(
            "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
            AsyncMock(return_value=(sub_ref, tid)),
        ),
        patch("src.app.modules.billing.webhook.job_tenant_context", _fake_ctx),
        patch("src.app.modules.billing.webhook.crud_billing_records.exists", AsyncMock(return_value=False)),
        patch(
            "src.app.modules.billing.webhook.handlers.refunds.execute_scoped",
            AsyncMock(return_value=delta_res),
        ),
        patch("src.app.modules.billing.webhook.crud_billing_records.create", create_spy),
    ):
        await handle_refund_updated(ev_missing_owner)
    create_spy.assert_not_awaited()
    assert delta_row.stripe_refund_id == "re_3"
    assert delta_row.amount_cents == -500


# ---------------------------------------------------------------------------
# P2-9 (R1-54 / R1-55): Audit deterministic classification & rollback guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_9_audit_data_error_and_rollback_failure_returns_none() -> None:
    assert _is_audit_data_error(ProgrammingError("INS", {}, Exception("undefined column"))) is True
    assert _is_audit_data_error(NotSupportedError("INS", {}, Exception("unsupported"))) is True
    assert _is_audit_data_error(OperationalError("INS", {}, Exception("connection lost"))) is False

    broken_session = AsyncMock()
    broken_cm = MagicMock()
    broken_cm.__aenter__ = AsyncMock(side_effect=OperationalError("INS", {}, Exception("conn dead")))
    broken_cm.__aexit__ = AsyncMock(return_value=False)
    broken_session.begin_nested = MagicMock(return_value=broken_cm)
    broken_session.rollback = AsyncMock(side_effect=OperationalError("ROLLBACK", {}, Exception("socket closed")))

    # Must NOT raise even when session.rollback() fails; returns None so caller repushes batch
    res = await _isolate_poison_audit_rows(
        broken_session,
        [{"action": "test"}],
        [b'{"action":"test"}'],
        AsyncMock(),
    )
    assert res is None
    broken_session.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# P2-10 (R1-45 / R1-12): SMTP pool loop-swap atomicity & stale loop release
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_10_smtp_pool_loop_swap_atomic_and_stale_release_closes() -> None:
    pool = _SMTPConnectionPool(max_connections=2, max_idle=2)
    old_conn = MagicMock(is_connected=True)
    old_conn.quit = AsyncMock()
    old_conn.close = MagicMock()
    pool._idle.append((old_conn, 0.0))

    loop = asyncio.get_running_loop()

    async def _slow_close(conn: Any) -> None:
        # While closing stale connections, self._loop and self._semaphore MUST already be updated!
        assert pool._loop is loop
        assert pool._semaphore is not None
        await asyncio.sleep(0)

    with patch("src.app.clients.notifications.smtp._close_quietly", side_effect=_slow_close):
        sem1, sem2 = await asyncio.gather(
            pool._ensure_loop_semaphore(loop),
            pool._ensure_loop_semaphore(loop),
        )
    assert sem1 is sem2

    # Release of a connection checked out on a superseded semaphore closes instead of re-pooling
    stale_sem = asyncio.Semaphore(1)
    await stale_sem.acquire()
    stale_conn = MagicMock(is_connected=True)
    pool._checked_out[id(stale_conn)] = stale_sem
    with patch("src.app.clients.notifications.smtp._close_quietly", AsyncMock()) as close_spy:
        await pool.release(stale_conn)
    close_spy.assert_awaited_once_with(stale_conn)
    assert len(pool._idle) == 0


# ---------------------------------------------------------------------------
# P2-11 (R1-46 / R1-06): CacheClient.expire protocol parity & fail-open
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_11_cache_client_expire_protocol_and_fail_open_attribute_error() -> None:
    assert hasattr(CacheClient, "expire")
    broken_client = MagicMock(spec=[])  # No `expire` attribute -> AttributeError
    with patch("src.app.core.redis_provider.get_redis", return_value=broken_client):
        assert await cache_client.expire("k1", 60) is False


# ---------------------------------------------------------------------------
# P2-12 (R1-47 / R1-51): Circuit breaker sentinel isolation & broadcast audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_12_circuit_breaker_all_name_never_resets_all_and_audits_broadcast() -> None:
    reg = reg_mod.get_registry()
    assert reg_mod._RESET_ALL_TOKEN != "ALL"

    breaker = CircuitBreaker(name="p2_12_open_cb", failure_threshold=1)
    await breaker.record_failure(RuntimeError("trip"))
    reg.register("p2_12_open_cb", breaker)
    try:
        # "ALL" as a single-breaker name must NOT trigger reset_all_local()
        reg_mod._on_circuit_breaker_reset_message("ALL")
        assert breaker.state == CircuitState.OPEN

        # Reserved reset-all sentinel is refused by reset() without publishing
        with patch.object(reg_mod._circuit_breaker_reset_channel, "publish", AsyncMock()) as pub:
            assert await reg.reset(reg_mod._RESET_ALL_TOKEN, broadcast=True) is False
            assert await reg.reset("*", broadcast=True) is False
            pub.assert_not_awaited()

        # Absent remote breaker still audits the broadcast BEFORE raising 404
        req = MagicMock()
        with (
            patch("src.app.api.v1.admin.circuit_breakers.get_client_ip", return_value="127.0.0.1"),
            patch("src.app.api.v1.admin.circuit_breakers.audit", AsyncMock()) as audit_spy,
            patch.object(reg_mod._circuit_breaker_reset_channel, "publish", AsyncMock()) as pub,
            pytest.raises(HTTPException) as exc_info,
        ):
            await reset_circuit_breaker("remote_only_cb", request=req, current_user={"id": 1})
        assert exc_info.value.status_code == 404
        pub.assert_awaited_once_with("remote_only_cb")
        audit_spy.assert_awaited_once()
        assert audit_spy.await_args.kwargs["details"]["local_found"] is False
    finally:
        reg.unregister("p2_12_open_cb")


# ---------------------------------------------------------------------------
# P2-13 (R1-58): Batch RBAC invalidation isolates gen-counter WRONGTYPE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_13_batch_rbac_invalidation_isolates_gen_counter_error() -> None:
    deleted_keys: list[str] = []
    set_ops: list[tuple[str, str, int | None]] = []
    published: list[tuple[str, str]] = []
    call_idx = 0

    class _FakePipe:
        def __init__(self, idx: int) -> None:
            self._idx = idx
            self._deletes: list[str] = []
            self._sets: list[tuple[str, str, int | None]] = []
            self._pubs: list[tuple[str, str]] = []

        async def __aenter__(self) -> _FakePipe:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        def incr(self, _k: str) -> None:
            pass

        def expire(self, _k: str, _t: int) -> None:
            pass

        def delete(self, k: str) -> None:
            self._deletes.append(k)

        def set(self, k: str, val: str, ex: int | None = None) -> None:
            self._sets.append((k, val, ex))

        def publish(self, ch: str, msg: str) -> None:
            self._pubs.append((ch, msg))

        async def execute(self) -> list[int]:
            if self._idx == 0:
                raise ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value")
            deleted_keys.extend(self._deletes)
            set_ops.extend(self._sets)
            published.extend(self._pubs)
            return [1]

    def _pipe_factory(*_a: Any, **_kw: Any) -> _FakePipe:
        nonlocal call_idx
        p = _FakePipe(call_idx)
        call_idx += 1
        return p

    fake_redis = MagicMock()
    fake_redis.pipeline = MagicMock(side_effect=_pipe_factory)

    tid = uuid4()
    with patch("src.app.core.redis_provider.get_redis", return_value=fake_redis):
        await rbac_deps.invalidate_users_permissions_cache_batch([1, 2], tid)

    assert len(deleted_keys) == 2  # F23: only bitmask keys deleted; gen keys overwritten via atomic SET
    assert not any(":gen" in k for k in deleted_keys)
    assert len(set_ops) == 2
    assert all(":gen:" in k and int(val) > 0 and ex == rbac_deps.PERMISSIONS_CACHE_TTL * 2 for k, val, ex in set_ops)
    assert len(published) == 2


# ---------------------------------------------------------------------------
# P2-14 (R1-59 / R1-29 / R1-17): Tenant index multi-segment routing & TTL preservation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_14_tenant_index_routes_multi_segment_and_preserves_longer_ttl() -> None:
    # 1. Multi-segment user-scoped key must SREM from ALL tracked shards, not just :user
    srem_calls: list[tuple[str, tuple[str, ...]]] = []

    class _InvPipe:
        async def __aenter__(self) -> _InvPipe:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        def unlink(self, *_k: str) -> None:
            pass

        def srem(self, key: str, *members: str) -> None:
            srem_calls.append((key, members))

        def scard(self, _k: str) -> None:
            pass

        async def execute(self) -> list[int]:
            return [1, 1]

    redis_inv = MagicMock()
    redis_inv.smembers = AsyncMock(
        side_effect=[
            {"tenant:t1:user:42:v1:posts:9"},
            {"tenant_index:t1:user", "tenant_index:t1:posts"},
        ]
    )
    redis_inv.pipeline = MagicMock(return_value=_InvPipe())
    redis_inv.delete = AsyncMock(return_value=1)
    redis_inv.srem = AsyncMock(return_value=1)

    with patch.object(tenant_index_mod._state, "client", redis_inv):
        await tenant_index_mod.invalidate_tenant_cache("t1")

    shard_srems = {k for k, _m in srem_calls if k.startswith("tenant_index:t1:")}
    assert shard_srems == {"tenant_index:t1:user", "tenant_index:t1:posts"}

    # 2. Migration deduplicates EXPIRE and never shortens an existing longer-lived index
    expire_calls: list[tuple[str, int]] = []

    class _MigPipe:
        async def __aenter__(self) -> _MigPipe:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        def sadd(self, _k: str, *_m: str) -> None:
            pass

        def expire(self, key: str, ttl: int) -> None:
            expire_calls.append((key, ttl))

        async def execute(self) -> list[int]:
            return [1]

    async def _ttl_lookup(key: str) -> int:
        if key == "tenant:t2:items:1":
            return 10000  # Needs index_ttl(10000) > 7200
        if key == "tenant_index:t2":
            return 50000  # Existing index already outlives both
        return 300

    redis_mig = MagicMock()
    redis_mig.scan = AsyncMock(return_value=(0, [b"tenant:t2:items:1", b"tenant:t2:items:2"]))
    redis_mig.ttl = AsyncMock(side_effect=_ttl_lookup)
    redis_mig.pipeline = MagicMock(return_value=_MigPipe())

    with patch.object(tenant_index_mod._state, "client", redis_mig):
        res = await tenant_index_mod.migrate_tenant_cache_index()

    assert res == {"tenants_migrated": 1, "keys_indexed": 2}
    # Each of the 3 index/shard sets expired ONCE (not twice for 2 keys)
    assert len(expire_calls) == 3
    expire_map = dict(expire_calls)
    assert expire_map["tenant_index:t2"] == 50000
    assert expire_map["tenant_index:t2:items"] >= 20000


# ---------------------------------------------------------------------------
# P2-15 (R1-60 / R2-29 / R2-51): APIKeyService outbox IntegrityError & warmup rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_15_api_key_outbox_integrity_error_propagates_and_warmup_rolls_back() -> None:
    from src.app.modules.api_keys.schemas import APIKeyCreate

    # 1. IntegrityError from outbox commit must NOT be swallowed as DuplicateError("name")
    no_dup_res = MagicMock()
    no_dup_res.scalar_one_or_none.return_value = None
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(return_value=no_dup_res)
    db.flush = AsyncMock()
    db.commit = AsyncMock(
        side_effect=IntegrityError(
            "INSERT INTO outbox_events ...",
            {},
            Exception("violates foreign key constraint outbox_events_tenant_id_fkey"),
        )
    )
    db.rollback = AsyncMock()
    svc = APIKeyService(db)
    svc.crud = MagicMock()
    svc.crud.exists = AsyncMock(return_value=False)

    with (
        patch("src.app.core.events.enqueue_outbox_event", AsyncMock()),
        patch("src.app.modules.api_keys.service.execute_scoped", AsyncMock(return_value=no_dup_res)),
        pytest.raises(IntegrityError),
    ):
        await svc.create_api_key(
            user_id=1,
            tenant_id=uuid4(),
            api_key_data=APIKeyCreate(name="ci-key", scopes=["read"]),
        )
    db.rollback.assert_awaited_once()

    # 2. SQLAlchemyError during cache warmup rolls back self.db cleanly without failing key creation
    from datetime import UTC, datetime

    db2 = AsyncMock()
    db2.add = MagicMock()
    db2.flush = AsyncMock()
    db2.commit = AsyncMock()

    async def _hydrate_key(obj: Any) -> None:
        obj.id = 42
        obj.created_at = datetime.now(UTC)

    db2.refresh = AsyncMock(side_effect=_hydrate_key)
    db2.rollback = AsyncMock()
    db2.execute = AsyncMock(side_effect=OperationalError("SELECT tier", {}, Exception("db blip")))
    svc2 = APIKeyService(db2)
    svc2.crud = MagicMock()
    svc2.crud.exists = AsyncMock(return_value=False)

    fake_redis = MagicMock()
    with (
        patch("src.app.core.events.enqueue_outbox_event", AsyncMock()),
        patch("src.app.modules.api_keys.service.execute_scoped", AsyncMock(return_value=no_dup_res)),
        patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
    ):
        created = await svc2.create_api_key(
            user_id=1,
            tenant_id=uuid4(),
            api_key_data=APIKeyCreate(name="warm-key", scopes=["read"]),
        )
    assert created.key
    db2.rollback.assert_awaited_once()
