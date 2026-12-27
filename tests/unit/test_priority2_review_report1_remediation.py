"""Regression tests for Priority 2 findings from review-report1.log (F1, F6, F4, F9, F11, F12, F18)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.app.core.config import settings
from src.app.core.config.environment import CORSSettings
from src.app.core.config.services import IdempotencySettings
from src.app.core.db.database import Base
from src.app.core.guard.ordering import _cors_kwargs
from src.app.core.idempotency.hashing import (
    canonical_request_hash,
    derive_external_idempotency_key,
    normalize_route_path,
)
from src.app.core.idempotency.models import IdempotencyKey
from src.app.core.idempotency.store import IdempotencyScope, IdempotencyStore, _ensure_utc
from src.app.core.tenancy.context import TenantContext
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.modules.auth.services.sso import SSOService
from src.app.modules.billing.checkout_service import validate_portal_return_url
from src.app.modules.billing.models import BillingRecord
from src.app.modules.billing.webhook.handlers.refunds import handle_refund_updated
from src.app.modules.billing.webhook.locks import SubscriptionRef
from src.app.modules.storage.admin import StorageAdminService
from src.app.modules.storage.errors import StorageConfigurationError
from src.app.modules.storage.schemas import StorageProviderType as SchemaProviderType
from src.app.modules.storage.schemas import StorageSettingsUpdate
from src.app.modules.tenants.models import Tenant
from src.app.shared.error_codes import ErrorCode
from src.app.shared.exceptions import ValidationError as DomainValidationError

# ---------------------------------------------------------------------------
# F1 & F6: Default local storage resolution failures map to 500 StorageConfigurationError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raised_exc",
    [
        OSError("Permission denied on /srv/storage"),
        RuntimeError("Cannot determine home directory for ~"),
    ],
)
async def test_f1_f6_default_local_credentials_os_and_runtime_errors_raise_500_without_path_leak(
    raised_exc: Exception,
) -> None:
    tid = uuid4()
    svc = StorageAdminService(AsyncMock())
    row = SimpleNamespace(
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

    with (
        patch.object(svc, "get_settings_or_raise", AsyncMock(return_value=row)),
        patch("src.app.modules.storage.admin.default_local_credentials", side_effect=raised_exc),
        patch("src.app.modules.storage.admin.logger.error") as err_spy,
        pytest.raises(StorageConfigurationError) as exc_info,
    ):
        await svc.update_settings(tid, StorageSettingsUpdate(provider=SchemaProviderType.LOCAL))

    err = exc_info.value
    assert err.resolve_http_status() == 500
    assert err.resolve_response_code() == ErrorCode.INTERNAL_ERROR
    assert err.log_error is True
    assert "/srv/storage" not in err.resolve_public_message()
    assert "~" not in err.resolve_public_message()
    err_spy.assert_called_once()


# ---------------------------------------------------------------------------
# F4: IdempotencySettings TTL/lock-timeout invariants & runtime acquire floor
# ---------------------------------------------------------------------------


def test_f4_idempotency_settings_enforces_ttl_and_lock_timeout_invariants() -> None:
    # Valid configuration passes.
    valid = IdempotencySettings(
        _env_file=None,
        IDEMPOTENCY_DEFAULT_TTL_SECONDS=120,
        IDEMPOTENCY_SECRET_TTL_SECONDS=120,
        IDEMPOTENCY_LOCK_TIMEOUT_SECONDS=120,
    )
    assert valid.IDEMPOTENCY_LOCK_TIMEOUT_SECONDS == 120

    # Lock timeout exceeding default TTL must fail validation.
    with pytest.raises(PydanticValidationError, match="IDEMPOTENCY_LOCK_TIMEOUT_SECONDS"):
        IdempotencySettings(
            _env_file=None,
            IDEMPOTENCY_DEFAULT_TTL_SECONDS=60,
            IDEMPOTENCY_SECRET_TTL_SECONDS=60,
            IDEMPOTENCY_LOCK_TIMEOUT_SECONDS=120,
        )

    # Lock timeout exceeding secret TTL must fail validation.
    with pytest.raises(PydanticValidationError, match="IDEMPOTENCY_LOCK_TIMEOUT_SECONDS"):
        IdempotencySettings(
            _env_file=None,
            IDEMPOTENCY_DEFAULT_TTL_SECONDS=86400,
            IDEMPOTENCY_SECRET_TTL_SECONDS=60,
            IDEMPOTENCY_LOCK_TIMEOUT_SECONDS=90,
        )

    # Secret TTL exceeding default TTL must fail validation.
    with pytest.raises(PydanticValidationError, match="IDEMPOTENCY_SECRET_TTL_SECONDS"):
        IdempotencySettings(
            _env_file=None,
            IDEMPOTENCY_DEFAULT_TTL_SECONDS=60,
            IDEMPOTENCY_SECRET_TTL_SECONDS=900,
            IDEMPOTENCY_LOCK_TIMEOUT_SECONDS=30,
        )


@pytest.mark.asyncio
async def test_f4_store_acquire_never_expires_in_progress_claim_before_lock_timeout() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: IdempotencyKey.__table__.create(sync_conn, checkfirst=True))
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    try:
        t0 = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
        scope = IdempotencyScope(
            tenant_id=uuid4(),
            user_id=1,
            http_method="POST",
            route_path="/api/v1/billing/plans",
            key="floor-key",
        )
        async with factory() as db:
            store = IdempotencyStore(db)
            outcome = await store.acquire(
                scope,
                request_hash="a" * 64,
                ttl_seconds=30,
                lock_timeout_seconds=120,
                now=t0,
            )
            row = (await db.execute(select(IdempotencyKey).where(IdempotencyKey.id == outcome.record_id))).scalar_one()
            assert _ensure_utc(row.expires_at) == t0 + timedelta(seconds=120)
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# F9: normalize_route_path deterministically caps paths at 255 characters
# ---------------------------------------------------------------------------


def test_f9_normalize_route_path_caps_long_paths_deterministically_at_255_chars() -> None:
    exact_255 = "/" + ("a" * 254)
    assert normalize_route_path(exact_255) == exact_255
    assert len(normalize_route_path(exact_255)) == 255

    long_a = "/api/v1/billing/products/" + ("9" * 260) + "1/pricing"
    long_b = "/api/v1/billing/products/" + ("9" * 260) + "2/pricing"
    norm_a = normalize_route_path(long_a)
    norm_a_trailing = normalize_route_path(long_a + "/")
    norm_b = normalize_route_path(long_b)

    assert len(norm_a) == 255
    assert len(norm_b) == 255
    assert norm_a == norm_a_trailing
    assert norm_a.startswith("/api/v1/billing/products/")
    assert "#" in norm_a
    # Distinct suffixes past char 190 must produce distinct compacted paths, hashes, and external keys.
    assert norm_a != norm_b
    assert canonical_request_hash(method="POST", path=long_a, body=b"{}") != canonical_request_hash(
        method="POST", path=long_b, body=b"{}"
    )
    tid = uuid4()
    assert derive_external_idempotency_key(
        prefix="co", tenant_id=tid, user_id=1, http_method="POST", route_path=long_a, key="k1"
    ) != derive_external_idempotency_key(
        prefix="co", tenant_id=tid, user_id=1, http_method="POST", route_path=long_b, key="k1"
    )


# ---------------------------------------------------------------------------
# F11: Refund residual deletion emits structured reconciliation audit log
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f11_refund_updated_logs_deleted_residual_ids_and_amounts() -> None:
    import src.app.models  # noqa: F401

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with factory() as session:
            tenant = Tenant(name="Audit Log Refund Org", slug="audit-log-refund-org", is_active=True)
            session.add(tenant)
            await session.commit()
            await session.refresh(tenant)

            residual = BillingRecord(
                tenant_id=tenant.id,
                user_id=None,
                user_subscription_id=None,
                stripe_payment_intent_id="pi_res_log",
                stripe_invoice_id=None,
                stripe_refund_id=None,
                amount_cents=-250,
                currency="usd",
                status="refunded",
                description="Refund processed for charge ch_res_log",
                is_partial_delta=True,
            )
            session.add(residual)
            await session.commit()
            await session.refresh(residual)
            residual_id = residual.id

            @asynccontextmanager
            async def _tenant_ctx(tid: Any):
                tctx = TenantContext(
                    tenant_id=tid,
                    tenant_slug="audit-log-refund-org",
                    tenant_name="Audit Log Refund Org",
                    is_active=True,
                )
                with bound_tenant(tctx):
                    yield session

            sub_ref = SubscriptionRef(tenant_id=tenant.id, user_id=None, subscription_id=None)
            event: Any = {
                "id": "evt_res_log",
                "type": "refund.updated",
                "data": {
                    "object": {
                        "id": "re_larger",
                        "status": "succeeded",
                        "amount": 500,
                        "currency": "usd",
                        "payment_intent": "pi_res_log",
                        "charge": "ch_res_log",
                    }
                },
            }

            with (
                patch(
                    "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
                    AsyncMock(return_value=(sub_ref, tenant.id)),
                ),
                patch("src.app.modules.billing.webhook.job_tenant_context", _tenant_ctx),
                patch("src.app.modules.billing.webhook.logger.warning") as warn_spy,
            ):
                await handle_refund_updated(event)

            warn_spy.assert_called_once_with(
                "Consumed residual refund delta row(s) during refund.updated reconciliation",
                val="re_larger",
                payment_intent="pi_res_log",
                refund_amount_cents=500,
                deleted_residual_ids=[residual_id],
                deleted_residual_cents=250,
            )
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# F12: SSO FRONTEND_URL & Portal return_url reject all C0/C1 controls & whitespace
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://exa mple.com",
        "https://example.com\x00/path",
        "https://example.com\x0b/path",
        "https://example.com\x0c/path",
        "https://example.com\x1f/path",
        "https://example.com\x7f/path",
        "https://example.com\x85/path",
        "https://example.com\u00a0/path",
        "https://example.com\\evil.com",
    ],
)
def test_f12_sso_origin_and_portal_return_url_reject_controls_and_whitespace(bad_url: str) -> None:
    with (
        patch.object(settings.app, "FRONTEND_URL", bad_url),
        pytest.raises(DomainValidationError, match="backslashes, whitespace, or control characters"),
    ):
        SSOService._configured_public_origin()

    with pytest.raises(DomainValidationError, match="Invalid return_url form"):
        validate_portal_return_url(bad_url, "https://example.com")


# ---------------------------------------------------------------------------
# F18: CORS expose_headers includes Retry-After for 409 / 429 browser clients
# ---------------------------------------------------------------------------


def test_f18_cors_expose_headers_includes_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    cors_kwargs = _cors_kwargs(SimpleNamespace(cors=CORSSettings(_env_file=None)))
    assert cors_kwargs is not None
    assert "Retry-After" in cors_kwargs["expose_headers"]
    assert "Idempotency-Key" in cors_kwargs["expose_headers"]
    assert "Idempotent-Replayed" in cors_kwargs["expose_headers"]
