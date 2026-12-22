"""Behavioral verification suite for Phase 2 (P2.1 - P2.4) middleware streamlining."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from src.app.core.config import EnvironmentOption, settings
from src.app.core.guard.ordering import GUARD_ORDER, resolve_guard_order
from src.app.core.security.rate_policy import RateLimitVerdict
from src.app.core.security.request_admission import AdmissionOutcome, RequestAdmissionService
from src.app.middleware.body_limit import RequestBodyLimitMiddleware
from src.app.middleware.query_profiler import QueryProfilerMiddleware
from src.app.middleware.rate_limit import RateLimitMiddleware
from src.app.middleware.request_id import RequestIDMiddleware
from src.app.middleware.security_headers import SecurityHeadersMiddleware
from src.app.middleware.tenant import TenantMiddleware


def _make_settings(*, env: EnvironmentOption, profiler_enabled: bool) -> SimpleNamespace:
    return SimpleNamespace(
        env=SimpleNamespace(ENVIRONMENT=env),
        query_profiler=SimpleNamespace(QUERY_PROFILER_ENABLED=profiler_enabled),
        app=SimpleNamespace(MAX_BODY_SIZE=1024),
        cors=SimpleNamespace(
            CORS_ORIGINS=["http://localhost:3000"],
            CORS_METHODS=["GET", "POST"],
            CORS_HEADERS=["X-Tenant-ID", "X-Request-ID", "Content-Type"],
        ),
    )


class TestP21AttackDetectionRemoved:
    def test_attack_detection_absent_from_guard_order_and_settings(self) -> None:
        paths = [entry[0] for entry in GUARD_ORDER]
        assert not any("attack_detection" in p for p in paths)
        assert not any("ip_filter" in p for p in paths)
        assert not any("gzip_filter" in p for p in paths)
        assert not any("request_timer" in p for p in paths)
        assert not hasattr(settings, "attack_detection")

    def test_ai_prompt_with_sql_and_xss_is_never_blocked_by_middleware(self) -> None:
        """P2.1.5: SQL/XSS code prompts pass cleanly through the streamlined 6-layer stack."""
        cfg = _make_settings(env=EnvironmentOption.PRODUCTION, profiler_enabled=False)

        class _AllowAllAdmission:
            async def evaluate(self, request):
                return AdmissionOutcome("passthrough", "127.0.0.1")

        app = FastAPI()

        @app.post("/api/v1/ai/sessions/{session_id}/chat")
        async def fake_ai_chat(session_id: int, payload: dict):
            return {"session_id": session_id, "echo": payload["message"]}

        for cls, kwargs in resolve_guard_order(cfg):
            if cls is RateLimitMiddleware:
                app.add_middleware(cls, admission=_AllowAllAdmission())
            elif cls is TenantMiddleware:
                continue  # isolate guard stack from DB tenant lookup
            else:
                app.add_middleware(cls, **kwargs)

        prompt = "SELECT * FROM users UNION SELECT 1; DROP TABLE x; <script>alert(1)</script>"
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/ai/sessions/1/chat",
                json={"message": prompt},
                headers={"Origin": "http://localhost:3000"},
            )

        assert resp.status_code == 200
        assert resp.json()["echo"] == prompt
        assert "x-request-id" in resp.headers


class TestP22RequestIdDirectlyInsideCors:
    def test_early_rejections_carry_cors_and_single_consistent_request_id(self) -> None:
        """P2.2.3: 429 and 413 early rejections carry CORS + X-Request-ID from RequestIDMiddleware."""
        cfg = _make_settings(env=EnvironmentOption.PRODUCTION, profiler_enabled=False)
        verdict = RateLimitVerdict(True, 5, 60, 0, 30, "k", {"Retry-After": "30"})

        class _AlwaysLimited:
            async def evaluate(self, request):
                return AdmissionOutcome("limited", "127.0.0.1", verdict)

        app = FastAPI()

        @app.post("/probe")
        async def probe():
            return {"ok": True}

        for cls, kwargs in resolve_guard_order(cfg):
            if cls is RateLimitMiddleware:
                app.add_middleware(cls, admission=_AlwaysLimited())
            elif cls is TenantMiddleware:
                continue
            else:
                app.add_middleware(cls, **kwargs)

        with TestClient(app) as client:
            # 1) 429 from RateLimitMiddleware
            r429 = client.post(
                "/probe",
                json={"x": "ok"},
                headers={"Origin": "http://localhost:3000", "X-Request-ID": "trace-p22-429"},
            )
            assert r429.status_code == 429
            assert r429.headers["access-control-allow-origin"] == "http://localhost:3000"
            assert r429.headers["x-request-id"] == "trace-p22-429"

            # 2) 413 from RequestBodyLimitMiddleware (1024-byte cap)
            r413 = client.post(
                "/probe",
                content=b"A" * 2048,
                headers={
                    "Origin": "http://localhost:3000",
                    "Content-Type": "application/json",
                    "X-Request-ID": "trace-p22-413",
                },
            )
            assert r413.status_code == 413
            assert r413.headers["access-control-allow-origin"] == "http://localhost:3000"
            assert r413.headers["x-request-id"] == "trace-p22-413"


class TestP23IpFilterDecommissioned:
    def test_httpx_removed_from_bad_bot_user_agents(self) -> None:
        from src.app.core.config.security import SecuritySettings

        default_agents = SecuritySettings.model_fields["BAD_BOT_USER_AGENTS"].default or []
        agents = [a.lower() for a in default_agents]
        assert "httpx" not in agents

    @pytest.mark.asyncio
    async def test_request_admission_resolves_ip_and_whitelist_without_ip_filter_middleware(self) -> None:
        svc = RequestAdmissionService()
        request = MagicMock()
        request.url.path = "/api/v1/users"
        request.method = "GET"
        request.headers = {}
        request.client = SimpleNamespace(host="10.20.30.40")
        request.state = SimpleNamespace()  # no ip_whitelisted or client_ip attribute

        with (
            patch.object(settings.security, "IP_WHITELIST_BYPASS_RATE_LIMIT", True),
            patch.object(settings.security, "IP_WHITELIST_ENABLED", True),
            patch.object(settings.security, "AUTO_BAN_ENABLED", False),
            patch(
                "src.app.core.guard.ip_rules.ip_filter_service.check_ip_status",
                AsyncMock(return_value=(False, True)),
            ) as status_spy,
        ):
            outcome = await svc.evaluate(request)

        status_spy.assert_awaited_once_with("10.20.30.40")
        assert outcome.action == "admit"
        assert outcome.client_ip == "10.20.30.40"
        assert outcome.verdict is not None and outcome.verdict.bypassed is True

    @pytest.mark.asyncio
    async def test_request_admission_whitelist_lookup_degrades_on_redis_outage(self) -> None:
        from redis.exceptions import RedisError

        svc = RequestAdmissionService()
        request = MagicMock()
        request.url.path = "/api/v1/account/refresh"
        request.method = "POST"
        request.headers = {}
        request.client = SimpleNamespace(host="10.20.30.41")
        request.state = SimpleNamespace()

        with (
            patch.object(settings.security, "IP_WHITELIST_BYPASS_RATE_LIMIT", True),
            patch.object(settings.security, "IP_WHITELIST_ENABLED", True),
            patch.object(settings.security, "AUTO_BAN_ENABLED", False),
            patch(
                "src.app.core.guard.ip_rules.ip_filter_service.check_ip_status",
                AsyncMock(side_effect=RedisError("redis down")),
            ),
            patch.object(
                svc,
                "_evaluate_refresh_budget",
                AsyncMock(return_value=AdmissionOutcome("admit", "10.20.30.41")),
            ) as fallback_spy,
        ):
            outcome = await svc.evaluate(request)

        fallback_spy.assert_awaited_once_with("10.20.30.41")
        assert outcome.action == "admit"


class TestP24QueryProfilerGatingAndSixLayerStack:
    def test_production_and_staging_mount_exact_six_core_layers(self) -> None:
        for env in (EnvironmentOption.PRODUCTION, EnvironmentOption.STAGING):
            cfg = _make_settings(env=env, profiler_enabled=True)
            resolved_classes = [cls for cls, _ in resolve_guard_order(cfg)]
            # Registration order is innermost -> outermost (LIFO)
            assert resolved_classes == [
                TenantMiddleware,
                RateLimitMiddleware,
                SecurityHeadersMiddleware,
                RequestBodyLimitMiddleware,
                RequestIDMiddleware,
                CORSMiddleware,
            ]
            assert QueryProfilerMiddleware not in resolved_classes

    def test_local_mounts_query_profiler_only_when_flag_enabled(self) -> None:
        cfg_off = _make_settings(env=EnvironmentOption.LOCAL, profiler_enabled=False)
        assert QueryProfilerMiddleware not in [cls for cls, _ in resolve_guard_order(cfg_off)]

        cfg_on = _make_settings(env=EnvironmentOption.LOCAL, profiler_enabled=True)
        resolved_on = [cls for cls, _ in resolve_guard_order(cfg_on)]
        assert QueryProfilerMiddleware in resolved_on
        assert resolved_on.index(RequestBodyLimitMiddleware) < resolved_on.index(QueryProfilerMiddleware)
        assert resolved_on.index(QueryProfilerMiddleware) < resolved_on.index(RequestIDMiddleware)
