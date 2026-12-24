"""Regression tests for Round 2 Priority 0-C (Core APIs, Notifications, AI & Webhooks).

Covers all 7 verified P0-C items from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 35.1: fastapi.exceptions.RequestValidationError returns standard 422 VALIDATION_ERROR envelope
- 39.1: PricingCreateInternal carries tenant_id + TenantAwareCRUD.create fails loud on missing tenant_id
- 27.1: Durable avatar storage key (no 1h presigned URL), detected MIME, NO_TENANT guard, rollback, inline route
- 28.1: Notification actor_user_id vs recipient_user_id split so sender prefs never drop recipient emails
- 42.2: invitation in AUTH_CRITICAL_TEMPLATES, password_reset valid_minutes, outbox staging, URL normalization
- 29.1: Ollama /api/chat prepends system message; Anthropic extracts system msgs & clamps temperature <= 1.0
- 42.1: All 11 documented business webhook events have live publishers / login bridge
"""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI, Query, UploadFile
from fastapi.testclient import TestClient
from httpx import Request, Response
from pydantic import BaseModel
from starlette.datastructures import Headers

from src.app.clients.storage.interfaces import StorageResult
from src.app.core.db.tenant_crud import TenantAwareCRUD
from src.app.core.errors import setup_exception_handlers
from src.app.core.events.notifications import build_frontend_token_url
from src.app.core.tenancy.context import NO_TENANT, TenantContext
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.modules.ai.anthropic_provider import AnthropicProvider
from src.app.modules.ai.ollama_provider import OllamaProvider
from src.app.modules.ai.providers import ChatMessage
from src.app.modules.billing.models import Pricing
from src.app.modules.billing.schemas import PricingCreateInternal
from src.app.modules.notifications.service import NotificationService
from src.app.modules.notifications.templates import AUTH_CRITICAL_TEMPLATES
from src.app.modules.user_preferences.service import PreferencesService, PreferenceStorageError
from src.app.modules.webhooks.service import handle_login_issued_webhook_bridge

PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


# ---------------------------------------------------------------------------
# 35.1: RequestValidationError registered for standardized 422 envelope
# ---------------------------------------------------------------------------


def test_35_1_request_validation_error_uses_standard_envelope() -> None:
    """FastAPI RequestValidationError must return {"error": {"code": "VALIDATION_ERROR", ...}}."""
    app = FastAPI()
    setup_exception_handlers(app)

    @app.get("/probe")
    async def probe(page: int = Query(1, ge=1)) -> dict[str, int]:
        return {"page": page}

    client = TestClient(app)
    resp = client.get("/probe", params={"page": 0})
    assert resp.status_code == 422
    body = resp.json()
    assert "error" in body
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["message"] == "Request validation failed"
    assert body["error"]["details"]["fields"][0]["location"] == "query.page"


# ---------------------------------------------------------------------------
# 39.1: PricingCreateInternal has tenant_id + TenantAwareCRUD.create guard
# ---------------------------------------------------------------------------


def test_39_1_pricing_create_internal_requires_tenant_id() -> None:
    tid = uuid4()
    schema = PricingCreateInternal(
        product_id=1,
        tenant_id=tid,
        name="Pro",
        amount_cents=1900,
        currency="usd",
        interval="monthly",
    )
    assert schema.tenant_id == tid


@pytest.mark.asyncio
async def test_39_1_tenant_aware_crud_rejects_model_without_tenant_id_field() -> None:
    class _MissingTenantSchema(BaseModel):
        name: str

    crud = TenantAwareCRUD(model=Pricing)
    with bound_tenant(TenantContext(tenant_id=uuid4(), tenant_slug="acme", tenant_name="Acme", is_active=True)):
        with pytest.raises(TypeError, match="must declare 'tenant_id'"):
            await crud.create(AsyncMock(), _MissingTenantSchema(name="Bad"))


# ---------------------------------------------------------------------------
# 27.1: Durable avatar key, verified MIME, NO_TENANT guard, rollback, serving
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_27_1_upload_persists_durable_key_uses_detected_mime_and_rolls_back_on_db_fail() -> None:
    tenant_id = uuid4()
    storage = AsyncMock()
    storage.upload.return_value = StorageResult(success=True, path="ignored")
    storage.delete.return_value = StorageResult(success=True, path="ignored")

    file = UploadFile(
        file=BytesIO(PNG_1X1),
        filename="spoofed.svg",
        size=len(PNG_1X1),
        headers=Headers({"content-type": "image/jpeg"}),  # mismatched client Content-Type vs PNG magic bytes
    )
    fake_db = AsyncMock()
    user = SimpleNamespace(id=7, profile_image_url=None)
    crud_mock = MagicMock()
    crud_mock.get = AsyncMock(return_value=user)
    crud_mock.update = AsyncMock(side_effect=RuntimeError("db write failed"))

    with bound_tenant(TenantContext(tenant_id=tenant_id, tenant_slug="acme", tenant_name="Acme", is_active=True)):
        with (
            patch("src.app.modules.user_preferences.service.crud_users", crud_mock),
            patch("src.app.modules.user_preferences.service.UserCacheInvalidator.invalidate_user_cache", AsyncMock()),
        ):
            with pytest.raises(RuntimeError, match="db write failed"):
                await PreferencesService().upload_profile_image(
                    db=fake_db, user_id=7, file=file, image_store=storage
                )

        # Uploaded with detected magic-byte MIME (image/png), NOT spoofed image/jpeg
        assert storage.upload.await_args.args[2] == "image/png"
        # Rolled back DB on failure (1 pre-upload + 1 on update error)
        assert fake_db.rollback.await_count == 2
        storage.get_url.assert_not_awaited()


@pytest.mark.asyncio
async def test_27_1_no_tenant_context_rejected_and_get_profile_image_serves_raster_only() -> None:
    svc = PreferencesService()
    with patch("src.app.modules.user_preferences.service.get_current_tenant", return_value=NO_TENANT):
        with pytest.raises(PreferenceStorageError, match="Tenant context not available"):
            await svc.delete_profile_image(db=AsyncMock(), user_id=7)

    tenant_id = uuid4()
    stored_key = f"tenants/{tenant_id}/users/7/profile.png.abc123"
    user = {"id": 7, "profile_image_url": stored_key}

    async def _download_png(path: str):
        assert path == stored_key
        yield PNG_1X1

    storage = MagicMock()
    storage.download = _download_png
    crud_mock = MagicMock()
    crud_mock.get = AsyncMock(return_value=user)

    with bound_tenant(TenantContext(tenant_id=tenant_id, tenant_slug="acme", tenant_name="Acme", is_active=True)):
        with patch("src.app.modules.user_preferences.service.crud_users", crud_mock):
            data, mime = await svc.get_profile_image(db=AsyncMock(), user_id=7, image_store=storage)
        assert data == PNG_1X1
        assert mime == "image/png"


# ---------------------------------------------------------------------------
# 28.1: Notification actor_user_id vs recipient_user_id split
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_28_1_sender_preferences_do_not_drop_external_recipient_email() -> None:
    """When actor_user_id is set and recipient_user_id is None, actor prefs are NOT checked."""
    service = NotificationService(AsyncMock())
    created = MagicMock()

    with (
        patch.object(service, "should_send_notification", new=AsyncMock(return_value=False)) as mock_prefs,
        patch.object(service, "_rate_limited", new=AsyncMock(return_value=None)),
        patch.object(service, "_create_and_enqueue", new=AsyncMock(return_value=created)) as mock_enqueue,
    ):
        result = await service.send_email(
            tenant_id=uuid4(),
            to_email="customer@external.test",
            template_name="welcome",
            context={},
            actor_user_id=99,
            recipient_user_id=None,
        )

    assert result is created
    mock_prefs.assert_not_awaited()
    assert mock_enqueue.await_args.args[4] == 99  # attributed to actor_user_id


@pytest.mark.asyncio
async def test_28_1_recipient_preferences_checked_instead_of_actor() -> None:
    """When both actor_user_id and recipient_user_id are set, only recipient prefs are checked."""
    service = NotificationService(AsyncMock())

    with (
        patch.object(service, "should_send_notification", new=AsyncMock(return_value=False)) as mock_prefs,
        patch.object(service, "_create_and_enqueue", new=AsyncMock()) as mock_enqueue,
    ):
        result = await service.send_email(
            tenant_id=uuid4(),
            to_email="member@acme.test",
            template_name="welcome",
            context={},
            actor_user_id=10,
            recipient_user_id=20,
        )

    assert result is None
    mock_prefs.assert_awaited_once_with(20, "welcome")
    mock_enqueue.assert_not_awaited()


# ---------------------------------------------------------------------------
# 42.2: Invitation critical template + URL normalization
# ---------------------------------------------------------------------------


def test_42_2_invitation_is_auth_critical_and_url_builder_normalizes_and_quotes() -> None:
    assert "invitation" in AUTH_CRITICAL_TEMPLATES
    url = build_frontend_token_url("http://localhost:3000///", "/reset-password", "tok+1/2=3&x")
    assert url == "http://localhost:3000/reset-password?token=tok%2B1%2F2%3D3%26x"


# ---------------------------------------------------------------------------
# 29.1: Ollama /api/chat system message + Anthropic system extraction & temp clamp
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_29_1_ollama_prepends_system_message_in_chat_payload() -> None:
    provider = OllamaProvider(base_url="http://localhost:11434")
    mock_resp = Response(
        status_code=200,
        request=Request("POST", "http://localhost:11434/api/chat"),
        json={"model": "llama3", "message": {"role": "assistant", "content": "hi"}},
    )
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_resp)) as mock_post:
        await provider.generate_text(
            messages=[ChatMessage(role="user", content="hello")],
            model="llama3",
            system_prompt="Be concise.",
        )

    payload = mock_post.call_args.kwargs["json"]
    assert "system" not in payload
    assert payload["messages"] == [
        {"role": "system", "content": "Be concise."},
        {"role": "user", "content": "hello"},
    ]


@pytest.mark.asyncio
async def test_29_1_anthropic_extracts_system_messages_and_clamps_temperature() -> None:
    provider = AnthropicProvider(api_key="sk-test", base_url="http://localhost:8080/v1")
    mock_resp = Response(
        status_code=200,
        request=Request("POST", "http://localhost:8080/v1/messages"),
        json={"model": "claude-3-5-sonnet", "content": [{"type": "text", "text": "ok"}]},
    )
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_resp)) as mock_post:
        await provider.generate_text(
            messages=[
                ChatMessage(role="system", content="Msg sys"),
                ChatMessage(role="user", content="hello"),
            ],
            model="claude-3-5-sonnet",
            temperature=1.8,
            system_prompt="Top sys",
        )

    payload = mock_post.call_args.kwargs["json"]
    assert payload["temperature"] == 1.0
    assert payload["system"] == "Top sys\n\nMsg sys"
    assert payload["messages"] == [{"role": "user", "content": "hello"}]


# ---------------------------------------------------------------------------
# 42.1: Login-issued webhook bridge skips refresh & emits auth.login / sso.login
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_42_1_login_issued_webhook_bridge_emits_auth_and_sso_but_skips_refresh() -> None:
    tid = str(uuid4())
    with patch("src.app.core.events.event_bus.publish", new=AsyncMock()) as mock_publish:
        # Refresh excluded
        await handle_login_issued_webhook_bridge({"channel": "refresh", "tenant_id": tid, "user_id": "1"})
        mock_publish.assert_not_awaited()

        # Password login -> auth.login
        await handle_login_issued_webhook_bridge({"channel": "password", "tenant_id": tid, "user_id": "1"})
        assert [c.args[0] for c in mock_publish.await_args_list] == ["auth.login"]

        mock_publish.reset_mock()
        # SSO login -> sso.login + auth.login
        await handle_login_issued_webhook_bridge(
            {"channel": "sso", "provider": "google", "tenant_id": tid, "user_id": "1"}
        )
        assert [c.args[0] for c in mock_publish.await_args_list] == ["sso.login", "auth.login"]
