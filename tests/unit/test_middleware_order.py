"""R1-16 / Phase 2 guard: middleware registration order is a security contract.

Starlette executes middleware in LIFO order (last added runs first on the
request path). The stack in ``core/guard/ordering.py`` is added in this order
(innermost -> outermost):

    Tenant, RateLimit, SecurityHeaders, RequestBodyLimit,
    [QueryProfiler when LOCAL + enabled], RequestID, CORS

``add_middleware`` inserts at position 0, so ``app.user_middleware`` is in
REQUEST EXECUTION order (outermost first):

    CORS -> RequestID -> [QueryProfiler] -> BodyLimit -> SecurityHeaders
    -> RateLimit -> Tenant

(CORS is outermost so guard short-circuits — BodyLimit 413, RateLimit 429,
Tenant 400/403 — still carry Access-Control-Allow-Origin, and RequestID sits
immediately inside CORS so every rejection carries X-Request-ID.)
"""

import pytest


class TestMiddlewareOrder:
    def test_middleware_execution_order(self):
        """user_middleware (request execution order) matches the 6-layer Phase 2 contract."""
        from fastapi.middleware.cors import CORSMiddleware

        from src.app.core.config import settings
        from src.app.core.guard.ordering import _query_profiler_should_mount
        from src.app.main import app
        from src.app.middleware.body_limit import RequestBodyLimitMiddleware
        from src.app.middleware.query_profiler import QueryProfilerMiddleware
        from src.app.middleware.rate_limit import RateLimitMiddleware
        from src.app.middleware.request_id import RequestIDMiddleware
        from src.app.middleware.security_headers import SecurityHeadersMiddleware
        from src.app.middleware.tenant import TenantMiddleware

        # app.user_middleware is in request execution order (outermost first):
        # add_middleware inserts at index 0.
        registered = [m.cls for m in app.user_middleware]

        expected = [
            CORSMiddleware,  # outermost — wraps every guard short-circuit (C4)
            RequestIDMiddleware,  # directly inside CORS — tags every reject (P2.2)
            RequestBodyLimitMiddleware,
            SecurityHeadersMiddleware,
            RateLimitMiddleware,
            TenantMiddleware,
        ]
        if _query_profiler_should_mount(settings):
            expected.insert(2, QueryProfilerMiddleware)

        assert registered == expected, (
            "Middleware order changed. This reorders the request execution "
            "stack and can break rate-limit/tenant trust boundaries. If "
            "intentional, update main.py's ordering comment AND this test "
            "together.\n"
            f"Got:      {[c.__name__ for c in registered]}\n"
            f"Expected: {[c.__name__ for c in expected]}"
        )

    def test_request_id_runs_before_rate_limit_on_request(self):
        """P2.2: RequestID executes directly inside CORS, before RateLimit/Tenant."""
        from fastapi.middleware.cors import CORSMiddleware

        from src.app.main import app
        from src.app.middleware.rate_limit import RateLimitMiddleware
        from src.app.middleware.request_id import RequestIDMiddleware

        registered = [m.cls for m in app.user_middleware]
        assert registered.index(CORSMiddleware) < registered.index(RequestIDMiddleware)
        assert registered.index(RequestIDMiddleware) < registered.index(RateLimitMiddleware)

    def test_rate_limit_runs_before_tenant_on_request(self):
        """P1-15: RateLimit executes before TenantMiddleware on the request path.

        A 429 must reject before the tenant lookup (L1+L2+DB) runs. Safe
        because the middleware resolves tenant_id from JWT claims /
        request.state and never reads the tenant ContextVar; dep-layer
        ``is_rate_limited`` still sees the context since TenantMiddleware
        runs before the handler regardless.
        """
        from src.app.main import app
        from src.app.middleware.rate_limit import RateLimitMiddleware
        from src.app.middleware.tenant import TenantMiddleware

        registered = [m.cls for m in app.user_middleware]
        assert registered.index(RateLimitMiddleware) < registered.index(TenantMiddleware), (
            "RateLimit must execute before TenantMiddleware on the request "
            "path so 429s skip the tenant lookup (P1-15)."
        )

    def test_cors_headers_present_on_guard_rejection(self):
        """C4 regression: a guard short-circuit (429 here) still carries CORS
        headers, so cross-origin clients can read the real status instead of
        an opaque network error."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from src.app.core.guard import resolve_guard_order
        from src.app.core.security.rate_policy import RateLimitVerdict
        from src.app.core.security.request_admission import AdmissionOutcome
        from src.app.middleware.rate_limit import RateLimitMiddleware

        verdict = RateLimitVerdict(True, 7, 60, 0, 30, "k", {"Retry-After": "30"})

        class _Limited:
            async def evaluate(self, request):
                return AdmissionOutcome("limited", "127.0.0.1", verdict)

        class _Settings:
            class app:  # noqa: N801
                MAX_BODY_SIZE = 1024

            class cors:  # noqa: N801
                CORS_ORIGINS = ["https://app.example.com"]
                CORS_METHODS = ["GET"]
                CORS_HEADERS = ["X-Tenant-ID"]

        app = FastAPI()
        for cls, kwargs in resolve_guard_order(_Settings):
            if cls is RateLimitMiddleware:
                app.add_middleware(cls, admission=_Limited())
            else:
                app.add_middleware(cls, **kwargs)

        with TestClient(app) as client:
            response = client.get("/", headers={"Origin": "https://app.example.com"})

        assert response.status_code == 429
        assert response.headers["access-control-allow-origin"] == "https://app.example.com"

    def test_cors_allows_and_exposes_idempotency_headers(self, monkeypatch: pytest.MonkeyPatch):
        """CORSSettings default allows Idempotency-Key and _cors_kwargs exposes idempotency response headers."""
        from types import SimpleNamespace

        from src.app.core.config.environment import CORSSettings
        from src.app.core.guard.ordering import _cors_kwargs

        monkeypatch.delenv("CORS_HEADERS", raising=False)
        default_cors = CORSSettings(_env_file=None)
        assert "Idempotency-Key" in default_cors.CORS_HEADERS
        cors_kwargs = _cors_kwargs(SimpleNamespace(cors=default_cors))
        assert cors_kwargs is not None
        assert "Idempotency-Key" in cors_kwargs["allow_headers"]
        assert cors_kwargs["expose_headers"] == [
            "X-Request-ID",
            "Retry-After",
            "Idempotency-Key",
            "Idempotent-Replayed",
        ]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
