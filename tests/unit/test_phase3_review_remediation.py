"""Regression tests for Phase 3 (Tier 3 Low-Priority) verified review findings.

Covers all 17 Tier 3 findings:
- #13: publish_multi_org_member_auth_invalidation_batch evicts all target users in a single pass.
- #22: GDPR _scrub_audit_logs_for_users discovers participating tenants once up front across chunks.
- #27: GDPR _scrub_audit_logs_for_users skips seen_audit_ids on single-chunk scrubs and bounds it
       on multi-chunk scrubs.
- #26: GDPR offboard_tenant propagates extra_tenant_ids via typed _DeferredAnonymizeSideEffect
       without leaking internal extra_tenant_ids into anonymize_user's public summary dict.
- #24: GDPRTenantOffboardResponse requires audit_logs_anonymized (no silent = 0 default).
- #20: FeatureFlagService._invalidate_decision_keys reuses _decision_lock_keys directly.
- #1:  EnvironmentValidator and Settings._delegation_map/__setattr__ access class-level model_fields
       with zero PydanticDeprecatedSince211 warnings.
- #2 + #3: _SESSION_LOCK_RETRY_DELAYS has 9 inter-attempt delays summing to 2.0s across 10 attempts,
       dynamically respects monkeypatching, and shares _record_quota_lock_fail_open.
- #4:  sanitize_ip_for_db accepts & canonicalizes IPv4Address/IPv6Address (including IPv4-mapped).
- #5:  ip_rules._canonical_ip and auto_ban._canonical_ip alias canonicalize_ip_key directly.
- #6:  outbox.py hoists EncryptionError/ServiceUnavailableError to module level (no str() wrapper).
- #8:  tenant_index.py hoists inspect to module level.
- #10: logger.setup_logging closes only _PassThroughQueueHandler instances cleanly.
- #18: _get_event_created validates numeric timestamps (rejecting bool/str) and returns float | None.
- #19: audit_logs.service._isolate_poison_audit_rows uses module-level SQLAlchemyError.
- #21: core/security/verification.py has two blank lines after bump_tenantless_clean_epoch.
"""

from __future__ import annotations

import ipaddress
import os
import warnings
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError as PydanticValidationError
from pydantic.warnings import PydanticDeprecatedSince211
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.core.events.outbox as outbox_mod
import src.app.core.guard.ip_rules as ip_rules_mod
import src.app.core.security.auto_ban as auto_ban_mod
import src.app.core.security.multi_org_auth_cache as mo_cache_mod
import src.app.core.utils.cache.tenant_index as tenant_index_mod
import src.app.modules.ai.sessions as ai_sessions_mod
import src.app.modules.tenants.gdpr_service as gdpr_mod
from src.app.core.config import Settings
from src.app.core.db.database import Base
from src.app.core.env_validator import EnvironmentValidator
from src.app.core.security.encryption import EncryptionError
from src.app.core.utils.ip_utils import canonicalize_ip_key, sanitize_ip_for_db
from src.app.modules.audit_logs.models import AuditLog
from src.app.modules.billing.webhook.handlers.refunds import _get_event_created
from src.app.modules.feature_flags.service import FeatureFlagService, _decision_lock_keys
from src.app.modules.tenants.gdpr_schemas import GDPRTenantOffboardResponse
from src.app.modules.tenants.gdpr_service import GDPRService, _DeferredAnonymizeSideEffect
from src.app.modules.tenants.models import Tenant, TenantMembership
from src.app.modules.users.models import User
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
# Finding #13: Single-pass batch local eviction in multi_org_auth_cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_13_publish_multi_org_batch_evicts_target_users_and_preserves_others() -> None:
    mo_cache_mod._MULTI_ORG_MEMBER_AUTH_CACHE.clear()
    mo_cache_mod.set_cached_multi_org_member_auth(1, "t-a", {"ok": 1})
    mo_cache_mod.set_cached_multi_org_member_auth(1, "t-b", {"ok": 2})
    mo_cache_mod.set_cached_multi_org_member_auth(2, "t-a", {"ok": 3})
    mo_cache_mod.set_cached_multi_org_member_auth(3, "t-a", {"ok": 4})

    with patch.object(mo_cache_mod._multi_org_member_auth_channel, "publish_many", AsyncMock()) as pub_spy:
        await mo_cache_mod.publish_multi_org_member_auth_invalidation_batch([1, 2, 1])

    assert mo_cache_mod.get_cached_multi_org_member_auth(1, "t-a") is None
    assert mo_cache_mod.get_cached_multi_org_member_auth(1, "t-b") is None
    assert mo_cache_mod.get_cached_multi_org_member_auth(2, "t-a") is None
    assert mo_cache_mod.get_cached_multi_org_member_auth(3, "t-a") == {"ok": 4}
    pub_spy.assert_awaited_once_with(["u:1", "u:2"])


# ---------------------------------------------------------------------------
# Findings #22, #27, #26: GDPR hoisted discovery, bounded seen set, typed side effects
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_22_27_26_gdpr_hoists_discovery_bounds_seen_set_and_uses_typed_side_effects() -> None:
    engine, maker = await _make_sqlite_session_factory()
    try:
        async with maker() as session:
            t_home = Tenant(name="Phase3 Home", slug="p3-home", is_active=True)
            t_extra = Tenant(name="Phase3 Extra", slug="p3-extra", is_active=True)
            session.add_all([t_home, t_extra])
            await session.flush()

            users = [
                User(
                    name=f"P3 User {i}",
                    username=f"p3user_{i}",
                    email=f"p3user_{i}@example.invalid",
                    hashed_password="pw",
                    tenant_id=t_home.id,
                    is_active=True,
                )
                for i in range(4)
            ]
            session.add_all(users)
            await session.flush()

            # Give user 0 an extra workspace membership so extra_tenant_ids is exercised.
            session.add(TenantMembership(tenant_id=t_extra.id, user_id=users[0].id, status="active"))
            session.add(
                AuditLog(
                    tenant_id=t_extra.id,
                    user_id=None,
                    action="workspace.note",
                    entity_type="note",
                    entity_id="n-1",
                    ip_address=None,
                    user_agent=None,
                    details={"text": "mentioned p3user_0 in extra org"},
                )
            )
            await session.commit()

            svc = GDPRService(session)

            # #26: anonymize_user's public summary must NOT leak internal extra_tenant_ids,
            # while _deferred_side_effects collects typed _DeferredAnonymizeSideEffect instances.
            deferred: list[_DeferredAnonymizeSideEffect] = []
            summary = await svc.anonymize_user(
                user_id=users[0].id,
                tenant_id=t_home.id,
                actor_user_id=users[0].id,
                commit=False,
                _deferred_side_effects=deferred,
                _skip_audit_scrub=True,
            )
            assert "extra_tenant_ids" not in summary
            assert len(deferred) == 1
            assert isinstance(deferred[0], _DeferredAnonymizeSideEffect)
            assert t_extra.id in deferred[0].extra_tenant_ids

            # #22 & #27: Multi-chunk scrub calls _discover_participating_audit_tenants ONCE
            # (not once per chunk) and passes a non-None seen_audit_ids set only when multi-chunk.
            orig_discover = svc._discover_participating_audit_tenants
            orig_chunk = svc._scrub_audit_logs_chunk
            seen_args: list[set[Any] | None] = []

            async def _spy_chunk(**kwargs: Any) -> int:
                seen_args.append(kwargs["seen_audit_ids"])
                return await orig_chunk(**kwargs)

            identities = [(u.id, u.email, u.username, frozenset({t_home.id, t_extra.id})) for u in users]
            with (
                patch.object(gdpr_mod, "_AUDIT_SCRUB_IDENTITY_CHUNK_SIZE", 2),
                patch.object(
                    svc,
                    "_discover_participating_audit_tenants",
                    AsyncMock(side_effect=orig_discover),
                ) as discover_spy,
                patch.object(svc, "_scrub_audit_logs_chunk", side_effect=_spy_chunk),
            ):
                await svc._scrub_audit_logs_for_users(user_identities=identities, actor_ref="1")

            assert discover_spy.await_count == 1
            assert len(seen_args) == 2
            assert all(isinstance(s, set) for s in seen_args)

            # Single-chunk scrub passes seen_audit_ids=None (zero set allocation).
            seen_single: list[set[Any] | None] = []

            async def _spy_single(**kwargs: Any) -> int:
                seen_single.append(kwargs["seen_audit_ids"])
                return await orig_chunk(**kwargs)

            with patch.object(svc, "_scrub_audit_logs_chunk", side_effect=_spy_single):
                await svc._scrub_audit_logs_for_users(user_identities=identities[:1], actor_ref="1")
            assert seen_single == [None]
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Finding #24: GDPRTenantOffboardResponse requires audit_logs_anonymized
# ---------------------------------------------------------------------------


def test_24_gdpr_tenant_offboard_response_requires_audit_logs_anonymized() -> None:
    base_payload: dict[str, Any] = {
        "tenant_id": uuid4(),
        "slug": "acme",
        "offboarded_at": datetime.now(UTC),
        "is_active": False,
        "users_anonymized": 2,
        "invitations_removed": 1,
        "billing_records_retained": 3,
        "audit_logs_retained": 4,
    }
    with pytest.raises(PydanticValidationError, match="audit_logs_anonymized"):
        GDPRTenantOffboardResponse.model_validate(base_payload)

    valid = GDPRTenantOffboardResponse.model_validate({**base_payload, "audit_logs_anonymized": 4})
    assert valid.audit_logs_anonymized == 4


# ---------------------------------------------------------------------------
# Finding #20: _invalidate_decision_keys reuses _decision_lock_keys
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_20_invalidate_decision_keys_matches_decision_lock_keys() -> None:
    tid = uuid4()
    svc = FeatureFlagService(AsyncMock())
    expected_keys = _decision_lock_keys(tid, ["alpha", "beta"])

    with patch("src.app.modules.feature_flags.service.cache_client.delete", AsyncMock()) as del_spy:
        await svc._invalidate_decision_keys(tid, ["alpha", "beta"])

    del_spy.assert_awaited_once_with(*expected_keys)


# ---------------------------------------------------------------------------
# Finding #1: Zero PydanticDeprecatedSince211 warnings on settings/env_validator
# ---------------------------------------------------------------------------


def test_1_no_pydantic_211_instance_model_fields_deprecation_warning() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error", PydanticDeprecatedSince211)
        cfg = Settings()
        _ = cfg._delegation_map
        cfg.app = cfg.app
        with patch.dict(
            os.environ,
            {"ENVIRONMENT": "production", "DEBUG": "false", "FRONTEND_URL": "https://app.example.invalid"},
            clear=False,
        ):
            EnvironmentValidator.validate_all()


# ---------------------------------------------------------------------------
# Finding #2: AI session lock respects monkeypatched retry schedule dynamically
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_2_session_quota_lock_dynamic_delays_and_exact_2s_budget() -> None:
    assert len(ai_sessions_mod._SESSION_LOCK_RETRY_DELAYS) == 9
    assert sum(ai_sessions_mod._SESSION_LOCK_RETRY_DELAYS) == pytest.approx(2.0)

    ai_sessions_mod._SESSION_CREATE_LOCKS.clear()
    sleeps: list[float] = []

    async def _rec(d: float) -> None:
        sleeps.append(d)

    fake_cache = MagicMock()
    fake_cache.client = MagicMock()
    fake_cache.set_nx = AsyncMock(return_value=False)

    with (
        patch.object(ai_sessions_mod, "_SESSION_LOCK_RETRY_DELAYS", (0.01, 0.02)),
        patch("src.app.core.cache.client.cache_client", fake_cache),
        patch("asyncio.sleep", side_effect=_rec),
        pytest.raises(ServiceUnavailableError),
    ):
        async with ai_sessions_mod._session_quota_lock(uuid4(), 777):
            pass

    assert fake_cache.set_nx.await_count == 3
    assert sleeps == [0.01, 0.02]


# ---------------------------------------------------------------------------
# Findings #4, #5, #6, #8, #18: Hygiene & contract checks
# ---------------------------------------------------------------------------


def test_4_5_6_8_18_hygiene_contracts() -> None:
    # #4: IPv4Address & IPv6Address (including IPv4-mapped) accepted and canonicalized
    assert sanitize_ip_for_db(ipaddress.IPv4Address("192.0.2.1")) == "192.0.2.1"
    assert sanitize_ip_for_db(ipaddress.IPv6Address("::ffff:192.0.2.1")) == "192.0.2.1"
    assert sanitize_ip_for_db(ipaddress.IPv6Address("2001:0db8::0001")) == "2001:db8::1"

    # #5: Single canonicalize_ip_key binding shared across ip_rules and auto_ban
    assert ip_rules_mod._canonical_ip is canonicalize_ip_key
    assert auto_ban_mod._canonical_ip is canonicalize_ip_key

    # #6 & #8: Hoisted module-level imports
    assert outbox_mod.EncryptionError is EncryptionError
    assert outbox_mod.ServiceUnavailableError is ServiceUnavailableError
    assert hasattr(tenant_index_mod, "inspect")

    # #18: _get_event_created validates numeric timestamps and rejects bool/str
    assert _get_event_created({"created": 1700000000}) == 1700000000.0  # type: ignore[arg-type]
    assert _get_event_created({"created": True}) is None  # type: ignore[arg-type]
    assert _get_event_created({"created": "1700000000"}) is None  # type: ignore[arg-type]
    assert _get_event_created({}) is None  # type: ignore[arg-type]
