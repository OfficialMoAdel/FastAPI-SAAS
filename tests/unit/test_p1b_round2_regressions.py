"""Regression tests for Round 2 Priority 1-B (Billing, Storage, Dashboard, Notifications & Routers).

Covers all 6 verified P1-B items from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 27.2: DashboardService net revenue (succeeded+refunded), successful-only logins/active_users, real webhook_deliveries
- 28.2: StripeSettingsService handles empty/null stripe_secret_key, get_encryption(), create IntegrityError;
        PricingService.update_pricing uses execute_scoped with ExplicitTenant(tid)
- 28.3: StorageAdminService strict target_provider credential extraction, clears bucket/region on switch to local,
        closes providers on TTLCache eviction/expiry, and broadcasts cross-worker invalidation via Pub/Sub
- 28.4: Email template overrides reject CR/LF in subject_override, validate AUTH_CRITICAL_TEMPLATES placeholders,
        recover from IntegrityError on concurrent upsert, cap limit at MAX_PER_PAGE, and make tenant_id optional
- 38.2: GET /ssos/{provider} uses get_settings_by_provider (no unnecessary decryption);
        GET /ssos/available-providers requires superuser and returns only SSOProvider enum values
- 38.3: GET /tiers/{tier_name}/rate-limits bounds page>=1 and per_page<=MAX_PER_PAGE;
        PATCH /features/{flag_name} rejects empty body (422) and uses parse_flag_bool(value)
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from src.app.api.deps import get_current_superuser, get_request_context
from src.app.clients.storage.provider_type import StorageProviderType
from src.app.core.config import settings
from src.app.core.pagination import MAX_PER_PAGE
from src.app.modules.audit_logs.trail import login_activity_subquery
from src.app.modules.auth.routers.sso_settings import get_sso_settings, list_available_providers
from src.app.modules.auth.routers.sso_settings import router as sso_settings_router
from src.app.modules.auth.schemas import SSOProvider
from src.app.modules.billing.schemas import PricingUpdate, StripeSettingsUpdate
from src.app.modules.billing.service import PricingService, StripeSettingsService
from src.app.modules.dashboard.service import DashboardService
from src.app.modules.feature_flags.router import router as feature_flags_router
from src.app.modules.feature_flags.router import update_feature_flag
from src.app.modules.feature_flags.schemas import FeatureFlagUpdateRequest
from src.app.modules.notifications.router import router as notifications_router
from src.app.modules.notifications.schemas import (
    EmailTemplateOverrideCreate,
    EmailTemplateOverrideUpdate,
    NotificationSendRequest,
)
from src.app.modules.notifications.templates import upsert_template_override, validate_override_content
from src.app.modules.rate_limits.router import router as rate_limits_router
from src.app.modules.storage.admin import (
    StorageAdminService,
    _ClosingProviderTTLCache,
    close_tenant_cached_providers,
)
from src.app.modules.storage.errors import InvalidCredentialsError
from src.app.modules.storage.schemas import (
    LocalCredentials,
    S3Credentials,
    StorageSettingsUpdate,
)
from src.app.modules.storage.schemas import StorageProviderType as SchemaProviderType
from src.app.shared.exceptions import ModelNotFoundError, ValidationError


def _compile_pg(stmt: object) -> str:
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# 27.2: DashboardService net revenue, successful logins, real webhook_deliveries
# ---------------------------------------------------------------------------


def test_27_2_dashboard_revenue_includes_refunded_and_preserves_negative_net() -> None:
    now = datetime.now(UTC)
    total_rev_sub, _, _ = DashboardService._revenue_subqueries(now, now, "tenant-1")
    sql = _compile_pg(total_rev_sub)
    assert "billing_records.status IN ('succeeded', 'refunded')" in sql

    # P1-16: Net negative period (refunds > charges) is preserved, not clamped to 0.0
    metrics = DashboardService._row_to_revenue_metrics((-500, 2, 10.0), offset=0, total_users=5)
    assert metrics.total_revenue == -5.0
    assert metrics.average_revenue_per_user == -1.0
    assert metrics.average_revenue_per_subscriber == -2.5


def test_27_2_dashboard_excludes_failed_logins_and_queries_webhook_deliveries_table() -> None:
    now = datetime.now(UTC)
    audit_sub = DashboardService._audit_grouped_subquery(now, now, "tenant-1")
    audit_sql = _compile_pg(audit_sub)
    assert "coalesce((audit_logs.details ->> 'success'), 'true') != 'false'" in audit_sql
    assert "webhook.%%" not in audit_sql

    wh_sub = DashboardService._webhook_deliveries_subquery(now, now, "tenant-1")
    wh_sql = _compile_pg(wh_sub)
    assert "FROM webhook_deliveries" in wh_sql

    # Trail parity oracle also excludes failed logins
    trail_logins_sql = _compile_pg(login_activity_subquery("tenant-1", now, now, metric="logins"))
    trail_active_sql = _compile_pg(login_activity_subquery("tenant-1", now, now, metric="active_users"))
    assert "coalesce((audit_logs.details ->> 'success'), 'true') != 'false'" in trail_logins_sql
    assert "coalesce((audit_logs.details ->> 'success'), 'true') != 'false'" in trail_active_sql


# ---------------------------------------------------------------------------
# 28.2: StripeSettingsService empty/null key, get_encryption, IntegrityError;
#       PricingService.update_pricing scoped lookup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_val", ["", None])
async def test_28_2_stripe_settings_pops_empty_or_null_secret_key(secret_val: str | None) -> None:
    db = AsyncMock()
    tid = uuid4()
    fake_enc = MagicMock()

    with patch("src.app.modules.billing.service.get_encryption", return_value=fake_enc) as mock_get_enc:
        service = StripeSettingsService(db, tenant_id=tid)
        mock_get_enc.assert_called_once()

    existing = {"id": 1, "tenant_id": tid}
    payload = StripeSettingsUpdate.model_construct(
        stripe_secret_key=secret_val,
        _fields_set={"stripe_secret_key"},
    )

    with (
        patch("src.app.modules.billing.service.require_active_tenant"),
        patch("src.app.modules.billing.service.crud_stripe_settings.get", AsyncMock(return_value=existing)),
        patch("src.app.modules.billing.service.crud_stripe_settings.update", AsyncMock()) as mock_update,
        patch("src.app.clients.billing.stripe.invalidate_stripe_api_key_cache_distributed", AsyncMock()),
    ):
        await service.update_settings(payload)

    sent_obj = mock_update.call_args.kwargs["object"]
    assert "stripe_secret_key" not in sent_obj
    assert "encrypted_secret_key" not in sent_obj
    assert "updated_at" in sent_obj


@pytest.mark.asyncio
async def test_28_2_stripe_settings_create_handles_integrity_error_race() -> None:
    db = AsyncMock()
    tid = uuid4()
    fake_enc = MagicMock()
    fake_enc.encrypt_column.return_value = "enc-key"
    with patch("src.app.modules.billing.service.get_encryption", return_value=fake_enc):
        service = StripeSettingsService(db, tenant_id=tid)

    existing_after_race = {"id": 9, "tenant_id": tid}

    with (
        patch("src.app.modules.billing.service.require_active_tenant"),
        patch(
            "src.app.modules.billing.service.crud_stripe_settings.get",
            AsyncMock(side_effect=[None, existing_after_race]),
        ),
        patch(
            "src.app.modules.billing.service.crud_stripe_settings.create",
            AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("unique"))),
        ),
        patch("src.app.modules.billing.service.crud_stripe_settings.update", AsyncMock()) as mock_update,
        patch("src.app.clients.billing.stripe.invalidate_stripe_api_key_cache_distributed", AsyncMock()),
    ):
        result = await service.update_settings(StripeSettingsUpdate(stripe_secret_key="sk_test_123"))

    db.rollback.assert_awaited_once()
    mock_update.assert_awaited_once()
    # P1-4: encrypted_secret_key is persisted via update() but NEVER leaked in the returned read projection
    assert mock_update.await_args.kwargs["object"]["encrypted_secret_key"] == "enc-key"
    assert "encrypted_secret_key" not in result


@pytest.mark.asyncio
async def test_28_2_update_pricing_uses_execute_scoped_not_unscoped_db_get() -> None:
    db = AsyncMock()
    tid = uuid4()
    service = PricingService(db, tenant_id=tid)

    scoped_res = MagicMock()
    scoped_res.scalar_one_or_none.return_value = None

    with (
        patch("src.app.modules.billing.service.execute_scoped", AsyncMock(return_value=scoped_res)) as mock_scoped,
        pytest.raises(ModelNotFoundError),
    ):
        await service.update_pricing(pricing_id=77, data=PricingUpdate(amount_cents=1500))

    mock_scoped.assert_awaited_once()
    db.get.assert_not_awaited()


# ---------------------------------------------------------------------------
# 28.3: StorageAdminService credential matching, local switch cleanup,
#       TTLCache close-on-eviction, and Pub/Sub broadcast
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_28_3_storage_admin_rejects_mismatched_credentials_and_clears_bucket_on_local() -> None:
    db = AsyncMock()
    tid = uuid4()
    service = StorageAdminService(db)

    current = SimpleNamespace(
        tenant_id=tid,
        provider="s3",
        bucket_name="old-bucket",
        region="us-east-1",
        credentials_encrypted=b"enc",
        max_file_size_mb=10,
        allowed_file_types=None,
        max_file_count=100,
        storage_quota_bytes=1024,
        updated_at=datetime.now(UTC),
    )

    # Switching to LOCAL with S3 credentials must fail with InvalidCredentialsError
    bad_update = StorageSettingsUpdate(
        provider=SchemaProviderType.LOCAL,
        s3_credentials=S3Credentials(
            access_key_id="AKIA1234567890",
            secret_access_key="secret1234567890",
            bucket_name="wrong",
            region="us-east-1",
        ),
    )
    with (
        patch.object(service, "get_settings_or_raise", AsyncMock(return_value=current)),
        pytest.raises(InvalidCredentialsError, match="do not match target storage provider"),
    ):
        await service.update_settings(tid, bad_update)

    # Switching to LOCAL with LocalCredentials clears bucket_name and region
    from pathlib import Path

    local_root = Path(settings.storage.STORAGE_LOCAL_ROOT).resolve()
    good_update = StorageSettingsUpdate(
        provider=SchemaProviderType.LOCAL,
        local_credentials=LocalCredentials(base_path=str(local_root / "tenant-test")),
    )
    fake_enc = MagicMock()
    fake_enc.encrypt_credential.return_value = b"new-enc"
    with (
        patch.object(service, "get_settings_or_raise", AsyncMock(return_value=current)),
        patch.object(service, "_validate_credentials", AsyncMock()),
        patch("src.app.modules.storage.admin.get_encryption", return_value=fake_enc),
        patch("src.app.modules.storage.admin.close_tenant_cached_providers", AsyncMock()) as mock_close_cached,
    ):
        updated = await service.update_settings(tid, good_update)

    assert updated.provider == StorageProviderType.LOCAL.value
    assert updated.bucket_name is None
    assert updated.region is None
    mock_close_cached.assert_awaited_once()


@pytest.mark.asyncio
async def test_28_3_ttlcache_eviction_closes_provider_and_close_tenant_broadcasts() -> None:
    cache = _ClosingProviderTTLCache(maxsize=1, ttl=60)
    p1 = MagicMock()
    p1.close = AsyncMock()
    p2 = MagicMock()
    p2.close = AsyncMock()

    t1, t2 = uuid4(), uuid4()
    cache[(t1, None)] = p1
    cache[(t2, None)] = p2  # Evicts p1 via popitem()
    await asyncio.sleep(0)
    p1.close.assert_awaited_once()

    with patch("src.app.modules.storage.admin._storage_provider_channel.publish", AsyncMock()) as mock_pub:
        await close_tenant_cached_providers(t1, broadcast=True)
    mock_pub.assert_awaited_once_with(str(t1))


# ---------------------------------------------------------------------------
# 28.4: Email template overrides CRLF, critical placeholders, race, pagination, optional tenant_id
# ---------------------------------------------------------------------------


def test_28_4_schemas_reject_crlf_and_allow_omitted_tenant_id() -> None:
    # tenant_id is optional on EmailTemplateOverrideCreate
    valid = EmailTemplateOverrideCreate(template_name="welcome", subject_override="Hi!", content="<p>Hello</p>")
    assert valid.tenant_id is None

    with pytest.raises(PydanticValidationError, match="CR or LF"):
        EmailTemplateOverrideCreate(
            template_name="welcome",
            subject_override="Hi\r\nBcc: evil@x.com",
            content="<p>x</p>",
        )

    with pytest.raises(PydanticValidationError, match="CR or LF"):
        EmailTemplateOverrideUpdate(subject_override="Line1\nLine2")

    with pytest.raises(PydanticValidationError, match="CR or LF"):
        NotificationSendRequest(
            template_name="welcome",
            to_email="user@example.com",
            subject_override="Injected\r\nHeader: 1",
        )


def test_28_4_critical_template_requires_mandatory_placeholders() -> None:
    with pytest.raises(ValidationError, match="reset_link"):
        validate_override_content("password_reset", "<p>Click here to reset</p>")

    # Valid override containing {{ reset_link }} passes
    validate_override_content("password_reset", "<p>Reset: {{ reset_link }}</p>")


@pytest.mark.asyncio
async def test_28_4_upsert_template_override_handles_integrity_error_race() -> None:
    db = AsyncMock()
    db.add = MagicMock()
    tid = uuid4()

    existing_row = SimpleNamespace(subject_override="old", content="<p>old</p>")
    first_res = MagicMock()
    first_res.scalar_one_or_none.return_value = None
    second_res = MagicMock()
    second_res.scalar_one_or_none.return_value = existing_row

    db.commit = AsyncMock(side_effect=[IntegrityError("INSERT", {}, Exception("dup")), None])

    with (
        patch("src.app.modules.notifications.templates.execute_scoped", AsyncMock(side_effect=[first_res, second_res])),
        patch("src.app.modules.notifications.templates.invalidate_template_cache", AsyncMock()) as mock_inv_tpl,
        patch("src.app.modules.notifications.service.invalidate_template_cache", AsyncMock()) as mock_inv_svc,
    ):
        row = await upsert_template_override(
            db,
            tenant_id=tid,
            template_name="welcome",
            subject_override="Welcome!",
            content="<p>Hello {{ name }}</p>",
        )

    assert row is existing_row
    assert row.subject_override == "Welcome!"
    db.rollback.assert_awaited_once()
    assert (mock_inv_tpl.await_count + mock_inv_svc.await_count) == 1


def test_28_4_list_template_overrides_caps_limit_at_max_per_page() -> None:
    app = FastAPI()
    app.include_router(notifications_router)
    app.dependency_overrides[get_request_context] = lambda: SimpleNamespace(
        db=AsyncMock(), tenant_id=uuid4(), user_id=1
    )
    # Bypass permission dependency for query validation check
    for route in notifications_router.routes:
        if getattr(route, "path", "") == "/notifications/templates/overrides":
            for dep in getattr(route, "dependencies", []):
                app.dependency_overrides[dep.dependency] = lambda: None
    client = TestClient(app)
    resp = client.get("/notifications/templates/overrides", params={"limit": MAX_PER_PAGE + 1})
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# 38.2: GET /ssos/{provider} uses get_settings_by_provider; /available-providers auth + enum
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_38_2_sso_available_providers_matches_enum_and_requires_superuser() -> None:
    providers = await list_available_providers()
    assert providers == [p.value for p in SSOProvider]
    assert "facebook" not in providers
    assert "slack" not in providers

    avail_route = next(
        r for r in sso_settings_router.routes if getattr(r, "path", "") == "/ssos/available-providers"
    )
    dep_funcs = [d.dependency for d in getattr(avail_route, "dependencies", [])]
    assert get_current_superuser in dep_funcs


@pytest.mark.asyncio
async def test_38_2_get_sso_settings_uses_cached_non_decrypted_lookup() -> None:
    ctx = SimpleNamespace(db=AsyncMock())
    fake_settings = {"id": 1, "provider": "google", "is_enabled": True}

    with (
        patch(
            "src.app.modules.auth.services.sso_settings.sso_settings_service.get_settings_by_provider",
            AsyncMock(return_value=fake_settings),
        ) as mock_by_provider,
        patch(
            "src.app.modules.auth.services.sso_settings.sso_settings_service.get_decrypted_settings",
            AsyncMock(side_effect=AssertionError("must not decrypt secrets on GET")),
        ),
    ):
        res = await get_sso_settings(MagicMock(), "google", ctx)  # type: ignore[arg-type]

    assert res == fake_settings
    mock_by_provider.assert_awaited_once_with(ctx.db, "google")


# ---------------------------------------------------------------------------
# 38.3: rate_limits pagination bounds + feature_flags PATCH consistency
# ---------------------------------------------------------------------------


def test_38_3_rate_limits_router_rejects_negative_page_and_oversized_per_page() -> None:
    app = FastAPI()
    app.include_router(rate_limits_router)
    app.dependency_overrides[get_request_context] = lambda: SimpleNamespace(
        db=AsyncMock(), tenant_id=uuid4(), user_id=1
    )
    client = TestClient(app)

    assert client.get("/tiers/free/rate-limits", params={"page": -1}).status_code == 422
    assert client.get("/tiers/free/rate-limits", params={"per_page": MAX_PER_PAGE + 1}).status_code == 422


@pytest.mark.asyncio
async def test_38_3_feature_flag_patch_rejects_empty_body_and_uses_parse_flag_bool() -> None:
    with pytest.raises(PydanticValidationError, match="Either 'value' or 'enabled' must be provided"):
        FeatureFlagUpdateRequest()

    app = FastAPI()
    app.include_router(feature_flags_router)
    app.dependency_overrides[get_request_context] = lambda: SimpleNamespace(
        require_tenant=lambda: SimpleNamespace(tenant_id=uuid4())
    )
    for route in feature_flags_router.routes:
        for dep in getattr(route, "dependencies", []):
            app.dependency_overrides[dep.dependency] = lambda: None
    client = TestClient(app)
    assert client.patch("/features/beta", json={}).status_code == 422

    # Non-boolean truthy strings/ints like "abc" or 42 evaluate to enabled=False matching parse_flag_bool
    ctx = SimpleNamespace(require_tenant=lambda: SimpleNamespace(tenant_id=uuid4()))
    mock_svc = MagicMock()
    mock_svc.update_tenant_flag = AsyncMock()
    resp_str = await update_feature_flag("beta", FeatureFlagUpdateRequest(value="abc"), ctx, mock_svc)  # type: ignore[arg-type]
    assert resp_str.enabled is False
    assert resp_str.value == "abc"

    resp_int = await update_feature_flag("beta", FeatureFlagUpdateRequest(value=42), ctx, mock_svc)  # type: ignore[arg-type]
    assert resp_int.enabled is False

    resp_true = await update_feature_flag("beta", FeatureFlagUpdateRequest(value="true"), ctx, mock_svc)  # type: ignore[arg-type]
    assert resp_true.enabled is True
