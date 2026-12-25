"""Regression tests for Wave P0 (P0-1 through P0-8) of the Unified OCR Remediation Plan."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import yaml
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.admin import initialize as admin_init
from src.app.core.config import settings
from src.app.core.db.database import Base
from src.app.core.env_validator import EnvironmentValidator, ValidationSeverity
from src.app.core.events.outbox import (
    OutboxEvent,
    OutboxStatus,
    drain_outbox_batch,
    enqueue_outbox_event,
    purge_published_outbox_events,
)
from src.app.core.events.priority import EventPriority
from src.app.core.principal import AuthenticatedUser
from src.app.core.utils.job_wrapper import _is_final_attempt, monitor_job
from src.app.core.worker.settings import WorkerSettings
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.tenants import GDPRAnonymizeRequest
from src.app.modules.tenants.models import Tenant
from src.app.modules.user_preferences.schemas import UserPreferencesResponse
from src.app.modules.user_preferences.service import PreferencesService
from src.app.modules.users.models import User
from src.app.modules.users.router import _verify_gdpr_step_up
from src.app.modules.users.session_invalidation import InvalidationReason
from src.app.shared.exceptions import RateLimitExceededError

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# P0-1: GDPR password step-up reads hash from UserDirectory & meters MFA_MUTATE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_1_gdpr_step_up_loads_hash_from_directory_and_propagates_429() -> None:
    real_user = AuthenticatedUser(id=77, email="member@example.com", username="member")
    assert not hasattr(real_user, "hashed_password")

    ctx = SimpleNamespace(
        is_superuser=False,
        user_id=77,
        user=real_user,
        request=SimpleNamespace(state=SimpleNamespace(jwt_payload={"auth_time": time.time() - 3600})),
        db=AsyncMock(),
    )

    with (
        patch("src.app.core.security.budgets.check", AsyncMock()) as mock_budget,
        patch(
            "src.app.modules.users.directory.UserDirectory.active",
            AsyncMock(return_value=SimpleNamespace(hashed_password="$2b$12$realhash")),
        ) as mock_active,
        patch("src.app.core.security.verify_password", AsyncMock(return_value=True)),
    ):
        await _verify_gdpr_step_up(ctx, GDPRAnonymizeRequest(password="CorrectHorse1!"))  # type: ignore[arg-type]

    mock_budget.assert_awaited_once()
    mock_active.assert_awaited_once_with(id=77)

    # Brute-force 429 must propagate immediately and never be swallowed into 403
    with (
        patch(
            "src.app.core.security.budgets.check",
            AsyncMock(side_effect=RateLimitExceededError("too many attempts", retry_after=60)),
        ),
        pytest.raises(RateLimitExceededError),
    ):
        await _verify_gdpr_step_up(ctx, GDPRAnonymizeRequest(password="WrongPass1!"))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# P0-2: env_validator aligns CRUD_ADMIN defaults with CRUDAdminSettings
# ---------------------------------------------------------------------------


def test_p0_2_env_validator_aligns_crud_admin_defaults_and_strips_workers() -> None:
    # Default CRUD_ADMIN_ENABLED=False, CRUD_ADMIN_REDIS_ENABLED=True must NOT fail multi-worker prod
    env_overrides = {
        "ENVIRONMENT": "production",
        "DEBUG": "false",
        "DB_WORKERS": " 4 ",
    }
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("CRUD_ADMIN_ENABLED", "CRUD_ADMIN_REDIS_ENABLED", "WEB_CONCURRENCY")
    }
    clean_env.update(env_overrides)

    with (
        patch.dict(os.environ, clean_env, clear=True),
        patch.object(settings.admin, "CRUD_ADMIN_ENABLED", False),
        patch.object(settings.admin, "CRUD_ADMIN_REDIS_ENABLED", True),
    ):
        results = EnvironmentValidator._check_production_settings()
    assert not any(r.key == "CRUD_ADMIN_REDIS_ENABLED" for r in results)

    # Admin enabled with default Redis enabled also passes
    with (
        patch.dict(os.environ, {**clean_env, "CRUD_ADMIN_ENABLED": "true"}, clear=True),
        patch.object(settings.admin, "CRUD_ADMIN_REDIS_ENABLED", True),
    ):
        results_ok = EnvironmentValidator._check_production_settings()
    assert not any(r.key == "CRUD_ADMIN_REDIS_ENABLED" for r in results_ok)

    # Padded DB_WORKERS=" 4 " with admin enabled and Redis explicitly disabled MUST fail with ERROR
    with patch.dict(
        os.environ,
        {**clean_env, "CRUD_ADMIN_ENABLED": "true", "CRUD_ADMIN_REDIS_ENABLED": "false"},
        clear=True,
    ):
        results_err = EnvironmentValidator._check_production_settings()
    keys = {r.key: r for r in results_err}
    assert "CRUD_ADMIN_REDIS_ENABLED" in keys
    assert keys["CRUD_ADMIN_REDIS_ENABLED"].severity == ValidationSeverity.ERROR


# ---------------------------------------------------------------------------
# P0-3: First GET /user/me/preferences validates against UserPreferencesResponse
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_3_get_preferences_missing_row_validates_response_model() -> None:
    db = AsyncMock()
    svc = PreferencesService()

    with patch(
        "src.app.modules.user_preferences.service.crud_user_preferences.get_by_user",
        AsyncMock(return_value=None),
    ):
        raw = await svc.get_preferences(db=db, user_id=999)

    validated = UserPreferencesResponse(**raw)
    assert validated.updated_at is not None
    assert validated.updated_at.tzinfo is not None
    assert validated.email_notifications_enabled is True
    assert validated.push_notifications_enabled is True
    db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# P0-4: Legacy API key digest upgrade uses isolated session & handles DB errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_4_legacy_api_key_upgrade_isolated_session_and_operational_error_rollback() -> None:
    request_db = MagicMock()
    request_db.commit = AsyncMock()
    request_db.rollback = AsyncMock()

    isolated_db = AsyncMock()
    isolated_cm = MagicMock()
    isolated_cm.__aenter__ = AsyncMock(return_value=isolated_db)
    isolated_cm.__aexit__ = AsyncMock(return_value=False)

    rls_cm = MagicMock()
    rls_cm.__aenter__ = AsyncMock(return_value=None)
    rls_cm.__aexit__ = AsyncMock(return_value=False)

    svc = APIKeyService(request_db)
    svc.crud = MagicMock()
    svc.crud.update = AsyncMock(side_effect=OperationalError("UPDATE", {}, Exception("deadlock")))

    tenant_id = uuid4()
    db_result = {
        "user_id": 1,
        "tenant_id": str(tenant_id),
        "scopes": ["read"],
        "key_id": 88,
        "expires_at": None,
        "valid_from": None,
        "tier_id": 1,
        "tier_name": "pro",
        "_legacy_digest": True,
    }
    written_keys: list[str] = []

    async def _capture_set(key: str, payload: str, ttl: int | None = None) -> None:
        written_keys.append(key)

    with (
        patch("src.app.core.db.database.get_db_context", return_value=isolated_cm),
        patch("src.app.core.db.rls.rls_context", return_value=rls_cm),
        patch("src.app.modules.api_keys.service.cache_client.get", AsyncMock(return_value=None)),
        patch("src.app.modules.api_keys.service.cache_client.set", AsyncMock(side_effect=_capture_set)),
        patch.object(svc, "_validate_from_db", AsyncMock(return_value=db_result)),
    ):
        validated = await svc.validate_api_key("sk_legacy_op_err")

    assert validated is not None
    # Request-scoped session must never be touched
    request_db.commit.assert_not_awaited()
    request_db.rollback.assert_not_awaited()
    # Isolated session must be rolled back on OperationalError
    isolated_db.rollback.assert_awaited_once()
    # Cache must fall back to legacy_cache_key so revocation still tombstones it
    assert len(written_keys) == 1
    assert written_keys[0].startswith("api_key:")


# ---------------------------------------------------------------------------
# P0-5: ARQ job_wrapper uses ARQ_MAX_TRIES fallback & isolates monitor errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_5_job_wrapper_arq_max_tries_fallback_and_monitor_type_error_isolation() -> None:
    with patch.object(settings.arq, "ARQ_MAX_TRIES", 3):
        # Production ARQ ctx omits max_tries
        assert _is_final_attempt({"job_id": "j1", "job_try": 1}) is False
        assert _is_final_attempt({"job_id": "j1", "job_try": 2}) is False
        assert _is_final_attempt({"job_id": "j1", "job_try": 3}) is True
        # Explicit ctx max_tries still honored
        assert _is_final_attempt({"job_id": "j1", "job_try": 2, "max_tries": 2}) is True

    mock_monitor = MagicMock()
    mock_monitor.record_job_start = AsyncMock(side_effect=TypeError("bad serialization"))
    mock_monitor.record_job_success = AsyncMock(side_effect=ValueError("bad metric"))
    mock_monitor.record_job_failure = AsyncMock()

    @monitor_job("resilient_task")
    async def sample_task(ctx: dict) -> str:
        return "done"

    with patch("src.app.core.utils.job_wrapper.get_job_monitor", return_value=mock_monitor):
        res = await sample_task({"job_id": "j-err"})

    assert res == "done"
    mock_monitor.record_job_failure.assert_not_awaited()


# ---------------------------------------------------------------------------
# P0-6: CRUDAdmin username/email history, hard delete, SQL/Redis error isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_6_crudadmin_invalidation_username_old_keys_hard_delete_and_error_isolation() -> None:
    assert "username" in admin_init._USER_SESSION_INVALIDATING_FIELDS

    # 1. Hard-deleted user uses captured identity + explicit_token_version (no SQL bump crash)
    fake_db = AsyncMock()
    db_cm = MagicMock()
    db_cm.__aenter__ = AsyncMock(return_value=fake_db)
    db_cm.__aexit__ = AsyncMock(return_value=False)
    bypass_cm = MagicMock()
    bypass_cm.__aenter__ = AsyncMock(return_value=fake_db)
    bypass_cm.__aexit__ = AsyncMock(return_value=False)

    tid = uuid4()
    events = [
        (
            "user",
            {
                "id": 42,
                "username": "new_alice",
                "email": "new@example.com",
                "tenant_id": tid,
                "token_version": 5,
                "old_emails": ["old@example.com"],
                "old_usernames": ["old_alice"],
                "deleted": True,
                "revoke_sessions": True,
            },
        ),
        ("tenant", {"id": tid, "slugs": ["acme-old", "acme-new"]}),
        ("feature_flag", {"key": "beta_ui"}),
    ]

    mock_inv_sessions = AsyncMock(return_value={42: 6})
    mock_inv_cache = AsyncMock()
    mock_tenant_svc = MagicMock()
    mock_tenant_svc.invalidate_tenant_cache = AsyncMock()
    mock_flag_svc = MagicMock()
    mock_flag_svc.purge_registry_caches = AsyncMock()

    with (
        patch.object(admin_init, "get_db_context", return_value=db_cm),
        patch("src.app.core.db.rls.bypass_rls", return_value=bypass_cm),
        patch("src.app.modules.users.session_invalidation.invalidate_user_sessions", mock_inv_sessions),
        patch("src.app.modules.users.UserCacheInvalidator.invalidate_user_cache", mock_inv_cache),
        patch("src.app.modules.tenants.TenantService", return_value=mock_tenant_svc),
        patch("src.app.modules.feature_flags.FeatureFlagService", return_value=mock_flag_svc),
    ):
        await admin_init._dispatch_admin_invalidations(events)

    mock_inv_sessions.assert_awaited_once()
    call_kwargs = mock_inv_sessions.call_args.kwargs
    assert call_kwargs["reason"] == InvalidationReason.DELETION
    assert call_kwargs["tenant_id"] == tid
    assert call_kwargs["commit"] is False
    assert call_kwargs["explicit_token_version"] == 6
    # Old email and old username caches both invalidated
    assert mock_inv_cache.await_count == 2
    # Public methods called on TenantService and FeatureFlagService
    assert mock_tenant_svc.invalidate_tenant_cache.await_count == 2
    mock_flag_svc.purge_registry_caches.assert_awaited_once_with("beta_ui")

    # 2. SQLAlchemyError / RedisError must NOT escape post-commit dispatch
    with (
        patch.object(admin_init, "get_db_context", return_value=db_cm),
        patch("src.app.core.db.rls.bypass_rls", return_value=bypass_cm),
        patch(
            "src.app.modules.users.session_invalidation.invalidate_user_sessions",
            AsyncMock(side_effect=SQLAlchemyError("db hiccup")),
        ),
        patch(
            "src.app.modules.tenants.TenantService",
            return_value=MagicMock(invalidate_tenant_cache=AsyncMock(side_effect=RedisError("redis down"))),
        ),
        patch("src.app.modules.feature_flags.FeatureFlagService", return_value=mock_flag_svc),
    ):
        await admin_init._dispatch_admin_invalidations(events)


@pytest.mark.asyncio
async def test_p0_6_collect_admin_flush_targets_captures_username_and_old_email() -> None:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        tenant = Tenant(name="Admin Org", slug="admin-org", is_active=True)
        session.add(tenant)
        await session.commit()
        await session.refresh(tenant)

        user = User(
            name="Alice",
            username="alice_old",
            email="old@example.com",
            hashed_password="$2b$12$hashedpasswordvalue",
            tenant_id=tenant.id,
        )
        session.add(user)
        await session.commit()

        user.username = "alice_new"
        user.email = "new@example.com"
        pending: list[tuple[str, dict]] = []
        admin_init._collect_admin_flush_targets(session.sync_session, pending)

    await engine.dispose()

    user_events = [d for k, d in pending if k == "user"]
    assert len(user_events) == 1
    assert user_events[0]["revoke_sessions"] is True
    assert "old@example.com" in user_events[0]["old_emails"]
    assert "alice_old" in user_events[0]["old_usernames"]


# ---------------------------------------------------------------------------
# P0-7: Outbox encrypts tokens at rest, decrypts on relay, scrubs & purges
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_7_outbox_encrypts_at_rest_decrypts_on_relay_scrubs_and_purges() -> None:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        tenant = Tenant(name="Sec Org", slug="sec-org", is_active=True)
        session.add(tenant)
        await session.commit()
        await session.refresh(tenant)

        raw_link = "http://test-frontend/reset-password?token=super-secret-live-token"
        row = await enqueue_outbox_event(
            session,
            event_name="notification.request",
            payload={
                "to_email": "victim@example.com",
                "template_name": "password_reset",
                "context": {"reset_link": raw_link, "valid_minutes": 60},
            },
            tenant_id=tenant.id,
        )
        t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
        row.next_attempt_at = t0
        await session.commit()
        await session.refresh(row)

        # Encrypted at rest while PENDING
        assert raw_link not in str(row.payload)
        assert isinstance(row.payload["context"]["reset_link"], dict)
        assert "__outbox_enc__" in row.payload["context"]["reset_link"]

        # Relay decrypts transparently for publisher, then scrubs DB payload on PUBLISHED
        relayed: list[dict] = []

        async def _pub(name: str, payload: dict, priority: EventPriority) -> None:
            relayed.append(payload)

        res = await drain_outbox_batch(session, publisher=_pub, now=t0)
        assert res.published == 1
        assert relayed[0]["context"]["reset_link"] == raw_link

        await session.refresh(row)
        assert row.status == OutboxStatus.PUBLISHED.value
        assert row.payload["context"]["reset_link"] == "[REDACTED]"
        assert row.payload["context"]["valid_minutes"] == 60

        # Dead-lettered row also gets scrubbed
        dead_row = await enqueue_outbox_event(
            session,
            event_name="notification.request",
            payload={
                "to_email": "dead@example.com",
                "template_name": "magic_link",
                "context": {"magic_link_url": "http://test-frontend/auth/magic-link?token=dead-tok"},
            },
            tenant_id=tenant.id,
            max_attempts=1,
        )
        dead_row.next_attempt_at = t0
        await session.commit()

        async def _fail(name: str, payload: dict, priority: EventPriority) -> None:
            raise RuntimeError("relay down")

        res_dead = await drain_outbox_batch(session, publisher=_fail, now=t0)
        assert res_dead.dead_lettered == 1
        await session.refresh(dead_row)
        assert dead_row.payload["context"]["magic_link_url"] == "[REDACTED]"

        # Retention purge deletes published rows older than 7 days, keeps dead-lettered/recent rows
        purged = await purge_published_outbox_events(session, retention_days=7, now=t0 + timedelta(days=8))
        assert purged == 1
        remaining = list((await session.execute(select(OutboxEvent))).scalars().all())
        assert len(remaining) == 1
        assert remaining[0].id == dead_row.id

    await engine.dispose()

    fn_names = {getattr(fn, "__name__", str(fn)) for fn in WorkerSettings.functions}
    assert "cleanup_published_outbox_events_task" in fn_names


# ---------------------------------------------------------------------------
# P0-8: Production compose paths & ARQ worker healthchecks
# ---------------------------------------------------------------------------


def test_p0_8_docker_compose_paths_and_worker_healthchecks() -> None:
    compose_dir = REPO_ROOT / "scripts/production_with_nginx"
    prod_compose = yaml.safe_load((compose_dir / "docker-compose.yml").read_text("utf-8"))
    for svc_name in ("web", "worker"):
        svc = prod_compose["services"][svc_name]
        assert svc["build"]["context"] == "../.."
        resolved_ctx = (compose_dir / svc["build"]["context"]).resolve()
        assert resolved_ctx == REPO_ROOT
        assert svc["build"]["dockerfile"] == "scripts/production_with_nginx/Dockerfile"
        assert (resolved_ctx / svc["build"]["dockerfile"]).is_file()
        assert "../../src/.env" in svc["env_file"]
        assert "../../src:/code/src" in svc["volumes"]
        assert "../../src/.env:/code/.env" in svc["volumes"]
    assert "../../src/.env" in prod_compose["services"]["db"]["env_file"]
    assert "../../default.conf:/etc/nginx/conf.d/default.conf:ro" in prod_compose["services"]["nginx"]["volumes"]
    assert (compose_dir / "../../default.conf").resolve().is_file()
    assert "arq" in prod_compose["services"]["worker"]["healthcheck"]["test"]
    assert "--check" in prod_compose["services"]["worker"]["healthcheck"]["test"]

    root_compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text("utf-8"))
    assert "--check" in root_compose["services"]["worker"]["healthcheck"]["test"]
    assert "src.app.core.worker.settings.WorkerSettings" in root_compose["services"]["worker"]["healthcheck"]["test"]
    assert "--check" in root_compose["services"]["worker-low"]["healthcheck"]["test"]
    assert (
        "src.app.core.worker.settings.LowPriorityWorkerSettings"
        in root_compose["services"]["worker-low"]["healthcheck"]["test"]
    )
    assert root_compose["services"]["create_superuser"]["healthcheck"]["disable"] is True
    assert root_compose["services"]["pytest"]["healthcheck"]["disable"] is True


# ---------------------------------------------------------------------------
# Wave 0 (R2-60): Legacy API key upgrade avoids PostgreSQL self-deadlock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave0_p0_1_legacy_api_key_avoids_request_row_lock_and_writes_last_used_isolated() -> None:
    tenant_id = uuid4()
    legacy_key_row = SimpleNamespace(
        id=99,
        user_id=7,
        tenant_id=tenant_id,
        hashed_key="legacy_sha256_digest",
        scopes='["read"]',
        expires_at=None,
        valid_from=None,
        user=SimpleNamespace(tier_id=2, tier=SimpleNamespace(name="pro")),
    )
    request_db = MagicMock()
    exec_result = MagicMock()
    exec_result.scalar_one_or_none.return_value = legacy_key_row
    request_db.execute = AsyncMock(return_value=exec_result)

    svc = APIKeyService(request_db)
    svc.crud = MagicMock()
    svc.crud.update = AsyncMock()

    # 1) Legacy hit in _validate_from_db MUST NOT acquire a row lock on self.db
    res_legacy = await svc._validate_from_db("current_hmac_digest", "legacy_sha256_digest")
    assert res_legacy is not None
    assert res_legacy["_legacy_digest"] is True
    svc.crud.update.assert_not_awaited()

    # 2) Isolated upgrade writes BOTH hashed_key and last_used_at in one atomic UPDATE
    isolated_db = AsyncMock()
    rls_cm = MagicMock()
    rls_cm.__aenter__ = AsyncMock(return_value=None)
    rls_cm.__aexit__ = AsyncMock(return_value=False)
    with patch("src.app.core.db.rls.rls_context", return_value=rls_cm):
        ok = await svc._apply_legacy_digest_update(
            isolated_db,
            key_id=99,
            tenant_id=tenant_id,
            current_digest="current_hmac_digest",
        )
    assert ok is True
    svc.crud.update.assert_awaited_once()
    call_kwargs = svc.crud.update.call_args.kwargs
    assert call_kwargs["db"] is isolated_db
    assert call_kwargs["commit"] is True
    assert call_kwargs["object"]["hashed_key"] == "current_hmac_digest"
    assert isinstance(call_kwargs["object"]["last_used_at"], datetime)

    # 3) Non-legacy hit still updates last_used_at on self.db with commit=False
    svc.crud.update.reset_mock()
    legacy_key_row.hashed_key = "current_hmac_digest"
    res_current = await svc._validate_from_db("current_hmac_digest", "legacy_sha256_digest")
    assert res_current is not None
    assert res_current["_legacy_digest"] is False
    svc.crud.update.assert_awaited_once()
    assert svc.crud.update.call_args.kwargs["db"] is request_db
    assert svc.crud.update.call_args.kwargs["commit"] is False
    assert "last_used_at" in svc.crud.update.call_args.kwargs["object"]


# ---------------------------------------------------------------------------
# Wave 0 (R2-59): Outbox DecryptionError is isolated per row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wave0_p0_2_outbox_decrypt_error_isolated_per_row_without_poisoning_batch() -> None:
    from cryptography.fernet import Fernet
    from pydantic import SecretStr

    from src.app.core.security.encryption import reset_encryption_caches

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    key_v1 = Fernet.generate_key().decode()
    key_v2 = Fernet.generate_key().decode()

    async with session_factory() as session:
        tenant = Tenant(name="Outbox Decrypt Tenant", slug="outbox-decrypt-tenant")
        session.add(tenant)
        await session.flush()

        # Enqueue row 1 encrypted under key_v1 (simulating lost/rotated key)
        with (
            patch.object(settings.crypt, "ENCRYPTION_KEY", SecretStr(key_v1)),
            patch.object(settings.crypt, "ENCRYPTION_KEY_OLD", None),
        ):
            reset_encryption_caches()
            bad_row = await enqueue_outbox_event(
                session,
                event_name="notification.request",
                payload={
                    "to_email": "corrupt@example.com",
                    "template_name": "password_reset",
                    "context": {"reset_link": "https://app.example.com/reset?token=old-secret"},
                },
                tenant_id=tenant.id,
                max_attempts=1,
            )
            bad_row.next_attempt_at = t0

        # Switch active key to key_v2 without ENCRYPTION_KEY_OLD, then enqueue healthy row 2
        with (
            patch.object(settings.crypt, "ENCRYPTION_KEY", SecretStr(key_v2)),
            patch.object(settings.crypt, "ENCRYPTION_KEY_OLD", None),
        ):
            reset_encryption_caches()
            good_row = await enqueue_outbox_event(
                session,
                event_name="notification.request",
                payload={
                    "to_email": "healthy@example.com",
                    "template_name": "password_reset",
                    "context": {"reset_link": "https://app.example.com/reset?token=fresh-secret"},
                },
                tenant_id=tenant.id,
                max_attempts=3,
            )
            good_row.next_attempt_at = t0
            await session.commit()

            relayed: list[dict] = []

            async def _pub(name: str, payload: dict, priority: EventPriority) -> None:
                relayed.append(payload)

            res = await drain_outbox_batch(session, publisher=_pub, now=t0)

        assert res.claimed == 2
        assert res.published == 1
        assert res.dead_lettered == 1
        assert len(relayed) == 1
        assert relayed[0]["to_email"] == "healthy@example.com"
        assert relayed[0]["context"]["reset_link"] == "https://app.example.com/reset?token=fresh-secret"

        await session.refresh(bad_row)
        await session.refresh(good_row)
        assert bad_row.status == OutboxStatus.DEAD_LETTERED.value
        assert bad_row.last_error is not None
        assert bad_row.last_error.startswith("payload_decrypt_failed:")
        assert bad_row.payload["context"]["reset_link"] == "[REDACTED]"
        assert good_row.status == OutboxStatus.PUBLISHED.value
        assert good_row.payload["context"]["reset_link"] == "[REDACTED]"

    reset_encryption_caches()
    await engine.dispose()
