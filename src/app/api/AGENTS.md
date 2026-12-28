# FastAPI SaaS API Layer - Agent Guidance

## Package Identity

API versioning, dependency injection seams, OpenAPI customization, and route aggregation. Routers live in feature modules; this package aggregates them and provides shared FastAPI dependencies.

## Structure

```
src/app/api/
├── __init__.py        # get_router() — wires v1 router into the app
├── deps/              # Shared dependency injection seams
│   ├── auth.py            # get_current_user, get_current_superuser, optional auth
│   ├── core.py            # DB session, pagination, common deps
│   ├── idempotency.py     # idempotent_guard, IdempotencyGuard (opt-in POST replay)
│   ├── request_context.py # RequestContext adapter; re-exports core ownership policy
│   └── tenant.py          # Tenant-scoping dependencies
├── monitoring.py      # API monitoring endpoints
├── openapi.py         # setup_custom_openapi(app), mount_docs_routes() — OpenAPI & staging docs cookie auth
└── v1/
    ├── __init__.py    # v1 router: aggregates ALL module routers under /v1
    └── admin/         # Superuser-protected admin endpoints
        ├── circuit_breakers.py
        └── jobs.py
```

## Patterns & Conventions

### Route Registration
✅ DO: Register new module routers in `src/app/api/v1/__init__.py` (one import + one `include_router`)
```python
# src/app/api/v1/__init__.py
from src.app.modules.posts.router import router as posts_router
router.include_router(posts_router)
```
❌ DON'T: Create endpoint files under `v1/` — there are none today (only `admin/`); endpoints belong in `src/app/modules/{module}/router.py`.

### Dependencies
✅ DO: Import deps from the package facade, not internals
```python
from src.app.api.deps import get_current_superuser, get_current_user
```
✅ DO: Use `Annotated` for clean dependency injection
```python
@router.get("/me")
async def get_me(current_user: Annotated[UserRead, Depends(get_current_user)]) -> UserRead:
    return current_user
```
❌ DON'T: Re-implement auth/tenant resolution inside a module router — the seams live in `deps/`.

### Thin Router Pattern
✅ DO: Keep routers thin — delegate all logic to the module service
```python
@router.post("/", response_model=PostRead)
async def create_post(
    post: PostCreate,
    request_context: Annotated[RequestContext, Depends(get_request_context)],
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> PostRead:
    return await PostService(db).create(post=post, ctx=request_context)
```

### Response Models
✅ DO: Always specify `response_model` for automatic serialization.
❌ DON'T: Return raw dicts from endpoints.

## Touch Points / Key Files

- Router aggregation: `src/app/api/v1/__init__.py` (prefix `/v1`; admin routers protected with `Depends(get_current_superuser)`)
- App-level wiring: `src/app/api/__init__.py::get_router`
- OpenAPI schema & docs routes: `src/app/api/openapi.py::setup_custom_openapi` (wired once in `main.py`) and `src/app/api/openapi.py::mount_docs_routes` (called from `src/app/composition.py::create_application`). Escapes Swagger/ReDoc `<title>` and inline ReDoc asset URLs; in `STAGING`, gates `/docs`, `/redoc`, and `/openapi.json` via `_require_staging_docs_superuser` (honoring `app.dependency_overrides[get_current_superuser]` and accepting either `Authorization: Bearer <jwt>` or the short-lived `__Host-docs_access_token` `HttpOnly; Secure; SameSite=Strict` cookie minted/cleared by staging-only `POST /docs/auth` and `POST /docs/logout` returning `DocsSessionResponse`)
- Monitoring readiness alias: `src/app/api/monitoring.py::readiness_probe` (`GET /api/health/ready`) short-circuits with `503` + `Retry-After: 5` (`status="not_ready"`, `reason="draining"`, `"checks"` preserved) when `src/app/core/shutdown.py::is_draining()` is True
- Deps: `src/app/api/deps/auth.py`, `core.py`, `idempotency.py`, `request_context.py`, `tenant.py` (re-exported via `src/app/api/deps/__init__.py`)
- Ownership policy: `src/app/core/security/ownership.py` (API context only adapts it)
- Admin endpoints: `src/app/api/v1/admin/circuit_breakers.py`, `src/app/api/v1/admin/jobs.py` (`get_dlq_items` caps `limit <= MAX_PER_PAGE` and `offset <= MAX_OFFSET`; all GET routes under `src/app/api/` are checked by the AST pagination guard in `tests/unit/core/test_pagination_domain_error.py`)

## JIT Index Hints

```bash
# Find all router definitions
rg -n "router = APIRouter" src/app/modules/

# Find endpoint decorators
rg -n "@router\.(get|post|put|delete)" src/app/modules/

# Find dependency functions
rg -n "^async def get_" src/app/api/deps/

# Verify route registration
uv run python -c "from src.app.main import app; print([r.path for r in app.routes])"
```

## Common Gotchas

- **Prefixes:** The `/v1` prefix is applied once in `v1/__init__.py`. Module routers define routes relative to their own prefix — never double-prefix.
- **Admin protection:** Everything under `v1/admin/` requires superuser via `dependencies=[Depends(get_current_superuser)]` — keep it that way.
- **Single OpenAPI hook:** Customize schemas in `api/openapi.py`, not by patching `app.openapi` elsewhere.
- **IdempotencyGuard (`deps/idempotency.py`):** Caches response models (via memoized `TypeAdapter`), 2xx `JSONResponse`, and bodyless 2xx/`204 Response` objects using out-of-band `has_response_body` and `response_media_type` columns on `IdempotencyKey` (preventing collisions with literal JSON payloads while keeping legacy pre-migration sentinel fallback when `has_response_body is None`), exposes `manages_commit(override_key=...)` as the single Pattern A commit-deferral gate, rejects uncacheable 2xx `StreamingResponse`/`FileResponse`/non-JSON responses with `TypeError` so Pattern A transactions roll back cleanly, and uses `Exception`-only best-effort cleanup so `asyncio.CancelledError` propagates while cleanup errors never mask in-flight domain exceptions.
- **The bearer path consumes the RAW auth payload.** `_load_and_validate_user` calls `UserDirectory.auth_info_dict()` and hands the dict to `_create_auth_context`, which builds `AuthenticatedUser(**user)`. That model is the ONE validator on this path: the old `UserAuthInfo.model_validate` → `model_dump()` round trip validated the same bytes twice and is gone (ADR-0026 still forbids `model_construct` here — validate once, not zero times). Liveness, `is_deleted` and `token_version` are checked on the raw dict in the same function, and a repo-wide `UserDirectory.auth_info` mock no longer intercepts this path — mock `auth_info_dict` returning a plain dict.

## Pre-PR Checks

```bash
uv run mypy src/app/api/ && uv run ruff check src/app/api/ && uv run pytest tests/contract/ -v
```
