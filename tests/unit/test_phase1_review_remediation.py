"""Regression tests for Phase 1 (Tier 1 High-Priority) verified review findings.

Covers:
- #41: Billing refund.updated preserves smaller unattributed delta rows (0 < delta < amount)
       and consolidates exact-match multi-row deltas without dropping earlier refunds.
- #40: RBAC batch WRONGTYPE fallback writes a strictly monotonic int64 generation value
       that never collides with "1" or None and remains compatible with subsequent INCRs.
- #30 + #36: UserCacheInvalidator.evict_auth_info_key avoids global epoch starvation and
       Pub/Sub floods on unknown-username misses, and enforces L2-delete-before-L1-publish.
- #12: blacklist_tokens unconditionally re-evicts _db_fallback_tenantless_clean_cache even
       when add_tokens_to_blacklist raises during a Redis outage.
- #29: purge_published_outbox_events exits on rowcount == 0 (full batch) and enforces
       max_duration_seconds based on batches_run rather than total_removed > 0.
- #23: GDPR _redact_audit_details performs token-level substitution on free-text strings
       so common usernames (e.g. "admin") preserve surrounding compliance notes and
       email+username pairs never leak email domains.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.core.rbac.dependencies as rbac_deps
import src.app.modules.users.cache as users_cache_mod
from src.app.core.db.database import Base
from src.app.core.events.outbox import purge_published_outbox_events
from src.app.core.security import revocation as revocation_mod
from src.app.core.security import verification as verification_mod
from src.app.core.tenancy.lifecycle import bound_tenant, fabricate_job_tenant
from src.app.modules.billing.models import BillingRecord
from src.app.modules.billing.webhook.handlers.refunds import handle_refund_updated
from src.app.modules.billing.webhook.locks import SubscriptionRef
from src.app.modules.tenants.gdpr_service import _redact_audit_details
from src.app.modules.tenants.models import Tenant
from src.app.modules.users.cache import UserCacheInvalidator, get_auth_info_epoch
from src.app.modules.users.cache_keys import _user_auth_cache_key
from src.app.modules.users.directory import UserDirectory
from src.app.shared.exceptions import ServiceUnavailableError


async def _make_sqlite_session_factory() -> tuple[Any, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


# ---------------------------------------------------------------------------
# Finding #41: Billing refund.updated delta reconciliation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_41_refund_updated_preserves_smaller_delta_and_consolidates_exact_multi_row_delta() -> None:
    engine, maker = await _make_sqlite_session_factory()
    try:
        async with maker() as session:
            tenant = Tenant(name="Billing Phase1", slug="billing-phase1", is_active=True)
            session.add(tenant)
            await session.commit()
            await session.refresh(tenant)

            # Case 1: Earlier synchronous refund booked as -500 unattributed delta;
            # later distinct async refund of 1000 arrives via refund.updated -> net -1500.
            earlier_delta = BillingRecord(
                tenant_id=tenant.id,
                user_id=None,
                user_subscription_id=None,
                stripe_payment_intent_id="pi_smaller_delta",
                stripe_invoice_id=None,
                stripe_refund_id=None,
                amount_cents=-500,
                currency="usd",
                status="refunded",
                description="Earlier unattributed delta refund",
            )
            # Case 2: Two unattributed delta rows (-300, -700) totaling -1000 matching
            # a 1000 refund -> consolidated cleanly into one attributed -1000 row.
            exact_part_1 = BillingRecord(
                tenant_id=tenant.id,
                user_id=None,
                user_subscription_id=None,
                stripe_payment_intent_id="pi_exact_multi",
                stripe_invoice_id=None,
                stripe_refund_id=None,
                amount_cents=-300,
                currency="usd",
                status="refunded",
                description="Delta part 1",
            )
            exact_part_2 = BillingRecord(
                tenant_id=tenant.id,
                user_id=None,
                user_subscription_id=None,
                stripe_payment_intent_id="pi_exact_multi",
                stripe_invoice_id=None,
                stripe_refund_id=None,
                amount_cents=-700,
                currency="usd",
                status="refunded",
                description="Delta part 2",
            )
            session.add_all([earlier_delta, exact_part_1, exact_part_2])
            await session.commit()

            @asynccontextmanager
            async def _tenant_ctx(tid: Any):
                with bound_tenant(fabricate_job_tenant(tid)):
                    yield session

            sub_ref = SubscriptionRef(tenant_id=tenant.id, user_id=None, subscription_id=None)

            def _refund_event(refund_id: str, pi_id: str, amount: int) -> Any:
                return {
                    "id": f"evt_{refund_id}",
                    "type": "refund.updated",
                    "data": {
                        "object": {
                            "id": refund_id,
                            "status": "succeeded",
                            "amount": amount,
                            "currency": "usd",
                            "payment_intent": pi_id,
                            "charge": f"ch_{pi_id}",
                        }
                    },
                }

            with (
                patch(
                    "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
                    AsyncMock(return_value=(sub_ref, tenant.id)),
                ),
                patch("src.app.modules.billing.webhook.job_tenant_context", _tenant_ctx),
            ):
                await handle_refund_updated(_refund_event("re_new_1000", "pi_smaller_delta", 1000))
                rows_smaller = list(
                    (
                        await session.execute(
                            select(BillingRecord)
                            .where(BillingRecord.stripe_payment_intent_id == "pi_smaller_delta")
                            .order_by(BillingRecord.id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(rows_smaller) == 2
                assert sum(r.amount_cents for r in rows_smaller) == -1500
                assert rows_smaller[0].stripe_refund_id is None
                assert rows_smaller[0].amount_cents == -500
                assert rows_smaller[1].stripe_refund_id == "re_new_1000"
                assert rows_smaller[1].amount_cents == -1000

                await handle_refund_updated(_refund_event("re_exact_1000", "pi_exact_multi", 1000))
                rows_exact = list(
                    (
                        await session.execute(
                            select(BillingRecord)
                            .where(BillingRecord.stripe_payment_intent_id == "pi_exact_multi")
                            .order_by(BillingRecord.id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(rows_exact) == 1
                assert rows_exact[0].stripe_refund_id == "re_exact_1000"
                assert rows_exact[0].amount_cents == -1000
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Finding #40: RBAC batch WRONGTYPE fallback generation monotonicity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_40_rbac_batch_fallback_fences_gen_1_and_none_and_stays_incr_compatible() -> None:
    tid = uuid4()
    uid = 42
    gen_key = rbac_deps._get_bitmask_gen_key(uid, tid)
    mask_key = rbac_deps._get_bitmask_cache_key(uid, tid)

    for initial_gen in ("1", None):
        store: dict[str, Any] = {}
        if initial_gen is not None:
            store[gen_key] = initial_gen
        pipe_idx = 0

        class _StatefulPipe:
            def __init__(self, idx: int) -> None:
                self._idx = idx
                self._ops: list[tuple[Any, ...]] = []

            async def __aenter__(self) -> _StatefulPipe:
                return self

            async def __aexit__(self, *_a: Any) -> bool:
                return False

            def incr(self, k: str) -> None:
                self._ops.append(("incr", k))

            def expire(self, k: str, ttl: int) -> None:
                self._ops.append(("expire", k, ttl))

            def delete(self, k: str) -> None:
                self._ops.append(("delete", k))

            def set(self, k: str, val: str, ex: int | None = None) -> None:
                self._ops.append(("set", k, val, ex))

            def publish(self, ch: str, msg: str) -> None:
                self._ops.append(("publish", ch, msg))

            async def execute(self) -> list[int]:
                if self._idx == 0:
                    raise ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value")
                for op in self._ops:
                    kind = op[0]
                    if kind == "delete":
                        store.pop(op[1], None)
                    elif kind == "set":
                        store[op[1]] = op[2]
                    elif kind == "incr":
                        cur = store.get(op[1], "0")
                        store[op[1]] = str(int(cur) + 1)
                return [1]

        def _make_pipe(*_a: Any, **_kw: Any) -> _StatefulPipe:
            nonlocal pipe_idx
            p = _StatefulPipe(pipe_idx)
            pipe_idx += 1
            return p

        fake_redis = MagicMock()
        fake_redis.pipeline = MagicMock(side_effect=_make_pipe)
        fake_redis.get = AsyncMock(side_effect=lambda k: store.get(k))
        fake_redis.setex = AsyncMock(side_effect=lambda k, _ttl, v: store.__setitem__(k, v))

        started = asyncio.Event()
        release = asyncio.Event()

        @asynccontextmanager
        async def _fake_session():
            yield AsyncMock()

        @asynccontextmanager
        async def _noop_rls(_sess: Any, _tid: str):
            yield

        async def _slow_perms(_u: int, _t: Any, _s: Any) -> set[str]:
            started.set()
            await release.wait()
            return {"users:read"}

        rbac_deps._bitmask_l1.clear()
        with (
            patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
            patch("src.app.core.db.database.local_session", _fake_session),
            patch("src.app.core.db.rls.rls_context", _noop_rls),
            patch.object(rbac_deps, "get_user_permissions", side_effect=_slow_perms),
        ):
            fill_task = asyncio.create_task(rbac_deps._compute_and_cache_bitmask(uid, tid, fake_redis, mask_key))
            await started.wait()

            # Simulate another worker performing batch invalidation that hits WRONGTYPE fallback.
            # Keep local _bitmask_epoch unchanged so ONLY the Redis gen_key check decides staleness.
            saved_epoch = rbac_deps._bitmask_epoch
            await rbac_deps.invalidate_users_permissions_cache_batch([uid], tid)
            rbac_deps._bitmask_epoch = saved_epoch

            release.set()
            await fill_task

        # gen_key must differ from initial_gen ("1" or None) so stale L2 write-back was skipped.
        assert store.get(gen_key) is not None
        assert store[gen_key] != initial_gen
        fake_redis.setex.assert_not_awaited()

        # Subsequent normal INCR on the repaired gen_key must succeed as an integer.
        next_val = int(store[gen_key]) + 1
        assert next_val > int(store[gen_key])


# ---------------------------------------------------------------------------
# Findings #30 + #36: Auth-info cache eviction starvation & L2-before-L1 guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_30_36_unknown_username_miss_does_not_starve_cache_and_failed_delete_skips_publish() -> None:
    tid = uuid4()
    unknown_key = _user_auth_cache_key("attacker_unknown_1", tid)
    legit_key = _user_auth_cache_key("legit_user", tid)
    users_cache_mod._auth_info_l1.clear()

    # 1. Unknown username miss (not in L1, Redis DELETE returns 0):
    #    must NOT bump global epoch, must NOT publish, and must NOT starve concurrent fills.
    redis_miss = MagicMock()
    redis_miss.delete = AsyncMock(return_value=0)
    redis_miss.setex = AsyncMock()
    epoch_before = get_auth_info_epoch()

    with (
        patch.object(UserCacheInvalidator, "get_cached_user", AsyncMock(return_value=None)),
        patch(
            "src.app.modules.users.directory.crud_users.get_user_with_tier_eager",
            AsyncMock(return_value=None),
        ),
        patch("src.app.core.redis_provider.get_redis", return_value=redis_miss),
        patch("src.app.modules.users.cache.get_redis", return_value=redis_miss),
        patch.object(users_cache_mod._auth_info_l1_seam, "publish_many", AsyncMock()) as pub_spy,
    ):
        res = await UserDirectory(AsyncMock()).auth_info_dict(username="attacker_unknown_1", tenant_id=tid)
        assert res is None
        assert get_auth_info_epoch() == epoch_before
        pub_spy.assert_not_awaited()
        assert unknown_key not in users_cache_mod._auth_info_l1

        # Concurrent legitimate user fill using epoch_before still succeeds.
        await UserCacheInvalidator.cache_user_auth_info(
            legit_key,
            {"id": 1, "username": "legit_user", "tier": None},
            expected_epoch=epoch_before,
        )
        assert legit_key in users_cache_mod._auth_info_l1
        redis_miss.setex.assert_awaited_once()

    # 2. Redis DELETE failure on an L1-present key: drops local L1 safely, logs warning,
    #    and does NOT publish to peers (preserving L2-delete-before-L1-publish contract).
    stale_key = _user_auth_cache_key("revoked_user", tid)
    users_cache_mod._auth_info_l1[stale_key] = {"id": 9, "tier": None}
    redis_err = MagicMock()
    redis_err.delete = AsyncMock(side_effect=RedisError("redis unavailable"))

    with (
        patch("src.app.core.redis_provider.get_redis", return_value=redis_err),
        patch.object(users_cache_mod._auth_info_l1_seam, "publish_many", AsyncMock()) as pub_err_spy,
    ):
        await UserCacheInvalidator.evict_auth_info_key(stale_key)

    assert stale_key not in users_cache_mod._auth_info_l1
    pub_err_spy.assert_not_awaited()

    # 3. L1 miss + Redis DELETE returns 1 (stale entry existed in L2):
    #    MUST bump epoch and publish cross-worker L1 invalidation after L2 delete lands.
    l2_only_key = _user_auth_cache_key("l2_stale_user", tid)
    redis_hit = MagicMock()
    redis_hit.delete = AsyncMock(return_value=1)
    epoch_before_l2 = get_auth_info_epoch()

    with (
        patch("src.app.core.redis_provider.get_redis", return_value=redis_hit),
        patch.object(users_cache_mod._auth_info_l1_seam, "publish_many", AsyncMock()) as pub_l2_spy,
    ):
        await UserCacheInvalidator.evict_auth_info_key(l2_only_key)

    assert get_auth_info_epoch() > epoch_before_l2
    pub_l2_spy.assert_awaited_once_with([l2_only_key])


# ---------------------------------------------------------------------------
# Finding #12: blacklist_tokens post-commit re-eviction on Redis write error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_12_blacklist_tokens_re_evicts_tenantless_clean_cache_when_redis_raises() -> None:
    tid = uuid4()
    jti = "jti-outage-12"
    token = "raw-access-token-12"
    payload = {
        "sub": "superadmin",
        "jti": jti,
        "tenant_id": str(tid),
        "exp": (datetime.now(UTC) + timedelta(minutes=15)).timestamp(),
    }

    fake_db = MagicMock()

    @asynccontextmanager
    async def _nested():
        yield

    fake_db.begin_nested = MagicMock(side_effect=_nested)
    fake_db.add = MagicMock()
    fake_db.flush = AsyncMock()

    async def _commit_with_raced_fallback_memo() -> None:
        # Simulate a concurrent verification fallback memoizing the token as clean
        # in the window between pre-commit eviction and DB commit.
        verification_mod._db_fallback_tenantless_clean_cache[jti] = True
        verification_mod._db_fallback_tenantless_clean_cache[token] = True

    fake_db.commit = AsyncMock(side_effect=_commit_with_raced_fallback_memo)
    fake_db.rollback = AsyncMock()

    epoch_before = verification_mod.get_tenantless_clean_epoch()
    failing_add_many = AsyncMock(side_effect=ServiceUnavailableError("Redis unavailable"))

    with (
        patch.object(revocation_mod, "_jwt_svc_attr", side_effect=lambda name, default: {
            "add_tokens_to_blacklist": failing_add_many,
            "TokenBlacklist": MagicMock(side_effect=lambda **kw: kw),
        }.get(name, default)),
        pytest.raises(ServiceUnavailableError),
    ):
        await revocation_mod.blacklist_tokens(
            access_token=token,
            refresh_token=None,
            db=fake_db,
            access_payload=payload,
        )

    assert jti not in verification_mod._db_fallback_tenantless_clean_cache
    assert token not in verification_mod._db_fallback_tenantless_clean_cache
    # Pre-commit eviction + post-commit eviction inside finally both advanced epoch.
    assert verification_mod.get_tenantless_clean_epoch() >= epoch_before + 2


# ---------------------------------------------------------------------------
# Finding #29: Outbox purge exits on zero rowcount and enforces deadline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_29_outbox_purge_breaks_on_zero_rowcount_and_respects_deadline() -> None:
    # 1. Full batch selected but DELETE reports rowcount == 0 -> stops after 1 iteration.
    full_batch = [uuid4(), uuid4()]
    select_res = MagicMock()
    select_res.scalars.return_value.all.return_value = full_batch
    delete_res = MagicMock()
    delete_res.rowcount = 0

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[select_res, delete_res])
    db.commit = AsyncMock()

    removed = await purge_published_outbox_events(db, retention_days=7, batch_size=2)
    assert removed == 0
    assert db.execute.await_count == 2
    assert db.commit.await_count == 1

    # 2. Time-budget guard fires after first batch based on batches_run > 0.
    select_res_2 = MagicMock()
    select_res_2.scalars.return_value.all.return_value = [uuid4(), uuid4()]
    delete_res_2 = MagicMock()
    delete_res_2.rowcount = 2
    db_budget = AsyncMock()
    db_budget.execute = AsyncMock(side_effect=[select_res_2, delete_res_2])
    db_budget.commit = AsyncMock()

    # monotonic(): deadline = 100.0 + 1.0 = 101.0; next loop check returns 102.0 -> breaks.
    with patch("src.app.core.events.outbox.time.monotonic", side_effect=[100.0, 102.0]):
        removed_budget = await purge_published_outbox_events(
            db_budget,
            retention_days=7,
            batch_size=2,
            max_duration_seconds=1.0,
        )
    assert removed_budget == 2
    assert db_budget.execute.await_count == 2


# ---------------------------------------------------------------------------
# Finding #23: Token-level GDPR audit redaction preserves compliance notes
# ---------------------------------------------------------------------------


def test_23_gdpr_redact_audit_details_preserves_compliance_notes_and_is_idempotent() -> None:
    raw = {
        "note": "admin approved invoice 123 for alice@acme.local and alice",
        "actor": "admin",
        "untouched": "administration reviewed",
        "already": "[REDACTED]",
    }
    pii = frozenset({"admin", "alice@acme.local", "alice", "redacted"})

    first, changed_first = _redact_audit_details(raw, known_pii=pii, redact_all_pii_keys=False)
    assert changed_first is True
    assert first["note"] == "[REDACTED] approved invoice 123 for [REDACTED] and [REDACTED]"
    assert first["actor"] == "[REDACTED]"
    assert first["untouched"] == "administration reviewed"
    assert first["already"] == "[REDACTED]"

    # Second pass must be completely idempotent (even when "redacted" is in known_pii).
    second, changed_second = _redact_audit_details(first, known_pii=pii, redact_all_pii_keys=False)
    assert changed_second is False
    assert second == first
