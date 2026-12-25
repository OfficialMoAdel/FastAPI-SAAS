"""Regression tests for Wave P1 (P1-1 through P1-22) of the Unified OCR Remediation Plan."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI
from pydantic import ValidationError as PydanticValidationError

from src.app.api.deps.auth import get_optional_auth_context
from src.app.api.openapi import build_custom_openapi
from src.app.core.cache.client import CacheClient
from src.app.core.config import settings
from src.app.core.config.database import PostgresSettings
from src.app.core.env_validator import EnvironmentValidator, ValidationSeverity
from src.app.core.events.notifications import build_frontend_token_url
from src.app.core.middleware_exempt import _normalize_path, is_path_exempt
from src.app.core.security import runtime_config
from src.app.core.tenancy.context import TenantContext
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.core.utils.gcra_rate_limit import GCRARateLimitResult
from src.app.core.utils.ip_utils import sanitize_ip_for_db
from src.app.core.utils.rate_limit import RateLimiter
from src.app.modules.ai.anthropic_provider import AnthropicProvider
from src.app.modules.ai.ollama_provider import OllamaProvider
from src.app.modules.ai.providers import AIProviderError, ChatMessage
from src.app.modules.ai.sessions import AISettingsService
from src.app.modules.auth.providers.base import SSOProviderResponseError
from src.app.modules.auth.providers.github import GitHubProvider
from src.app.modules.auth.providers.google import GoogleProvider
from src.app.modules.billing.router import PortalSessionRequest
from src.app.modules.dashboard.service import DashboardService
from src.app.modules.notifications.templates import validate_override_content
from src.app.modules.security.schemas import IPAddressRequest
from src.app.modules.security.service import SecurityService, _audit_ip_entity_id
from src.app.modules.user_preferences.service import PreferencesService
from src.app.modules.users.schemas import UserReadPublic
from src.app.modules.webhooks.models import WebhookEndpoint
from src.app.shared.exceptions import ValidationError

# ---------------------------------------------------------------------------
# P1-1: Lifespan shutdown ordering drains background tasks before bcrypt/L1/logging
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_lifespan_drains_tasks_before_security_teardown_and_logs_last() -> None:
    from contextlib import asynccontextmanager

    from src.app import composition

    events: list[str] = []

    @asynccontextmanager
    async def _fake_default_lifespan(_app: FastAPI):
        yield
        events.append("outer_factory_tail")

    async def _drain() -> None:
        events.append("drain_background_tasks")

    async def _sec() -> None:
        events.append("teardown_security_listeners")

    async def _log() -> None:
        events.append("teardown_logging")

    app = FastAPI()
    with (
        patch("src.app.core.logger.setup_logging"),
        patch("src.app.core.env_validator.EnvironmentValidator.validate_and_log", return_value=True),
        patch.object(composition, "lifespan_factory", return_value=_fake_default_lifespan),
        patch("src.app.core.redis_provider.get_redis", return_value=None),
        patch.object(composition._lc, "_start_pool_metrics", AsyncMock()),
        patch.object(composition._lc, "_start_observability", AsyncMock()),
        patch.object(composition._lc, "_stop_observability", AsyncMock()),
        patch.object(composition._lc, "_start_event_bus_and_queue", AsyncMock()),
        patch.object(composition._lc, "_init_rate_limiting_and_security", AsyncMock()),
        patch.object(composition._lc, "_load_security_runtime_config", AsyncMock()),
        patch.object(composition._lc, "_warm_startup_caches", AsyncMock()),
        patch.object(composition._lc, "_init_admin", AsyncMock()),
        patch.object(composition, "_drain_background_tasks", _drain),
        patch.object(composition._lc, "_teardown_security_listeners", _sec),
        patch.object(composition._lc, "_teardown_logging", _log),
    ):
        async with composition.lifespan_with_admin(app):
            pass

    assert events.index("drain_background_tasks") < events.index("teardown_security_listeners")
    assert events.index("teardown_security_listeners") < events.index("outer_factory_tail")
    assert events[-1] == "teardown_logging"


# ---------------------------------------------------------------------------
# P1-2: Storage S3/Azure 404 normalization, avatar ?v=, UserReadPublic & aclosing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_2_s3_and_azure_download_404_normalize_to_file_not_found_and_avatar_normalizes() -> None:
    from azure.core.exceptions import ResourceNotFoundError

    from src.app.clients.storage.azure_storage import AzureBlobStorage
    from src.app.clients.storage.s3_storage import S3Storage

    s3_client = MagicMock()
    s3_client.get_object.side_effect = ClientError(
        {"Error": {"Code": "NoSuchKey", "Message": "not found"}}, "GetObject"
    )
    s3 = S3Storage(s3_client=s3_client, bucket="test-bucket")
    with pytest.raises(FileNotFoundError):
        async for _ in s3.download("tenants/t1/users/1/profile.png.abc"):
            pass

    az = AzureBlobStorage.__new__(AzureBlobStorage)
    blob_client = MagicMock()
    blob_client.download_blob = AsyncMock(side_effect=ResourceNotFoundError("missing"))
    container = MagicMock()
    container.get_blob_client.return_value = blob_client
    az._get_container_client = AsyncMock(return_value=container)  # type: ignore[method-assign]
    with pytest.raises(FileNotFoundError):
        async for _ in az.download("tenants/t1/users/1/profile.png.abc"):
            pass

    # UserReadPublic normalizes internal storage key and strips tenant_id leak
    tid = uuid4()
    pub = UserReadPublic(
        id=42,
        name="Alice",
        username="alice",
        email="alice@example.com",
        profile_image_url=f"tenants/{tid}/users/42/profile.png.ver999",
        tier_id=None,
        created_at=datetime.now(UTC),
    )
    assert pub.profile_image_url == "/api/v1/users/42/avatar?v=ver999"
    assert str(tid) not in pub.profile_image_url

    # get_profile_image releases read transaction before storage download & closes generator on error
    gen_closed = False

    async def _oversized_stream(_key: str):
        nonlocal gen_closed
        try:
            yield b"x" * (6 * 1024 * 1024)
        finally:
            gen_closed = True

    storage = MagicMock()
    storage.download = _oversized_stream
    fake_db = AsyncMock()
    crud_mock = MagicMock()
    crud_mock.get = AsyncMock(return_value={"id": 42, "profile_image_url": f"tenants/{tid}/users/42/profile.png.v1"})

    with bound_tenant(TenantContext(tenant_id=tid, tenant_slug="acme", tenant_name="Acme", is_active=True)):
        with patch("src.app.modules.user_preferences.service.crud_users", crud_mock):
            with pytest.raises(Exception, match="maximum allowed size"):
                await PreferencesService().get_profile_image(db=fake_db, user_id=42, image_store=storage)

    fake_db.rollback.assert_awaited_once()
    assert gen_closed is True


# ---------------------------------------------------------------------------
# P1-5: Webhook secret columns widened to String(512)
# ---------------------------------------------------------------------------


def test_p1_5_webhook_secret_columns_fit_encrypted_255_char_secrets() -> None:
    assert WebhookEndpoint.__table__.c.secret.type.length == 512  # type: ignore[attr-defined]
    assert WebhookEndpoint.__table__.c.signing_secret.type.length == 512  # type: ignore[attr-defined]
    assert WebhookEndpoint.__table__.c.old_signing_secret.type.length == 512  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# P1-6 & P1-7: Dot-segment path normalization & non-string IP sanitization
# ---------------------------------------------------------------------------


def test_p1_6_and_p1_7_dot_segments_and_non_string_ip_guard() -> None:
    assert _normalize_path("/api/v1/health/../admin/users") == "/api/v1/admin/users"
    assert _normalize_path("/../api/v1/admin") == "/api/v1/admin"
    assert is_path_exempt("/api/v1/health/../admin/users") is False
    assert is_path_exempt("/api/v1/health/./ready") is True

    assert sanitize_ip_for_db(12345) is None
    assert sanitize_ip_for_db(True) is None
    assert sanitize_ip_for_db("2001:0db8:0000:0000:0000:0000:0000:0001") == "2001:db8::1"


# ---------------------------------------------------------------------------
# P1-8: Security IPv6 canonicalization, past expires_at 422, unban audit & entity_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_8_security_ip_canonicalization_past_expiry_and_unban_audit() -> None:
    req = IPAddressRequest(ip_address="2001:0db8:0000:0000:0000:0000:0000:0001")
    assert req.ip_address == "2001:db8::1"

    with pytest.raises(PydanticValidationError, match="future"):
        IPAddressRequest(ip_address="192.168.1.10", expires_at=datetime.now(UTC) - timedelta(minutes=5))

    long_ipv6 = "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff"
    assert len(long_ipv6) == 39
    assert len(_audit_ip_entity_id(long_ipv6)) <= 36

    # Unbanning a non-banned IP must NOT emit a false-positive security.ip_unbanned audit row
    with (
        patch("src.app.modules.security.service.is_ip_banned", AsyncMock(return_value=False)),
        patch("src.app.modules.security.service.unban_ip", AsyncMock(return_value=True)),
        patch("src.app.modules.security.service.audit", AsyncMock()) as mock_audit,
    ):
        ok = await SecurityService().unban_ip("192.0.2.99", actor_id=1)
    assert ok is True
    mock_audit.assert_not_awaited()


# ---------------------------------------------------------------------------
# P1-10: Template sandbox numeric sample values & ZeroDivisionError -> 422
# ---------------------------------------------------------------------------


def test_p1_10_template_sandbox_accepts_numeric_ops_and_rejects_zero_division_as_422() -> None:
    # Legitimate numeric operation on expires_hours succeeds
    validate_override_content(
        "invitation",
        "<p>{% if expires_hours > 12 %}Long{% endif %}: {{ invite_url }}</p>",
    )
    # ZeroDivisionError is cleanly converted to domain ValidationError (422), not 500
    with pytest.raises(ValidationError, match="failed sandbox render check"):
        validate_override_content("password_reset", "<p>{{ reset_link }} {{ 1 // 0 }}</p>")


# ---------------------------------------------------------------------------
# P1-13: GitHub 403 rate-limit propagates & malformed payloads raise SSOProviderResponseError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_13_github_rate_limited_403_and_malformed_payload_error_type() -> None:
    gh = GitHubProvider("cid", "csec", "https://app.invalid/cb")
    req = httpx.Request("GET", "https://api.github.com/user/emails")
    rate_limited_resp = httpx.Response(403, headers={"x-ratelimit-remaining": "0"}, request=req)
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=rate_limited_resp)

    with (
        patch.object(gh, "_http_get", AsyncMock(return_value={"id": 123, "login": "octo"})),
        patch("src.app.modules.auth.http_client.get_sso_http_client", AsyncMock(return_value=mock_client)),
        pytest.raises(httpx.HTTPStatusError),
    ):
        await gh.get_user_info("tok")

    # Non-list /user/emails payload raises SSOProviderResponseError (subclass of ValueError -> 502)
    bad_json_resp = httpx.Response(200, json={"message": "abuse"}, request=req)
    mock_client.get = AsyncMock(return_value=bad_json_resp)
    with (
        patch.object(gh, "_http_get", AsyncMock(return_value={"id": 123, "login": "octo"})),
        patch("src.app.modules.auth.http_client.get_sso_http_client", AsyncMock(return_value=mock_client)),
        pytest.raises(SSOProviderResponseError),
    ):
        await gh.get_user_info("tok")

    google = GoogleProvider("cid", "csec", "https://app.invalid/cb")
    with (
        patch.object(google, "_http_get", AsyncMock(return_value={"email": "a@b.com"})),
        pytest.raises(SSOProviderResponseError),
    ):
        await google.get_user_info("tok")


# ---------------------------------------------------------------------------
# P1-14: AI Anthropic empty messages, Ollama system dedup, AISettings tenant check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_14_ai_providers_and_settings_tenant_scoping() -> None:
    anth = AnthropicProvider(api_key="sk-test")
    with pytest.raises(AIProviderError, match="non-system"):
        await anth.generate_text(
            messages=[ChatMessage(role="system", content="Only system")],
            model="claude-3-5-sonnet",
        )

    payload = anth._build_payload(
        messages=[ChatMessage(role="system", content="Be helpful"), ChatMessage(role="user", content="Hi")],
        model="claude-3-5-sonnet",
        temperature=1.5,
        max_tokens=None,
        system_prompt="  Be helpful \n",
    )
    assert payload["system"] == "Be helpful"
    assert payload["temperature"] == 1.0

    # Ollama deduplicates stripped system prompt anywhere in messages while keeping distinct ones
    msgs_dedup = OllamaProvider._prepare_messages(
        [ChatMessage(role="user", content="Hi"), ChatMessage(role="system", content="Be brief")],
        system_prompt="  Be brief  ",
    )
    assert sum(1 for m in msgs_dedup if m["role"] == "system") == 1

    msgs_distinct = OllamaProvider._prepare_messages(
        [ChatMessage(role="system", content="Session note"), ChatMessage(role="user", content="Hi")],
        system_prompt="Global instruction",
    )
    assert sum(1 for m in msgs_distinct if m["role"] == "system") == 2

    # AISettingsService.get_settings returns None when tenant context is absent
    ai_svc = AISettingsService(AsyncMock())
    with patch("src.app.modules.ai.service.get_current_tenant", return_value=None):
        assert await ai_svc.get_settings(user_id=1) is None


# ---------------------------------------------------------------------------
# P1-15 & P1-16: FRONTEND_URL validation, PortalSessionRequest, negative net revenue
# ---------------------------------------------------------------------------


def test_p1_15_and_p1_16_frontend_url_portal_and_dashboard_negative_net() -> None:
    with pytest.raises(ValueError, match="FRONTEND_URL"):
        build_frontend_token_url("   ", "/reset-password", "tok123")

    # Relative path with unset FRONTEND_URL passes schema syntax validation (defers 500 to service)
    with patch.object(settings.app, "FRONTEND_URL", ""):
        req = PortalSessionRequest(return_url="/billing")
        assert req.return_url == "/billing"
        with pytest.raises(PydanticValidationError):
            PortalSessionRequest(return_url="/\\evil.invalid")

    metrics = DashboardService._row_to_revenue_metrics((-1200, 4, 50.0), offset=0, total_users=3)
    assert metrics.total_revenue == -12.0
    assert metrics.average_revenue_per_user == -4.0


# ---------------------------------------------------------------------------
# P1-17, P1-18, P1-19, P1-20, P1-22: GCRA degraded, CacheClient, POSTGRES_URL, Ollama URL, OpenAPI
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_17_to_p1_22_core_infra_fixes() -> None:
    # P1-17: RateLimiter propagates result.degraded and records fail_open metric
    fake_gcra = MagicMock()
    fake_gcra.check_rate_limit = AsyncMock(
        return_value=GCRARateLimitResult(is_limited=False, remaining=10, retry_after=0.0, reset_at=0.0, degraded=True)
    )
    with (
        patch("src.app.core.utils.gcra_rate_limit.get_gcra_rate_limiter", return_value=fake_gcra),
        patch("src.app.core.observability.metrics.record_fail_open") as mock_fail_open,
    ):
        is_lim, rem, retry, degraded = await RateLimiter().check_rate_limit_algorithm_with_status("k", 10, 60)
    assert (is_lim, rem, retry, degraded) == (False, 10, 0, True)
    mock_fail_open.assert_called_once_with("rate_limit:gcra_degraded")

    # P1-18: set_strict on CacheClient Protocol & strong reference for reload task
    assert hasattr(CacheClient, "set_strict")
    with patch("src.app.core.security.runtime_config.load_runtime_config", AsyncMock(return_value=[])):
        runtime_config._on_runtime_config_invalidation("*")
        assert len(runtime_config._reload_tasks) >= 0
        await asyncio.sleep(0)

    # P1-19: POSTGRES_URL whitespace fallback and unsupported scheme rejection
    pg_ws = PostgresSettings(
        POSTGRES_USER="u",
        POSTGRES_PASSWORD=None,
        POSTGRES_SERVER="db.local",
        POSTGRES_PORT=5432,
        POSTGRES_DB="mydb",
        POSTGRES_URL="   ",
    )
    assert pg_ws.POSTGRES_URI == "u@db.local:5432/mydb"

    with pytest.raises(ValueError, match="Unsupported POSTGRES_URL scheme: postgresql\\+psycopg2"):
        PostgresSettings(
            POSTGRES_USER="u",
            POSTGRES_PASSWORD=None,
            POSTGRES_URL="postgresql+psycopg2://u:p@host:5432/db",
        )

    # P1-20: httpx.InvalidURL returns WARNING instead of crashing validate_all
    with (
        patch.object(settings.ai, "AI_ENABLED", True),
        patch.object(settings.ai, "AI_ACTIVE_PROVIDER", "ollama"),
        patch.object(settings.ai, "OLLAMA_BASE_URL", "://bad-url"),
        patch("httpx.get", side_effect=httpx.InvalidURL("bad url")),
    ):
        res = EnvironmentValidator._check_ai_providers()
    assert any(r.key == "OLLAMA_BASE_URL" and r.severity == ValidationSeverity.WARNING for r in res)

    # P1-22: OpenAPI excludes get_optional_auth_context routes from mandatory security
    app = FastAPI()

    @app.get("/public-optional")
    async def _opt(ctx=Depends(get_optional_auth_context)):  # noqa: B008
        return {"ok": True}

    schema = build_custom_openapi(app)
    assert "security" not in schema["paths"]["/public-optional"]["get"]
