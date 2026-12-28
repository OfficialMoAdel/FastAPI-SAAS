# FastAPI SaaS Application Layer - Agent Guidance

## Package identity

Main FastAPI application layer providing the web interface, admin panel, middleware, and core application setup. Integrates all modules into a cohesive web application.

## Setup & run

```bash
uv run uvicorn src.app.main:app --reload
uv run uvicorn src.app.main:app --host 0.0.0.0 --port 8000
uv run python -c "from src.app.main import app; print('App loaded successfully')"
```

## Composition root pattern

Keep `main.py` thin — all wiring is delegated:

```python
from src.app.composition import create_application, lifespan_with_admin

app = create_application(
    router=get_router(),
    settings=settings,
    lifespan=lifespan_with_admin,
)
```

Do not add setup logic (routes, handlers, admin mount) directly to `main.py` — extend `src/app/composition.py` or a lifespan phase. `core/runtime.py` contains only the reusable phase mechanism.

## Admin interface configuration

Use the configurable admin panel with proper security. Admin settings live in the `settings.admin` namespace (`src/app/core/config/services.py`); initial superuser creds in `settings.first_user`. The admin DB session bypasses RLS with an audited `bypass_rls` reason. Admin mounting happens inside the lifespan, not at import time.

Do not hardcode admin credentials or security settings.

## Middleware pattern

Write native ASGI middleware (scope/receive/send) — not `BaseHTTPMiddleware`. The hot path is native ASGI; `BaseHTTPMiddleware.dispatch` pays an anyio task-group + memory-stream hop that double-buffers request bodies.

Registration order is owned by `src/app/core/guard/ordering.py::GUARD_ORDER` (pinned by `tests/unit/test_middleware_order.py`) — never add middleware by editing call sites:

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

## Schema organization

Keep schemas in their module — `src/app/modules/{module}/schemas.py`, inheriting base DTOs. Only cross-cutting schemas live at `src/app/schemas/` (currently `job.py`).

## Global exception handling

Rely on central error translation — services raise domain errors, HTTP happens in one place:

- Domain errors: `src/app/shared/exceptions.py` (all derive from `AppException`)
- HTTP translation table: `src/app/core/errors.py` (`EXCEPTION_HANDLERS` + `_make_table_handler`)
- Registered once in `src/app/composition.py::create_application` → `setup_exception_handlers(app)`

Do not register per-route `@app.exception_handler` blocks in `main.py` or raise raw `HTTPException` from services.

## Touch points / key files

- Composition root: `src/app/main.py` — `create_application()` and `lifespan_with_admin` from `src/app/composition.py`, LIFO middleware stack, `setup_custom_openapi`
- Graceful ASGI entrypoint: `src/app/server.py` — `GracefulUvicornServer` (lock-free `mark_draining()` on `SIGTERM`, optional `SHUTDOWN_DRAIN_DELAY_SECONDS` pre-exit window, duplicate `SIGTERM` enters bounded graceful exit while duplicate `SIGINT` forces immediate exit; shares `DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS` from `src/app/core/shutdown.py`)
- Application wiring: `src/app/composition.py` + `src/app/lifecycle.py` — web phase plan with strict LIFO teardown (`_mark_draining` → `_drain_background_tasks` → `_teardown_security_listeners` → `_stop_observability` [logs daemon-thread errors] → 4 outbound clients → `_dispose_engine` → Redis pools → `_teardown_logging`), non-blocking `backfill_ban_index` task scheduling via `create_safe_task`, and `mount_docs_routes` in `src/app/api/openapi.py`
- Worker composition root: `src/app/worker.py` — wires `WorkerContainer`, feature tasks, and `FeatureCollaborators` (including `close_webhook_http_client`)
- Runtime mechanism: `src/app/core/runtime.py` — reusable `StartupPhase` / `compose_phases`
- Infrastructure hooks: `src/app/core/setup.py` — Redis/table startup and teardown primitives
- Admin init: `src/app/admin/initialize.py` — CRUDAdmin configuration (mounted inside lifespan)
- Admin views: `src/app/admin/views.py` — admin panel view registration
- Middleware stack: `src/app/middleware/` → see `src/app/middleware/AGENTS.md`
- Job schemas: `src/app/schemas/job.py` — background job schemas (module schemas live in `modules/{m}/schemas.py`)
- Outbound adapters: `src/app/clients/{billing,notifications,storage}/` — vendor SDK adapters; services never import vendor SDKs directly
- Domain exceptions: `src/app/shared/exceptions.py` — `AppException` hierarchy
- App-level events: `src/app/events.py` — event bus initialization
- Models base: `src/app/models/__init__.py` — Alembic model discovery registry

## JIT index hints

```bash
rg -n "FastAPI\(|app\.add_middleware\|app\.include_router" src/app/main.py
rg -n "CRUDAdmin\|create_admin_interface" src/app/admin/
rg -n "class.*Middleware" src/app/middleware/
rg -n "include_router\|mount\(" src/app/main.py
rg -n "add_middleware" src/app/main.py
rg -n "CRUD_ADMIN_" src/app/core/config/
```

## Pre-PR checks

```bash
uv run python -c "from src.app.main import app; print('App loaded successfully')"
uv run pytest tests/unit/admin/ -v
uv run pytest tests/unit/middleware/ -v
uv run mypy src/app/
uv run ruff check src/app/
```
