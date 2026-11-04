# FastAPI SaaS Database Migrations - Agent Guidance

## Package identity

Database migration management using Alembic with async SQLAlchemy 2.0 and PostgreSQL.

Migrations are **8 named origin layers** (`01_foundation.py` … `08_enable_rls_policies.py`) — not date-stamped revisions. New schema changes should extend the relevant layer's `upgrade()`/`downgrade()` rather than stacking a new dated revision, unless the layer is already applied in production; a column read by live code on an already-applied layer needs a repair revision.

`src/app/core/setup.py::resolve_create_tables_on_start` notes that `create_all`-created tables silently lack the migration 08 RLS policies.

## Setup & run

```bash
uv run alembic revision --autogenerate -m "Migration description"
uv run alembic upgrade head
uv run alembic upgrade +1
uv run alembic downgrade -1
uv run alembic downgrade <revision_id>
uv run alembic history
uv run alembic current
uv run alembic upgrade head --sql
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

## Column addition

Add nullable columns, then backfill and make non-nullable:

```python
op.add_column('users', sa.Column('tier_id', sa.Integer(), nullable=True))
op.execute("UPDATE users SET tier_id = 1 WHERE tier_id IS NULL")
op.alter_column('users', 'tier_id', nullable=False)
```

## Foreign key constraints

```python
op.create_foreign_key(
    'fk_users_tier_id',
    'users', 'tiers',
    ['tier_id'], ['id'],
    ondelete='SET NULL',
)
```

## Touch points / key files

- Alembic config: `alembic.ini`
- Migration environment: `src/migrations/env.py`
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
uv run alembic revision --autogenerate -m "Test migration"
uv run alembic upgrade head --sql
uv run alembic upgrade head
uv run alembic downgrade -1
```
