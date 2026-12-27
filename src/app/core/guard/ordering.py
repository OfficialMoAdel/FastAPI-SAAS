"""Request-guard middleware ordering — the single wiring point (Phase 2).

Starlette executes middleware LIFO (last added runs first on request).
This table lists middleware innermost → outermost *registration* order,
i.e. the exact ``add_middleware`` call sequence. ``main.py`` iterates it;
``tests/unit/test_middleware_order.py`` pins the resulting execution
order. Reorder here — never by editing call sites.

Production execution order (6 core layers, outermost first on request):
  CORS → RequestID → BodyLimit → SecurityHeaders → RateLimit → Tenant

In LOCAL development with ``QUERY_PROFILER_ENABLED=True``,
``QueryProfilerMiddleware`` is conditionally mounted inside ``RequestID``
(zero runtime attachment in staging/production).

Edge proxy (Nginx / Cloudflare / Envoy) owns TLS, WAF, IP allow/deny,
bad-bot filtering, and GZip/Brotli compression.

Key constraints (do not break):
- CORS outermost (C4): every guard short-circuit (BodyLimit 413,
  RateLimit 429, Tenant 400/403) carries ``Access-Control-Allow-Origin``.
- RequestID directly inside CORS (P2.2): every guard rejection and log
  line shares one consistent ``X-Request-ID`` without per-guard wrappers.
- RateLimit before Tenant (P1-15): 429s skip the tenant lookup.
"""

from __future__ import annotations

from typing import Any


def _entry(cls_path: str, **kwargs: Any) -> tuple[str, dict[str, Any]]:
    return (cls_path, kwargs)


def _query_profiler_should_mount(settings: Any) -> bool:
    """P2.4.3: Mount QueryProfilerMiddleware ONLY in LOCAL with flag enabled."""
    if settings is None:
        return False
    env_val = getattr(getattr(settings, "env", None), "ENVIRONMENT", None)
    env_str = getattr(env_val, "value", env_val)
    if str(env_str).lower() != "local":
        return False
    return bool(getattr(getattr(settings, "query_profiler", None), "QUERY_PROFILER_ENABLED", False))


# Innermost → outermost registration (== add_middleware call order).
GUARD_ORDER: tuple[tuple[str, dict[str, Any]], ...] = (
    _entry("src.app.middleware.tenant:TenantMiddleware"),
    _entry("src.app.middleware.rate_limit:RateLimitMiddleware"),
    _entry("src.app.middleware.security_headers:SecurityHeadersMiddleware"),
    _entry("src.app.middleware.body_limit:RequestBodyLimitMiddleware"),
    _entry("src.app.middleware.query_profiler:QueryProfilerMiddleware"),
    # P2.2: RequestID sits immediately inside CORS so every guard short-circuit
    # (413, 429, 400, 403) carries X-Request-ID without duplicate wrappers.
    _entry("src.app.middleware.request_id:RequestIDMiddleware"),
    # C4: CORS is OUTERMOST (registered last ⇒ runs first) so guard
    # rejections stay readable cross-origin. Skipped when no origins are
    # configured (see resolve_guard_order).
    _entry("fastapi.middleware.cors:CORSMiddleware"),
)


def resolve_guard_order(settings: Any = None) -> list[tuple[Any, dict[str, Any]]]:
    """Import middleware classes and fill per-entry kwargs.

    Fills the body-limit size and the CORS policy from ``settings``; entries
    whose configuration disables them (CORS with no origins, QueryProfiler
    outside LOCAL or with QUERY_PROFILER_ENABLED=False) are omitted cleanly
    rather than registered as pass-through wrappers.
    """
    import importlib

    resolved: list[tuple[Any, dict[str, Any]]] = []
    for cls_path, kwargs in GUARD_ORDER:
        mod_name, cls_name = cls_path.split(":")
        if cls_name == "QueryProfilerMiddleware" and not _query_profiler_should_mount(settings):
            continue
        cls = getattr(importlib.import_module(mod_name), cls_name)
        kw = dict(kwargs)
        if cls_name == "RequestBodyLimitMiddleware" and settings is not None:
            kw.setdefault("max_body_size", settings.app.MAX_BODY_SIZE)
        elif cls_name == "CORSMiddleware":
            cors_kwargs = _cors_kwargs(settings)
            if cors_kwargs is None:
                continue
            kw.update(cors_kwargs)
        resolved.append((cls, kw))
    return resolved


def _cors_kwargs(settings: Any) -> dict[str, Any] | None:
    """Build CORSMiddleware kwargs from settings; None when disabled."""
    if settings is None:
        return None
    origins = settings.cors.CORS_ORIGINS
    if not origins:
        return None
    return {
        "allow_origins": origins,
        # Credentialed CORS with a "*" origin is rejected by browsers and
        # defeats the allowlist — mirrors the historical gate in setup.py.
        "allow_credentials": "*" not in origins,
        "allow_methods": settings.cors.CORS_METHODS,
        "allow_headers": settings.cors.CORS_HEADERS,
        "expose_headers": ["X-Request-ID", "Retry-After", "Idempotency-Key", "Idempotent-Replayed"],
    }


__all__ = ["GUARD_ORDER", "resolve_guard_order"]
