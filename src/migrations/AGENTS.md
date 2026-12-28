# FastAPI SaaS Database Migrations - Agent Guidance

## Package identity

Database migration management using Alembic with async SQLAlchemy 2.0 and PostgreSQL.

Migrations are **8 named origin layers** (`01_foundation.py` … `08_enable_rls_policies.py`) — not date-stamped revisions. New schema changes should extend the relevant layer's `upgrade()`/`downgrade()` rather than stacking a new dated revision, unless the layer is already applied in production; a column read by live code on an already-applied layer needs a repair revision.

`src/app/core/setup.py::resolve_create_tables_on_start` notes that `create_all`-created tables silently lack the migration 08 RLS policies.

## Setup & run

```bash
uv run alembic -c src/alembic.ini revision --autogenerate -m "Migration description"
uv run alembic -c src/alembic.ini upgrade head
uv run alembic -c src/alembic.ini upgrade +1
uv run alembic -c src/alembic.ini downgrade -1
uv run alembic -c src/alembic.ini downgrade <revision_id>
uv run alembic -c src/alembic.ini history
uv run alembic -c src/alembic.ini current
uv run alembic -c src/alembic.ini upgrade head --sql
uv run python scripts/checks/migration_safety.py
```

## Migration file structure

Use descriptive migration names:

```python
"""Migration description

Revision ID: 001
Revises: 
Create Date: 2024-01-01 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '001'
down_revision = None
branch_labels = None
depends_on = None

def upgrade() -> None:
    pass

def downgrade() -> None:
    pass
```

## Async migration pattern

Use async patterns for database operations in `src/migrations/env.py`.

## Table creation

Create tables with proper constraints and indexes:

```python
op.create_table(
    'users',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('email', sa.String(length=100), nullable=False),
    sa.Column('username', sa.String(length=50), nullable=False),
    sa.Column('hashed_password', sa.String(length=255), nullable=False),
    sa.Column('is_active', sa.Boolean(), nullable=True),
    sa.Column('is_superuser', sa.Boolean(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('email'),
    sa.UniqueConstraint('username'),
)
op.create_index('ix_users_email', 'users', ['email'], unique=True)
```

## Column addition (zero-downtime, `MS004`-safe)

Prefer a constant non-volatile `server_default` (O(1) metadata-only on PostgreSQL 11+):

```python
op.add_column(
    "users",
    sa.Column("locale", sa.String(length=16), nullable=False, server_default=sa.text("'en'")),
)
```

When values vary per row and require bounded backfill across releases, split across Expand + Validate revisions:

```python
# Revision N (Expand): nullable column
op.add_column("users", sa.Column("external_ref", sa.String(length=128), nullable=True))

# Revision N+1 (after bounded backfill): fast metadata-only NOT VALID check
op.create_check_constraint(
    "ck_users_external_ref_nn",
    "users",
    "external_ref IS NOT NULL",
    postgresql_not_valid=True,
)

# Revision N+2 (retry-safe separate tx validation + metadata-only SET NOT NULL on PG 12+)
with op.get_context().autocommit_block():
    op.execute("ALTER TABLE users VALIDATE CONSTRAINT ck_users_external_ref_nn")
# migration-safety: allow-MS004 reason="Backed by ck_users_external_ref_nn added in rev N+1 and validated above"
op.alter_column("users", "external_ref", nullable=False)
op.drop_constraint("ck_users_external_ref_nn", "users", type_="check")
```

## Foreign key constraints (`MS007`-safe)

Add the constraint `NOT VALID` in one revision, then validate in a separate revision via `autocommit_block()`:

```python
# Revision N (metadata-only SHARE ROW EXCLUSIVE lock)
op.create_foreign_key(
    "fk_users_tier_id",
    "users",
    "tiers",
    ["tier_id"],
    ["id"],
    ondelete="SET NULL",
    postgresql_not_valid=True,
)

# Revision N+1 (natively idempotent SHARE UPDATE EXCLUSIVE validation)
with op.get_context().autocommit_block():
    op.execute("ALTER TABLE users VALIDATE CONSTRAINT fk_users_tier_id")
```

## Migration safety gate (`scripts/checks/migration_safety.py`)

`scripts/checks/migration_safety.py` enforces 10 zero-DB static rules (`MS001`–`MS010`) in pre-commit, `scripts/checks/run_all.py`, and CI:

- **Origin layers (`01..08`)** are checked for `MS001`, `MS002`, `MS003`, `MS006`, `MS008`, `MS010` (pass `--strict-origin` to apply all 10).
- **Incremental revisions** (any revision not in `ORIGIN_REVISIONS`) receive all 10 rules; same-migration `created_tables`/`created_indexes` are exempt from live-table lock rules.
- **Explicit Contract-phase overrides** require an engineering rationale (`>= 12` chars, no placeholder text, never `# noqa` or `# type: ignore`):
  ```python
  # migration-safety: allow-MS002 reason="Contract phase: legacy_tier_code stopped reading in PR #389"
  op.drop_column("users", "legacy_tier_code")
  ```
- **Stale, duplicate, or malformed directives fail `MS010`.**

## Lock & statement timeouts (`src/migrations/runtime_guards.py` + `src/migrations/env.py`)

- `src/migrations/env.py` enables `transaction_per_migration=True`, routes `structlog` to `stderr` in offline `--sql` mode when unconfigured, and applies PostgreSQL session timeouts via `src/migrations/runtime_guards.py` (`ALEMBIC_LOCK_TIMEOUT_MS=5000`, `ALEMBIC_STATEMENT_TIMEOUT_MS=30000` in `src/app/core/config/database.py`), committing immediately so SQLAlchemy 2.0 `autobegin` never disables `autocommit_block()`.
- For long `CREATE INDEX CONCURRENTLY` builds on hot tables, override per-run with `-x statement_timeout_ms=0` (keeping `lock_timeout` active):
  ```bash
  uv run alembic -c src/alembic.ini -x statement_timeout_ms=0 upgrade head
  ```

## Expand-Contract 3-phase runbook

1. **Phase 1 — Expand (Release N)**: Add nullable column / new table, build indexes with `with op.get_context().autocommit_block():` + `postgresql_concurrently=True` (`if_not_exists=True`), add `NOT VALID` constraints, and dual-write in application code.
2. **Phase 2 — Migrate & Switch (Release N+1)**: Run bounded batch backfills with a selective `WHERE`, validate constraints in a separate transaction/revision, switch application reads to the new schema, and stop writing the old column.
3. **Phase 3 — Contract (Release N+2)**: Remove old ORM column references first, then drop the deprecated column/table in a subsequent migration using `# migration-safety: allow-MS002 reason="..."` (or `allow-MS001`).

## Touch points / key files

- Alembic config: `src/alembic.ini`
- Migration environment: `src/migrations/env.py`
- Runtime timeout guards: `src/migrations/runtime_guards.py`
- Static safety linter: `scripts/checks/migration_safety.py`
- Script template: `src/migrations/script.py.mako`
- Versions: `src/migrations/versions/`
- Base models: `src/app/core/db/models.py`
- Module models: `src/app/modules/*/models.py`

## JIT index hints

```bash
ls src/migrations/versions/
uv run alembic history
uv run alembic show <revision_id>
rg -n "def upgrade\|def downgrade" src/migrations/versions/
rg -n "class.*Base" src/app/modules/
rg -n "__tablename__" src/app/modules/
rg -n "sa\.Column" src/app/modules/
rg -n "sa\.ForeignKey" src/app/modules/
```

## Common gotchas

### Migration dependencies

Ensure proper migration ordering with `down_revision`. Do not create circular dependencies.

### Column changes

Use a two-step process for non-nullable columns: add nullable, update data, then alter to non-nullable. Do not add non-nullable columns without default values.

### Data migration

Include data migration in the upgrade function when adding required fields. Do not forget data migration.

### Rollback safety

Ensure the downgrade function properly reverses changes. Do not create migrations that cannot be safely rolled back.

### Column types are a contract

The migration must conform to the ORM, not the other way around. The application reads and writes through the ORM, so the migration is what must match. `create_all` derives the schema from the ORM, so a dev database built that way can never show this class of bug. Only a database built by `alembic upgrade head` can.

Measured example: `api_keys.scopes` was `postgresql.JSONB` in layer 03 while the model maps `Text`, and `key_prefix` was `String(10)` against `String(8)`. The INSERT still succeeded on the jsonb column (asyncpg sends untyped parameters), but the READ broke — SQLAlchemy's asyncpg dialect decodes a jsonb column to a Python list, and the service read that value with `json_loads`, which raises on a list.

Measure a type drift by reading the column through the ORM (`select(Model)`), never through the raw driver.

## Schema parity gate

`scripts/checks/schema_parity.py` compares column names AND types:

- Different SQL family → FAIL (e.g., `Text` vs `JSONB`)
- Column narrower than the ORM → FAIL (e.g., `String(1024)` vs `String(500)`)
- Bare `String` against `String(n)` → reported, not failed
- Wider column or different spelling of same shape → not drift

Two traps: spelling width differently (`String(255)` on model, `sa.String(length=255)` in migration), and splitting a migration on `op.create_table(` text — both sides are parsed with `ast`.

An allowlisted row is printed on every successful run with its reason; an entry that no longer corresponds to real drift fails the gate.

## alembic check

`alembic check` stays non-blocking (`continue-on-error: true`). Making it blocking would fail the build on unexamined diffs. Its type coverage is no longer the gap — `scripts/checks/schema_parity.py` covers that now.

## Correcting an applied create_table

When layer N declares the wrong type:

1. Correct layer N's `create_table` so a database built from scratch is right and the parity gate stops reporting the row.
2. Drop and rebuild the database rather than adding a new revision — unless the layer is already applied in production, in which case the fix becomes a correction to layer N plus a NEW revision that `ALTER`s the existing column.

Record the decision of which side moves in the new revision.

## Revision IDs

Revision IDs must fit Alembic's `alembic_version.version_num VARCHAR(32)`. Keep IDs at 32 characters or shorter; `09_passkey_and_quiet_hours` (27) is the precedent.

## Pre-PR checks

```bash
uv run python scripts/checks/migration_safety.py
uv run alembic -c src/alembic.ini revision --autogenerate -m "Test migration"
uv run alembic -c src/alembic.ini upgrade head --sql
uv run alembic -c src/alembic.ini upgrade head
uv run alembic -c src/alembic.ini downgrade -1
```
