# Feature Flags Module - Agent Guidance

## Package identity

Feature flag management system for controlled feature rollout per tenant. Uses PostgreSQL JSONB for storage with optional user-level overrides. Supports boolean, string, number, and JSON flag values.

## Setup & run

```bash
uv run pytest tests/unit/modules/feature_flags/ -v
uv run mypy src/app/modules/feature_flags/
uv run ruff check src/app/modules/feature_flags/
uv run pytest tests/integration/modules/feature_flags/ -v
```

## Module structure

```
src/app/modules/feature_flags/
├── __init__.py           # Exports: FeatureFlagService, get_feature_flag_service, models, schemas, CRUD
├── router.py             # FastAPI routes (prefix /features) + get_feature_flag_service factory
├── service.py            # FeatureFlagService business logic (the single flag API)
├── schemas.py            # Pydantic schemas
├── models.py             # SQLAlchemy models (FeatureFlag, FeatureFlagOverride)
└── crud.py               # FastCRUD operations
```

There is no `utils.py` — it was deleted along with the legacy JSONB shims (`is_feature_enabled` / `update_feature_flag` / `bulk_update_feature_flags`), which had no production callers and whose Redis cache key collided with the service's. `FeatureFlagService` is the single flag module; `get_tenant_flags` is the tenant-JSONB read (with cache).

## B7 precedence contract (highest wins)

Flag resolution order — implemented in `service.py::is_enabled` and `get_flag_value`:

1. **Tenant override** — `FeatureFlagOverride.custom_value` (per-tenant row)
2. **Registry default** — `FeatureFlag.default_value` (global flag row)
3. **Legacy tenant JSONB** — `Tenant.feature_flags` dict
4. **Caller default** — the `default=` argument

`is_enabled()` is boolean-only — no coercion of string/number flags. Use `get_flag_value()` or `get_tenant_flags()` for typed values.

Result state is cached per tenant+flag in Redis; mutations go through `_invalidate_cache`. A value that fell through to the caller's `default` is never cached — both accessors cache only values sourced from the registry, an override, or the tenant JSONB, because the cache key does not include `default`. The JSONB tier requires the flag to be *in* the map (`feature_name in tenant.feature_flags`), not merely that the map is non-empty.

## Tenant-JSONB writes are locked

`update_tenant_flag` / `delete_tenant_flag` / `bulk_update_tenant_flags` read-modify-write the whole `Tenant.feature_flags` column:

- **Row lock** — the Tenant read is `db.get(Tenant, tid, with_for_update=True)` (`_get_tenant_for_update`). Without it, two concurrent writes for different flags on one tenant both load the same dict and the second commit discards the first flag.
- **Same singleflight lock as readers** — commit + invalidation run under `_flag_cache_locks[features]` (`_commit_and_invalidate`), the same lock `get_tenant_flags`' `_load()` holds across its `db.get` + `cache_client.set`.
- **One invalidation shape** — every write evicts all three key shapes in a single varargs delete: `features`, `feature:{name}`, and `feature_value:{name}` (F27). Single and bulk paths both go through `_invalidate_decision_keys`.

The single-flight is process-local by design — N workers can still load the same cold key N times. A distributed single-flight is designed but not implemented (see `docs/adr/0029-feature-flag-distributed-singleflight.md`).

## Feature flag storage

The JSONB column is the fallback tier of the B7 contract, not the primary store. Registry rows (`FeatureFlag` / `FeatureFlagOverride`) are authoritative:

```python
feature_flags: Mapped[dict] = mapped_column(
    JSONB, nullable=False, default_factory=dict, server_default="{}"
)
```

## Check if feature is enabled

Use `FeatureFlagService`:

```python
from src.app.modules.feature_flags import FeatureFlagService

service = FeatureFlagService(db)
enabled = await service.is_enabled(tenant_id, "advanced_reporting")
value = await service.get_flag_value(tenant_id, "limits", default=None)
```

Do not query `FeatureFlag`/`Tenant` models directly for tenant-level checks — route through the service so the B7 precedence and cache invalidation apply.

## Get all feature flags

Read the merged per-tenant flag map via the service:

```python
flags = await service.get_tenant_flags(ctx.tenant_id)
return FeatureFlagsResponse(feature_flags=flags)
```

The response field is `feature_flags`, not `flags` — `FeatureFlagsResponse.feature_flags: dict[str, Any]`. Passing `flags=` silently drops the payload.

## Update / delete / bulk-update flags

Mutate through the service (cache invalidation included):

```python
await service.update_tenant_flag(tenant_id, flag_name, value)
await service.delete_tenant_flag(tenant_id, flag_name)
await service.bulk_update_tenant_flags(tenant_id, {"dark_mode": True, "theme": "dark"})
```

## User-level overrides

Use `FeatureFlagOverride` rows for per-tenant custom values. Overrides resolve at precedence tier 1; `custom_value` may be a plain value or `{"value": ...}` / `{"enabled": ...}`.

## Touch points / key files

- Core service: `src/app/modules/feature_flags/service.py` — `FeatureFlagService`: `is_enabled`, `get_flag_value`, `get_tenant_flags`, `update_tenant_flag` / `delete_tenant_flag` / `bulk_update_tenant_flags`, override CRUD, `warm_feature_flags(session)` warmer
- Router: `src/app/modules/feature_flags/router.py` — mounted at `/api/v1/features` (not `/api/v1/feature-flags`); `get_feature_flag_service` DI factory lives here
- Schemas: `FeatureFlagsResponse` (`{"feature_flags": {...}}`), `FeatureFlagCheckResponse`, `FeatureFlagUpdateRequest`, `FeatureFlagBulkUpdateRequest`
- Models: `FeatureFlag` (global flag definitions), `FeatureFlagOverride` (user-level overrides)

## JIT index hints

```bash
rg -n "is_enabled|get_flag_value" src/app/modules/feature_flags/
rg -n 'prefix="/features"' src/app/modules/feature_flags/
rg -n "update_tenant_flag|bulk_update_tenant_flags" src/app/modules/feature_flags/
rg -n "^class FeatureFlag" src/app/modules/feature_flags/schemas.py
```

## Common gotchas

- **Flag value types**: flags can be any JSON-serializable type (bool, str, int, list, dict)
- **Missing flags**: `is_enabled` resolves to the caller's `default` (default `False`) when no flag matches — but `delete_tenant_flag` on a missing flag raises `ModelNotFoundError`, mapped to 404 via the exception's own `http_status`
- **Admin protection**: RBAC is enforced per-route via `requires_permission(Permission.FEATURE_FLAGS_*)` from `src.app.core.rbac.dependencies` — do not re-add it or hand-roll admin checks
- **Performance**: cache frequently checked flags in Redis (`is_enabled`/`get_tenant_flags` already do) — do not query the database on every `is_enabled()` call in hot paths

## Doc pointer integrity

Every rooted path in this file is a claim the path exists, enforced by:

```bash
uv run python scripts/checks/doc_paths.py
```

If you add a pointer here and the checker fails, fix the pointer or add a reasoned `ALLOWLIST` entry — never leave a dead pointer.
