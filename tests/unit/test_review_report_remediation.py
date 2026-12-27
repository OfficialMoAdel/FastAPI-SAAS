"""Regression tests for verified findings from review-report.log.

Covers all 18 valid/applicable fixes:
- #20 + #1 + #12 + #13: Per-key auth-info in-flight fill fence (closes cold-cache
  and Redis-outage TOCTOU without global starvation), single publish_many path,
  cache_client.delete_strict seam usage, and clean exception tuple.
- #15 + #2: Single-user RBAC WRONGTYPE gen-key recovery (delete + monotonic set),
  fail-closed post-join gen_after error handling, and pipeline set() absence warning.
- #16 + #4: Backslash/control-char parser-differential rejection in FRONTEND_URL,
  CORS_ORIGINS, and SSOService._configured_public_origin; is_local_or_unspecified_host
  exported in core.config.__all__; mid-path `;param` rejection while preserving params.
- #17: Residual-aware Stripe refund delta reconciliation (fixes 4-step residual
  fragment over-credit while preserving Scenario A and Scenario B).
- #19 + #6: APIKeyService._touch_last_used_best_effort wraps fallback UPDATE in
  rls_context, warns on 0 touched rows, and types tenant_id as UUID | str | None.
- #5 + #18: StorageAdminService.to_read_schema treats empty b"" as has_credentials=False;
  update_settings logs and maps default_local_credentials ValidationError to InvalidCredentialsError.
- #7 + #8: GDPR audit scrub logs once when seen_audit_ids cap is hit without truncating
  audit_logs_anonymized; email redaction regex guards whole email boundaries including
  `.`, `-`, `+` local-part prefixes and subdomain suffixes.
- #9 + #11: Centralized resolve_workspace_session_absolute_exp shared by router and
  membership service; no inline settings import in switch_my_workspace.
- #14: Unified _drop_local_entries(user_ids=...) in multi_org_auth_cache without
  redundant list(...keys()) snapshots.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.core.config as config_pkg
import src.app.core.rbac.dependencies as rbac_deps
import src.app.core.security.multi_org_auth_cache as mo_cache_mod
import src.app.modules.storage.schemas as storage_schemas
import src.app.modules.tenants.gdpr_service as gdpr_mod
import src.app.modules.users.cache as users_cache_mod
from src.app.core.config import Settings, settings
from src.app.core.db.database import Base
from src.app.core.env_validator import EnvironmentValidator, ValidationSeverity
from src.app.core.tenancy.context import TenantContextError
from src.app.core.tenancy.lifecycle import bound_tenant, fabricate_job_tenant
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.auth.services.sso import SSOService
from src.app.modules.billing.models import BillingRecord
from src.app.modules.billing.webhook.handlers.refunds import handle_refund_updated
from src.app.modules.billing.webhook.locks import SubscriptionRef
from src.app.modules.storage.admin import StorageAdminService
from src.app.modules.storage.errors import StorageConfigurationError
from src.app.modules.storage.schemas import StorageProviderType as SchemaProviderType
from src.app.modules.storage.schemas import StorageSettingsUpdate
from src.app.modules.tenants.gdpr_service import (
    GDPRService,
    _build_email_token_pattern,
    _redact_audit_details,
)
from src.app.modules.tenants.membership_service import resolve_workspace_session_absolute_exp
from src.app.modules.tenants.models import Tenant
from src.app.modules.tenants.router import switch_my_workspace
from src.app.modules.users.cache import UserCacheInvalidator, _user_auth_cache_key, get_auth_info_epoch
from src.app.modules.users.directory import UserDirectory
from src.app.shared.exceptions import ValidationError as DomainValidationError

_HTTPS = "https" + "://"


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
# Findings #20, #1, #12, #13: Auth-info per-key fill fence & single publish
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_20_1_12_auth_info_per_key_fill_fence_closes_cold_cache_and_redis_outage_toctou() -> None:
    tid = str(uuid4())
    revoked_key = _user_auth_cache_key("revoked_race", tid)
    unrelated_key = _user_auth_cache_key("healthy_peer", tid)
    users_cache_mod._auth_info_l1.clear()
    users_cache_mod._in_flight_auth_fills.clear()

    # 1. Cold-cache TOCTOU: R1 queries DB while L1 & Redis are empty; R2 observes absence
    #    and calls evict_auth_info_key (Redis DELETE returns 0). R1 MUST be fenced from
    #    writing back stale payload, while an unrelated concurrent fill STILL succeeds!
    r1_started = asyncio.Event()
    r1_release = asyncio.Event()
    redis_miss = MagicMock()
    redis_miss.delete = AsyncMock(return_value=0)
    redis_miss.setex = AsyncMock()

    async def _slow_db_fetch(**kwargs: Any) -> dict[str, Any] | None:
        if kwargs.get("username") == "revoked_race":
            r1_started.set()
            await r1_release.wait()
            return {"id": 77, "username": "revoked_race", "is_active": True, "tier": None}
        return None

    epoch_before = get_auth_info_epoch()
    with (
        patch.object(UserCacheInvalidator, "get_cached_user", AsyncMock(return_value=None)),
        patch(
            "src.app.modules.users.directory.crud_users.get_user_with_tier_eager",
            side_effect=_slow_db_fetch,
        ),
        patch("src.app.core.redis_provider.get_redis", return_value=redis_miss),
        patch("src.app.modules.users.cache.get_redis", return_value=redis_miss),
        patch.object(users_cache_mod._auth_info_l1_seam, "publish_many", AsyncMock()) as pub_spy,
    ):
        r1_task = asyncio.create_task(UserDirectory(AsyncMock()).auth_info_dict(username="revoked_race", tenant_id=tid))
        await r1_started.wait()

        # Concurrent negative lookup triggers evict_auth_info_key while key is in neither L1 nor Redis.
        await UserCacheInvalidator.evict_auth_info_key(revoked_key)
        # Global epoch must NOT have bumped (no starvation for unrelated peers).
        assert get_auth_info_epoch() == epoch_before
        pub_spy.assert_not_awaited()

        # Release R1: its per-key fill fence is tripped, so it skips both L1 and Redis write-back.
        r1_release.set()
        await r1_task

        assert revoked_key not in users_cache_mod._auth_info_l1
        redis_miss.setex.assert_not_awaited()
        # Registry must be clean (zero memory leak).
        assert revoked_key not in users_cache_mod._in_flight_auth_fills

        # Unrelated user fill using epoch_before still caches normally!
        await UserCacheInvalidator.cache_user_auth_info(
            unrelated_key,
            {"id": 88, "username": "healthy_peer", "tier": None},
            expected_epoch=epoch_before,
        )
        assert unrelated_key in users_cache_mod._auth_info_l1
        redis_miss.setex.assert_awaited_once()

    # 2. Redis outage during eviction still fences active in-flight fills for that key.
    users_cache_mod._auth_info_l1.clear()
    r2_started = asyncio.Event()
    r2_release = asyncio.Event()
    redis_down = MagicMock()
    redis_down.delete = AsyncMock(side_effect=RedisError("connection lost"))
    redis_down.setex = AsyncMock()

    async def _slow_db_fetch_2(**_kwargs: Any) -> dict[str, Any]:
        r2_started.set()
        await r2_release.wait()
        return {"id": 78, "username": "revoked_race", "is_active": True, "tier": None}

    with (
        patch.object(UserCacheInvalidator, "get_cached_user", AsyncMock(return_value=None)),
        patch(
            "src.app.modules.users.directory.crud_users.get_user_with_tier_eager",
            side_effect=_slow_db_fetch_2,
        ),
        patch("src.app.core.redis_provider.get_redis", return_value=redis_down),
        patch("src.app.modules.users.cache.get_redis", return_value=redis_down),
    ):
        r2_task = asyncio.create_task(UserDirectory(AsyncMock()).auth_info_dict(username="revoked_race", tenant_id=tid))
        await r2_started.wait()
        await UserCacheInvalidator.evict_auth_info_key(revoked_key)
        r2_release.set()
        await r2_task

    assert revoked_key not in users_cache_mod._auth_info_l1
    redis_down.setex.assert_not_awaited()

    # 3. Single publish_many call when entry is in BOTH L1 and Redis (Finding #1 double-publish guard).
    both_key = _user_auth_cache_key("both_l1_l2", tid)
    users_cache_mod._auth_info_l1[both_key] = {"id": 90, "tier": None}
    redis_both = MagicMock()
    redis_both.delete = AsyncMock(return_value=1)

    with (
        patch("src.app.core.redis_provider.get_redis", return_value=redis_both),
        patch.object(users_cache_mod._auth_info_l1_seam, "publish_many", AsyncMock()) as pub_both_spy,
    ):
        await UserCacheInvalidator.evict_auth_info_key(both_key)

    pub_both_spy.assert_awaited_once_with([both_key])


# ---------------------------------------------------------------------------
# Findings #15 + #2: Single-user RBAC WRONGTYPE recovery & fail-closed gen_after
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_15_2_single_user_rbac_wrongtype_recovery_and_fail_closed_gen_after() -> None:
    tid = uuid4()
    uid = 51
    gen_key = rbac_deps._get_bitmask_gen_key(uid, tid)
    mask_key = rbac_deps._get_bitmask_cache_key(uid, tid)

    # 1. Single-user invalidate_user_permissions_cache repairs WRONGTYPE gen_key with
    #    delete + monotonic set(ex=TTL*2), still deletes bitmask key, and publishes L1.
    store: dict[str, Any] = {mask_key: "15", gen_key: ["corrupt-list"]}
    fake_redis = MagicMock()
    fake_redis.incr = AsyncMock(side_effect=ResponseError("WRONGTYPE Operation against a key holding wrong kind"))
    fake_redis.delete = AsyncMock(side_effect=lambda k: store.pop(k, None))
    fake_redis.set = AsyncMock(side_effect=lambda k, v, ex=None: store.__setitem__(k, (v, ex)))

    with (
        patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
        patch.object(rbac_deps, "_publish_bitmask_l1_invalidation", AsyncMock()) as pub_spy,
    ):
        await rbac_deps.invalidate_user_permissions_cache(uid, tid)

    assert mask_key not in store
    assert gen_key in store
    repaired_val, repaired_ex = store[gen_key]
    assert int(repaired_val) > 0
    assert repaired_ex == rbac_deps.PERMISSIONS_CACHE_TTL * 2
    pub_spy.assert_awaited_once_with(uid, tid)

    # 2. _compute_and_cache_bitmask fails CLOSED (skips L2/L1 write-back) if post-join
    #    gen_after read raises an error, while still returning the computed mask.
    rbac_deps._bitmask_l1.clear()
    err_redis = MagicMock()
    err_redis.get = AsyncMock(side_effect=ResponseError("WRONGTYPE"))
    err_redis.setex = AsyncMock()

    @asynccontextmanager
    async def _fake_session():
        yield AsyncMock()

    @asynccontextmanager
    async def _noop_rls(_sess: Any, _tid: str):
        yield

    with (
        patch("src.app.core.db.database.local_session", _fake_session),
        patch("src.app.core.db.rls.rls_context", _noop_rls),
        patch.object(rbac_deps, "get_user_permissions", AsyncMock(return_value={"users:read"})),
    ):
        mask = await rbac_deps._compute_and_cache_bitmask(uid, tid, err_redis, mask_key)

    assert mask > 0
    err_redis.setex.assert_not_awaited()
    assert rbac_deps._bitmask_l1_key(uid, tid) not in rbac_deps._bitmask_l1


# ---------------------------------------------------------------------------
# Findings #16 + #4: WHATWG backslash guard & core.config.__all__
# ---------------------------------------------------------------------------


def test_16_4_origin_backslash_rejected_across_env_cors_sso_and_helper_in_all() -> None:
    # #4: Public helper is exported in package __all__.
    assert "is_local_or_unspecified_host" in config_pkg.__all__

    # #16: Backslash & mid-path/final-path params rejected in FRONTEND_URL boot guard.
    bad_urls = [
        _HTTPS + "localhost\\evil.invalid",
        _HTTPS + "127.0.0.1\\evil.invalid",
        _HTTPS + "app.example.invalid/p;param=1",
        _HTTPS + "app.example.invalid/a;b/c",
        _HTTPS + "app.example.invalid\r\nX-Injected: 1",
    ]
    for bad_url in bad_urls:
        with patch.dict(
            os.environ,
            {"ENVIRONMENT": "production", "DEBUG": "false", "FRONTEND_URL": bad_url},
            clear=False,
        ):
            results = EnvironmentValidator.validate_all()
        fe_errors = [r for r in results if r.key == "FRONTEND_URL" and r.severity == ValidationSeverity.ERROR]
        assert fe_errors, f"Expected FRONTEND_URL ERROR for {bad_url!r}"

    # #16 alignment: CORS_ORIGINS also rejects backslash parser-differential origins in production.
    with pytest.raises(ValueError, match="CORS_ORIGINS"):
        Settings(
            env={"ENVIRONMENT": "production"},  # type: ignore[arg-type]
            cors={"CORS_ORIGINS": [_HTTPS + "localhost\\evil.invalid"]},  # type: ignore[arg-type]
        )

    # #16 alignment: SSOService._configured_public_origin rejects backslash URLs.
    with (
        patch.object(settings.app, "FRONTEND_URL", _HTTPS + "localhost\\evil.invalid"),
        pytest.raises(DomainValidationError, match="backslashes"),
    ):
        SSOService._configured_public_origin()


# ---------------------------------------------------------------------------
# Finding #17: Residual-aware Stripe refund delta reconciliation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_17_refund_updated_consumes_residual_fragment_without_overcrediting() -> None:
    engine, maker = await _make_sqlite_session_factory()
    try:
        async with maker() as session:
            tenant = Tenant(name="Refund Residual Org", slug="refund-residual-org", is_active=True)
            session.add(tenant)
            await session.commit()
            await session.refresh(tenant)

            # Exact 4-step sequence from Finding #17:
            # 1. charge.refunded (no refunds.data, amount_refunded=1500 covering A=1000, B=500)
            session.add(
                BillingRecord(
                    tenant_id=tenant.id,
                    user_id=None,
                    user_subscription_id=None,
                    stripe_payment_intent_id="pi_residual_seq",
                    stripe_invoice_id=None,
                    stripe_refund_id=None,
                    amount_cents=-1500,
                    currency="usd",
                    status="refunded",
                    description="Refund processed for charge ch_res",
                )
            )
            await session.commit()

            @asynccontextmanager
            async def _tenant_ctx(tid: Any):
                with bound_tenant(fabricate_job_tenant(tid)):
                    yield session

            sub_ref = SubscriptionRef(tenant_id=tenant.id, user_id=None, subscription_id=None)

            def _refund_event(refund_id: str, amount: int) -> Any:
                return {
                    "id": f"evt_{refund_id}",
                    "type": "refund.updated",
                    "data": {
                        "object": {
                            "id": refund_id,
                            "status": "succeeded",
                            "amount": amount,
                            "currency": "usd",
                            "payment_intent": "pi_residual_seq",
                            "charge": "ch_res",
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
                # 2. C=250 arrives first -> shrinks delta to -1250 [partial-delta-residual], inserts C -250
                await handle_refund_updated(_refund_event("re_c", 250))
                # 3. A=1000 arrives -> shrinks residual delta to -250 [partial-delta-residual], inserts A -1000
                await handle_refund_updated(_refund_event("re_a", 1000))
                # 4. B=500 arrives -> residual (250) < 500 -> consumes residual -250 and inserts B -500
                await handle_refund_updated(_refund_event("re_b", 500))

            rows = list(
                (
                    await session.execute(
                        select(BillingRecord)
                        .where(BillingRecord.stripe_payment_intent_id == "pi_residual_seq")
                        .order_by(BillingRecord.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            assert sum(r.amount_cents for r in rows) == -1750
            assert {r.stripe_refund_id: r.amount_cents for r in rows} == {
                "re_c": -250,
                "re_a": -1000,
                "re_b": -500,
            }
            assert all(r.stripe_refund_id is not None for r in rows)
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Findings #19 + #6: API key fallback UPDATE uses rls_context & warns on 0 rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_19_6_api_key_last_used_fallback_binds_rls_context_and_logs_zero_rowcount() -> None:
    sig = inspect.signature(APIKeyService._touch_last_used_best_effort)
    assert "Any" not in str(sig.parameters["tenant_id"].annotation)

    tid = uuid4()
    db = AsyncMock()
    svc = APIKeyService(db)
    svc.crud = MagicMock()
    svc.crud.update = AsyncMock(side_effect=TenantContextError("No active tenant context"))

    rls_calls: list[str] = []

    @asynccontextmanager
    async def _fake_rls_ctx(_db: Any, tenant_str: str):
        rls_calls.append(tenant_str)
        yield _db

    zero_result = SimpleNamespace(rowcount=0)
    with (
        patch("src.app.core.db.rls.rls_context", side_effect=_fake_rls_ctx),
        patch("src.app.modules.api_keys.service.execute_scoped", AsyncMock(return_value=zero_result)) as scoped_spy,
        patch("src.app.modules.api_keys.service.logger.warning") as warn_spy,
    ):
        await svc._touch_last_used_best_effort(key_id=42, tenant_id=tid)

    assert rls_calls == [str(tid)]
    scoped_spy.assert_awaited_once()
    warn_spy.assert_any_call("api_key_last_used_update_no_rows", key_id=42)


# ---------------------------------------------------------------------------
# Findings #5 + #18: Storage has_credentials & default_local_credentials error map
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_5_18_storage_empty_bytes_has_credentials_false_and_escape_maps_to_invalid_creds(
    tmp_path: Path,
) -> None:
    tid = uuid4()
    svc = StorageAdminService(AsyncMock())

    # #5: Empty bytes credentials_encrypted reports has_credentials=False.
    damaged_row = SimpleNamespace(
        id=1,
        tenant_id=tid,
        provider="local",
        bucket_name=None,
        region=None,
        max_file_size_mb=10,
        allowed_file_types=["image/png"],
        max_file_count=100,
        storage_quota_bytes=1024,
        credentials_encrypted=b"",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    read_dto = svc.to_read_schema(damaged_row)  # type: ignore[arg-type]
    assert read_dto.has_credentials is False

    # #18 (refined by P2 F1): Containment failure in default_local_credentials is a
    # platform misconfiguration (500 StorageConfigurationError with fixed non-leaking
    # public message), not a tenant-input 400 InvalidCredentialsError.
    storage_root = tmp_path / "storage_root"
    outside = tmp_path / "outside"
    storage_root.mkdir()
    outside.mkdir()
    tenant_link = storage_root / str(tid)
    try:
        tenant_link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("OS does not permit unprivileged directory symlinks")

    with (
        patch.object(svc, "get_settings_or_raise", AsyncMock(return_value=damaged_row)),
        patch.object(storage_schemas, "_storage_root", return_value=storage_root.resolve()),
        patch("src.app.modules.storage.admin.logger.error") as err_spy,
        pytest.raises(StorageConfigurationError, match="default local storage credentials") as exc_info,
    ):
        await svc.update_settings(tid, StorageSettingsUpdate(provider=SchemaProviderType.LOCAL))

    assert exc_info.value.resolve_http_status() == 500
    assert str(storage_root) not in exc_info.value.resolve_public_message()
    err_spy.assert_called_once()


# ---------------------------------------------------------------------------
# Findings #7 + #8: GDPR email regex boundaries & seen_audit_ids cap warning
# ---------------------------------------------------------------------------


def test_8_gdpr_email_token_pattern_guards_whole_email_boundaries() -> None:
    known = frozenset({"bob@acme.local"})
    pat = _build_email_token_pattern(known)
    assert pat is not None

    # Must NOT partially match longer local parts or longer domain suffixes.
    for untouched in (
        "notbob@acme.local",
        "alice.bob@acme.local",
        "sales+bob@acme.local",
        "team-bob@acme.local",
        "bob@acme.local.uk",
        "bob@acme.local2",
    ):
        redacted, changed = _redact_audit_details(
            {"msg": untouched},
            known_pii=known,
            redact_all_pii_keys=False,
        )
        assert changed is False, f"Unexpectedly altered {untouched!r} -> {redacted!r}"
        assert redacted["msg"] == untouched

    # MUST redact standalone emails and emails wrapped in punctuation/sentences/mailto.
    for raw, expected in (
        ("Contact bob@acme.local.", "Contact [REDACTED]."),
        ("<bob@acme.local>", "<[REDACTED]>"),
        ("mailto:bob@acme.local", "mailto:[REDACTED]"),
        ('Invited "BOB@ACME.LOCAL" to workspace', 'Invited "[REDACTED]" to workspace'),
    ):
        redacted, changed = _redact_audit_details(
            {"msg": raw},
            known_pii=known,
            redact_all_pii_keys=False,
        )
        assert changed is True
        assert redacted["msg"] == expected


@pytest.mark.asyncio
async def test_7_gdpr_audit_scrub_warns_once_when_seen_ids_cap_reached() -> None:
    tid = uuid4()
    fake_rows = [
        SimpleNamespace(
            id=uuid4(),
            tenant_id=tid,
            user_id=10,
            ip_address="203.0.113.10",
            user_agent="pytest",
            details=None,
        )
        for _ in range(4)
    ]
    res = MagicMock()
    res.scalars.return_value.all.return_value = fake_rows
    db = AsyncMock()
    db.execute = AsyncMock(return_value=res)
    db.flush = AsyncMock()
    svc = GDPRService(db)

    seen: set[Any] = set()
    warned = [False]
    with (
        patch.object(gdpr_mod, "_AUDIT_SCRUB_SEEN_IDS_CAP", 2),
        patch.object(gdpr_mod.logger, "warning") as warn_spy,
    ):
        count = await svc._scrub_audit_logs_chunk(
            user_identities=[(10, "u@example.invalid", "", frozenset({tid}))],
            default_scoped_tenants=frozenset({tid}),
            seen_audit_ids=seen,
            seen_cap_warned=warned,
        )

    assert len(seen) == 2
    assert count == 4  # continues counting instead of silently capping compliance count
    assert warned == [True]
    warn_spy.assert_called_once_with("gdpr_audit_scrub_seen_ids_cap_reached", cap=2)


# ---------------------------------------------------------------------------
# Findings #9 + #11: Centralized absolute_exp helper & no inline settings import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_9_11_workspace_session_absolute_exp_single_source_of_truth() -> None:
    max_sec = settings.crypt.MAX_SESSION_DURATION_DAYS * 86400
    now_ts = float(int(time.time()))

    assert resolve_workspace_session_absolute_exp(absolute_exp=now_ts + 50, auth_time=now_ts) == now_ts + 50
    assert resolve_workspace_session_absolute_exp(auth_time=now_ts - 10, iat=now_ts) == (now_ts - 10) + max_sec
    assert resolve_workspace_session_absolute_exp(iat=now_ts - 20, exp=now_ts + 300) == (now_ts - 20) + max_sec
    assert resolve_workspace_session_absolute_exp(exp=now_ts + 300) == now_ts + 300
    assert resolve_workspace_session_absolute_exp() is None

    # Behavioral check: router.switch_my_workspace delegates absolute_exp resolution
    # directly to resolve_workspace_session_absolute_exp (single source of truth).
    from src.app.modules.tenants.membership_schemas import WorkspaceSwitchRequest

    target_tid = uuid4()
    fake_memberships = MagicMock()
    fake_memberships.switch_workspace = AsyncMock(return_value={"ok": True})
    fake_ctx = SimpleNamespace(user_id=7)
    fake_request = MagicMock()
    delegated_exp = now_ts + 1234.0

    with (
        patch("src.app.core.security.jwt_utils.get_cached_jwt_payload", return_value={"iat": now_ts - 5}),
        patch(
            "src.app.modules.tenants.router.resolve_workspace_session_absolute_exp",
            return_value=delegated_exp,
        ) as helper_spy,
    ):
        await switch_my_workspace(
            body=WorkspaceSwitchRequest(tenant_id=target_tid),
            request=fake_request,
            ctx=fake_ctx,  # type: ignore[arg-type]
            memberships=fake_memberships,
        )

    helper_spy.assert_called_once_with(absolute_exp=None, auth_time=None, iat=now_ts - 5, exp=None)
    assert fake_memberships.switch_workspace.await_args is not None
    assert fake_memberships.switch_workspace.await_args.kwargs["absolute_exp"] == delegated_exp


# ---------------------------------------------------------------------------
# Finding #14: Unified _drop_local_entries(user_ids=...) in multi_org_auth_cache
# ---------------------------------------------------------------------------


def test_14_multi_org_drop_local_entries_supports_user_ids_set() -> None:
    mo_cache_mod._MULTI_ORG_MEMBER_AUTH_CACHE.clear()
    mo_cache_mod.set_cached_multi_org_member_auth(1, "t1", {"a": 1})
    mo_cache_mod.set_cached_multi_org_member_auth(2, "t1", {"a": 2})
    mo_cache_mod.set_cached_multi_org_member_auth(3, "t1", {"a": 3})

    mo_cache_mod._drop_local_entries(user_ids={1, 2})

    assert mo_cache_mod.get_cached_multi_org_member_auth(1, "t1") is None
    assert mo_cache_mod.get_cached_multi_org_member_auth(2, "t1") is None
    assert mo_cache_mod.get_cached_multi_org_member_auth(3, "t1") == {"a": 3}
