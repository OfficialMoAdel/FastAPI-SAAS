"""Regression tests for Priority 2 Batches 1 & 2 (11 items).

Batch 1: 2.2, 3.2, 3.3, 6.2, 15.4, 17.3, 20.4
Batch 2: 5.2, 5.4, 8.4, 14.4
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel, ConfigDict

# =============================================================================
# [2.2] Frozen Pydantic models in TenantAwareCRUD
# =============================================================================


class _FrozenCreateSchema(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str
    tenant_id: UUID | None = None


class TestP2Batch1TenantCrudFrozen:
    @pytest.mark.asyncio
    async def test_create_and_update_support_frozen_pydantic_models(self) -> None:
        from src.app.core.db.tenant_crud import TenantAwareCRUD
        from src.app.core.tenancy.scope import ExplicitTenant
        from src.app.modules.webhooks.models import WebhookEndpoint

        real_tid = uuid4()
        attacker_tid = uuid4()
        crud: Any = TenantAwareCRUD(WebhookEndpoint, scope=ExplicitTenant(tenant_id=real_tid, reason="test"))

        payload = _FrozenCreateSchema(name="alpha", tenant_id=attacker_tid)
        db = AsyncMock()

        with (
            patch("fastcrud.FastCRUD.create", new=AsyncMock(return_value={"ok": True})) as mock_create,
            patch("fastcrud.FastCRUD.update", new=AsyncMock(return_value=None)) as mock_update,
        ):
            await crud.create(db, payload)
            await crud.update(db, payload, id=1)

        # Caller's frozen model must stay untouched, while the copy passed to super() has real_tid
        assert payload.tenant_id == attacker_tid
        assert mock_create.await_args.args[1].tenant_id == real_tid
        assert mock_update.await_args.args[1].tenant_id == real_tid


# =============================================================================
# [3.2] + [3.3] Tenant slug normalization & L1 poisoning guard
# =============================================================================


class TestP2Batch1TenancyResolver:
    @pytest.mark.asyncio
    async def test_resolve_and_invalidate_normalize_slug(self) -> None:
        from src.app.core.tenancy import cache as tenancy_cache
        from src.app.core.tenancy.resolver import resolve_tenant_by_slug

        tid = uuid4()
        tenancy_cache._L1_TENANT_CACHE["acme"] = {
            "id": str(tid),
            "slug": "acme",
            "name": "Acme",
            "is_active": True,
        }
        try:
            ctx = await resolve_tenant_by_slug("  ACME  ", redis_client=None)
            assert ctx is not None
            assert ctx.id == tid
            assert ctx.slug == "acme"

            tenancy_cache.invalidate_tenant_l1("  ACME  ")
            assert "acme" not in tenancy_cache._L1_TENANT_CACHE
        finally:
            tenancy_cache.invalidate_tenant_l1()

    @pytest.mark.asyncio
    async def test_l2_corrupt_or_reserved_payload_does_not_poison_l1(self) -> None:
        from src.app.core.tenancy import cache as tenancy_cache
        from src.app.core.tenancy.resolver import resolve_tenant_by_slug

        tenancy_cache.invalidate_tenant_l1()

        # Reserved UUID(int=0) stored in Redis under a normal slug must not poison L1
        pipe = MagicMock()
        pipe.exists = MagicMock()
        pipe.get = MagicMock()
        reserved_json = (
            '{"id": "00000000-0000-0000-0000-000000000000", "slug": "legit", "name": "System", "is_active": true}'
        )
        pipe.execute = AsyncMock(return_value=[0, reserved_json])
        fake_redis = MagicMock()
        fake_redis.pipeline.return_value = pipe

        ctx = await resolve_tenant_by_slug("legit", redis_client=fake_redis)
        assert ctx is None
        assert "legit" not in tenancy_cache._L1_TENANT_CACHE
        assert "legit" not in tenancy_cache._L1_TENANT_PARSED

        # Corrupt payload (missing id) must fall through to DB without poisoning L1
        pipe.execute = AsyncMock(return_value=[0, '{"slug": "broken"}'])
        fake_session = AsyncMock()
        fake_result = MagicMock()
        fake_result.scalar_one_or_none.return_value = None
        fake_session.execute = AsyncMock(return_value=fake_result)
        fake_session.connection = AsyncMock(return_value=MagicMock())

        class _SessionCtx:
            async def __aenter__(self) -> Any:
                return fake_session

            async def __aexit__(self, *args: Any) -> bool:
                return False

        with patch("src.app.core.db.rls.clear_rls_context", new=AsyncMock()):
            ctx2 = await resolve_tenant_by_slug(
                "broken",
                session_factory=lambda: _SessionCtx(),
                redis_client=fake_redis,
            )
        assert ctx2 is None
        assert "broken" not in tenancy_cache._L1_TENANT_CACHE
        tenancy_cache.invalidate_tenant_l1()


# =============================================================================
# [6.2] Monotonic CircuitBreaker timers & unconditional transition metrics
# =============================================================================


class TestP2Batch1CircuitBreaker:
    @pytest.mark.asyncio
    async def test_monotonic_clock_immune_to_wall_clock_jumps_and_unconditional_metrics(self) -> None:
        from src.app.core.config import settings
        from src.app.core.utils.circuit_breaker import CircuitBreaker, CircuitState

        breaker = CircuitBreaker(name="mono-test", failure_threshold=1, recovery_timeout=30.0, success_threshold=1)

        with (
            patch.object(settings.r1_unified, "CIRCUIT_BREAKER_USE_DOUBLE_CHECK", False),
            patch("src.app.core.observability.metrics.record_circuit_breaker_transition") as mock_metric,
            patch("src.app.core.utils.circuit_breaker.time.time", side_effect=AssertionError("must use monotonic")),
        ):
            await breaker.record_failure(RuntimeError("boom"))
            assert breaker.state == CircuitState.OPEN
            assert 0.0 < breaker.recovery_remaining_seconds() <= 30.0
            mock_metric.assert_called_once_with("open", breaker="mono-test")

            # Advance monotonic clock past recovery_timeout
            breaker._last_failure_time = time.monotonic() - 31.0
            assert breaker.state == CircuitState.HALF_OPEN
            assert breaker.recovery_remaining_seconds() == 0.0

            token = breaker.try_acquire_probe()
            assert token is not None
            await breaker.record_success(token)
            assert breaker.state == CircuitState.CLOSED
            assert mock_metric.call_args_list[-1].args == ("closed",)


# =============================================================================
# [15.4] IP rules L1 Pub/Sub & corrupt JSON guard in _get_list
# =============================================================================


class TestP2Batch1IpRules:
    @pytest.mark.asyncio
    async def test_blacklist_publishes_l1_invalidation_and_skips_corrupt_entries(self) -> None:
        from src.app.core.guard import ip_rules as ipm

        service = ipm.IPFilterService()
        conn = MagicMock()
        conn.set = AsyncMock()
        conn.scan = AsyncMock(return_value=(0, [b"security:ip:blacklist:1.1.1.1", b"security:ip:blacklist:2.2.2.2"]))
        pipe = MagicMock()
        pipe.get = MagicMock()
        pipe.ttl = MagicMock()
        pipe.execute = AsyncMock(
            return_value=[
                b"{not-valid-json",
                100,
                b'{"ip_address": "2.2.2.2", "reason": "abuse"}',
                60,
            ]
        )
        pipe.__aenter__ = AsyncMock(return_value=pipe)
        pipe.__aexit__ = AsyncMock(return_value=False)
        conn.pipeline = MagicMock(return_value=pipe)

        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=conn)
        ctx.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.object(ipm, "get_redis_client", return_value=ctx),
            patch.object(ipm._ip_status_l1_seam, "publish", new=AsyncMock()) as mock_pub,
        ):
            ok = await service.add_to_blacklist("1.1.1.1", reason="bad")
            entries = await service.get_blacklist()

        assert ok is True
        mock_pub.assert_awaited_once_with("1.1.1.1")
        assert len(entries) == 1
        assert entries[0]["ip_address"] == "2.2.2.2"
        assert "expires_at" in entries[0]


# =============================================================================
# [17.3] RBAC batch invalidation re-raises & shielded singleflight
# =============================================================================


class TestP2Batch1RbacDependencies:
    @pytest.mark.asyncio
    async def test_batch_invalidation_reraises_redis_delete_error(self) -> None:
        from src.app.core.rbac import dependencies as rbac_deps

        failing_pipe = MagicMock()
        failing_pipe.incr = MagicMock()
        failing_pipe.expire = MagicMock()
        failing_pipe.delete = MagicMock()
        failing_pipe.execute = AsyncMock(side_effect=RuntimeError("redis delete failed"))
        failing_pipe.__aenter__ = AsyncMock(return_value=failing_pipe)
        failing_pipe.__aexit__ = AsyncMock(return_value=False)

        fake_redis = MagicMock()
        fake_redis.pipeline = MagicMock(return_value=failing_pipe)

        with (
            patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
            pytest.raises(RuntimeError, match="redis delete failed"),
        ):
            await rbac_deps.invalidate_users_permissions_cache_batch([1, 2], uuid4())

    @pytest.mark.asyncio
    async def test_singleflight_cancelling_one_waiter_does_not_abort_peer(self) -> None:
        from src.app.core.rbac import dependencies as rbac_deps

        tid = uuid4()
        started = asyncio.Event()
        release = asyncio.Event()

        async def _slow_compute(*_args: Any, **_kwargs: Any) -> int:
            started.set()
            await release.wait()
            return 42

        rbac_deps._bitmask_l1.clear()
        with (
            patch("src.app.core.redis_provider.get_redis", return_value=None),
            patch.object(rbac_deps, "_compute_and_cache_bitmask", side_effect=_slow_compute),
        ):
            t1 = asyncio.create_task(rbac_deps.get_cached_permissions_bitmask(101, tid))
            t2 = asyncio.create_task(rbac_deps.get_cached_permissions_bitmask(101, tid))
            await started.wait()

            t1.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t1

            release.set()
            assert await t2 == 42


# =============================================================================
# [20.4] Warmer SQL limit + read_through cached None & shielded unlock
# =============================================================================


class TestP2Batch1CacheWarmerAndReadThrough:
    @pytest.mark.asyncio
    async def test_warm_tenant_cache_pushes_limit_into_sql(self) -> None:
        from src.app.core.cache.warmer import warm_tenant_cache
        from src.app.modules.tenants.models import Tenant

        captured_stmts: list[Any] = []
        session = AsyncMock()

        async def _fake_exec(stmt: Any) -> Any:
            captured_stmts.append(stmt)
            res = MagicMock()
            res.scalars.return_value.all.return_value = []
            return res

        session.execute = AsyncMock(side_effect=_fake_exec)
        pipe = MagicMock()
        pipe.execute = AsyncMock(return_value=[])
        pipe.__aenter__ = AsyncMock(return_value=pipe)
        pipe.__aexit__ = AsyncMock(return_value=False)
        fake_redis = MagicMock()
        fake_redis.pipeline.return_value = pipe

        with (
            patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
            patch("src.app.core.cache.warmer.require_tenant_model", return_value=Tenant),
        ):
            assert await warm_tenant_cache(session) == 0

        assert len(captured_stmts) == 1
        sql_text = str(captured_stmts[0].compile(compile_kwargs={"literal_binds": True}))
        assert "LIMIT 1001" in sql_text.upper()

    @pytest.mark.asyncio
    async def test_read_through_caches_none_sentinel_and_shields_unlock(self) -> None:
        from src.app.core.cache.read_through import read_through

        store: dict[str, Any] = {}
        cache = MagicMock()
        cache.client = object()
        cache.get_json = AsyncMock(side_effect=lambda k: store.get(k))

        async def _set_json(k: str, v: Any, ttl: int = 60) -> None:
            store[k] = v

        cache.set_json = AsyncMock(side_effect=_set_json)
        cache.set_nx = AsyncMock(return_value=True)
        cache.release_lock_if_owned = AsyncMock(return_value=True)

        fetch = AsyncMock(return_value=None)
        assert await read_through(cache, "nullable:key", fetch, ttl=60) is None
        assert await read_through(cache, "nullable:key", fetch, ttl=60) is None
        # Second call hit the cached None sentinel without re-running fetch
        fetch.assert_awaited_once()

        # Verify cancellation during fetch still runs release_lock_if_owned under shield
        released = asyncio.Event()

        async def _slow_release(*_args: Any) -> bool:
            await asyncio.sleep(0.01)
            released.set()
            return True

        cache2 = MagicMock()
        cache2.client = object()
        cache2.get_json = AsyncMock(return_value=None)
        cache2.set_nx = AsyncMock(return_value=True)
        cache2.release_lock_if_owned = AsyncMock(side_effect=_slow_release)

        fetch_started = asyncio.Event()

        async def _blocking_fetch() -> Any:
            fetch_started.set()
            await asyncio.sleep(10)

        task = asyncio.create_task(read_through(cache2, "cancel:key", _blocking_fetch, ttl=60))
        await fetch_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(released.wait(), timeout=1.0)
        cache2.release_lock_if_owned.assert_awaited_once()


# =============================================================================
# [5.2] Scoped revoke_user_passkeys
# =============================================================================


class TestP2Batch2StepUp:
    @pytest.mark.asyncio
    async def test_revoke_user_passkeys_scopes_with_explicit_tenant(self) -> None:
        from src.app.modules.auth.services.step_up import revoke_user_passkeys

        tid = uuid4()
        db = MagicMock()
        res = MagicMock(rowcount=2)
        db.execute = AsyncMock(return_value=res)
        db.flush = AsyncMock()

        with patch("src.app.core.config.settings.auth.REVOKE_PASSKEYS_ON_PASSWORD_CHANGE", True):
            removed = await revoke_user_passkeys(db, user_id=99, tenant_id=tid)

        assert removed == 2
        stmt = db.execute.await_args.args[0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "user_id" in compiled
        assert "tenant_id" in compiled


# =============================================================================
# [5.4] Dynamic _get_rp_name & PendingTokenStore :verify_claim cleanup
# =============================================================================


class TestP2Batch2PasskeyAndPendingStore:
    def test_get_rp_name_reads_settings_dynamically(self) -> None:
        from src.app.core.config import settings
        from src.app.modules.auth.services.passkey import _get_rp_name

        with patch.object(settings.app, "APP_NAME", "DynamicBrand"):
            assert _get_rp_name() == "DynamicBrand"

    @pytest.mark.asyncio
    async def test_pending_token_store_deletes_verify_claim_on_consume_and_delete(self) -> None:
        from src.app.core.security.pending_token_store import PendingTokenStore

        fake_redis = AsyncMock()
        fake_redis.delete = AsyncMock(return_value=1)
        store = PendingTokenStore(fake_redis, prefix="mfa_pending", ttl_seconds=300)

        with patch("src.app.core.utils.lua_manager.get_lua_manager") as mock_lua:
            mock_lua.return_value.execute = AsyncMock(return_value=b'{"user_id": 1}')
            data = await store.consume("tok-1")

        assert data == {"user_id": 1}
        fake_redis.delete.assert_awaited_once_with("mfa_pending:tok-1:verify_claim")

        fake_redis.delete.reset_mock()
        deleted = await store.delete("tok-2")
        assert deleted is True
        deleted_keys = [c.args[0] for c in fake_redis.delete.await_args_list]
        assert deleted_keys == ["mfa_pending:tok-2", "mfa_pending:tok-2:verify_claim"]


# =============================================================================
# [8.4] Single-transaction SSO user creation
# =============================================================================


class TestP2Batch2SsoAtomicCreate:
    @pytest.mark.asyncio
    async def test_create_sso_user_passes_sentinel_hash_in_single_create_call(self) -> None:
        from src.app.modules.auth.services.sso import SSOService

        svc = SSOService()
        user_info = SimpleNamespace(email="alice@corp.org", name="Alice")
        mock_user_svc = MagicMock()
        mock_user_svc.create = AsyncMock(return_value=SimpleNamespace(id=7))
        mock_user_svc.crud.update = AsyncMock()

        with patch("src.app.modules.auth.services.sso.UserService", return_value=mock_user_svc):
            result = await svc._create_sso_user(AsyncMock(), user_info)

        assert result.id == 7
        mock_user_svc.create.assert_awaited_once()
        assert mock_user_svc.create.await_args.kwargs["hashed_password_override"] == "!SSO_ONLY_ACCOUNT_NO_PASSWORD"
        mock_user_svc.crud.update.assert_not_awaited()


# =============================================================================
# [14.4] MFA lockout reset, strict ":" binding, and off-loop PBKDF2
# =============================================================================


class TestP2Batch2MfaHardening:
    @pytest.mark.asyncio
    async def test_enable_mfa_rejects_unbound_token_without_colon(self) -> None:
        from src.app.modules.auth.schemas import MFAEnableRequest
        from src.app.modules.auth.services.mfa import MFAService
        from src.app.shared.exceptions import ValidationError

        svc = MFAService()
        fake_redis = AsyncMock()
        fake_redis.get = AsyncMock(return_value=b"LEGACY_SECRET_WITHOUT_UID")

        with (
            patch("src.app.modules.auth.services.mfa.crud_mfa_methods.get", new=AsyncMock(return_value=None)),
            patch("src.app.modules.auth.services.mfa.get_redis", return_value=fake_redis),
            pytest.raises(ValidationError, match="missing user binding"),
        ):
            await svc.enable_mfa(
                user_id=10,
                request=MFAEnableRequest(setup_token="tok", totp_token="123456", password="StepUpPassword1!"),
                db=AsyncMock(),
            )

    @pytest.mark.asyncio
    async def test_enable_mfa_resets_lockout_on_success(self) -> None:
        from src.app.modules.auth.schemas import MFAEnableRequest
        from src.app.modules.auth.services.mfa import MFAService

        svc = MFAService()
        fake_redis = AsyncMock()
        fake_redis.get = AsyncMock(return_value=b"10:JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
        fake_redis.delete = AsyncMock()
        db = AsyncMock()
        db.add = MagicMock()

        with (
            patch("src.app.modules.auth.services.mfa.crud_mfa_methods.get", new=AsyncMock(return_value=None)),
            patch("src.app.modules.auth.services.mfa.get_redis", return_value=fake_redis),
            patch("pyotp.TOTP.verify", return_value=True),
            patch.object(svc, "_check_mfa_lockout", new=AsyncMock()),
            patch.object(svc, "_reset_mfa_lockout", new=AsyncMock()) as mock_reset,
            patch.object(svc, "_encrypt_secret", new=AsyncMock(return_value="enc")),
            patch.object(svc, "_generate_backup_codes", new=AsyncMock(return_value=["AAAA-BBBB"])),
            patch.object(svc, "_hash_backup_code", new=AsyncMock(return_value="hashed")),
            patch("src.app.modules.users.UserDirectory") as mock_dir,
            patch("src.app.modules.auth.services.mfa.audit", new=AsyncMock()),
        ):
            mock_dir.return_value.member = AsyncMock(return_value=SimpleNamespace(tenant_id=uuid4()))
            res = await svc.enable_mfa(
                user_id=10,
                request=MFAEnableRequest(setup_token="tok", totp_token="123456", password="StepUpPassword1!"),
                db=db,
            )

        assert res["message"] == "MFA enabled successfully"
        mock_reset.assert_awaited_once_with(10)

    @pytest.mark.asyncio
    async def test_cold_fernet_derivation_offloaded_via_to_thread(self) -> None:
        from src.app.modules.auth.services.mfa import MFAService

        svc = MFAService()
        MFAService.reset_fernet_cache()
        fake_fernet = MagicMock()
        fake_fernet.encrypt.return_value = b"cipher"

        with patch(
            "src.app.modules.auth.services.mfa.asyncio.to_thread",
            new=AsyncMock(return_value=fake_fernet),
        ) as tt:
            out = await svc._encrypt_secret("plain")

        assert out == "cipher"
        tt.assert_awaited_once_with(svc._get_fernet)
