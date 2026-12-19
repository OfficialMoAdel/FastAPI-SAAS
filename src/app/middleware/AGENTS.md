# Middleware Layer - Agent Guidance

## Package identity

Starlette middleware stack for tenant isolation, rate limiting, security hardening, and request observability. All middleware is registered by iterating `core/guard/ordering.py::GUARD_ORDER` in `src/app/main.py` — nowhere else.

## Module structure

```
src/app/middleware/
├── __init__.py            # Exports all middleware
├── body_limit.py          # RequestBodyLimitMiddleware (MAX_BODY_SIZE)
├── query_profiler.py      # Dev-mode DB query profiling (mounted only in LOCAL when enabled)
├── rate_limit.py          # GCRA user/tier-based rate limiting + auto-ban
├── request_id.py          # X-Request-ID propagation (directly inside CORS)
├── security_headers.py    # Defense-in-depth security response headers
└── tenant.py              # Tenant context extraction (header → validation → RLS)
```

## Setup & run

```bash
uv run pytest tests/unit/middleware/ -v
```

## Patterns & conventions

Write native ASGI middleware (scope/receive/send) — not `BaseHTTPMiddleware`. The hot path is native ASGI; `BaseHTTPMiddleware.dispatch` pays an anyio task-group + memory-stream hop that double-buffers request bodies.

```python
from starlette.types import ASGIApp, Receive, Scope, Send

class MyMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # ... guard logic; reject via core.errors.middleware_error_response ...
        await self.app(scope, receive, send)
```

Registration order is owned by `src/app/core/guard/ordering.py::GUARD_ORDER` (pinned by `tests/unit/test_middleware_order.py`) — never add middleware by editing call sites:

```
Production request flow (6 layers):
  CORS → RequestID → BodyLimit → SecurityHeaders → RateLimit → Tenant → Handler
(In LOCAL with QUERY_PROFILER_ENABLED=True, QueryProfiler mounts between RequestID and BodyLimit.)
```

Key decisions:
- **CORS** outermost (last entry in `core/guard/ordering.py`) so every guard short-circuit carries `Access-Control-Allow-Origin`
- **RequestID** directly inside CORS so every early rejection (`413`, `429`, `400`, `403`) shares a single consistent `X-Request-ID`
- **BodyLimit** + **SecurityHeaders** kept as zero-I/O defense-in-depth layers for standalone and proxied deployments
- **RateLimit** runs before Tenant so cheap 429s skip tenant resolution (P1-15)
- **WAF / IP Filtering / Bad-Bot / GZip** are offloaded to the Edge Proxy (see `docs/EDGE_PROXY_ARCHITECTURE.md`)

Always clear tenant context in `finally` blocks to prevent cross-request leakage:

```python
from src.app.core.tenancy.context import clear_tenant_context

finally:
    clear_tenant_context()
```

Use the central exempt-path helper:

```python
from src.app.core.middleware_exempt import is_path_exempt
```

## Touch points / key files

- Rate limit: `rate_limit.py` — GCRA (Redis), per-user/tier limits + auto-ban; health/auth paths exempt
- Query profiler: `query_profiler.py` — `QUERY_PROFILER_ENABLED`, `QUERY_PROFILER_SLOW_THRESHOLD_MS` (mounted only in `LOCAL` when enabled)
- Tenant: `tenant.py` — header validation → tenant context → RLS session variables
- Exempt paths: `src/app/core/middleware_exempt.py`
- Edge proxy offloading guide: `docs/EDGE_PROXY_ARCHITECTURE.md`

## Common gotchas

- **Order matters**: registration order = reverse execution order
- **Tenant context**: clear in `finally` blocks
- **CORS**: configured from `settings.cors` in `core/guard/ordering.py::_cors_kwargs` (skipped when `CORS_ORIGINS` is empty), not in `create_application`
- **Rate limiting**: applied per-user/tier via Redis GCRA
- **CORS preflight**: OPTIONS requests bypass most middleware

## Pre-PR checks

```bash
uv run pytest tests/unit/middleware/ -v && uv run ruff check src/app/middleware/ && uv run mypy src/app/middleware/
```
