# Middleware Layer - Agent Guidance

## Package identity

Starlette middleware stack for tenant isolation, rate limiting, security hardening, and request observability. All middleware is registered by iterating `core/guard/ordering.py::GUARD_ORDER` in `src/app/main.py` — nowhere else.

## Module structure

```
src/app/middleware/
├── __init__.py            # Exports all middleware
├── attack_detection.py    # SQLi/XSS/path-traversal detection (log/block/ban modes)
├── body_limit.py          # RequestBodyLimitMiddleware (MAX_BODY_SIZE)
├── gzip_filter.py         # GZip with content-type filter (exempts SSE/binary)
├── ip_filter.py           # IP whitelist/blacklist (Redis-backed, exact-key matching)
├── query_profiler.py      # Dev-mode DB query profiling (disabled in production)
├── rate_limit.py          # GCRA user/tier-based rate limiting
├── request_id.py          # X-Request-ID propagation (innermost)
├── security_headers.py    # XSS-prevention headers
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
Request flow:
  CORS → RequestTimer → GZip → QueryProfiler → IPFilter → BodyLimit
    → SecurityHeaders → RateLimit → Tenant → AttackDetection → RequestID → Handler
```

Key decisions:
- **RequestID**: first added = innermost, closest to handler for accurate tracing
- **RateLimit** runs before Tenant so a cheap 429 never pays the tenant lookup, and before AttackDetection's expensive body scan so 429s reject first
- **AttackDetection** runs after BodyLimit, so oversized payloads are rejected by 413 before the scan buffers them
- **IPFilter** runs early and sets `ip_whitelisted` state consumed by RateLimit
- **GZip** compresses all responses including errors
- **CORS** outermost (last entry in `core/guard/ordering.py`) so guard short-circuits still carry `Access-Control-Allow-Origin`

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

- Attack detection: `attack_detection.py` — config `ATTACK_DETECTION_ENABLED`, `ATTACK_DETECTION_MODE` (log/block/ban), `ATTACK_DETECTION_LOG_FULL_REQUEST`
- IP filter: `ip_filter.py` — Redis-backed, exact-key IP trust list + blocklist (no CIDR ranges); fail-closed on Redis outage → 503
- Rate limit: `rate_limit.py` — GCRA (Redis), per-user/tier limits; health/auth paths exempt
- Query profiler: `query_profiler.py` — `QUERY_PROFILER_ENABLED`, `QUERY_PROFILER_SLOW_THRESHOLD_MS`
- Tenant: `tenant.py` — header validation → tenant context → RLS session variables
- Exempt paths: `src/app/core/middleware_exempt.py`

## Body-scan method gate

`attack_detection.py` scans path, query string, and security-relevant headers for every method, and the body only for `POST`/`PUT`/`PATCH` (`_BODY_METHODS`). A bodyless GET still has its path, query string, and headers scanned. The predicate on `logger.is_enabled_for(logging.DEBUG)` is real — it is `False` at INFO and `True` at DEBUG with a `LevelAwareBoundLogger`.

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
