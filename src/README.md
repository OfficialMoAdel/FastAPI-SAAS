# src Blueprint

## System Overview
`src/` is the code-bearing root of the FastAPI SaaS Boilerplate: a modular monolith
(`src.app`) with async FastAPI, SQLAlchemy 2.0 (asyncpg/PostgreSQL), Pydantic v2, Redis
(cache/queue/rate limits), ARQ background jobs, and Alembic migrations. The composition
root (`main.py` + `composition.py`) wires lifespan phases, middleware, and exception
handling; 21 feature modules under `modules/` hold router/service/models/schemas/crud
contracts; tenant isolation is enforced fail-closed via scoped CRUD and Row Level
Security (`core/db/rls.py`). Operator tooling lives in `scripts/` (bootstrap, module
generator, checks) and `benchmarks/` (perf measurement harnesses, never imported by
`src.app`); schema evolution lives in `migrations/` as an 8-layer linear revision chain.

## Local Interface & Invariants
- `__init__.py`: empty package marker — no public symbols (`["None"]`)
- `alembic.ini`: Alembic configuration for the `migrations/` harness
- `AGENTS.md`: agent guidance for this package subtree
- Invariants: `["None"]` — no code symbols or state invariants in the root directory itself

## Subdirectories & System Boundaries
- [app](./app/README.md) - FastAPI application package: composition root (`main.py`, `composition.py`), `api/` versioned routes, `core/` platform services (config, db/RLS, events, guard, security, tenancy, worker), `middleware/`, `clients/` outbound adapters, and 21 feature `modules/`
- [benchmarks](./benchmarks/README.md) - Operator-run performance harnesses: shared `protocol.py` (measure/verdict/stamp/render), percentiles, Redis command-count census, route/driver counters, request-path/loop-occupancy probes, run-manifest/status-gate gating; boots the real ASGI app against real Postgres/Redis; not imported by `src.app`
- [migrations](./migrations/README.md) - Alembic migration harness: `env.py` wires `Base.metadata` from `src.app.models` (async engine, offline/online modes), `script.py.mako` generates revision stubs, `versions/` holds the 8 origin layers (`01_foundation` … `08_enable_rls_policies`)
- [scripts](./scripts/README.md) - Operator CLI scripts: first superuser, default tier, `tasks:manage` grant, webhook recovery, index verification, and the `create_module` Jinja2 scaffolder (`templates/`)

## Global Invariants
- All endpoints and database operations are async (`async def`); services stay HTTP-free and raise domain exceptions translated centrally (`core/errors.py`)
- Tenant-owned data is isolated fail-closed: scoped CRUD seam + PostgreSQL Row Level Security; cross-tenant access is denied at the policy layer (`core/db/rls.py`)
- Mutating endpoints (POST/PUT/PATCH/DELETE) declare a `response_model` (CI-enforced); imports use absolute `src.app.` paths, config comes from Pydantic Settings/env only
- Outbound integrations (Stripe, SMTP, storage) sit behind `clients/` adapters; services never import vendor SDKs directly

## Global Side Effects
- PostgreSQL: tenant-scoped business data, audit logs, webhook idempotency records, Alembic schema evolution
- Redis: cache, rate limits, ARQ job queue, webhook-event locks
- Outbound network: Stripe API, SMTP email, S3-compatible object storage (via `clients/` adapters)
- Filesystem: none in production runtime (operator scripts under `scripts/` and harnesses under `benchmarks/` write only when invoked directly)

## System Verification
- Run: `uv run pytest`
