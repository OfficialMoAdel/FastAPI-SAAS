"""Regression tests for Phase 2 (Tier 2 Medium-Priority) verified review findings.

Covers all 16 Tier 2 findings:
- #28: EnvironmentValidator.validate_all guards urlparse() ValueError on malformed IPv6 URLs.
- #32: Shared is_local_or_unspecified_host rejects 0.0.0.0, ::, 127.0.0.2, ::ffff:127.0.0.1,
       localhost., *.localhost, and inet_aton IPv4 literals (127.1, 2130706433).
- #9:  EnvironmentValidator rejects FRONTEND_URL with query, fragment, params, or userinfo.
- #7:  _batch_read_ttls catches RedisError (TimeoutError/ConnectionError/ResponseError)
       on both pipeline and per-key fallback paths.
- #31: RoleService.remove_role_from_user strips roles from revoked/suspended home-tenant
       members while assign_role_to_user continues rejecting revoked home-tenant members.
- #35: APIKeyService.validate_api_key legacy fallback catches TenantContextError (and any
       unexpected error) cleanly and falls back to execute_scoped with ExplicitTenant.
- #25: switch_my_workspace derives absolute_exp fallback (auth_time -> iat -> exp) for
       pre-rollout access tokens lacking absolute_exp.
- #34: _is_refund_owner_retry_expired ignores refund.created so slow async refunds settling
       after 30 minutes are never dropped on first delivery.
- #33: _extract_delta_refund_rows operates strictly on ScopedResult and fails loudly on
       malformed result objects instead of silently returning [].
- #38: _with_flag_locks acquires 500+ keys iteratively without RecursionError in sorted order.
- #37: FeatureFlagService.create_flag converts duplicate key="uuid_support" to DuplicateError
       (409) on fallback branches while still re-raising IntegrityError on uuid violations.
- #14: protect_outbox_payload rejects NaN, Inf, -Inf, and >64-bit ints with ValueError.
- #15 + #16: StorageAdminService.update_settings self-heals empty bytes b"" credentials and
       unconditionally clears stale bucket_name/region on LOCAL rows.
- #17: default_local_credentials enforces LocalCredentials._validate_base_path (rejecting
       escaping symlinks) and is exported in schemas.__all__.
- #11: _session_quota_lock emits record_fail_open("ai:session_quota_lock") when Redis client
       is None on entry.
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError as PydanticValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.modules.storage.schemas as storage_schemas
from src.app.core.config import is_local_or_unspecified_host, settings
from src.app.core.db.database import Base
from src.app.core.env_validator import EnvironmentValidator, ValidationSeverity
from src.app.core.events.outbox import protect_outbox_payload
from src.app.core.security.encryption import CredentialEncryption
from src.app.core.tenancy.context import TenantContextError
from src.app.core.utils.cache.tenant_index import _batch_read_ttls
from src.app.modules.ai.sessions import _SESSION_CREATE_LOCKS, _session_quota_lock
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.billing.webhook.handlers.refunds import (
    _extract_delta_refund_rows,
    _is_refund_owner_retry_expired,
    handle_refund_updated,
)
from src.app.modules.feature_flags.schemas import FeatureFlagCreate
from src.app.modules.feature_flags.service import FeatureFlagService, _with_flag_locks, reset_feature_flag_locks
from src.app.modules.rbac.models import Role, UserRole
from src.app.modules.rbac.service import RoleService
from src.app.modules.storage.admin import StorageAdminService
from src.app.modules.storage.schemas import StorageProviderType as SchemaProviderType
from src.app.modules.storage.schemas import StorageSettingsUpdate, default_local_credentials
from src.app.modules.tenants import MembershipStatus, WorkspaceSwitchRequest
from src.app.modules.tenants.models import Tenant, TenantMembership
from src.app.modules.tenants.router import switch_my_workspace
from src.app.modules.users.models import User
from src.app.shared.exceptions import DuplicateError, ModelNotFoundError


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
# Findings #28, #32, #9: FRONTEND_URL boot validation hardening
# ---------------------------------------------------------------------------

_SCHEME_HTTP = "http://"
_SCHEME_HTTPS = "https://"


@pytest.mark.parametrize(
    "bad_url",
    [
        # #28: Malformed IPv6 literals that make urlparse() raise ValueError
        _SCHEME_HTTP + "[::1",
        _SCHEME_HTTP + "[::1:3000",
        # #32: Extended loopback / unspecified / localhost variants
        _SCHEME_HTTP + "0.0.0.0:3000",
        _SCHEME_HTTP + "[::]:3000",
        _SCHEME_HTTP + "127.0.0.2:3000",
        _SCHEME_HTTP + "[::ffff:127.0.0.1]:3000",
        _SCHEME_HTTP + "localhost.:3000",
        _SCHEME_HTTP + "sub.localhost:3000",
        _SCHEME_HTTP + "127.1:3000",
        _SCHEME_HTTP + "2130706433:3000",
        # #9: Disallowed URL parts rejected by SSOService._configured_public_origin()
        _SCHEME_HTTPS + "app.example.invalid?foo=bar",
        _SCHEME_HTTPS + "app.example.invalid#frag",
        _SCHEME_HTTPS + "app.example.invalid;param=1",
        _SCHEME_HTTPS + "user:pass@app.example.invalid",
        _SCHEME_HTTPS + "user@app.example.invalid",
    ],
)
def test_28_32_9_env_validator_rejects_malformed_local_and_sso_incompatible_frontend_urls(bad_url: str) -> None:
    with patch.dict(
        os.environ,
        {"ENVIRONMENT": "production", "DEBUG": "false", "FRONTEND_URL": bad_url},
        clear=False,
    ):
        results = EnvironmentValidator.validate_all()

    fe_errors = [r for r in results if r.key == "FRONTEND_URL" and r.severity == ValidationSeverity.ERROR]
    assert fe_errors, f"Expected FRONTEND_URL ERROR for {bad_url!r}"


def test_32_is_local_or_unspecified_host_allows_public_hosts() -> None:
    assert is_local_or_unspecified_host("app.example.invalid") is False
    assert is_local_or_unspecified_host("mylocalhost.example.invalid") is False
    assert is_local_or_unspecified_host("203.0.113.10") is False
    assert is_local_or_unspecified_host("localhost.") is True
    assert is_local_or_unspecified_host("api.localhost") is True
    assert is_local_or_unspecified_host("0.0.0.0") is True
    assert is_local_or_unspecified_host("::ffff:127.0.0.1") is True


# ---------------------------------------------------------------------------
# Finding #7: _batch_read_ttls catches RedisError on pipeline & per-key fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_7_batch_read_ttls_catches_redis_error_on_pipeline_and_fallback() -> None:
    class _FailingPipe:
        async def __aenter__(self) -> _FailingPipe:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        def ttl(self, _k: str) -> None:
            pass

        async def execute(self) -> list[int]:
            raise RedisTimeoutError("pipeline timed out")

    client = MagicMock()
    client.pipeline = MagicMock(return_value=_FailingPipe())
    client.ttl = AsyncMock(side_effect=[120, RedisConnectionError("conn reset")])

    ttls = await _batch_read_ttls(client, ["tenant:t1:k1", "tenant:t1:k2"])
    assert ttls == [120, None]


# ---------------------------------------------------------------------------
# Finding #31: remove_role_from_user cleans up revoked/suspended home members
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_31_remove_role_works_for_revoked_member_while_assign_rejects() -> None:
    engine, maker = await _make_sqlite_session_factory()
    try:
        async with maker() as session:
            tenant = Tenant(name="RBAC Phase2", slug="rbac-phase2", is_active=True)
            session.add(tenant)
            await session.flush()

            user = User(
                name="Revoked Home",
                username="revoked_rbac_u",
                email="revoked_rbac@example.invalid",
                hashed_password="pw",
                tenant_id=tenant.id,
                is_active=True,
            )
            role = Role(
                tenant_id=tenant.id,
                name="editor",
                description="Editor role",
                is_system=False,
            )
            session.add_all([user, role])
            await session.flush()

            session.add(
                TenantMembership(
                    tenant_id=tenant.id,
                    user_id=user.id,
                    status=MembershipStatus.REVOKED.value,
                )
            )
            session.add(UserRole(tenant_id=tenant.id, user_id=user.id, role_id=role.id))
            await session.commit()

            svc = RoleService(session, tenant.id)

            # Assigning a new role to a revoked home-tenant member must still fail with 404.
            with pytest.raises(ModelNotFoundError):
                await svc.assign_role_to_user(user_id=user.id, role_id=role.id, actor_is_superuser=True)

            # Removing a lingering role from the same revoked member MUST succeed.
            with patch(
                "src.app.modules.users.session_invalidation.invalidate_user_sessions",
                AsyncMock(),
            ) as inv_spy:
                await svc.remove_role_from_user(user_id=user.id, role_id=role.id, actor_is_superuser=True)
                inv_spy.assert_awaited_once()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Finding #35: API key legacy fallback swallows TenantContextError & uses scoped update
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_35_validate_api_key_legacy_fallback_handles_tenant_context_error_without_failing() -> None:
    tid = uuid4()
    db = AsyncMock()
    svc = APIKeyService(db)
    svc.crud = MagicMock()
    svc.crud.update = AsyncMock(side_effect=TenantContextError("No active tenant context"))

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
    cache_set_spy = AsyncMock()
    scoped_spy = AsyncMock()

    with (
        patch("src.app.modules.api_keys.service.cache_client.get", AsyncMock(return_value=None)),
        patch("src.app.modules.api_keys.service.cache_client.set", cache_set_spy),
        patch("src.app.modules.api_keys.service.execute_scoped", scoped_spy),
        patch.object(svc, "_validate_from_db", AsyncMock(return_value=dict(db_payload))),
        patch.object(svc, "_upgrade_legacy_digest_isolated", AsyncMock(return_value=False)),
    ):
        res = await svc.validate_api_key("legacy-raw-key-1")

    assert res is not None and res["key_id"] == 99
    scoped_spy.assert_awaited_once()
    cache_set_spy.assert_awaited_once()

    # Even if the fallback scoped update ALSO raises an unexpected error, auth still succeeds.
    with (
        patch("src.app.modules.api_keys.service.cache_client.get", AsyncMock(return_value=None)),
        patch("src.app.modules.api_keys.service.cache_client.set", AsyncMock()) as cache_set_spy_2,
        patch(
            "src.app.modules.api_keys.service.execute_scoped",
            AsyncMock(side_effect=ValueError("unexpected driver fault")),
        ),
        patch.object(svc, "_validate_from_db", AsyncMock(return_value=dict(db_payload))),
        patch.object(svc, "_upgrade_legacy_digest_isolated", AsyncMock(return_value=False)),
    ):
        res2 = await svc.validate_api_key("legacy-raw-key-2")

    assert res2 is not None and res2["key_id"] == 99
    cache_set_spy_2.assert_awaited_once()


# ---------------------------------------------------------------------------
# Finding #25: switch_my_workspace derives absolute_exp fallback for pre-rollout tokens
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_25_switch_my_workspace_derives_absolute_exp_when_claim_absent() -> None:
    target_tid = uuid4()
    max_sec = settings.crypt.MAX_SESSION_DURATION_DAYS * 86400
    now_ts = float(int(time.time()))

    cases = [
        ({"auth_time": now_ts - 60, "iat": now_ts - 10, "exp": now_ts + 900}, (now_ts - 60) + max_sec),
        ({"iat": now_ts - 120, "exp": now_ts + 900}, (now_ts - 120) + max_sec),
        ({"exp": now_ts + 600}, now_ts + 600),
    ]

    for payload, expected_abs in cases:
        fake_memberships = MagicMock()
        fake_memberships.switch_workspace = AsyncMock(return_value={"ok": True})
        fake_ctx = SimpleNamespace(user_id=7)
        fake_request = MagicMock()

        with patch("src.app.core.security.jwt_utils.get_cached_jwt_payload", return_value=payload):
            await switch_my_workspace(
                body=WorkspaceSwitchRequest(tenant_id=target_tid),
                request=fake_request,
                ctx=fake_ctx,  # type: ignore[arg-type]
                memberships=fake_memberships,
            )

        assert fake_memberships.switch_workspace.await_args is not None
        assert fake_memberships.switch_workspace.await_args.kwargs["absolute_exp"] == expected_abs


# ---------------------------------------------------------------------------
# Findings #34 + #33: Stripe async refund retry window & strict ScopedResult
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_34_and_33_refund_retry_ignores_refund_created_and_extract_fails_loudly() -> None:
    # #34: Slow async refund created 4 hours ago whose event omits event.created must NOT be dropped.
    old_refund_event: Any = {
        "id": "evt_slow_async",
        "type": "refund.updated",
        "data": {
            "object": {
                "id": "re_slow_async",
                "status": "succeeded",
                "amount": 500,
                "currency": "eur",
                "payment_intent": "pi_slow_async",
                "created": time.time() - 14400,
            }
        },
    }
    assert _is_refund_owner_retry_expired(old_refund_event) is False

    with (
        patch(
            "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
            AsyncMock(return_value=(None, None)),
        ),
        pytest.raises(ValueError, match="Could not resolve billing owner"),
    ):
        await handle_refund_updated(old_refund_event)

    # #33: Broken/non-ScopedResult object raises loudly instead of silently returning [].
    with pytest.raises(AttributeError):
        _extract_delta_refund_rows(object())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Findings #38 + #37: Feature flags iterative locks & precise key/uuid duplicate detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_38_and_37_feature_flags_iterative_locks_and_uuid_named_key_dup() -> None:
    reset_feature_flag_locks()

    # #38: 500 keys would exceed Python recursion limit with recursive locking; iterative succeeds.
    keys = [f"tenant:t1:feature:flag_{i:04d}" for i in range(500)]

    async def _work() -> str:
        return "ok"

    assert await _with_flag_locks(keys, _work()) == "ok"

    # #37: Duplicate key whose value contains "uuid" (e.g. "uuid_support") on a custom
    # constraint name must still produce 409 DuplicateError, while (uuid)= still re-raises.
    db = AsyncMock()
    db.rollback = AsyncMock()
    svc = FeatureFlagService(db)

    class _FakeOrig(Exception):
        def __init__(self, msg: str, *, pgcode: str = "23505", constraint_name: str = "") -> None:
            super().__init__(msg)
            self.pgcode = pgcode
            self.constraint_name = constraint_name

    key_dup_err = IntegrityError(
        "INSERT INTO feature_flags",
        {},
        _FakeOrig(
            'duplicate key value violates unique constraint "custom_ff_uniq"\n'
            "DETAIL:  Key (key)=(uuid_support) already exists.",
            constraint_name="custom_ff_uniq",
        ),
    )
    with (
        patch.object(svc, "create", AsyncMock(side_effect=key_dup_err)),
        pytest.raises(DuplicateError),
    ):
        await svc.create_flag(
            FeatureFlagCreate(key="uuid_support", description="d", default_value=False, value_type="boolean")
        )

    uuid_dup_err = IntegrityError(
        "INSERT INTO feature_flags",
        {},
        _FakeOrig(
            'duplicate key value violates unique constraint "custom_uuid_uniq"\n'
            "DETAIL:  Key (uuid)=(00000000-0000-0000-0000-000000000001) already exists.",
            constraint_name="custom_uuid_uniq",
        ),
    )
    with (
        patch.object(svc, "create", AsyncMock(side_effect=uuid_dup_err)),
        pytest.raises(IntegrityError),
    ):
        await svc.create_flag(
            FeatureFlagCreate(key="normal_flag", description="d", default_value=False, value_type="boolean")
        )


# ---------------------------------------------------------------------------
# Finding #14: Outbox scalar encryption rejects NaN/Inf and >64-bit ints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_scalar", [float("nan"), float("inf"), float("-inf"), 1 << 65])
def test_14_protect_outbox_payload_rejects_non_finite_and_oversized_int_scalars(bad_scalar: Any) -> None:
    enc = CredentialEncryption(Fernet.generate_key().decode())
    payload = {"context": {"otp": bad_scalar}}
    with (
        patch("src.app.core.events.outbox._resolve_outbox_encryptor", return_value=enc),
        pytest.raises(ValueError),
    ):
        protect_outbox_payload(payload)


# ---------------------------------------------------------------------------
# Findings #15, #16, #17: Storage self-heal on b"", cloud metadata clearing, containment & __all__
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_15_16_17_storage_self_heal_empty_bytes_clears_cloud_meta_and_enforces_containment(
    tmp_path: Path,
) -> None:
    tid = uuid4()

    # #15 + #16: Existing LOCAL row with empty-bytes b"" credentials and stale S3 metadata.
    db = AsyncMock()
    svc = StorageAdminService(db)
    damaged_local = SimpleNamespace(
        tenant_id=tid,
        provider="local",
        bucket_name="stale-s3-bucket",
        region="us-east-1",
        credentials_encrypted=b"",
        max_file_size_mb=10,
        allowed_file_types=None,
        max_file_count=100,
        storage_quota_bytes=1024,
        updated_at=datetime.now(UTC),
    )
    with (
        patch.object(svc, "get_settings_or_raise", AsyncMock(return_value=damaged_local)),
        patch.object(svc, "_validate_credentials", AsyncMock()) as val_spy,
        patch("src.app.modules.storage.admin.close_tenant_cached_providers", AsyncMock()),
    ):
        healed = await svc.update_settings(tid, StorageSettingsUpdate(provider=SchemaProviderType.LOCAL))

    val_spy.assert_awaited_once()
    assert healed.credentials_encrypted
    assert healed.bucket_name is None
    assert healed.region is None

    # #17: default_local_credentials is in __all__ and enforces LocalCredentials._validate_base_path.
    assert "default_local_credentials" in storage_schemas.__all__

    storage_root = tmp_path / "storage_root"
    outside_dir = tmp_path / "outside_escape"
    storage_root.mkdir()
    outside_dir.mkdir()
    tenant_link = storage_root / str(tid)
    try:
        tenant_link.symlink_to(outside_dir, target_is_directory=True)
    except OSError:
        pytest.skip("OS does not permit unprivileged directory symlinks")

    with (
        patch.object(storage_schemas, "_storage_root", return_value=storage_root.resolve()),
        pytest.raises(PydanticValidationError, match="inside the platform storage root"),
    ):
        default_local_credentials(tid)


# ---------------------------------------------------------------------------
# Finding #11: AI session quota lock emits fail-open telemetry when Redis is None on entry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_11_session_quota_lock_emits_fail_open_when_redis_none_at_entry() -> None:
    _SESSION_CREATE_LOCKS.clear()
    tid = uuid4()
    fail_open_spy = MagicMock()
    down_cache = MagicMock()
    down_cache.client = None

    with (
        patch("src.app.core.cache.client.cache_client", down_cache),
        patch("src.app.core.observability.metrics.record_fail_open", fail_open_spy),
    ):
        async with _session_quota_lock(tid, 303):
            pass

    fail_open_spy.assert_called_once_with("ai:session_quota_lock")
