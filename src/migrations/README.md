# Migrations

## Overview

This directory is the Alembic migration harness for the FastAPI SaaS
application (async SQLAlchemy 2.0 + PostgreSQL). `env.py` wires the canonical
model registry into `Base.metadata` for autogenerate and runs migrations
through an async engine; `script.py.mako` is the template used when Alembic
generates a new revision file; `versions/` holds the 8 named origin layers.

## Interface

- `env.py:target_metadata` — `Base.metadata` from
  `src.app.core.db.database`, populated by importing `src.app.models` (the
  canonical registry) and `TokenBlacklist`, so every model is registered
  without a per-module discovery loop.
- `env.py:run_migrations_offline()` — offline mode: configures the context
  with only a URL (no engine) and emits migration SQL to the script output.
- `env.py:run_async_migrations()` / `env.py:do_run_migrations()` — online
  mode: builds an async engine via `async_engine_from_config` with
  `pool.NullPool`, then runs `do_run_migrations` inside
  `connection.run_sync(...)`.
- `env.py:run_migrations_online()` — entry point; dispatches to offline or
  online based on `context.is_offline_mode()`.
- `script.py.mako:revision` template — generates the revision header
  (`revision` / `down_revision` / `branch_labels` / `depends_on`) and the
  `upgrade()` / `downgrade()` stubs for new revisions.
- [Versions](./versions/README.md) — the 8-layer revision chain
  `01_foundation` … `08_enable_rls_policies`.

## Invariants

- Single-database configuration: one `sqlalchemy.url` built from the
  `settings` object (`POSTGRES_ASYNC_PREFIX`, user, password, server, port,
  db); no multi-database branching.
- `target_metadata = Base.metadata` is the single source of truth for
  autogenerate — new models must be reachable from `src.app.models`.
- New schema changes extend the relevant layer's
  `upgrade()` / `downgrade()` instead of stacking a new dated revision,
  unless the layer is already applied in production; a column read by live
  code on an applied layer needs a repair revision (see `AGENTS.md`).

## Side Effects

- Builds an async PostgreSQL engine from `config.get_section(...)` and opens
  connections during online migrations; raises if the configured database is
  unreachable.
- `fileConfig(...)` loads logging config from the Alembic ini file when one
  is configured.
- Autogenerate compares `Base.metadata` against the database and writes new
  revision files under `versions/` (no source-code changes are made by this
  contract itself).

## Verification

- Run: `uv run pytest`
