"""Regression tests for OCR Audit Wave P2 Batch 1 (Concurrency, Caching & Performance)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from src.app.api.deps.auth import (
    _MULTI_ORG_MEMBER_AUTH_CACHE,
    _load_multi_org_member_user_by_id,
    invalidate_multi_org_member_auth_cache,
)
from src.app.core.cache.read_through import ReadThroughPolicy, read_through
from src.app.core.security.verification import (
    _check_db_fallback,
    _db_fallback_tenantless_clean_cache,
)
from src.app.core.utils.cache.tenant_index import (
    _drain_tenant_global_pipelined,
    migrate_tenant_cache_index,
)
from src.app.modules.ai.completion import ChatCompletionService
from src.app.modules.ai.sessions import _SESSION_CREATE_LOCKS, _session_quota_lock
from src.app.modules.billing.webhook.locks import retrieve_invoice_with_optional_tenant
from src.app.modules.feature_flags import service as ff_service_mod
from src.app.modules.feature_flags.service import FeatureFlagService
from src.app.modules.user_preferences.schemas import UserPreferencesUpdate
from src.app.modules.user_preferences.service import PreferencesService
from src.app.modules.users.session_invalidation import InvalidationReason, invalidate_user_sessions
from src.app.shared.exceptions import ServiceUnavailableError, ValidationError

# ---------------------------------------------------------------------------
# P2 (R1-44): Multi-org external member API-key auth cache + invalidation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_44_multi_org_member_auth_cache_hits_and_invalidates() -> None:
    _MULTI_ORG_MEMBER_AUTH_CACHE.clear()
    tid = uuid4()
    bypass_calls = 0

    @asynccontextmanager
    async def _counting_bypass(session: Any, *_args: Any, **_kwargs: Any):
        nonlocal bypass_calls
        bypass_calls += 1
        yield session

    member = SimpleNamespace(
        id=42,
        uuid=uuid4(),
        created_at=None,
        updated_at=None,
        name="External Member",
        username="ext",
        email="ext@other.org",
        profile_image_url=None,
        tier_id=None,
        is_superuser=False,
        is_deleted=False,
        is_active=True,
        is_email_verified=True,
        token_version=1,
        tier=None,
    )
    exec_res = MagicMock()
    exec_res.unique.return_value.scalar_one_or_none.return_value = member
    db = AsyncMock()
    db.execute = AsyncMock(return_value=exec_res)

    with patch("src.app.core.db.rls.bypass_rls", _counting_bypass):
        first = await _load_multi_org_member_user_by_id(db, 42, tid)
        second = await _load_multi_org_member_user_by_id(db, 42, tid)
        assert first is not None and second is not None
        assert bypass_calls == 1

        invalidate_multi_org_member_auth_cache(user_id=42, tenant_id=tid)
        third = await _load_multi_org_member_user_by_id(db, 42, tid)
        assert third is not None
        assert bypass_calls == 2


# ---------------------------------------------------------------------------
# P2 (R1-45): retrieve_invoice_with_optional_tenant releases bypass DB before HTTP I/O
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_45_retrieve_invoice_releases_db_session_before_stripe_http_call() -> None:
    events: list[str] = []

    @asynccontextmanager
    async def _fake_bypass(_reason: str):
        events.append("db_enter")
        yield AsyncMock()
        events.append("db_exit")

    key_gw = MagicMock()

    async def _get_api_key(_tid: Any) -> str:
        events.append("get_api_key")
        return "sk_tenant_123"

    key_gw.get_api_key = AsyncMock(side_effect=_get_api_key)

    http_gw = MagicMock()

    async def _retrieve_invoice(inv_id: str) -> dict[str, Any]:
        events.append(f"retrieve_invoice:{inv_id}")
        return {"id": inv_id}

    http_gw.retrieve_invoice = AsyncMock(side_effect=_retrieve_invoice)

    def _gw_factory(db: Any = None, api_key: str | None = None) -> Any:
        if db is not None:
            return key_gw
        assert api_key == "sk_tenant_123"
        return http_gw

    with (
        patch("src.app.modules.billing.webhook.job_bypass_context", _fake_bypass),
        patch("src.app.clients.billing.stripe.get_payment_gateway", side_effect=_gw_factory),
    ):
        res = await retrieve_invoice_with_optional_tenant("in_123", tenant_hint=uuid4())

    assert res == {"id": "in_123"}
    assert events == ["db_enter", "get_api_key", "db_exit", "retrieve_invoice:in_123"]


# ---------------------------------------------------------------------------
# P2 (R1-50 + R1-06 + R1-07 + EX-5): Tenant cache index partitioning, SCAN fallback & EXPIRE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_50_and_r1_06_tenant_global_drain_partitions_srem_and_scans_empty_registry() -> None:
    srem_calls: list[tuple[str, tuple[str, ...]]] = []

    class _FakePipe:
        async def __aenter__(self) -> _FakePipe:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        def unlink(self, *_keys: str) -> None:
            pass

        def srem(self, key: str, *members: str) -> None:
            srem_calls.append((key, members))

        def scard(self, _key: str) -> None:
            pass

        async def execute(self) -> list[int]:
            return [2]

    fake_redis = MagicMock()
    # Global index has 2 keys from 2 distinct prefixes; shard registry is EMPTY -> triggers SCAN fallback
    fake_redis.smembers = AsyncMock(
        side_effect=[
            {b"tenant:t1:users:1", b"tenant:t1:posts:2"},
            set(),
        ]
    )
    fake_redis.scan = AsyncMock(return_value=(0, [b"tenant_index:t1:users", b"tenant_index:t1:posts"]))
    fake_redis.pipeline = MagicMock(return_value=_FakePipe())
    fake_redis.srem = AsyncMock()

    deleted = await _drain_tenant_global_pipelined(fake_redis, "t1")
    assert deleted == 2
    fake_redis.scan.assert_awaited_once()

    # Each shard receives ONLY its own matching member (not the full chunk)
    by_shard = dict(srem_calls)
    assert by_shard["tenant_index:t1:users"] == ("tenant:t1:users:1",)
    assert by_shard["tenant_index:t1:posts"] == ("tenant:t1:posts:2",)


@pytest.mark.asyncio
async def test_r1_07_and_ex5_migrate_tenant_cache_index_sets_expire_on_all_three_sets() -> None:
    expired_keys: list[str] = []

    class _FakePipe:
        async def __aenter__(self) -> _FakePipe:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        def sadd(self, _key: str, *_members: str) -> None:
            pass

        def expire(self, key: str, ttl: int) -> None:
            assert ttl > 0
            expired_keys.append(key)

        async def execute(self) -> list[int]:
            return [1]

    fake_redis = MagicMock()
    fake_redis.scan = AsyncMock(return_value=(0, [b"tenant:t9:items:42"]))
    fake_redis.pipeline = MagicMock(return_value=_FakePipe())

    with patch("src.app.core.utils.cache.tenant_index._state.client", fake_redis):
        res = await migrate_tenant_cache_index()

    assert res == {"tenants_migrated": 1, "keys_indexed": 1}
    assert set(expired_keys) == {"tenant_index:t9", "tenant_index:t9:items", "tenant_shards:t9"}


# ---------------------------------------------------------------------------
# P2 (R1-56 + R1-72): FeatureFlag registry backfill & get_tenant_flags epoch guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_56_and_r1_72_feature_flag_epoch_blocks_stale_backfill() -> None:
    svc = FeatureFlagService(AsyncMock())
    set_spy = AsyncMock()

    async def _db_get_with_concurrent_invalidation(**_kwargs: Any) -> dict[str, Any]:
        ff_service_mod._flag_invalidation_epoch += 1
        return {
            "id": 1,
            "key": "beta_ui",
            "description": None,
            "default_value": True,
            "value_type": "boolean",
            "flag_metadata": {},
            "is_system": False,
        }

    with (
        patch("src.app.modules.feature_flags.service.cache_client.get", AsyncMock(return_value=None)),
        patch("src.app.modules.feature_flags.service.cache_client.set", set_spy),
        patch.object(svc.crud, "get", side_effect=_db_get_with_concurrent_invalidation),
    ):
        flag = await svc.get_flag_by_key_or_none("beta_ui")
    assert flag is not None
    set_spy.assert_not_awaited()

    async def _exec_scoped_with_invalidation(*_args: Any, **_kwargs: Any) -> MagicMock:
        ff_service_mod._flag_invalidation_epoch += 1
        res = MagicMock()
        res.all.return_value = [("beta_ui", {"value": True})]
        return res

    with (
        patch("src.app.modules.feature_flags.service.cache_client.get", AsyncMock(return_value=None)),
        patch("src.app.modules.feature_flags.service.cache_client.set", set_spy),
        patch("src.app.modules.feature_flags.service.execute_scoped", side_effect=_exec_scoped_with_invalidation),
    ):
        flags = await svc.get_tenant_flags(uuid4())
    assert flags == {"beta_ui": True}
    set_spy.assert_not_awaited()


# ---------------------------------------------------------------------------
# P2 (R1-51 + R1-65 + R1-64): AI session lock pruning, contention 503, atomic persist
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_51_and_r1_65_session_quota_lock_prunes_and_raises_on_contention() -> None:
    _SESSION_CREATE_LOCKS.clear()
    tid = uuid4()

    fake_cache = MagicMock()
    fake_cache.client = None
    with patch("src.app.core.cache.client.cache_client", fake_cache):
        async with _session_quota_lock(tid, 10):
            assert (str(tid), 10) in _SESSION_CREATE_LOCKS
    # Pruned immediately after last waiter exits
    assert (str(tid), 10) not in _SESSION_CREATE_LOCKS

    # Distributed lock contention exhaustion -> fails closed with 503 ServiceUnavailableError
    busy_cache = MagicMock()
    busy_cache.client = MagicMock()
    busy_cache.set_nx = AsyncMock(return_value=False)
    with (
        patch("src.app.core.cache.client.cache_client", busy_cache),
        patch("src.app.modules.ai.sessions.asyncio.sleep", AsyncMock()),
        pytest.raises(ServiceUnavailableError, match="temporarily busy"),
    ):
        async with _session_quota_lock(tid, 11):
            pass
    assert (str(tid), 11) not in _SESSION_CREATE_LOCKS


@pytest.mark.asyncio
async def test_r1_64_persist_assistant_message_commits_atomically_once() -> None:
    fresh_db = AsyncMock()

    @asynccontextmanager
    async def _session_factory():
        yield fresh_db

    add_msg_spy = AsyncMock(return_value={"id": 1})
    msg_svc_cls = MagicMock(return_value=SimpleNamespace(add_message=add_msg_spy))
    sessions_crud = MagicMock(update=AsyncMock())

    svc = ChatCompletionService(db=AsyncMock(), provider=MagicMock())
    with (
        patch("src.app.modules.ai.service.local_session", _session_factory),
        patch("src.app.modules.ai.service.ChatMessageService", msg_svc_cls),
        patch("src.app.modules.ai.service.crud_chat_sessions", sessions_crud),
    ):
        await svc._persist_assistant_message(session_id=5, content="hello", token_count=10, persist_message=True)

    assert add_msg_spy.await_args.kwargs["commit"] is False
    assert sessions_crud.update.await_args.kwargs["commit"] is False
    fresh_db.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# P2 (R0-16): Tenant-less token DB fallback avoids repeated bypass_rls audit spam
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r0_16_tenantless_clean_token_memoized_briefly_to_avoid_bypass_spam() -> None:
    from src.app.core.security import jwt_service as js

    js._db_fallback_cache.clear()
    _db_fallback_tenantless_clean_cache.clear()
    bypass_calls = 0

    @asynccontextmanager
    async def _fake_local_session():
        yield AsyncMock()

    @asynccontextmanager
    async def _counting_bypass(session: Any, *_args: Any, **_kwargs: Any):
        nonlocal bypass_calls
        bypass_calls += 1
        yield session

    with (
        patch("src.app.core.db.database.local_session", _fake_local_session),
        patch("src.app.core.db.rls.bypass_rls", _counting_bypass),
        patch("src.app.core.security.jwt_service.crud_token_blacklist.exists", AsyncMock(return_value=False)),
    ):
        r1 = await _check_db_fallback("jti-su-burst", "not-a-jwt")
        r2 = await _check_db_fallback("jti-su-burst", "not-a-jwt")

    assert r1 is False and r2 is False
    assert bypass_calls == 1


# ---------------------------------------------------------------------------
# P2 (R1-31): invalidate_user_sessions clears SessionManager concurrently
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_31_invalidate_user_sessions_runs_session_manager_invalidation_concurrently() -> None:
    users = [
        {"id": 1, "username": "u1", "email": "u1@x.com", "tenant_id": uuid4(), "token_version": 1},
        {"id": 2, "username": "u2", "email": "u2@x.com", "tenant_id": uuid4(), "token_version": 1},
    ]
    inv_mock = AsyncMock(side_effect=[1, RuntimeError("transient")])

    with (
        patch(
            "src.app.modules.users.session_invalidation._bump_token_versions",
            AsyncMock(return_value={1: 2, 2: 2}),
        ),
        patch("src.app.modules.users.session_invalidation._invalidate_caches_delegate", AsyncMock()),
        patch("src.app.core.security.session_manager.session_manager.invalidate_all_sessions", inv_mock),
    ):
        await invalidate_user_sessions(AsyncMock(), users, InvalidationReason.DEACTIVATION, commit=False)

    assert inv_mock.await_count == 2


# ---------------------------------------------------------------------------
# P2 (R1-36): Partial quiet-hours PATCH performs only ONE get_by_user SELECT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_36_quiet_hours_partial_patch_reads_preferences_only_once() -> None:
    db = AsyncMock()
    existing = SimpleNamespace(
        user_id=1,
        preferences={"theme": "system"},
        email_notifications_enabled=True,
        push_notifications_enabled=True,
        disabled_notification_types=[],
        quiet_hours_enabled=True,
        quiet_hours_start="22:00",
        quiet_hours_end="07:00",
    )
    get_by_user_spy = AsyncMock(return_value=existing)
    svc = PreferencesService()

    with patch("src.app.modules.user_preferences.crud.crud_user_preferences.get_by_user", get_by_user_spy):
        with pytest.raises(ValidationError, match="cannot be identical"):
            await svc.update_preferences(db, 1, UserPreferencesUpdate(quiet_hours_end="22:00"))

    get_by_user_spy.assert_awaited_once()


# ---------------------------------------------------------------------------
# P2 (R1-11): read_through shielded release catches RedisError cleanly on cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r1_11_read_through_shielded_release_logs_error_without_propagating_on_cancel() -> None:
    release_attempted = asyncio.Event()
    fetch_started = asyncio.Event()

    async def _slow_fetch() -> dict[str, str]:
        fetch_started.set()
        await asyncio.sleep(10)
        return {"ok": "1"}

    async def _failing_release(_k: str, _t: str) -> bool:
        release_attempted.set()
        raise RedisConnectionError("redis dropped during unlock")

    fake_cache = MagicMock()
    fake_cache.get_json = AsyncMock(return_value=None)
    fake_cache.set_nx = AsyncMock(return_value=True)
    fake_cache.release_lock_if_owned = AsyncMock(side_effect=_failing_release)

    task = asyncio.create_task(
        read_through(
            fake_cache,
            "k:cancel",
            _slow_fetch,
            ttl=60,
            policy=ReadThroughPolicy(give_up_seconds=0.1, lock_ttl_seconds=10),
        )
    )
    await fetch_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(release_attempted.wait(), timeout=1.0)
    await asyncio.sleep(0)
