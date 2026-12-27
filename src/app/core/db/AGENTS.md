# Database Layer - Agent Guidance

## Package identity

Async SQLAlchemy 2.0 ORM with PostgreSQL via asyncpg. Manages connections, sessions, and base model definitions.

## Setup & run

```bash
uv run python -c "from src.app.core.db.database import async_engine; print('Connected')"
uv run alembic upgrade head
uv run alembic revision -m "description"
```

## Patterns & conventions

Use the async session properly:

```python
from src.app.core.db.database import async_get_db
from sqlalchemy.ext.asyncio import AsyncSession

async def get_users(db: AsyncSession = Depends(async_get_db)):
    result = await db.execute(select(User))
    return result.scalars().all()
```

Never use a sync session in an async context.

## Two session constructors — both pinned by a gate

There are two session constructors, the same lifecycle in two shapes:

```python
# core/db/database.py
async_get_db()                     # FastAPI dependency: Depends(async_get_db)
get_db_context()                   # async context manager: async with get_db_context() as db:
```

`get_db_context()` exists because the auth path stopped taking a session as a dependency parameter — `get_current_user` is now a pure delegator and the shared resolver opens the session itself. The C-3 gate (`scripts/perf-validation/isomorphism_validator.py`) enumerates both shapes: `C3_DB_CALLERS` (holders) and `C3_SESSION_OPENERS` (openers). Both are closed worlds — a new member of either class fails a gate until classified.

Do not add a session to an except handler. The 401 path must not touch the database. A `rollback` is the one permitted use (a rollback on a session that never connected performs zero pool checkouts).

## Declarative base pattern

```python
from src.app.core.db.database import Base
from sqlalchemy.orm import Mapped, mapped_column

class MyModel(Base):
    __tablename__ = "my_table"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
```

Add proper indexes for foreign keys and frequently queried columns:

```python
tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
email: Mapped[str] = mapped_column(unique=True, index=True)
```

Use `UniqueConstraint` for tenant-specific uniqueness:

```python
__table_args__ = (
    UniqueConstraint("tenant_id", "slug", name="uq_tenant_slug"),
)
```

## Module structure

```
src/app/core/db/
├── __init__.py              # Exports async_get_db, local_session, Base
├── database.py              # Engine, sessionmaker, Base, get_async_engine
├── models.py                # UUIDMixin, TimestampMixin
├── pk.py                    # Primary key type helpers
├── rls.py                   # Row Level Security helpers
├── tenant_crud.py           # Tenant-scoped CRUD helpers
├── crud_token_blacklist.py  # DB CRUD for blacklisted tokens
├── token_blacklist.py       # Token blacklist model
├── profiler.py              # Query profiling support
└── QUERY_OPTIMIZATION.md    # Query/index optimization guide
```

## Query profiler

`profiler.py` owns the cross-request repeated-pattern tracker. Its warning is
`query_tracker_repeated_pattern_detected` with `scope="cross_request"`; it is
**not** per-request N+1 detection. Per-request N+1 detection lives in
`QueryProfilerMiddleware._log_results`. A normal endpoint that executes one
statement per request will reach the repeat threshold after that many requests;
do not treat that as an N+1 inside one request.

## Row Level Security (RLS)

Database-level tenant isolation using PostgreSQL RLS policies. Fail-closed security that prevents cross-tenant data leaks even if application-level checks are bypassed.

```python
from src.app.core.db.rls import set_rls_context, clear_rls_context, rls_context, bypass_rls

await set_rls_context(conn, tenant_id=123, user_id=456)
await clear_rls_context(conn)

async with rls_context(session, tenant_id, user_id):
    result = await session.execute(select(User))

async with bypass_rls(session, reason="Admin data export"):
    result = await session.execute(select(Tenant))
```

Tables protected by `ENABLE + FORCE ROW LEVEL SECURITY` (`TENANT_TABLES` in `08_enable_rls_policies.py` — 34 tables with `tenant_id`):
`users`, `audit_logs`, `api_keys`, `files`, `feature_flag_overrides`, `stripe_settings`, `subscription_plans`, `products`, `pricing`, `user_subscriptions`, `billing_records`, `roles`, `user_roles`, `tenant_invitations`, `tenant_memberships`, `storage_settings`, `webhook_endpoints`, `webhook_deliveries`, `notifications`, `email_template_overrides`, `outbox_events`, `ai_chat_sessions`, `ai_chat_messages`, `ai_settings`, `ai_token_usage`, `token_blacklist`, `password_reset_tokens`, `email_verification_tokens`, `user_sso_connections`, `tenant_sso_providers`, `passkey_credentials`, `magic_links`, `mfa_methods`, `idempotency_keys`.

Explicit `GLOBAL_TABLES` allowlist (10 non-RLS platform/user-scoped tables, verified by `scripts/checks/rls_completeness.py`):
`tenants`, `tier`, `permissions`, `role_permissions`, `rate_limit`, `feature_flags`, `sso_settings`, `user_preferences` (user-scoped per FR-024), `rls_audit_log`, `webhook_events`.

Measured overhead: < 10% for typical queries.

## Database circuit breaker

Protects the database from cascading failures. `db_circuit_guard()` fails fast with HTTPException(503) when the circuit is OPEN.

- Fail fast: no waiting on timeouts when the circuit is OPEN.
- Infra-only tripping: only infrastructure errors (OperationalError, timeouts, disconnects) count. Business-logic errors never trip the circuit.
- HALF_OPEN probing: one test request per recovery window.
- Admin control: reset circuit breakers via API (`/admin/circuit-breakers`).

```python
from src.app.core.resilience import db_circuit_guard

async with db_circuit_guard():
    result = await db.execute(stmt)
```

## Touch points

- Engine setup & disposal: `database.py::async_engine`, `database.py::dispose_engines` (single shared disposal seam for both web lifespan and ARQ worker shutdown; disposes main + audit engines, clears `_local_session`, and `get_async_engine()`/`get_audit_engine()` warn via `engine_created_while_draining` if invoked after draining starts)
- Session factory: `database.py::local_session`
- Base class: `database.py::Base`
- Mixins: `models.py::UUIDMixin`, `TimestampMixin`

## Common gotchas

- Each request gets its own session via dependency injection
- Connection pooling: tune pool size for production
- Use `async with` for explicit transactions
- Always review auto-generated migrations
- Use `datetime.now(UTC)`, never `datetime.utcnow()`

## JIT index hints

```bash
rg -n "class.*Base" src/app/modules/
rg -n "ForeignKey" src/app/modules/
rg -n "index=True" src/app/modules/
rg -n "async_get_db" src/app/
```

## Pre-PR checks

```bash
uv run mypy src/app/core/db/ && uv run alembic upgrade head && uv run ruff check src/app/core/db/
```
