# FastAPI SaaS Core Infrastructure - Agent Guidance

## Package identity

Shared infrastructure layer: grouped settings, async database, security services, cache, event bus, resilience, tenancy, RBAC, background worker, and observability. Everything here is framework-adjacent and reusable by all modules.

## Structure

```
src/app/core/
├── setup.py            # Reusable infrastructure startup/teardown hooks
├── runtime.py          # StartupPhase / compose_phases lifecycle mechanism
├── config/             # Grouped Pydantic Settings namespaces
│   ├── __init__.py         # Exports `settings`, `Settings`, `EnvironmentOption`
│   ├── app.py, auth.py, cache.py, crypt.py, database.py, environment.py,
│   ├── integrations.py, performance.py, security.py, services.py
├── db/                 # Engine, sessions, RLS, token blacklist DB  → db/AGENTS.md
├── security/           # JWT, passwords, blacklist cache, ban, encryption → security/AGENTS.md
├── cache/              # Redis cache client, deps, invalidation channel, warmer
├── events/             # Internal event bus, public registration seam, DLQ
├── exceptions/         # cache_exceptions.py (CacheException tree, still live)
├── idempotency/        # HTTP Idempotency-Key ORM model, canonical hashing, atomic store
├── monitoring/         # Metrics collection
├── observability/      # structlog config, log sanitizer
├── rbac/               # Permission checking (requires_permission)
├── resilience/         # Circuit breakers (db_circuit_guard), retry policies
├── tenancy/            # Tenant context (contextvars) helpers
├── utils/              # cache (client slots), queue, pure utilities
├── worker/             # ARQ worker: main.py, functions.py, rls_context.py, settings.py
├── env_validator.py    # EnvironmentValidator (refuses bad prod env)
├── errors.py           # EXCEPTION_HANDLERS table + setup_exception_handlers(app)
├── health.py           # Health check helpers
├── job_monitoring.py   # Background job status/health tracking
├── json_utils.py       # ORJSON helpers
├── logger.py           # get_logger / setup_logging (structlog + sanitizer)
├── middleware_exempt.py# is_path_exempt — single source of exempt paths
├── pagination.py       # FastAPI offset/cursor pagination deps, PaginationParams, CursorPaginationParams, validate_offset_limit (re-exports pagination_keyset)
├── pagination_keyset.py# FastAPI-free keyset cursor encode/decode, row-value tuple_() seek, paginate_keyset, build_keyset_response
├── redis_provider.py   # THE Redis seam: get_redis / get_redis_pool / get_queue_pool / close_redis_pool
├── shutdown.py         # Lock-free POSIX-signal-safe draining state & shared shutdown budget constants
└── schemas.py          # Shared core schemas
```

The app-level event bus entry point is `src/app/events.py` (initializes `core/events`).

## Setup & run

```bash
uv run pytest tests/unit/core/ -v
uv run mypy src/app/core/
```

## Configuration — grouped namespaces

Access settings through the namespace that owns it:

```python
from src.app.core.config import settings

settings.app.APP_NAME
settings.env.ENVIRONMENT
settings.cors.CORS_ORIGINS
```

Do not hardcode configuration values or add new flat fields — add a field to the matching namespace file in `core/config/`.

## Redis — the one seam

Acquire the Redis client through the provider or DI:

```python
from src.app.core.redis_provider import get_redis            # call-time
redis: Annotated[Redis, Depends(async_get_redis)]            # router (from core.utils.cache)
```

Do not construct `redis.Redis(...)` directly in services or read module-level globals. Cache clients use `get_redis_pool()` (`decode_responses=True` against `REDIS_CACHE_URL`); ARQ queue clients use `get_queue_pool()` (`decode_responses=False` against `REDIS_QUEUE_URL`). Shutdown hooks (`redis_provider.shutdown()` and `setup.close_redis_cache_pool()`) disconnect both pools explicitly.

## Event bus — priority, degradation, payload contracts

Publish through the bus and treat the payload as read-only:

```python
from src.app.core.events import EventPriority, event_bus

await event_bus.publish("user.created", {"user_id": str(user.id)}, priority=EventPriority.NORMAL)
```

- `CRITICAL` runs handlers inline in the publishing task; `NORMAL`/`LOW` enqueue to ARQ. Nothing publishes `CRITICAL` today — the inline path is the ARQ-degradation path.
- When ARQ is unavailable, the bus runs handlers inline, bounded by the concurrency semaphore and `settings.events.EVENT_HANDLER_TIMEOUT_SECONDS`; a failing handler is DLQ-routed, never dropped.
- Every handler of one publish receives the SAME dict and MUST NOT mutate it.
- `NORMAL` → `arq:queue`; `LOW` → `arq:queue_low_priority`, consumed by the second worker (`core/worker/settings.py::LowPriorityWorkerSettings`).
- Use `settings.events.*`, not the flat `settings.EVENT_BUS_*` form — the flat form resolves only through config-layer delegation and static analysers cannot see it.

### Transactional outbox & notification seam

- Critical domain mutation events (`user.*`, `api_key.*`, `tenant.*`, `billing.*`) must be staged via `enqueue_outbox_event` (`src/app/core/events/outbox.py`) inside the owning database transaction before `commit()`. Direct `event_bus.publish` / `publish_strict` calls for those prefixes fail `scripts/checks/cross_module_seams.py` (`non-transactional-domain-event`) unless explicitly allowlisted in `DIRECT_BUS_EVENT_ALLOWLIST` (e.g., high-frequency auth events).
- `core/events/notifications.py::request_notification` stages an ACID `OutboxEvent` when `db` is supplied; omitting `db` logs `notification_dispatched_without_outbox` and falls back to `event_bus.publish` for legacy compatibility only.
- Terminal retention and backlog visibility live in `src/app/core/events/outbox.py`: `get_outbox_health_snapshot` computes aggregate `pending`, `stale_pending`, `dead_lettered`, and oldest pending age in one query; `purge_published_outbox_events` (7d default) and `purge_dead_lettered_outbox_events` (30d default) purge in bounded batches; `core/worker/functions.py::cleanup_published_outbox_events_task` runs both daily and warns with `outbox_backlog_detected` when dead-lettered or stale pending rows exist.

## Error handling — central translation

Domain exceptions derive from `AppException` (`src/app/shared/exceptions.py`). `core/errors.py` builds the `EXCEPTION_HANDLERS` table and is registered by `src/app/composition.py::create_application`. Services stay HTTP-free; routers don't catch anything.

Do not raise raw `HTTPException(409, …)` from a service or re-create `_base/exceptions` (deleted). There is no HTTP-shaped exception tree: every error is a `shared/exceptions` domain error translated by `core/errors.py`. A 409 is `DuplicateError`; a 404 is `ModelNotFoundError`. `core/exceptions/cache_exceptions.py` survives for the Redis `CacheException` tree, a separate concern.

## Resilience

Wrap DB operations with the circuit guard:

```python
from src.app.core.resilience import db_circuit_guard

async with db_circuit_guard():
    result = await db.execute(stmt)
```

- Fail fast: raises HTTPException(503) when the circuit is OPEN.
- Infra-only tripping: only infrastructure errors count toward the threshold. Business-logic errors never trip the circuit.
- HALF_OPEN probing allows one test request per recovery window.

The probe slot is a lease, never left claimed. `try_acquire_probe()` returns an int lease token (or None); `release_probe(token)` / `record_success(probe_token)` / `record_failure(error, probe_token)` / `clear_probe_async(probe_token)` release only when the token is still current. A call admitted while CLOSED owns no lease and passes None. Gate on `allow_single_flight()` / `probe_gate()`, not on `is_closed` (True during virtual HALF_OPEN). A caller that must distinguish "I own the HALF_OPEN probe" uses `allow_single_flight_with_claim()` or `probe_gate_with_claim()`, then passes the returned token to `record_*`/`release_probe`; token-less record calls from a straggler admitted before the transition are ignored. Pinned by `tests/unit/core/resilience/test_probe_ownership.py` and `test_probe_lease.py`.

## Cache warming

`warmer.warm_all(session)` / `warm_specific(name, session)` run on a session the CALLER owns. Each warmer is wrapped in a SAVEPOINT, so one failed warmer unwinds only its own statements. `CacheWarmingResult.duration_ms` records wall-clock elapsed time. Pinned by `tests/unit/core/test_cache_warmer_isolation.py`.

## Cache & distributed locks

The cache fails open: `get` reads as a miss, `set`/`delete`/`exists` degrade quietly. A Redis outage must never turn a succeeded business operation into a 500.

The one exception is the claim (`set_nx`): "the key was taken" and "the claim could not be made" are different answers. A distributed lock carries an ownership token and is released with an ownership check (`cache_client.release_lock_if_owned`). A blind `delete` lets a slow holder whose lock expired delete a different worker's lock — there is no blind-delete fallback.

Batch reads are `get_json_many` (one MGET). Batch claims are `set_nx_many` and do NOT fail open — a backend error propagates.

## Tenancy & RLS

Tenant context lives in contextvars (`core/tenancy/context.py` — bind with `bound_tenant`/`bind_tenant`, release with `unbind_tenant`); Postgres RLS scoping via `core/db/rls.py` (`set_rls_context`, `rls_context`, `bypass_rls`). Background jobs use `core/worker/rls_context.py`.

Resolution (`core/tenancy/resolver.py`): slug → L1 in-process cache → L2 Redis → L3 DB, under a per-slug stampede lock. A corrupt L1 entry is dropped at detection and falls through to L2/L3. Fail-closed accessors (`require_active_tenant`, `RequestContext.require_tenant`) raise `TenantContextError` for a missing or inactive tenant.

RLS GUCs on a pooled connection: every mutation inside `core/db/rls.py` marks the connection dirty before mutating. Code outside that module changing GUCs with raw SQL must call `mark_rls_dirty(connection)`.

Model columns: there is no tenant mixin — a declarative mixin cannot add a column to a `MappedAsDataclass` model. Tenant-scoped models declare their `tenant_id` column directly.

## Touch points

- Composition roots: `main.py` + `src/app/composition.py`; `core/setup.py` for reusable hooks; `core/runtime.py` for phases
- Error translation: `core/errors.py::setup_exception_handlers`
- Redis: `core/redis_provider.py`
- Logger: `core/logger.py::get_logger` + `core/observability/log_sanitizer.py`
- Exempt paths: `core/middleware_exempt.py::is_path_exempt`
- Pagination: `src/app/core/pagination.py` (`PaginationParams`, `get_pagination_params`, `@lru_cache` `pagination_dependency`, `CursorPaginationParams`, `cursor_pagination_dependency`, `validate_offset_limit`, `MAX_OFFSET = 100_000`, `MAX_PER_PAGE`) + FastAPI-free `src/app/core/pagination_keyset.py` (row-value `tuple_()` seek, strict URL-safe base64 + `MAX_CURSOR_LENGTH = 256` + signed `int64`/`UUID` coercion, re-exported via `src/app/core/pagination.py`; typed offset pagination is the v1 default for page-jump UIs with sibling `/keyset` routes for high-volume append-only streams; `src/app/core/config/app.py::AppSettings` clamps an unset implicit `PAGINATION_DEFAULT_PER_PAGE` when only `PAGINATION_MAX_PER_PAGE` is lowered below 20 while rejecting explicit conflicting bounds; router compliance enforced by `tests/unit/core/test_pagination_domain_error.py`)
- HTTP idempotency: `core/idempotency/` (`models.py` with out-of-band `has_response_body`/`response_media_type` columns, `hashing.py`, `store.py`) + `settings.idempotency` (`core/config/services.py::IdempotencySettings`, enforcing `LOCK_TIMEOUT <= min(DEFAULT_TTL, SECRET_TTL)` and `SECRET_TTL <= DEFAULT_TTL`; `normalize_route_path` deterministically compacts paths over 255 chars to `prefix[:190]#<sha256>`); CORS exposes `Retry-After` alongside `Idempotency-Key` and `Idempotent-Replayed` (`core/guard/ordering.py`)
- Transactional outbox: `core/events/outbox.py` (`enqueue_outbox_event`, `drain_outbox_batch`, `get_outbox_health_snapshot`, `purge_published_outbox_events`, `purge_dead_lettered_outbox_events`) + `core/events/notifications.py::request_notification`
- Worker: `core/worker/main.py` + `functions.py` (`drain_outbox_events_task` 10s cron, `cleanup_published_outbox_events_task` daily terminal purge + backlog check, `cleanup_expired_idempotency_keys_task` daily cron); `WorkerSettings` and `LowPriorityWorkerSettings` mirror `job_completion_wait = settings.arq.ARQ_JOB_COMPLETION_WAIT` (`core/config/integrations.py`) so `SIGTERM` drains in-flight jobs before `shutdown()` runs reverse-order teardown (`drain_background_tasks` → `close_webhook_http_client` → container/`SessionManager.reset_redis_client()`/event-bus reset → `core/db/database.py::dispose_engines` → Redis disconnect → `shutdown_logging`)
- Graceful shutdown state & budgets: `src/app/core/shutdown.py` (`is_draining`, `mark_draining`, `get_shutdown_event`, `reset_draining`, plus shared `DEFAULT_CONTAINER_STOP_GRACE_SECONDS`, `DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS`, and `DEFAULT_SHUTDOWN_HEADROOM_SECONDS` referenced by `src/app/server.py` and `src/app/core/env_validator.py`) — strictly lock-free for raw POSIX signal frames; `core/security/password.py::shutdown_bcrypt_executor_bounded` bounds bcrypt teardown on shutdown

## Common gotchas

- Strict typing: `core.*` runs with `disallow_untyped_defs = true` — type every function
- `ENCRYPTION_KEY` must be a Fernet key; settings LOAD enforces it. Generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Do not re-add a KDF fallback deriving the key from `SECRET_KEY`
- `AuthenticatedUser.tenant_id` is normalized, not trusted — a before-validator parses UUID-shaped values
- Sessions: always via DI (`async_get_db`); never construct sessions in routes
- Async only: no blocking I/O
- UTC: `datetime.now(UTC)`, never `datetime.utcnow()`
- RLS bypass requires an explicit reason and is audited
- `create_all` gate: outside `local`, startup `create_all` requires `settings.app.CREATE_TABLES_ON_STARTUP=true`

## Pre-PR checks

```bash
uv run mypy src/app/core/ && uv run ruff check src/app/core/ && uv run pytest tests/unit/core/ -v
```
