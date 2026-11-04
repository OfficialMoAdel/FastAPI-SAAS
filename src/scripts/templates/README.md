# Scripts Templates

## Overview

Jinja2 templates consumed by `src/scripts/create_module.py` to scaffold a complete FastAPI SaaS feature module (models, schemas, CRUD, service, router, package init, AGENTS.md) plus an optional Alembic migration skeleton with tenant row-level-security (RLS) statements. Template variables (for example `{{ ModelName }}`, `{{ module_name }}`, `{{ table_name }}`, `{{ fields }}`, `{{ tenant_aware }}`) are supplied by `create_module.py:render_template` / `render_migration_template` via `ModuleContext`; the effective generated code is determined by those variables, not by the `.j2` files alone.

## Interface

- `__init__.py.j2`: lazy-import package `__init__` exporting `{{ ModelName }}`, `{{ ModelName }}Service`, `router` via module `__getattr__`
- `AGENTS.md.j2`: generated module agent guide (setup commands, service/CRUD conventions, tenant-isolation notes)
- `crud.py.j2`: `crud_{{ module_name }}` — `TenantAwareCRUD({{ ModelName }})`, or plain `FastCRUD` when `no_tenant`
- `migration.py.j2`: Alembic skeleton `revision`/`down_revision` with `TABLE_NAME`, `RLS_UPGRADE_SQL` (ENABLE/FORCE ROW LEVEL SECURITY + tenant policies); upgrade/downgrade bodies are `NotImplementedError` TODO placeholders for autogenerate
- `models.py.j2`: SQLAlchemy `{{ ModelName }}(Base)` model (`__tablename__ = "{{ table_name }}"`) with per-field `Mapped` columns and tenant relationship/indexes when tenant-aware
- `router.py.j2`: FastAPI `router = APIRouter(prefix="/{{ module_name }}s")`, `get_{{ module_name }}_service` dependency factory, `{{ ModelName }}ServiceDep` alias
- `schemas.py.j2`: `{{ ModelName }}Base`/`{{ ModelName }}Create`/`{{ ModelName }}Read`/`{{ ModelName }}Update`/`{{ ModelName }}List` Pydantic schemas extending `src/app/modules/_base/schemas.py` bases
- `service.py.j2`: `{{ ModelName }}Service(BaseService[{{ ModelName }}])` using `self.crud` (no explicit `tenant_id` kwargs — injected from request context)

## Invariants

- `create_module.py:FIELD_TYPE_MAP` maps `str|int|bool|float|Decimal|datetime|text|json|uuid` to Pydantic and SQLAlchemy column definitions; unknown types fall back to `str` in `FieldDefinition.get_sqlalchemy_column` / `get_pydantic_field` (but `parse_field` rejects unknown types with `ValueError`)
- Tenant-aware rendering (`no_tenant` false) requires tenant columns/relationships/RLS; `--no-tenant` renders the non-tenant variants
- The migration skeleton never ships a tenant table without ENABLE/FORCE RLS (A-M4); the table DDL itself must be filled from Alembic autogenerate — the skeleton raises `NotImplementedError` until then
- Generated service must use `self.crud` (built by `BaseService.__init__`) and return schema objects, not raw ORM models — see `service.py.j2` comments

## Side Effects

- None by themselves: these files are inert templates. Filesystem writes (module directory, optional migration file) occur only when `create_module.py:generate_module` / `main` renders them

## Verification

- Run: `uv run pytest`
