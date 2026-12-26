"""Regression tests for Verified Code Review Remediation Plan — P2 tasks (P2-1 through P2-14)."""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from src.app.clients.notifications.smtp import _SMTPConnectionPool
from src.app.core import logger as core_logger
from src.app.core.events.outbox import purge_published_outbox_events
from src.app.core.guard import ip_rules
from src.app.core.observability.log_sanitizer import LogSanitizer
from src.app.core.resilience import registry as reg_mod
from src.app.core.resilience.registry import is_reserved_reset_token
from src.app.core.security import auto_ban, multi_org_auth_cache
from src.app.core.tenancy.resolver import _purge_reserved_tenant_caches
from src.app.core.utils.cache import tenant_index as tenant_index_mod
from src.app.core.utils.ip_utils import canonicalize_ip, canonicalize_ip_key
from src.app.modules.ai.sessions import _SESSION_CREATE_LOCKS, _SESSION_LOCK_RETRY_DELAYS, _session_quota_lock
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.auth.providers import apple as apple_provider_mod
from src.app.modules.auth.providers import microsoft as ms_provider_mod
from src.app.modules.auth.providers.base import SSOProviderResponseError
from src.app.modules.feature_flags import service as ff_mod
from src.app.modules.feature_flags.schemas import FeatureFlagCreate
from src.app.modules.feature_flags.service import FeatureFlagService, _decision_lock_keys
from src.app.modules.notifications import recovery as notif_recovery
from src.app.modules.security.router import _canonicalize_ip_or_raise
from src.app.modules.security.schemas import IPAddressRemoveRequest, IPAddressRequest
from src.app.modules.storage.schemas import default_local_credentials
from src.app.modules.user_preferences.crud import CRUDUserPreferences
from src.app.modules.user_preferences.models import UserPreferences
from src.app.modules.user_preferences.service import _default_preferences_response, _DefaultPreferencesRecord
from src.app.shared.exceptions import ServiceUnavailableError, ValidationError

# ---------------------------------------------------------------------------
# P2-1 (#8 & #18): Unified IP canonicalization seam & non-str safety
# ---------------------------------------------------------------------------


def test_p2_1_unified_ip_canonicalization_and_non_str_safety() -> None:
    assert canonicalize_ip("::ffff:192.0.2.10") == "192.0.2.10"
    assert canonicalize_ip("2001:0db8:0000::1") == "2001:db8::1"
    assert canonicalize_ip(None) is None
    assert canonicalize_ip(12345) is None

    # Non-str inputs never raise AttributeError on key builders
    assert canonicalize_ip_key(None) == "None"
    assert auto_ban._canonical_ip(None) == "None"
    assert ip_rules._canonical_ip(12345) == "12345"
    assert auto_ban._canonical_ip("  ::ffff:10.0.0.1 ") == "10.0.0.1"
    assert ip_rules._canonical_ip("2001:0db8::0001") == "2001:db8::1"

    # Security router & schemas delegate to canonicalize_ip
    assert _canonicalize_ip_or_raise("::ffff:198.51.100.7") == "198.51.100.7"
    with pytest.raises(ValidationError):
        _canonicalize_ip_or_raise("not-an-ip")
    assert IPAddressRequest(ip_address="2001:0db8:0000::2").ip_address == "2001:db8::2"
    assert IPAddressRemoveRequest(ip_address="::ffff:203.0.113.9").ip_address == "203.0.113.9"


# ---------------------------------------------------------------------------
# P2-2 (#1 & #31): Shared public is_reserved_reset_token helper
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_2_circuit_breaker_reserved_reset_token_single_source_of_truth() -> None:
    assert is_reserved_reset_token("") is True
    assert is_reserved_reset_token("*") is True
    assert is_reserved_reset_token(reg_mod._RESET_ALL_TOKEN) is True
    assert is_reserved_reset_token("database") is False

    reg = reg_mod.CircuitBreakerRegistry()
    with patch.object(reg_mod._circuit_breaker_reset_channel, "publish", AsyncMock()) as pub_spy:
        assert await reg.reset(reg_mod._RESET_ALL_TOKEN, broadcast=True) is False
        assert await reg.reset("*", broadcast=True) is False
        pub_spy.assert_not_awaited()


# ---------------------------------------------------------------------------
# P2-3 (#10): _SMTPConnectionPool._ensure_loop_semaphore returns local semaphore
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_3_smtp_ensure_loop_semaphore_returns_local_instance_across_swap() -> None:
    pool = _SMTPConnectionPool(max_connections=3)
    other_loop = MagicMock(spec=asyncio.AbstractEventLoop)
    other_sem = asyncio.Semaphore(3)
    fake_conn = MagicMock()
    pool._loop = other_loop
    pool._idle.append((fake_conn, 0.0))

    async def _swap_pool_mid_close(_conn: Any) -> None:
        # Simulate another loop swapping pool._semaphore while _close_quietly awaits
        pool._loop = MagicMock(spec=asyncio.AbstractEventLoop)
        pool._semaphore = other_sem

    current_loop = asyncio.get_running_loop()
    with patch("src.app.clients.notifications.smtp._close_quietly", AsyncMock(side_effect=_swap_pool_mid_close)):
        returned_sem = await pool._ensure_loop_semaphore(current_loop)

    assert returned_sem is not other_sem


# ---------------------------------------------------------------------------
# P2-4 (#17): setup_logging() detaches _owned_queue_handler BEFORE stopping listener
# ---------------------------------------------------------------------------


def test_p2_4_setup_logging_detaches_queue_handler_before_stopping_listener() -> None:
    order: list[str] = []
    fake_handler = logging.NullHandler()
    fake_listener = MagicMock()
    fake_listener.handlers = []

    root_logger = logging.getLogger()
    root_logger.addHandler(fake_handler)
    orig_remove = root_logger.removeHandler

    def _spy_remove(h: logging.Handler) -> None:
        if h is fake_handler:
            order.append("remove_handler")
        orig_remove(h)

    def _spy_stop(_listener: Any) -> None:
        order.append("stop_listener")

    orig_listener = core_logger._log_listener
    orig_owned = core_logger._owned_queue_handler
    try:
        core_logger._log_listener = fake_listener
        core_logger._owned_queue_handler = fake_handler  # type: ignore[assignment]
        with (
            patch.object(root_logger, "removeHandler", side_effect=_spy_remove),
            patch.object(core_logger, "_stop_listener_safely", side_effect=_spy_stop),
        ):
            core_logger._detach_and_stop_log_listener()
    finally:
        core_logger._log_listener = orig_listener
        core_logger._owned_queue_handler = orig_owned

    assert order == ["remove_handler", "stop_listener"]


# ---------------------------------------------------------------------------
# P2-5 (#22): Malformed p:<uid>: clears multi-org auth cache (fail-safe)
# ---------------------------------------------------------------------------


def test_p2_5_multi_org_auth_cache_malformed_pair_payload_clears_all() -> None:
    tid = uuid4()
    multi_org_auth_cache.set_cached_multi_org_member_auth(10, tid, {"id": 10})
    multi_org_auth_cache.set_cached_multi_org_member_auth(20, tid, {"id": 20})

    multi_org_auth_cache._on_multi_org_member_auth_invalidation("p:10:")
    assert multi_org_auth_cache.get_cached_multi_org_member_auth(10, tid) is None
    assert multi_org_auth_cache.get_cached_multi_org_member_auth(20, tid) is None


# ---------------------------------------------------------------------------
# P2-6 (#29): Best-effort last_used_at fallback when legacy digest upgrade fails
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_6_legacy_api_key_updates_last_used_at_when_isolated_upgrade_fails() -> None:
    tid = uuid4()
    db = AsyncMock()
    svc = APIKeyService(db)
    svc.crud = MagicMock()
    svc.crud.update = AsyncMock()

    db_payload = {
        "user_id": 5,
        "tenant_id": tid,
        "scopes": ["read"],
        "key_id": 99,
        "expires_at": None,
        "valid_from": None,
        "tier_id": 1,
        "tier_name": "pro",
        "_legacy_digest": True,
    }
    with (
        patch("src.app.modules.api_keys.service.cache_client.get", AsyncMock(return_value=None)),
        patch("src.app.modules.api_keys.service.cache_client.set", AsyncMock()),
        patch.object(svc, "_validate_from_db", AsyncMock(return_value=db_payload)),
        patch.object(svc, "_upgrade_legacy_digest_isolated", AsyncMock(return_value=False)),
    ):
        res = await svc.validate_api_key("legacy-raw-key")

    assert res is not None
    assert res["key_id"] == 99
    svc.crud.update.assert_awaited_once()
    assert svc.crud.update.await_args.kwargs["id"] == 99
    assert "last_used_at" in svc.crud.update.await_args.kwargs["object"]
    assert svc.crud.update.await_args.kwargs["commit"] is False


# ---------------------------------------------------------------------------
# P2-7 (#30 & #27): Feature flag uuid unique violation not misclassified &
# unified _decision_lock_keys scope on tenant flag write paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_7_feature_flag_uuid_violation_and_unified_decision_lock_keys() -> None:
    tid = uuid4()
    keys = _decision_lock_keys(tid, ["dark_mode"])
    assert len(keys) == 3
    assert any(k.endswith(":features") for k in keys)
    assert any(k.endswith(":feature:dark_mode") for k in keys)
    assert any(k.endswith(":feature_value:dark_mode") for k in keys)

    # PostgreSQL uq_feature_flags_uuid violation must NOT be misreported as DuplicateError("key")
    db = AsyncMock()
    db.rollback = AsyncMock()
    svc = FeatureFlagService(db)
    uuid_err = IntegrityError(
        "INSERT INTO feature_flags",
        {},
        Exception('duplicate key value violates unique constraint "uq_feature_flags_uuid"'),
    )
    with (
        patch.object(svc, "create", AsyncMock(side_effect=uuid_err)),
        pytest.raises(IntegrityError),
    ):
        await svc.create_flag(
            FeatureFlagCreate(key="beta", description="d", default_value=False, value_type="boolean")
        )

    # update_tenant_flag locks all 3 decision keys via _with_flag_locks
    captured_lock_keys: list[list[str]] = []

    async def _capture_locks(lock_keys: Any, coro: Any) -> Any:
        captured_lock_keys.append(list(lock_keys))
        return await coro

    with (
        patch.object(ff_mod, "_with_flag_locks", side_effect=_capture_locks),
        patch.object(svc, "_upsert_tenant_override", AsyncMock()),
        patch.object(svc, "_invalidate_decision_keys", AsyncMock()),
    ):
        await svc.update_tenant_flag(tid, "dark_mode", True)

    assert len(captured_lock_keys) == 1
    assert set(captured_lock_keys[0]) == set(keys)


# ---------------------------------------------------------------------------
# P2-8 (#2 & #3): Outbox purge handles rowcount == -1 cleanly without decrementing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_8_outbox_purge_handles_negative_rowcount_without_decrementing() -> None:
    id1, id2 = uuid4(), uuid4()
    select_res = MagicMock()
    select_res.scalars.return_value.all.return_value = [id1, id2]
    delete_res = MagicMock()
    delete_res.rowcount = -1

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[select_res, delete_res])
    db.commit = AsyncMock()

    removed = await purge_published_outbox_events(db, retention_days=7, batch_size=10)
    assert removed == 2


# ---------------------------------------------------------------------------
# P2-9 (#5 & #6): _accepts_kwarg ignores POSITIONAL_ONLY & hoists out of loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_9_notification_recovery_positional_only_and_hoisted_signature_check() -> None:
    def _pos_only(nid: Any, retry_count: int = 0, /) -> bool:
        return bool(nid and retry_count)

    def _kw_ok(nid: Any, *, retry_count: int = 0) -> bool:
        return bool(nid and retry_count)

    assert notif_recovery._accepts_kwarg(_pos_only, "retry_count") is False
    assert notif_recovery._accepts_kwarg(_kw_ok, "retry_count") is True

    # Hoisted: inspect.signature called ONCE for a batch of 3 notifications
    nids = [uuid4(), uuid4(), uuid4()]
    fake_pool = MagicMock()
    fake_pool.pipeline = MagicMock(side_effect=RuntimeError("pipe down"))

    async def _single(nid: Any, *, retry_count: int = 0) -> bool:
        return retry_count > 0

    sig_calls = 0
    real_sig = inspect.signature

    def _counting_sig(fn: Any) -> inspect.Signature:
        nonlocal sig_calls
        sig_calls += 1
        return real_sig(fn)

    with (
        patch("src.app.core.utils.queue.pool", fake_pool),
        patch.object(
            notif_recovery,
            "_svc_attr",
            side_effect=lambda name, default: _single if name == "_notification_job_is_live" else default,
        ),
        patch("inspect.signature", side_effect=_counting_sig),
    ):
        res = await notif_recovery._notifications_jobs_live(nids, retry_counts={nids[0]: 1, nids[1]: 2, nids[2]: 3})

    assert res == {nids[0]: True, nids[1]: True, nids[2]: True}
    assert sig_calls == 1


# ---------------------------------------------------------------------------
# P2-10 (#9): migrate_tenant_cache_index pipelines TTL reads (zero client.ttl calls)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_10_migrate_tenant_cache_index_pipelines_ttl_reads() -> None:
    ttl_pipe_batches: list[list[str]] = []
    expire_calls: list[tuple[str, int]] = []

    class _FullPipe:
        def __init__(self) -> None:
            self._ttl_keys: list[str] = []

        async def __aenter__(self) -> _FullPipe:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        def ttl(self, key: str) -> None:
            self._ttl_keys.append(key)

        def sadd(self, _k: str, *_m: str) -> None:
            pass

        def expire(self, key: str, ttl: int) -> None:
            expire_calls.append((key, ttl))

        async def execute(self) -> list[int]:
            if self._ttl_keys:
                ttl_pipe_batches.append(list(self._ttl_keys))
                return [50000 if k == "tenant_index:t9" else 10000 for k in self._ttl_keys]
            return [1]

    fake_redis = MagicMock()
    fake_redis.scan = AsyncMock(return_value=(0, [b"tenant:t9:items:1", b"tenant:t9:items:2"]))
    fake_redis.ttl = AsyncMock(side_effect=AssertionError("sequential client.ttl should not be called"))
    fake_redis.pipeline = MagicMock(side_effect=lambda **_kw: _FullPipe())

    with patch.object(tenant_index_mod._state, "client", fake_redis):
        res = await tenant_index_mod.migrate_tenant_cache_index()

    assert res == {"tenants_migrated": 1, "keys_indexed": 2}
    # 2 pipelined TTL batches (1 for scanned keys, 1 for touched target sets)
    assert len(ttl_pipe_batches) == 2
    assert dict(expire_calls)["tenant_index:t9"] == 50000


# ---------------------------------------------------------------------------
# P2-11 (#13 & #14): AI session lock skips final 0.4s sleep & records fail-open
# when Redis client disappears mid-wait.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_11_ai_session_lock_skips_final_sleep_and_records_fail_open() -> None:
    _SESSION_CREATE_LOCKS.clear()
    tid = uuid4()

    # 1. Contention path runs len(delays)+1 attempts and sleeps len(delays) times (not after final attempt)
    sleep_calls: list[float] = []

    async def _record_sleep(d: float) -> None:
        sleep_calls.append(d)

    fake_cache = MagicMock()
    fake_cache.client = MagicMock()
    fake_cache.set_nx = AsyncMock(return_value=False)

    with (
        patch("src.app.core.cache.client.cache_client", fake_cache),
        patch("asyncio.sleep", side_effect=_record_sleep),
        pytest.raises(ServiceUnavailableError),
    ):
        async with _session_quota_lock(tid, 101):
            pass

    assert fake_cache.set_nx.await_count == len(_SESSION_LOCK_RETRY_DELAYS) + 1
    assert len(sleep_calls) == len(_SESSION_LOCK_RETRY_DELAYS)
    assert sum(sleep_calls) == pytest.approx(2.0)

    # 2. Client disappearing mid-wait emits record_fail_open("ai:session_quota_lock")
    fail_open_spy = MagicMock()
    flaky_cache = MagicMock()
    flaky_cache.client = MagicMock()

    async def _drop_client_on_set_nx(*_a: Any, **_kw: Any) -> bool:
        flaky_cache.client = None
        return False

    flaky_cache.set_nx = AsyncMock(side_effect=_drop_client_on_set_nx)

    with (
        patch("src.app.core.cache.client.cache_client", flaky_cache),
        patch("asyncio.sleep", AsyncMock()),
        patch("src.app.core.observability.metrics.record_fail_open", fail_open_spy),
    ):
        async with _session_quota_lock(tid, 102):
            pass

    fail_open_spy.assert_called_once_with("ai:session_quota_lock")


# ---------------------------------------------------------------------------
# P2-12 (#24 & #25): Single SELECT on partial quiet-hours PATCH & typed default
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_12_user_preferences_single_select_and_typed_default_record() -> None:
    crud = CRUDUserPreferences(UserPreferences)
    existing_row = SimpleNamespace(
        preferences={"theme": "dark"},
        quiet_hours_start="22:00",
        quiet_hours_end="07:00",
        updated_at=datetime.now(UTC),
    )
    db = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    with (
        patch.object(crud, "get_by_user", AsyncMock(return_value=existing_row)) as get_spy,
        patch.object(crud, "get_or_create", AsyncMock()) as get_or_create_spy,
    ):
        updated = await crud.update_preferences(db=db, user_id=7, updates={"quiet_hours_end": "08:00"})

    assert updated is existing_row
    get_spy.assert_awaited_once()
    get_or_create_spy.assert_not_awaited()

    default_resp = _default_preferences_response()
    assert isinstance(_DefaultPreferencesRecord(), _DefaultPreferencesRecord)
    assert default_resp["email_notifications"] is True
    assert default_resp["push_notifications"] is True
    assert default_resp["quiet_hours_enabled"] is False


# ---------------------------------------------------------------------------
# P2-13 (#21): Tenant resolver cleanup swallows TypeError/ValueError fail-open
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_13_tenant_resolver_reserved_cleanup_handles_type_and_value_errors() -> None:
    bad_client = MagicMock()
    bad_client.delete = MagicMock(return_value="not-awaitable")  # await raises TypeError
    await _purge_reserved_tenant_caches("system", "tenant:slug:system", bad_client)

    bad_client_val = MagicMock()
    bad_client_val.delete = AsyncMock(side_effect=ValueError("bad key"))
    await _purge_reserved_tenant_caches("system", "tenant:slug:system", bad_client_val)


# ---------------------------------------------------------------------------
# P2-14 (#4, #11, #19, #20): Storage helper, LogSanitizer signature, OAuth imports
# ---------------------------------------------------------------------------


def test_p2_14_hygiene_helpers_signatures_and_top_level_imports() -> None:
    tid = uuid4()
    creds = default_local_credentials(tid)
    assert creds["base_url"] == "/files"
    assert str(tid) in creds["base_path"]

    # _redact_scalar no longer carries dead _depth / _max_depth params
    sig = inspect.signature(LogSanitizer._redact_scalar)
    assert list(sig.parameters.keys()) == ["value"]
    assert LogSanitizer._redact_scalar(b"\x80\xff") == "[REDACTED]"

    # SSOProviderResponseError hoisted to module level on Apple & Microsoft providers
    assert apple_provider_mod.SSOProviderResponseError is SSOProviderResponseError
    assert ms_provider_mod.SSOProviderResponseError is SSOProviderResponseError
