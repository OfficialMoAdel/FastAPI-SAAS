"""Regression tests for Round 2 Priority 1-E (Migrations, Schemas, OpenAPI, CI/CD & Email Templates).

Covers all 6 verified P1-E items from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 37.3: AISettings per-tenant unique (tenant_id, user_id), case-insensitive user/tenant unique indexes,
        TenantMembership partial default-workspace unique index, and passive_deletes on User.notifications/files
- 37.4: SoftDeleteMixin.deleted_at timezone=True, offline --sql-safe 03_access_control.py without stale DELETE,
        SET search_path on SECURITY DEFINER RLS helpers, and consolidated 01-08 origin layers
- 39.2: CheckoutCreate scheme match (blocks http downgrade), feature_flags key/default/bulk/no-mutation bounds,
        and webhooks URL/field/payload caps + no public tenant_id on WebhookEndpointCreate
- 39.3: OpenAPI bearerAuth login path (/api/v1/account/login), get_auth_context instead of get_optional_user,
        and bearerAuth-only security on superuser routes
- 41.3: CI/CD workflows pin actions by commit SHA, fix uv root paths, tighten performance.yml permissions,
        remove || uv sync and cache: pip, and run FORCE RLS tests against Alembic-migrated DB
- 42.3: render_template_source injects base defaults without overriding caller values, send_email_task attaches
        plaintext text_content preserving links, and welcome.html.jinja2 uses password_setup_url (no temp password)
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Depends, FastAPI
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import DateTime, UniqueConstraint

from src.app.api.deps.auth import get_current_superuser, get_optional_user
from src.app.api.openapi import build_custom_openapi
from src.app.core.config import settings
from src.app.core.db.models import SoftDeleteMixin
from src.app.core.principal import get_auth_context
from src.app.modules.ai.models import AISettings
from src.app.modules.billing.schemas import CheckoutCreate
from src.app.modules.feature_flags.schemas import (
    MAX_BULK_FEATURE_FLAGS,
    FeatureFlagBase,
    FeatureFlagBulkUpdateRequest,
    FeatureFlagOverrideBase,
)
from src.app.modules.notifications.sender import html_to_plain_text, send_email_task
from src.app.modules.notifications.templates import render_template_source
from src.app.modules.tenants.models import Tenant, TenantMembership
from src.app.modules.users.models import User
from src.app.modules.webhooks.schemas import (
    WebhookEndpointCreate,
    WebhookTestRequest,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 37.3: Schema / Multi-Org ORM constraints & passive_deletes
# ---------------------------------------------------------------------------


def test_37_3_orm_multi_org_constraints_and_passive_deletes() -> None:
    # AISettings: user_id is NOT globally unique; (tenant_id, user_id) is unique
    assert AISettings.__table__.c.user_id.unique is not True
    uq_names = {c.name for c in AISettings.__table__.constraints if isinstance(c, UniqueConstraint)}
    assert "uq_ai_settings_tenant_user" in uq_names

    # User: case-insensitive partial unique indexes on lower(email) and lower(username)
    user_indexes = {idx.name: idx for idx in User.__table__.indexes}
    assert "uq_user_email_tenant" in user_indexes
    assert "lower(email)" in str(list(user_indexes["uq_user_email_tenant"].expressions)[0]).lower()
    assert "uq_user_username_tenant" in user_indexes
    assert "lower(username)" in str(list(user_indexes["uq_user_username_tenant"].expressions)[0]).lower()

    # Tenant: case-insensitive slug unique index
    tenant_indexes = {idx.name: idx for idx in Tenant.__table__.indexes}
    assert "uq_tenants_lower_slug" in tenant_indexes
    assert tenant_indexes["uq_tenants_lower_slug"].unique is True

    # TenantMembership: partial unique index on (user_id) WHERE is_default = true
    tm_indexes = {idx.name: idx for idx in TenantMembership.__table__.indexes}
    assert "uq_tenant_memberships_user_default" in tm_indexes
    assert tm_indexes["uq_tenant_memberships_user_default"].unique is True

    # User.notifications and User.files use passive_deletes=True without delete-orphan
    notif_rel = User.__mapper__.relationships["notifications"]
    files_rel = User.__mapper__.relationships["files"]
    assert notif_rel.passive_deletes is True
    assert "delete-orphan" not in notif_rel.cascade
    assert files_rel.passive_deletes is True
    assert "delete-orphan" not in files_rel.cascade


# ---------------------------------------------------------------------------
# 37.4: SoftDeleteMixin tz-aware, --sql-safe 03, pinned search_path 08, consolidated 01-08 layers
# ---------------------------------------------------------------------------


def test_37_4_soft_delete_timezone_and_migrations_hardened() -> None:
    col_type = SoftDeleteMixin.deleted_at.column.type  # type: ignore[attr-defined]
    assert isinstance(col_type, DateTime)
    assert col_type.timezone is True

    m01 = (REPO_ROOT / "src/migrations/versions/01_foundation.py").read_text(encoding="utf-8")
    assert "uq_tenants_lower_slug" in m01
    assert 'sa.text("lower(email)")' in m01
    assert 'sa.text("lower(username)")' in m01
    assert 'sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("false"))' in m01

    m02 = (REPO_ROOT / "src/migrations/versions/02_authentication.py").read_text(encoding="utf-8")
    assert 'sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"))' in m02

    m03 = (REPO_ROOT / "src/migrations/versions/03_access_control.py").read_text(encoding="utf-8")
    assert "op.get_bind().execute" not in m03
    assert "DELETE FROM permissions WHERE slug IN" not in m03
    assert "uq_tenant_invitations_pending_tenant_email" in m03
    assert "uq_tenant_memberships_user_default" in m03

    m06 = (REPO_ROOT / "src/migrations/versions/06_ai_features.py").read_text(encoding="utf-8")
    assert "uq_ai_settings_tenant_user" in m06
    assert 'op.create_index("ix_ai_settings_user_id", "ai_settings", ["user_id"], unique=False)' in m06
    assert "server_default=sa.text(\"'gemma3'\")" in m06
    assert 'server_default=sa.text("2048")' in m06

    m08 = (REPO_ROOT / "src/migrations/versions/08_enable_rls_policies.py").read_text(encoding="utf-8")
    assert m08.count("SET search_path = pg_catalog, auth") >= 2


# ---------------------------------------------------------------------------
# 39.2: CheckoutCreate scheme guard + feature_flags & webhooks schema bounds
# ---------------------------------------------------------------------------


def test_39_2_checkout_create_rejects_http_scheme_downgrade() -> None:
    https_front = "https://" + "app.invalid"
    http_url = "http://" + "app.invalid/ok"
    https_url = "https://" + "app.invalid/ok"

    with patch.object(settings.app, "FRONTEND_URL", https_front):
        with pytest.raises(PydanticValidationError, match="scheme must match"):
            CheckoutCreate(
                plan_id=1,
                billing_interval="monthly",
                success_url=http_url,  # type: ignore[arg-type]
                cancel_url=https_url,  # type: ignore[arg-type]
            )
        valid = CheckoutCreate(
            plan_id=1,
            billing_interval="monthly",
            success_url=https_url,  # type: ignore[arg-type]
            cancel_url=https_url,  # type: ignore[arg-type]
        )
        assert str(valid.success_url) == https_url


def test_39_2_feature_flags_and_webhooks_schema_bounds() -> None:
    # FeatureFlagBase: default_value=False and key max_length=100
    flag = FeatureFlagBase(key="dark_mode")
    assert flag.default_value is False
    with pytest.raises(PydanticValidationError):
        FeatureFlagBase(key="k" * 101)

    # FeatureFlagBulkUpdateRequest capped at MAX_BULK_FEATURE_FLAGS
    with pytest.raises(PydanticValidationError, match="Cannot update more than"):
        FeatureFlagBulkUpdateRequest(feature_flags={f"f{i}": True for i in range(MAX_BULK_FEATURE_FLAGS + 1)})

    # FeatureFlagOverrideBase does not mutate caller dict in place
    raw_input = {"feature_flag_id": 1, "custom_value": True}
    override = FeatureFlagOverrideBase.model_validate(raw_input)
    assert override.custom_value == {"enabled": True}
    assert raw_input["custom_value"] is True

    # WebhookEndpointCreate does not expose tenant_id; enforces max_length bounds
    assert "tenant_id" not in WebhookEndpointCreate.model_fields
    long_https = "https://" + "hooks.invalid/" + ("a" * 2040)
    with pytest.raises(PydanticValidationError):
        WebhookEndpointCreate(url=long_https, event_type="user.created")  # type: ignore[arg-type]
    with pytest.raises(PydanticValidationError):
        WebhookEndpointCreate(url="https://" + "hooks.invalid/ok", event_type="e" * 101)  # type: ignore[arg-type]
    with pytest.raises(PydanticValidationError):
        WebhookEndpointCreate(
            url="https://" + "hooks.invalid/ok",  # type: ignore[arg-type]
            event_type="user.created",
            secret="s" * 256,
        )

    # WebhookTestRequest caps serialized payload size
    with pytest.raises(PydanticValidationError, match="exceeds maximum size"):
        WebhookTestRequest(event_type="user.created", payload={"blob": "x" * 70_000})


# ---------------------------------------------------------------------------
# 39.3: OpenAPI security metadata accuracy
# ---------------------------------------------------------------------------


def test_39_3_openapi_security_metadata_accuracy() -> None:
    app = FastAPI()

    @app.get("/optional", dependencies=[Depends(get_optional_user)])
    async def opt_route() -> dict:
        return {}

    @app.get("/tenant-ctx", dependencies=[Depends(get_auth_context)])
    async def ctx_route() -> dict:
        return {}

    @app.get("/admin-only", dependencies=[Depends(get_current_superuser)])
    async def admin_route() -> dict:
        return {}

    schema = build_custom_openapi(app)
    bearer_desc = schema["components"]["securitySchemes"]["bearerAuth"]["description"]
    assert "/api/v1/account/login" in bearer_desc
    assert "/api/v1/auth/login" not in bearer_desc

    # Optional auth route does NOT receive custom mandatory bearerAuth / ApiKeyAuth
    opt_sec = schema["paths"]["/optional"]["get"].get("security", [])
    assert {"bearerAuth": []} not in opt_sec
    assert {"ApiKeyAuth": []} not in opt_sec
    # get_auth_context route IS marked protected (bearerAuth + ApiKeyAuth)
    assert schema["paths"]["/tenant-ctx"]["get"]["security"] == [{"bearerAuth": []}, {"ApiKeyAuth": []}]
    # Superuser route advertises bearerAuth ONLY (no ApiKeyAuth)
    assert schema["paths"]["/admin-only"]["get"]["security"] == [{"bearerAuth": []}]


# ---------------------------------------------------------------------------
# 41.3: CI/CD workflow hardening
# ---------------------------------------------------------------------------


def test_41_3_ci_workflows_hardened_and_sha_pinned() -> None:
    wf_dir = REPO_ROOT / ".github/workflows"
    sec_yml = (wf_dir / "security-supply-chain.yml").read_text(encoding="utf-8")
    perf_yml = (wf_dir / "performance.yml").read_text(encoding="utf-8")
    tests_yml = (wf_dir / "tests.yml").read_text(encoding="utf-8")

    # Root uv paths fixed in security-supply-chain.yml
    assert "uv export --project src" not in sec_yml
    assert "cd src && uv sync" not in sec_yml

    # performance.yml least-privilege, no || uv sync, no cache: pip
    assert "contents: write" not in perf_yml
    assert "uv sync --frozen || uv sync" not in perf_yml
    assert "cache: pip" not in perf_yml

    # tests.yml includes FORCE RLS integration test step against parity_check migrated DB
    assert "FORCE RLS" in tests_yml

    # All third-party uses: references pinned to 40-char commit SHAs
    sha_ref_re = re.compile(r"uses:\s+[^@\s]+@[0-9a-f]{40}\b")
    workflows = (
        ("security-supply-chain.yml", sec_yml),
        ("performance.yml", perf_yml),
        ("tests.yml", tests_yml),
    )
    for name, content in workflows:
        for line in content.splitlines():
            if "uses:" in line and not line.strip().startswith("#"):
                assert sha_ref_re.search(line), f"Unpinned action in {name}: {line.strip()}"


# ---------------------------------------------------------------------------
# 42.3: Email template defaults, plaintext alternative & no temporary_password
# ---------------------------------------------------------------------------


def test_42_3_template_defaults_and_welcome_no_plaintext_password() -> None:
    rendered_default = render_template_source("{{ app_name }}|{{ tenant_name }}|{{ current_year }}|{{ subject }}", {})
    parts = rendered_default.split("|")
    assert all(p.strip() for p in parts)

    # Caller-supplied values win over defaults
    rendered_custom = render_template_source(
        "{{ app_name }}|{{ tenant_name }}|{{ subject }}",
        {"app_name": "CustomApp", "tenant_name": "Acme", "subject": "Hello"},
    )
    assert rendered_custom == "CustomApp|Acme|Hello"

    welcome_src = (REPO_ROOT / "src/app/templates/email/welcome.html.jinja2").read_text(encoding="utf-8")
    assert "temporary_password" not in welcome_src
    assert "password_setup_url" in welcome_src


@pytest.mark.asyncio
async def test_42_3_send_email_task_populates_plaintext_alternative() -> None:
    html_body = '<html><body><style>.a{color:red}</style><p>Hi! <a href="https://app.invalid/go">Click</a></p></body></html>'
    plain = html_to_plain_text(html_body)
    assert "color:red" not in plain
    assert "Click (https://app.invalid/go)" in plain

    captured_messages: list = []

    class _FakeProvider:
        async def send_email(self, msg) -> bool:
            captured_messages.append(msg)
            return True

    fake_db = MagicMock()
    fake_db.__aenter__ = AsyncMock(return_value=fake_db)
    fake_db.__aexit__ = AsyncMock(return_value=None)
    fake_svc = MagicMock()
    fake_svc.mark_sent = AsyncMock()
    fake_svc.mark_failed = AsyncMock()

    with (
        patch("src.app.core.db.database.async_session_maker", return_value=fake_db),
        patch("src.app.modules.notifications.sender.get_email_provider", return_value=_FakeProvider()),
        patch("src.app.modules.notifications.service.get_email_provider", return_value=_FakeProvider()),
        patch("src.app.modules.notifications.NotificationService", return_value=fake_svc),
        patch("src.app.modules.notifications.service.NotificationService", return_value=fake_svc),
    ):
        await send_email_task(
            ctx={},
            notification_id="00000000-0000-0000-0000-000000000001",
            to_email="user@example.invalid",
            subject="Welcome",
            html_content=html_body,
        )

    assert len(captured_messages) == 1
    assert captured_messages[0].text_content is not None
    assert "https://app.invalid/go" in captured_messages[0].text_content
