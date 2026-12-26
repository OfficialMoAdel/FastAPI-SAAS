"""Regression tests for Unified OCR Remediation Plan — Wave 2 Batch 3 (P2-16 through P2-22)."""

from __future__ import annotations

import ast
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.admin import initialize as admin_init
from src.app.core import redis_provider
from src.app.core import setup as runtime_setup
from src.app.core.config import settings
from src.app.core.db.database import Base
from src.app.core.events.outbox import (
    OutboxEvent,
    OutboxStatus,
    enqueue_outbox_event,
    protect_outbox_payload,
    purge_published_outbox_events,
    scrub_outbox_payload,
    unprotect_outbox_payload,
)
from src.app.core.redis_provider import (
    close_queue_pool as _real_close_queue_pool,
)
from src.app.core.redis_provider import (
    close_redis_pool as _real_close_redis_pool,
)
from src.app.core.security.encryption import reset_encryption_caches
from src.app.core.worker.settings import LowPriorityWorkerSettings, WorkerSettings
from src.app.modules.feature_flags import service as ff_mod
from src.app.modules.feature_flags.schemas import FeatureFlagCreate
from src.app.modules.tenants.models import Tenant
from src.app.modules.user_preferences.crud import CRUDUserPreferences
from src.app.modules.user_preferences.models import UserPreferences
from src.app.modules.user_preferences.router import get_my_profile_image
from src.app.modules.user_preferences.service import PreferencesService
from src.app.shared.exceptions import ServiceUnavailableError, TenantContextError, ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# P2-16 (R1-61 / R1-63 / R1-20): FeatureFlagService duplicate match & epoch re-check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_16_feature_flag_not_null_with_unique_key_name_is_not_409() -> None:
    db = AsyncMock()
    db.rollback = AsyncMock()
    svc = ff_mod.FeatureFlagService(db)
    # SQL embeds "feature_flags" and parameter "unique_flag", while driver orig is NOT NULL
    not_null_exc = IntegrityError(
        "INSERT INTO feature_flags (key, flag_metadata) VALUES (:key, :flag_metadata)",
        {"key": "unique_flag", "flag_metadata": None},
        Exception('null value in column "flag_metadata" violates not-null constraint'),
    )
    with (
        patch.object(svc, "create", AsyncMock(side_effect=not_null_exc)),
        pytest.raises(IntegrityError),
    ):
        await svc.create_flag(FeatureFlagCreate(key="unique_flag", default_value=True))

    # Post-set epoch check deletes stale backfill if invalidation landed while awaiting set()
    flag_row = SimpleNamespace(
        id=1,
        key="beta_ui",
        description=None,
        default_value=False,
        value_type="boolean",
        flag_metadata={},
        is_system=False,
    )
    del_spy = AsyncMock()

    async def _set_with_concurrent_bump(*_a, **_kw) -> None:
        ff_mod._flag_invalidation_epoch += 1

    with (
        patch("src.app.modules.feature_flags.service.cache_client.get", AsyncMock(return_value=None)),
        patch(
            "src.app.modules.feature_flags.service.cache_client.set",
            AsyncMock(side_effect=_set_with_concurrent_bump),
        ),
        patch("src.app.modules.feature_flags.service.cache_client.delete", del_spy),
        patch.object(svc.crud, "get", AsyncMock(return_value=flag_row)),
    ):
        await svc.get_flag_by_key_or_none("beta_ui")
    del_spy.assert_awaited_once_with("feature_flag:beta_ui")


# ---------------------------------------------------------------------------
# P2-17 (R1-62 / R2-50 / R2-27 / R2-31): user_preferences side-effect-free & stable GET
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_17_preferences_validation_no_write_stable_updated_at_and_tenant_guard() -> None:
    crud = CRUDUserPreferences(UserPreferences)
    db = AsyncMock()
    with (
        patch.object(crud, "get_or_create", AsyncMock()) as goc_spy,
        pytest.raises(ValidationError, match="cannot be identical"),
    ):
        await crud.update_preferences(
            db=db,
            user_id=12,
            updates={"quiet_hours_start": "22:00", "quiet_hours_end": "22:00"},
        )
    goc_spy.assert_not_awaited()

    # Two read-only GETs with no stored row return identical deterministic updated_at
    svc = PreferencesService()
    with patch(
        "src.app.modules.user_preferences.service.crud_user_preferences.get_by_user",
        AsyncMock(return_value=None),
    ):
        r1 = await svc.get_preferences(db=db, user_id=99)
        r2 = await svc.get_preferences(db=db, user_id=99)
    assert r1["updated_at"] == r2["updated_at"]
    assert r1["email_notifications"] == r1["email_notifications_enabled"] is True

    # get_my_profile_image enforces ctx.require_tenant()
    no_tenant_ctx = SimpleNamespace(
        db=db,
        user_id=99,
        require_tenant=MagicMock(side_effect=TenantContextError("Tenant context required")),
    )
    with pytest.raises(TenantContextError):
        await get_my_profile_image(ctx=no_tenant_ctx, service=svc)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# P2-18 (R2-35 / R2-39 / R2-40): ARQ worker health_check_interval & isolated key
# ---------------------------------------------------------------------------


def test_wave2_p2_18_arq_worker_healthcheck_interval_and_isolated_keys() -> None:
    assert WorkerSettings.health_check_interval <= 60
    assert LowPriorityWorkerSettings.health_check_interval == WorkerSettings.health_check_interval
    assert WorkerSettings.health_check_key != LowPriorityWorkerSettings.health_check_key
    assert LowPriorityWorkerSettings.health_check_key == "arq:health-check:low_priority"


# ---------------------------------------------------------------------------
# P2-19 (R2-36 / R2-44 / R2-03 / R2-13): Outbox recursive protection & chunked purge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_19_outbox_recursive_protection_and_chunked_purge() -> None:
    key = Fernet.generate_key().decode()
    with patch.object(settings.crypt, "ENCRYPTION_KEY", SecretStr(key)):
        reset_encryption_caches()
        raw = {
            "to_email": "u@example.com",
            "context": {
                "secret": "top-secret-1",
                "otp": "123456",
                "nested": {"reset_link": "https://app.example/reset?token=nested-tok", "label": "safe"},
                "api_key": ["live_api_key_secret_alpha", "live_api_key_secret_beta"],
            },
        }
        protected = protect_outbox_payload(raw)
        assert "top-secret-1" not in str(protected)
        assert "123456" not in str(protected)
        assert "nested-tok" not in str(protected)
        assert "live_api_key_secret_alpha" not in str(protected)
        assert "live_api_key_secret_beta" not in str(protected)
        assert protected["context"]["nested"]["label"] == "safe"

        unprotected = unprotect_outbox_payload(protected)
        assert unprotected == raw

        scrubbed = scrub_outbox_payload(protected)
        assert scrubbed["context"]["secret"] == "[REDACTED]"
        assert scrubbed["context"]["otp"] == "[REDACTED]"
        assert scrubbed["context"]["nested"]["reset_link"] == "[REDACTED]"
        assert scrubbed["context"]["nested"]["label"] == "safe"
        assert scrubbed["context"]["api_key"] == ["[REDACTED]", "[REDACTED]"]
    reset_encryption_caches()

    # retention_days < 1 raises ValueError instead of wiping freshly published rows
    with pytest.raises(ValueError, match="retention_days must be >= 1"):
        await purge_published_outbox_events(AsyncMock(), retention_days=0)

    # Chunked purge deletes across multiple batches
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    try:
        async with maker() as session:
            tenant = Tenant(name="Purge Org", slug="purge-org", is_active=True)
            session.add(tenant)
            await session.flush()
            for i in range(5):
                row = await enqueue_outbox_event(
                    session,
                    event_name="test.ev",
                    payload={"idx": i},
                    tenant_id=tenant.id,
                )
                row.status = OutboxStatus.PUBLISHED.value
                row.published_at = t0
            await session.commit()

            removed = await purge_published_outbox_events(
                session,
                retention_days=7,
                now=t0 + timedelta(days=10),
                batch_size=2,
            )
            assert removed == 5
            left = list((await session.execute(select(OutboxEvent))).scalars().all())
            assert left == []
    finally:
        await engine.dispose()

    # Partial index exists in ORM and migration 07_observability.py
    index_names = {idx.name for idx in OutboxEvent.__table__.indexes}
    assert "idx_outbox_events_published_at" in index_names
    mig_text = (REPO_ROOT / "src/migrations/versions/07_observability.py").read_text("utf-8")
    assert "idx_outbox_events_published_at" in mig_text


# ---------------------------------------------------------------------------
# P2-20 (R2-43 / R2-45): Redis provider & setup teardown always clears slots
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_20_redis_teardown_clears_pools_and_disconnects_queue_on_failure() -> None:
    bad_shared = MagicMock(disconnect=AsyncMock(side_effect=RuntimeError("shared disconnect boom")))
    good_queue = MagicMock(disconnect=AsyncMock())
    redis_provider._shared_pool = bad_shared
    redis_provider._queue_pool = good_queue

    with (
        patch.object(redis_provider, "close_queue_pool", _real_close_queue_pool),
        pytest.raises(RuntimeError, match="shared disconnect boom"),
    ):
        await _real_close_redis_pool()
    assert redis_provider._shared_pool is None
    assert redis_provider._queue_pool is None
    good_queue.disconnect.assert_awaited_once()

    # setup.close_redis_cache_pool clears _cache.pool even when client close raises ValueError
    import src.app.core.utils.cache as cache_mod

    cache_mod.client = MagicMock(aclose=AsyncMock(side_effect=ValueError("mock close err")))
    cache_mod.pool = MagicMock()
    with patch.object(redis_provider, "close_redis_pool", AsyncMock()) as close_pool_spy:
        await runtime_setup.close_redis_cache_pool()
    assert cache_mod.client is None
    assert cache_mod.pool is None
    close_pool_spy.assert_awaited_once()


# ---------------------------------------------------------------------------
# P2-21 (R2-46): CRUDAdmin post-commit invalidation isolates AppException
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave2_p2_21_crudadmin_invalidation_catches_app_exception_and_continues() -> None:
    tenant_svc = MagicMock(invalidate_tenant_cache=AsyncMock())
    tid = uuid4()
    events = [
        ("user", {"id": 1, "email": "a@example.com", "username": "a", "tenant_id": tid, "invalidate_sessions": True}),
        ("tenant", {"id": tid, "slugs": ["acme"]}),
    ]
    fake_db = AsyncMock()
    fake_cm = MagicMock(__aenter__=AsyncMock(return_value=fake_db), __aexit__=AsyncMock(return_value=False))
    fake_bypass = MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=False))

    with (
        patch.object(admin_init, "get_db_context", return_value=fake_cm),
        patch("src.app.core.db.rls.bypass_rls", return_value=fake_bypass),
        patch(
            "src.app.modules.users.session_invalidation.invalidate_user_sessions",
            AsyncMock(side_effect=ServiceUnavailableError("DB circuit open")),
        ),
        patch("src.app.modules.tenants.TenantService", return_value=tenant_svc),
        patch("src.app.modules.tiers.TierService", return_value=MagicMock()),
        patch("src.app.modules.feature_flags.FeatureFlagService", return_value=MagicMock()),
    ):
        await admin_init._dispatch_admin_invalidations(events)

    # Tenant invalidation MUST still execute after user invalidation raised ServiceUnavailableError
    tenant_svc.invalidate_tenant_cache.assert_awaited_once_with(tid, slug="acme")


# ---------------------------------------------------------------------------
# P2-22 (R2-38): index_definition_consistency only unwraps text() calls
# ---------------------------------------------------------------------------


def test_wave2_p2_22_index_consistency_preserves_non_text_call_expressions() -> None:
    script_path = REPO_ROOT / "scripts/checks/index_definition_consistency.py"
    spec = importlib.util.spec_from_file_location("idx_check_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(spec.name, None)

    assert mod._column_expr(ast.parse('text("lower(email)")', mode="eval").body) == "lower(email)"
    assert mod._column_expr(ast.parse('sa.text("lower(email)")', mode="eval").body) == "lower(email)"
    assert mod._column_expr(ast.parse('sa.desc("created_at")', mode="eval").body) == "sa.desc('created_at')"
    assert mod._column_expr(ast.parse('func.lower("email")', mode="eval").body) == "func.lower('email')"
