# Scripts

## Overview

Operator-invoked, one-off CLI scripts for bootstrapping and maintaining a FastAPI SaaS deployment: seeding the first superuser and default billing tier, granting permissions, recovering stuck webhook deliveries, verifying database indexes, and scaffolding new feature modules. Every script is run as a module (`uv run python -m src.scripts.<name>`) and connects to a live database/Redis via `local_session()` / settings; none are imported by the running application.

## Interface

- `create_first_superuser.py`: `create_first_user(session, tenant_slug=SYSTEM_TENANT_SLUG)` / `main()` — creates the first superuser from `settings.first_user` via ORM `User` model; `_resolve_tenant_id(session, tenant_slug)` resolves the `"system"` tenant seeded by migration `01_foundation`
- `create_first_tier.py`: `create_first_tier(session)` / `main()` — idempotently seeds the default free tier named by `settings.billing.DEFAULT_FREE_TIER_NAME`
- `create_module.py`: module scaffolding CLI — `FieldDefinition` (`is_optional`, `get_sqlalchemy_column`, `get_pydantic_field`), `ModuleContext` (`has_decimal`/`has_datetime`/`has_json`/`has_uuid`/`has_text`), `FIELD_TYPE_MAP`, `parse_field`, `create_module_context`, `to_snake_case`/`to_pascal_case`/`to_singular`, `get_template_env`, `render_template`, `render_migration_template`, `get_current_alembic_head`, `generate_module`, `main()` (flags: `--fields`, `--no-tenant`, `--dry-run`, `--force`, `--migration`, `--output-dir`)
- `grant_tasks_manage.py`: `grant_tasks_manage(session, *, tenant_id, role_name, create_role=False) -> GrantOutcome` / `main(argv)` / `_main` — idempotently grants `PERMISSION_SLUG = "tasks:manage"` to a tenant role; raises `GrantError` when the permission or role is missing
- `recover_webhooks.py`: `main()` — manually runs `recover_stuck_deliveries` from `src.app.modules.webhooks.delivery` over an arq Redis pool built from `settings.redis_queue`
- `verify_indexes.py`: `EXPECTED_INDEXES`, `check_indexes(indexdefs)`, `indexed_columns(indexdef)`, `index_predicate(indexdef)`, `verify() -> int` — asserts RBAC and keyset-pagination indexes exist with the expected leading columns and no `WHERE` predicate, reading `pg_indexes` scoped to `current_schema()`
- `templates/`: Jinja2 templates rendered by `create_module.py` — see [Templates](./templates/README.md)

## Invariants

- `create_first_user` requires a resolvable tenant slug (default `"system"`, seeded by migration `01_foundation`) and a non-empty `settings.first_user.ADMIN_PASSWORD`; it checks existence tenant-scoped (`uq_user_email_tenant` semantics) and propagates failures instead of swallowing them
- `create_first_tier` is idempotent: an existing tier with the configured name is reported, not duplicated (errors are logged, not raised, in `create_first_tier`)
- `grant_tasks_manage` is idempotent and never silent: existing grants return `GrantOutcome(granted=False, reason="already granted")`; missing permission/role raises `GrantError`. Model registry is populated by importing `src.app.api.v1.router`
- `verify_indexes.check_indexes` treats a missing index, a partial (predicated) index, and a wrong leading column list all as problems; pure functions (`check_indexes`, `indexed_columns`, `index_predicate`) are unit-testable without a database
- `create_module` field syntax is `name:type` with optional `?` suffix; unknown types raise `ValueError`; generated modules default to tenant-aware unless `--no-tenant`

## Side Effects

- Database writes via `local_session()` / async engine: `User` insert (`create_first_superuser`), `Tier` insert (`create_first_tier`), `Role`/`RolePermission` inserts (`grant_tasks_manage`, committed)
- `recover_webhooks` opens and closes an arq Redis connection and re-enqueues stuck webhook deliveries
- `verify_indexes` is read-only: queries `pg_indexes` and prints `SUCCESS`/`ERROR` lines, returning exit code 0/1
- `create_module` writes generated module files under `src/app/modules/{module_name}/` (skipping existing files unless `--force`) and, with `--migration`, an Alembic skeleton under `src/migrations/versions/`; `--dry-run` prints the planned structure with no writes

## Verification

- Run: `uv run pytest`
