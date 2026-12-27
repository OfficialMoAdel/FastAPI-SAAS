"""Regression tests for Verified Code Review Remediation Plan — P1 tasks (P1-1 through P1-13)."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import orjson
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from redis.exceptions import ResponseError
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.app.core.config import settings
from src.app.core.db.database import Base
from src.app.core.env_validator import EnvironmentValidator, ValidationSeverity
from src.app.core.events import outbox as outbox_mod
from src.app.core.events.outbox import (
    protect_outbox_payload,
    scrub_outbox_payload,
    unprotect_outbox_payload,
)
from src.app.core.rbac import dependencies as rbac_deps
from src.app.core.security import auto_ban, multi_org_auth_cache
from src.app.core.security.encryption import DecryptionError, reset_encryption_caches
from src.app.modules.api_keys.schemas import APIKeyCreate
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.audit_logs.models import AuditLog
from src.app.modules.audit_logs.service import flush_audit_log_buffer
from src.app.modules.auth.providers.base import SSOProviderResponseError
from src.app.modules.auth.providers.microsoft import MicrosoftProvider
from src.app.modules.billing.webhook.handlers.refunds import handle_refund_updated
from src.app.modules.feature_flags import service as ff_service_mod
from src.app.modules.feature_flags.service import FeatureFlagService
from src.app.modules.storage.admin import StorageAdminService
from src.app.modules.storage.errors import InvalidCredentialsError
from src.app.modules.storage.schemas import StorageProviderType as SchemaProviderType
from src.app.modules.storage.schemas import StorageSettingsUpdate
from src.app.modules.tenants import gdpr_service as gdpr_service_mod
from src.app.modules.tenants.gdpr_schemas import GDPRTenantOffboardResponse
from src.app.modules.tenants.gdpr_service import GDPRService
from src.app.modules.tenants.models import Tenant
from src.app.modules.users import cache as users_cache_mod
from src.app.modules.users.cache import UserCacheInvalidator, get_auth_info_epoch
from src.app.modules.users.cache_keys import _user_auth_cache_key
from src.app.modules.users.directory import UserDirectory
from src.app.modules.users.models import User
from src.app.shared.exceptions import DuplicateError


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
# P1-1 (#39): APIKeyService.create_api_key matches uq_api_key_name_tenant
# accurately without misclassifying api_keys_hashed_key_key collisions.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_api_key_duplicate_constraint_matching() -> None:
    no_dup_res = MagicMock()
    no_dup_res.scalar_one_or_none.return_value = None

    async def _run_with_integrity_msg(msg: str) -> None:
        db = AsyncMock()
        db.add = MagicMock()
        db.flush = AsyncMock()
        db.rollback = AsyncMock()
        db.commit = AsyncMock(side_effect=IntegrityError("INSERT INTO api_keys", {}, Exception(msg)))
        svc = APIKeyService(db)
        svc.crud = MagicMock()
        svc.crud.exists = AsyncMock(return_value=False)
        with (
            patch("src.app.core.events.enqueue_outbox_event", AsyncMock()),
            patch("src.app.modules.api_keys.service.execute_scoped", AsyncMock(return_value=no_dup_res)),
        ):
            await svc.create_api_key(
                user_id=1,
                tenant_id=uuid4(),
                api_key_data=APIKeyCreate(name="ci-key", scopes=["read"]),
            )

    # PostgreSQL name constraint -> 409 DuplicateError("name")
    with pytest.raises(DuplicateError):
        await _run_with_integrity_msg('duplicate key value violates unique constraint "uq_api_key_name_tenant"')

    # SQLite composite unique constraint -> 409 DuplicateError("name")
    with pytest.raises(DuplicateError):
        await _run_with_integrity_msg("UNIQUE constraint failed: api_keys.name, api_keys.tenant_id")

    # hashed_key collision -> must NOT be misclassified as DuplicateError("name")
    with pytest.raises(IntegrityError):
        await _run_with_integrity_msg('duplicate key value violates unique constraint "api_keys_hashed_key_key"')


# ---------------------------------------------------------------------------
# P1-2 (#38 & #16): FRONTEND_URL staging/production boot validation rejects
# unset built-in localhost default, explicit localhost, and hostless URLs.
# ---------------------------------------------------------------------------


def test_p1_2_env_validator_rejects_unset_localhost_and_hostless_frontend_url() -> None:
    # 1. Unset FRONTEND_URL in production falls back to built-in localhost -> ERROR
    with patch.dict(os.environ, {"ENVIRONMENT": "production", "DEBUG": "false"}, clear=True):
        results = EnvironmentValidator._check_production_settings()
        assert any(r.key == "FRONTEND_URL" and r.severity == ValidationSeverity.ERROR for r in results)

    # 2. Explicit localhost / loopback / hostless / non-http schemes -> ERROR
    for bad_url in (
        "http://" + "localhost:3000",
        "https://" + "127.0.0.1:8000",
        "https://",
        "http://",
        "ftp://" + "app.example.invalid",
    ):
        with patch.dict(
            os.environ,
            {"ENVIRONMENT": "staging", "DEBUG": "false", "FRONTEND_URL": bad_url},
            clear=True,
        ):
            results = EnvironmentValidator._check_production_settings()
            assert any(r.key == "FRONTEND_URL" and r.severity == ValidationSeverity.ERROR for r in results), bad_url

    # 3. Valid public https URL -> passes
    with patch.dict(
        os.environ,
        {"ENVIRONMENT": "production", "DEBUG": "false", "FRONTEND_URL": "https://" + "app.example.invalid"},
        clear=True,
    ):
        results = EnvironmentValidator._check_production_settings()
        assert not any(r.key == "FRONTEND_URL" for r in results)


# ---------------------------------------------------------------------------
# P1-3 (#32 & #33): Outbox encrypts numeric sensitive leaves with exact type
# preservation and imports DecryptionError at module level.
# ---------------------------------------------------------------------------


def test_p1_3_outbox_encrypts_numeric_sensitive_leaves_preserving_types_and_top_level_import() -> None:
    assert outbox_mod.DecryptionError is DecryptionError

    key = Fernet.generate_key().decode()
    with patch.object(settings.crypt, "ENCRYPTION_KEY", SecretStr(key)):
        reset_encryption_caches()
        raw: dict[str, Any] = {
            "to_email": "user@example.com",
            "context": {
                "otp": 123456,
                "code": 987654,
                "api_key": "sk_live_secret_value",
                "nested": {"reset_token": 42.5, "flag": True, "label": "ok"},
            },
        }
        protected = protect_outbox_payload(raw)
        serialized = str(protected)
        assert "123456" not in serialized
        assert "987654" not in serialized
        assert "sk_live_secret_value" not in serialized
        assert "42.5" not in serialized
        assert protected["context"]["nested"]["flag"] is True
        assert protected["context"]["nested"]["label"] == "ok"

        unprotected = unprotect_outbox_payload(protected)
        assert unprotected == raw
        assert type(unprotected["context"]["otp"]) is int
        assert type(unprotected["context"]["code"]) is int
        assert type(unprotected["context"]["nested"]["reset_token"]) is float

        scrubbed = scrub_outbox_payload(protected)
        assert scrubbed["context"]["otp"] == "[REDACTED]"
        assert scrubbed["context"]["code"] == "[REDACTED]"
        assert scrubbed["context"]["api_key"] == "[REDACTED]"
        assert scrubbed["context"]["nested"]["reset_token"] == "[REDACTED]"
    reset_encryption_caches()


# ---------------------------------------------------------------------------
# P1-4 (#41): Audit log flush guards session.rollback() on primary bulk insert
# failure so trimmed Redis batches are still repushed on dead connections.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_4_audit_flush_repush_survives_rollback_failure_on_bulk_insert() -> None:
    payload_bytes = orjson.dumps(
        {
            "tenant_id": str(uuid4()),
            "action": "user.login",
            "entity_type": "user",
            "entity_id": "1",
            "user_id": 1,
            "details": {},
        }
    )

    repush_calls: list[tuple[str, tuple[Any, ...]]] = []

    class _FakePipe:
        def __init__(self, idx: int) -> None:
            self._idx = idx

        async def __aenter__(self) -> _FakePipe:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        def lrange(self, *_a: Any) -> None:
            pass

        def ltrim(self, *_a: Any) -> None:
            pass

        def lpush(self, key: str, *vals: Any) -> None:
            repush_calls.append((key, vals))

        async def execute(self) -> list[Any]:
            if self._idx == 0:
                return [[payload_bytes], True]
            return [1]

    pipe_idx = 0

    def _pipe_factory(*_a: Any, **_kw: Any) -> _FakePipe:
        nonlocal pipe_idx
        p = _FakePipe(pipe_idx)
        pipe_idx += 1
        return p

    fake_redis = MagicMock()
    fake_redis.pipeline = MagicMock(side_effect=_pipe_factory)

    dead_session = AsyncMock()
    dead_session.execute = AsyncMock(side_effect=OperationalError("INSERT", {}, Exception("connection reset")))
    dead_session.rollback = AsyncMock(side_effect=OperationalError("ROLLBACK", {}, Exception("socket closed")))

    with patch("src.app.modules.audit_logs.service.redis_cache.client", fake_redis):
        flushed = await flush_audit_log_buffer(max_flush_per_run=10, db=dead_session)

    assert flushed == 0
    assert len(repush_calls) == 1
    assert repush_calls[0][1] == (payload_bytes,)


# ---------------------------------------------------------------------------
# P1-5 (#42): UserDirectory.auth_info_dict DB miss evicts epoch, L1, L2, and
# publishes cross-worker L1 invalidation.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_5_auth_info_miss_evicts_epoch_l1_l2_and_publishes_peers() -> None:
    tid = uuid4()
    cache_key = _user_auth_cache_key("revoked@example.com", tid)
    users_cache_mod._auth_info_l1[cache_key] = {"id": 9, "tier": None}
    epoch_before = get_auth_info_epoch()

    fake_redis = MagicMock()
    fake_redis.delete = AsyncMock(return_value=1)

    with (
        patch.object(UserCacheInvalidator, "get_cached_user", AsyncMock(return_value=None)),
        patch(
            "src.app.modules.users.directory.crud_users.get_user_with_tier_eager",
            AsyncMock(return_value=None),
        ),
        patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
        patch.object(users_cache_mod._auth_info_l1_seam, "publish_many", AsyncMock()) as mock_pub,
    ):
        res = await UserDirectory(AsyncMock()).auth_info_dict(email="revoked@example.com", tenant_id=tid)

    assert res is None
    assert get_auth_info_epoch() > epoch_before
    assert cache_key not in users_cache_mod._auth_info_l1
    fake_redis.delete.assert_awaited_once_with(cache_key)
    mock_pub.assert_awaited_once_with([cache_key])


# ---------------------------------------------------------------------------
# P1-6 (#15): RBAC batch WRONGTYPE fallback deletes and repairs gen_key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_6_rbac_batch_fallback_deletes_and_repairs_wrongtype_gen_key() -> None:
    ops: list[tuple[Any, ...]] = []
    call_idx = 0

    class _FakePipe:
        def __init__(self, idx: int) -> None:
            self._idx = idx
            self._local_ops: list[tuple[Any, ...]] = []

        async def __aenter__(self) -> _FakePipe:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        def delete(self, key: str) -> None:
            self._local_ops.append(("del", key))

        def incr(self, key: str) -> None:
            self._local_ops.append(("incr", key))

        def expire(self, key: str, _ttl: int) -> None:
            self._local_ops.append(("expire", key))

        def set(self, key: str, value: str, ex: int | None = None) -> None:
            self._local_ops.append(("set", key, value, ex))

        def publish(self, ch: str, msg: str) -> None:
            self._local_ops.append(("pub", f"{ch}:{msg}"))

        async def execute(self) -> list[int]:
            if self._idx == 0:
                raise ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value")
            ops.extend(self._local_ops)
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
        await rbac_deps.invalidate_users_permissions_cache_batch([7], tid)

    gen_key = rbac_deps._get_bitmask_gen_key(7, tid)
    mask_key = rbac_deps._get_bitmask_cache_key(7, tid)
    assert ("del", mask_key) in ops
    # Atomic SET overwrites WRONGTYPE keys without a DEL gap (no absent-key TOCTOU).
    assert ("del", gen_key) not in ops
    set_ops = [op for op in ops if op[0] == "set" and op[1] == gen_key]
    assert len(set_ops) == 1
    assert int(set_ops[0][2]) > 1  # monotonic int64 token, never resets to "1"
    assert set_ops[0][3] == rbac_deps.PERMISSIONS_CACHE_TTL * 2
    # SET gen_key must precede DEL mask_key to mirror the happy-path invalidation order.
    assert ops.index(set_ops[0]) < ops.index(("del", mask_key))


# ---------------------------------------------------------------------------
# P1-7 (#44): FeatureFlagService.get_tenant_flags deletes stale fill when
# invalidation epoch advances during cache_client.set().
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_7_get_tenant_flags_deletes_stale_write_on_post_set_epoch_mismatch() -> None:
    tid = uuid4()
    svc = FeatureFlagService(AsyncMock())
    db_res = MagicMock()
    db_res.all.return_value = [("beta_flag", {"value": True})]

    async def _set_and_bump_epoch(*_a: Any, **_kw: Any) -> None:
        ff_service_mod._flag_invalidation_epoch += 1

    with (
        patch("src.app.modules.feature_flags.service.cache_client.get", AsyncMock(return_value=None)),
        patch(
            "src.app.modules.feature_flags.service.execute_scoped",
            AsyncMock(return_value=db_res),
        ),
        patch(
            "src.app.modules.feature_flags.service.cache_client.set",
            AsyncMock(side_effect=_set_and_bump_epoch),
        ) as mock_set,
        patch("src.app.modules.feature_flags.service.cache_client.delete", AsyncMock()) as mock_del,
    ):
        flags = await svc.get_tenant_flags(tid)

    assert flags == {"beta_flag": True}
    mock_set.assert_awaited_once()
    mock_del.assert_awaited_once()


# ---------------------------------------------------------------------------
# P1-8 (#34 & #37): StorageAdminService validates writability on credential-less
# LOCAL switch AND self-heals existing LOCAL rows with credentials_encrypted=None.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_8_storage_local_switch_validates_and_heals_damaged_local_rows() -> None:
    tid = uuid4()

    # 1. Credential-less switch S3 -> LOCAL probes writability & fails fast if unwritable
    db1 = AsyncMock()
    svc1 = StorageAdminService(db1)
    s3_row = SimpleNamespace(
        tenant_id=tid,
        provider="s3",
        bucket_name="b",
        region="us-east-1",
        credentials_encrypted=b"enc-s3",
        max_file_size_mb=10,
        allowed_file_types=None,
        max_file_count=100,
        storage_quota_bytes=1024,
        updated_at=datetime.now(UTC),
    )
    with (
        patch.object(svc1, "get_settings_or_raise", AsyncMock(return_value=s3_row)),
        patch.object(
            svc1,
            "_validate_credentials",
            AsyncMock(side_effect=InvalidCredentialsError("Local storage path is not writable")),
        ) as val_spy,
        pytest.raises(InvalidCredentialsError, match="not writable"),
    ):
        await svc1.update_settings(tid, StorageSettingsUpdate(provider=SchemaProviderType.LOCAL))
    db1.rollback.assert_awaited_once()
    val_spy.assert_awaited_once()

    # 2. Damaged existing LOCAL row (credentials_encrypted is None) self-heals on PATCH
    db2 = AsyncMock()
    svc2 = StorageAdminService(db2)
    damaged_local = SimpleNamespace(
        tenant_id=tid,
        provider="local",
        bucket_name=None,
        region=None,
        credentials_encrypted=None,
        max_file_size_mb=10,
        allowed_file_types=None,
        max_file_count=100,
        storage_quota_bytes=1024,
        updated_at=datetime.now(UTC),
    )
    with (
        patch.object(svc2, "get_settings_or_raise", AsyncMock(return_value=damaged_local)),
        patch.object(svc2, "_validate_credentials", AsyncMock()) as heal_val_spy,
        patch("src.app.modules.storage.admin.close_tenant_cached_providers", AsyncMock()),
    ):
        healed = await svc2.update_settings(tid, StorageSettingsUpdate(provider=SchemaProviderType.LOCAL))

    db2.rollback.assert_awaited_once()
    heal_val_spy.assert_awaited_once()
    assert healed.credentials_encrypted is not None
    decrypted = svc2._decrypt_credentials(healed)
    assert str(tid) in decrypted["base_path"]


# ---------------------------------------------------------------------------
# P1-9 (#45): Stripe refund.updated bounds owner-resolution retries by event age
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_9_refund_updated_bounds_owner_retry_window() -> None:
    now_ts = int(time.time())
    fresh_event: Any = {
        "id": "evt_fresh",
        "type": "refund.updated",
        "created": now_ts - 60,
        "data": {
            "object": {
                "id": "re_fresh",
                "status": "succeeded",
                "amount": 500,
                "currency": "usd",
                "payment_intent": "pi_fresh",
            }
        },
    }
    stale_event: Any = {
        "id": "evt_stale",
        "type": "refund.updated",
        "created": now_ts - 7200,
        "data": {
            "object": {
                "id": "re_stale",
                "status": "succeeded",
                "amount": 500,
                "currency": "usd",
                "payment_intent": "pi_stale",
            }
        },
    }

    with patch(
        "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
        AsyncMock(return_value=(None, None)),
    ):
        # Fresh event -> raises ValueError so Stripe retries
        with pytest.raises(ValueError, match="Could not resolve billing owner"):
            await handle_refund_updated(fresh_event)

        # Aged event (> 30m) -> logs error and returns cleanly (no infinite Stripe retry storm)
        await handle_refund_updated(stale_event)


# ---------------------------------------------------------------------------
# P1-10 (#46 & #48): GDPR offboarding chunks identity scrub passes & surfaces
# audit_logs_anonymized in audit details and response payload.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_10_gdpr_offboard_chunks_scrub_and_surfaces_audit_logs_anonymized() -> None:
    engine, maker = await _make_sqlite_session_factory()
    try:
        async with maker() as session:
            tenant = Tenant(name="Chunk Org", slug="chunk-org", is_active=True)
            session.add(tenant)
            await session.commit()
            await session.refresh(tenant)

            users = [
                User(
                    name=f"User {i}",
                    username=f"chunkuser{i}",
                    email=f"chunkuser{i}@chunk.local",
                    hashed_password="pw",
                    tenant_id=tenant.id,
                    is_active=True,
                )
                for i in range(5)
            ]
            session.add_all(users)
            await session.flush()

            # Create 3 audit logs: 1 authored by user 0, 1 mentioning user 3's email, 1 mentioning user 4's username
            logs = [
                AuditLog(
                    tenant_id=tenant.id,
                    user_id=users[0].id,
                    action="user.login",
                    entity_type="user",
                    entity_id=str(users[0].id),
                    ip_address="198.51.100.1",
                    user_agent="UA",
                    details={"email": "chunkuser0@chunk.local"},
                ),
                AuditLog(
                    tenant_id=tenant.id,
                    user_id=None,
                    action="invite.sent",
                    entity_type="invite",
                    entity_id="inv-3",
                    ip_address=None,
                    user_agent=None,
                    details={"note": "sent to chunkuser3@chunk.local"},
                ),
                AuditLog(
                    tenant_id=tenant.id,
                    user_id=None,
                    action="role.changed",
                    entity_type="role",
                    entity_id="r-4",
                    ip_address=None,
                    user_agent=None,
                    details={"note": "updated chunkuser4 role"},
                ),
            ]
            session.add_all(logs)
            await session.commit()

            svc = GDPRService(session)
            chunk_spy_calls = 0
            orig_chunk = svc._scrub_audit_logs_chunk

            async def _counting_chunk(*args: Any, **kwargs: Any) -> int:
                nonlocal chunk_spy_calls
                chunk_spy_calls += 1
                return await orig_chunk(*args, **kwargs)

            audit_spy = AsyncMock()
            with (
                patch.object(gdpr_service_mod, "_AUDIT_SCRUB_IDENTITY_CHUNK_SIZE", 2),
                patch.object(svc, "_scrub_audit_logs_chunk", side_effect=_counting_chunk),
                patch.object(svc, "_post_anonymize_side_effects", AsyncMock()),
                patch("src.app.modules.tenants.gdpr_service.audit", audit_spy),
                patch("src.app.modules.tenants.gdpr_service.enqueue_outbox_event", AsyncMock()),
                patch("src.app.modules.tenants.TenantService.invalidate_tenant_cache", AsyncMock()),
            ):
                result = await svc.offboard_tenant(tenant_id=tenant.id, actor_user_id=1)

            # 5 users with chunk size 2 -> 3 bounded passes (2 + 2 + 1)
            assert chunk_spy_calls == 3
            assert result["audit_logs_anonymized"] == 3
            validated = GDPRTenantOffboardResponse.model_validate(result)
            assert validated.audit_logs_anonymized == 3
            audit_spy.assert_awaited_once()
            assert audit_spy.await_args.kwargs["details"]["audit_logs_anonymized"] == 3
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P1-11 (#36): auto_ban.get_violation_stats canonicalizes IPv6 & IPv4-mapped IPs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_11_auto_ban_get_violation_stats_canonicalizes_ip() -> None:
    fake_redis = AsyncMock()
    fake_redis.get = AsyncMock(return_value=b"4")

    with patch("src.app.core.security.auto_ban.get_redis", return_value=fake_redis):
        v6_stats = await auto_ban.get_violation_stats("2001:0db8:0000::1")
        v4_mapped_stats = await auto_ban.get_violation_stats("::ffff:192.0.2.5")

    assert fake_redis.get.await_args_list[0].args == ("security:violations:2001:db8::1",)
    assert v6_stats == {"ip": "2001:db8::1", "violations": 4}
    assert fake_redis.get.await_args_list[1].args == ("security:violations:192.0.2.5",)
    assert v4_mapped_stats == {"ip": "192.0.2.5", "violations": 4}


# ---------------------------------------------------------------------------
# P1-12 (#23): Microsoft OAuth rejects whitespace-only sub & strips surrounding spaces
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_12_microsoft_provider_rejects_blank_sub_and_strips_whitespace() -> None:
    provider = MicrosoftProvider(
        client_id="cid",
        client_secret="csec",
        redirect_uri="https://" + "app.example.invalid/cb",
    )
    with (
        patch.object(provider, "_http_get", AsyncMock(return_value={"sub": "   ", "email": "u@example.com"})),
        pytest.raises(SSOProviderResponseError, match="sub"),
    ):
        await provider.get_user_info("access-tok")

    with patch.object(
        provider, "_http_get", AsyncMock(return_value={"sub": "  ms-user-42  ", "email": "u@example.com"})
    ):
        info = await provider.get_user_info("access-tok")
    assert info.provider_user_id == "ms-user-42"


# ---------------------------------------------------------------------------
# P1-13 (#43): Multi-org member auth cache batch invalidation uses 1 pipeline RTT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_13_multi_org_auth_invalidation_batch_uses_single_publish_many() -> None:
    tid = uuid4()
    multi_org_auth_cache.set_cached_multi_org_member_auth(10, tid, {"id": 10})
    multi_org_auth_cache.set_cached_multi_org_member_auth(20, tid, {"id": 20})

    with patch.object(
        multi_org_auth_cache._multi_org_member_auth_channel,
        "publish_many",
        AsyncMock(),
    ) as pub_many_spy:
        await multi_org_auth_cache.publish_multi_org_member_auth_invalidation_batch([10, 20, 10])

    assert multi_org_auth_cache.get_cached_multi_org_member_auth(10, tid) is None
    assert multi_org_auth_cache.get_cached_multi_org_member_auth(20, tid) is None
    pub_many_spy.assert_awaited_once_with(["u:10", "u:20"])
