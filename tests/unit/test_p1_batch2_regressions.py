"""Regression tests for P1 Batch 2 (3.1, 15.3, 16.2, 16.3, 8.3, 17.1, 17.2)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from starlette.datastructures import Headers

from src.app.api.deps.auth import (
    api_key_scope_allows,
    get_user_by_api_key,
    resolve_principal,
)
from src.app.core.config import settings
from src.app.core.rbac import dependencies as rbac_deps
from src.app.core.security.request_admission import RequestAdmissionService
from src.app.core.tenancy.context import NO_TENANT, TenantContext, get_current_tenant
from src.app.middleware.body_limit import RequestBodyLimitMiddleware
from src.app.middleware.rate_limit import RateLimitMiddleware
from src.app.middleware.tenant import TenantMiddleware
from src.app.modules.auth.schemas import SSOProvider
from src.app.modules.auth.services.sso import SSOService
from src.app.shared.exceptions import ForbiddenError, ValidationError


def _make_asgi_scope(
    *,
    path: str = "/api/v1/items",
    method: str = "POST",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> dict[str, Any]:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers or [],
        "client": ("127.0.0.1", 12345),
        "scheme": "http",
        "server": ("localhost", 8000),
    }


async def _run_asgi(app: Any, scope: dict[str, Any], body: bytes = b"") -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []
    delivered = False

    async def _receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    await app(scope, _receive, _send)
    return sent


# ---------------------------------------------------------------------------
# 3.1: Exempt paths & OPTIONS pass through with NO_TENANT when X-Tenant-ID is inactive
# ---------------------------------------------------------------------------


class TestP1231InactiveTenantExemptAndOptions:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("path", "method"),
        [
            ("/api/v1/health", "GET"),
            ("/api/v1/tenants/00000000-0000-4000-8000-000000000099", "PATCH"),
            ("/api/v1/users/me", "OPTIONS"),
        ],
    )
    async def test_inactive_tenant_header_allows_exempt_paths_and_options_with_no_tenant(
        self, path: str, method: str
    ) -> None:
        inactive_tenant = TenantContext(
            tenant_id=uuid4(),
            tenant_slug="suspended-org",
            tenant_name="Suspended Org",
            is_active=False,
        )
        observed_tenants: list[Any] = []

        async def _downstream(scope: Any, receive: Any, send: Any) -> None:
            observed_tenants.append(get_current_tenant())
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        mw = TenantMiddleware(_downstream)
        scope = _make_asgi_scope(
            path=path,
            method=method,
            headers=[(b"x-tenant-id", b"suspended-org")],
        )
        with patch.object(TenantMiddleware, "_get_tenant_by_slug", AsyncMock(return_value=inactive_tenant)):
            sent = await _run_asgi(mw, scope)

        assert sent[0]["status"] == 200
        assert observed_tenants == [NO_TENANT]

    @pytest.mark.asyncio
    async def test_inactive_tenant_header_still_rejects_normal_route_with_403(self) -> None:
        inactive_tenant = TenantContext(
            tenant_id=uuid4(),
            tenant_slug="suspended-org",
            tenant_name="Suspended Org",
            is_active=False,
        )
        downstream = AsyncMock()
        mw = TenantMiddleware(downstream)
        scope = _make_asgi_scope(
            path="/api/v1/users/me",
            method="GET",
            headers=[(b"x-tenant-id", b"suspended-org")],
        )
        with patch.object(TenantMiddleware, "_get_tenant_by_slug", AsyncMock(return_value=inactive_tenant)):
            sent = await _run_asgi(mw, scope)

        downstream.assert_not_awaited()
        assert sent[0]["status"] == 403


# ---------------------------------------------------------------------------
# 15.3: Negative/malformed Content-Length and CL+TE smuggling checks -> 400
# ---------------------------------------------------------------------------


class TestP12153BodyLimitSmugglingGuards:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_cl",
        [b"-1", b"-100", b"+10", b"10.5", b"abc", b""],
    )
    async def test_negative_or_malformed_content_length_returns_400(self, bad_cl: bytes) -> None:
        app = AsyncMock()
        mw = RequestBodyLimitMiddleware(app, max_body_size=1024)
        scope = _make_asgi_scope(headers=[(b"content-length", bad_cl)])
        sent = await _run_asgi(mw, scope, b"hello")
        app.assert_not_awaited()
        assert sent[0]["status"] == 400

    @pytest.mark.asyncio
    async def test_conflicting_content_length_and_transfer_encoding_returns_400(self) -> None:
        app = AsyncMock()
        mw = RequestBodyLimitMiddleware(app, max_body_size=1024)
        scope = _make_asgi_scope(
            headers=[
                (b"content-length", b"5"),
                (b"transfer-encoding", b"chunked"),
            ]
        )
        sent = await _run_asgi(mw, scope, b"hello")
        app.assert_not_awaited()
        assert sent[0]["status"] == 400


# ---------------------------------------------------------------------------
# 16.2: Dual Authorization Bearer + X-API-Key rejected with 400 across admission & auth
# ---------------------------------------------------------------------------


class TestP12162DualCredentialRejection:
    @pytest.mark.asyncio
    async def test_request_admission_and_middleware_reject_dual_credentials_with_400(self) -> None:
        svc = RequestAdmissionService()
        req = MagicMock()
        req.url.path = "/api/v1/users/me"
        req.method = "GET"
        req.headers = Headers({"Authorization": "Bearer some.jwt.token", "X-API-Key": "sk-test-key"})
        req.client = SimpleNamespace(host="203.0.113.5", port=1234)
        req.state = SimpleNamespace()

        with (
            patch.object(settings.security, "IP_BLACKLIST_ENABLED", False),
            patch.object(settings.security, "IP_WHITELIST_BYPASS_RATE_LIMIT", False),
        ):
            outcome = await svc.evaluate(req)
        assert outcome.action == "reject_invalid"

        downstream = AsyncMock()
        mw = RateLimitMiddleware(downstream, admission=svc)
        scope = _make_asgi_scope(
            path="/api/v1/users/me",
            method="GET",
            headers=[
                (b"authorization", b"Bearer some.jwt.token"),
                (b"x-api-key", b"sk-test-key"),
            ],
        )
        with (
            patch.object(settings.security, "IP_BLACKLIST_ENABLED", False),
            patch.object(settings.security, "IP_WHITELIST_BYPASS_RATE_LIMIT", False),
        ):
            sent = await _run_asgi(mw, scope)
        downstream.assert_not_awaited()
        assert sent[0]["status"] == 400

    @pytest.mark.asyncio
    async def test_resolve_principal_rejects_dual_credentials_with_validation_error(self) -> None:
        req = MagicMock()
        req.headers = Headers({"Authorization": "Bearer some.jwt.token", "X-API-Key": "sk-test-key"})
        with pytest.raises(ValidationError, match="not both"):
            await resolve_principal(req, db=AsyncMock())


# ---------------------------------------------------------------------------
# 16.3: Multi-org API keys, write:<resource> implies read:<resource>, fail-closed is_active
# ---------------------------------------------------------------------------


class TestP12163ApiKeyMultiOrgScopesAndFailClosed:
    def test_write_resource_scope_implies_read_resource(self) -> None:
        assert api_key_scope_allows(["write:files"], "GET", "/api/v1/files") is True
        assert api_key_scope_allows(["write:files"], "POST", "/api/v1/files") is True
        assert api_key_scope_allows(["write:files"], "GET", "/api/v1/users") is False
        assert api_key_scope_allows(["read:files"], "POST", "/api/v1/files") is False

    @pytest.mark.asyncio
    async def test_get_user_by_api_key_resolves_multi_org_member_and_fails_closed_on_missing_is_active(self) -> None:
        tenant_id = uuid4()
        tenant_ctx = TenantContext(tenant_id=tenant_id, tenant_slug="beta", tenant_name="Beta", is_active=True)
        req = MagicMock()
        req.state = SimpleNamespace()
        key_info = {"user_id": 77, "tenant_id": tenant_id, "scopes": ["write:files"], "key_id": 9}

        multi_org_payload = {
            "id": 77,
            "username": "ext_alice",
            "email": "alice@home.local",
            "tenant_id": tenant_id,
            "is_active": True,
            "is_deleted": False,
        }

        with (
            patch("src.app.modules.api_keys.service.APIKeyService") as svc_cls,
            patch("src.app.api.deps.auth.get_current_tenant", return_value=tenant_ctx),
            patch("src.app.api.deps.auth.UserDirectory") as ud_cls,
            patch(
                "src.app.api.deps.auth._load_multi_org_member_user_by_id",
                AsyncMock(return_value=multi_org_payload),
            ) as multi_spy,
        ):
            svc_cls.return_value.validate_api_key = AsyncMock(return_value=key_info)
            ud_cls.return_value.by_id = AsyncMock(return_value=None)
            user = await get_user_by_api_key("sk-multi", AsyncMock(), req)

        multi_spy.assert_awaited_once()
        assert user is not None
        assert user.id == 77
        assert user.api_key_scopes == ["write:files"]

        # Fail-closed when is_active is omitted from payload.
        missing_active = MagicMock()
        missing_active.model_dump.return_value = {
            "id": 77,
            "username": "ext_alice",
            "email": "alice@home.local",
            "tenant_id": tenant_id,
        }
        with (
            patch("src.app.modules.api_keys.service.APIKeyService") as svc_cls,
            patch("src.app.api.deps.auth.get_current_tenant", return_value=tenant_ctx),
            patch("src.app.api.deps.auth.UserDirectory") as ud_cls,
        ):
            svc_cls.return_value.validate_api_key = AsyncMock(return_value=key_info)
            ud_cls.return_value.by_id = AsyncMock(return_value=missing_active)
            denied_user = await get_user_by_api_key("sk-missing-active", AsyncMock(), req)

        assert denied_user is None


# ---------------------------------------------------------------------------
# 8.3: SSOService.process_callback rejects deactivated tenants
# ---------------------------------------------------------------------------


class TestP1283SsoInactiveTenantRejected:
    @pytest.mark.asyncio
    async def test_process_callback_raises_forbidden_for_inactive_tenant(self) -> None:
        tenant_id = uuid4()
        inactive_tenant = SimpleNamespace(id=tenant_id, slug="dead-org", name="Dead", is_active=False)

        mock_manager = AsyncMock()
        mock_manager.consume.return_value = {
            "provider": SSOProvider.GOOGLE.value,
            "redirect_uri": "http://localhost/callback",
            "extra_data": {"tenant_id": str(tenant_id)},
        }

        request = MagicMock()
        request.client = SimpleNamespace(host="127.0.0.1")
        request.headers = {"user-agent": "pytest"}

        with (
            patch("src.app.core.redis_provider.get_redis", return_value=MagicMock()),
            patch("src.app.modules.auth.services.sso.get_sso_state_manager", return_value=mock_manager),
            patch("src.app.modules.tenants.crud_tenants.get", AsyncMock(return_value=inactive_tenant)),
        ):
            with pytest.raises(ForbiddenError, match="Tenant is inactive"):
                await SSOService().process_callback(
                    AsyncMock(), request, SSOProvider.GOOGLE.value, "code", "state"
                )


# ---------------------------------------------------------------------------
# 17.1 & 17.2: RBAC singleflight rls_context binding & invalidation epoch/gen race guard
# ---------------------------------------------------------------------------


class TestP12171And172RbacRlsAndInvalidationRace:
    @pytest.mark.asyncio
    async def test_compute_and_cache_bitmask_wraps_db_read_in_rls_context(self) -> None:
        tenant_id = uuid4()
        events: list[tuple[str, str]] = []

        @asynccontextmanager
        async def _fake_session():
            yield AsyncMock()

        @asynccontextmanager
        async def _tracking_rls_context(session: Any, tid: str):
            events.append(("rls_enter", tid))
            try:
                yield session
            finally:
                events.append(("rls_exit", tid))

        async def _fake_get_perms(uid: int, tid: Any, sess: Any) -> set[str]:
            events.append(("get_perms", str(tid)))
            return {"users:read"}

        rbac_deps._bitmask_l1.clear()
        with (
            patch("src.app.core.db.database.local_session", _fake_session),
            patch("src.app.core.db.rls.rls_context", _tracking_rls_context),
            patch.object(rbac_deps, "get_user_permissions", side_effect=_fake_get_perms),
        ):
            mask = await rbac_deps._compute_and_cache_bitmask(1, tenant_id, None, "k")

        assert mask > 0
        assert events == [
            ("rls_enter", str(tenant_id)),
            ("get_perms", str(tenant_id)),
            ("rls_exit", str(tenant_id)),
        ]

    @pytest.mark.asyncio
    async def test_concurrent_invalidation_prevents_stale_bitmask_writeback_to_redis_and_l1(self) -> None:
        tenant_id = uuid4()
        started = asyncio.Event()
        release_query = asyncio.Event()

        @asynccontextmanager
        async def _fake_session():
            yield AsyncMock()

        @asynccontextmanager
        async def _noop_rls(session: Any, tid: str):
            yield session

        async def _slow_perms(uid: int, tid: Any, sess: Any) -> set[str]:
            started.set()
            await release_query.wait()
            return {"users:read", "roles:manage"}

        fake_redis = AsyncMock()
        gen_state: dict[str, int] = {}

        async def _fake_get(key: str) -> bytes | None:
            if key in gen_state:
                return str(gen_state[key]).encode()
            return None

        async def _fake_incr(key: str) -> int:
            gen_state[key] = gen_state.get(key, 0) + 1
            return gen_state[key]

        fake_redis.get.side_effect = _fake_get
        fake_redis.incr.side_effect = _fake_incr
        fake_redis.expire = AsyncMock()
        fake_redis.delete = AsyncMock()
        fake_redis.setex = AsyncMock()

        rbac_deps._bitmask_l1.clear()
        with (
            patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
            patch("src.app.core.db.database.local_session", _fake_session),
            patch("src.app.core.db.rls.rls_context", _noop_rls),
            patch.object(rbac_deps, "get_user_permissions", side_effect=_slow_perms),
            patch.object(rbac_deps, "_publish_bitmask_l1_invalidation", AsyncMock()),
        ):
            fill_task = asyncio.create_task(rbac_deps.get_cached_permissions_bitmask(5, tenant_id))
            await started.wait()

            # Role revocation invalidates while the DB join is still in flight.
            await rbac_deps.invalidate_user_permissions_cache(5, tenant_id)
            release_query.set()
            await fill_task

        # Neither Redis L2 nor local L1 may be repopulated with the stale mask.
        fake_redis.setex.assert_not_awaited()
        assert rbac_deps._bitmask_l1_key(5, tenant_id) not in rbac_deps._bitmask_l1
