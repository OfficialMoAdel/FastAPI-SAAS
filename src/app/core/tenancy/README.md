# tenancy

## Overview
Component package containing __init__.py, cache.py, context.py, lifecycle.py, models.py, query.py, resolver.py, scope.py.

## Interface
- __init__.py:__getattr__
- cache.py:invalidate_tenant_l1
- cache.py:_get_tenant_lock
- cache.py:get_tenant_cache_key
- cache.py:publish_tenant_l1_invalidation
- cache.py:start_l1_invalidation_listener
- context.py:TenantLike
- context.py:TenantContext
- context.py:_NoTenantContext
- context.py:get_current_tenant
- context.py:set_current_tenant
- context.py:clear_tenant_context
- context.py:require_active_tenant
- context.py:require_tenant_match
- context.py:resolve_tenant_id
- lifecycle.py:TenantWireError
- lifecycle.py:tenant_to_wire
- lifecycle.py:tenant_from_wire
- lifecycle.py:bind_tenant
- lifecycle.py:unbind_tenant
- lifecycle.py:bound_tenant
- lifecycle.py:preserved_tenant
- lifecycle.py:fabricate_job_tenant
- models.py:register_tenant_model
- models.py:reset_tenant_model
- models.py:require_tenant_model
- models.py:ensure_tenant_model_registered
- query.py:_resolve_tenant_id_from_context
- resolver.py:is_valid_slug
- resolver.py:normalize_slug
- resolver.py:slug_cache_key
- resolver.py:negative_cache_key
- resolver.py:tenant_cache_data_from_model
- resolver.py:tenant_context_from_cache_data
- resolver.py:_parse_l1_entry
- resolver.py:resolve_tenant_by_slug
- scope.py:ExplicitTenant
- scope.py:Unscoped
- scope.py:resolve_effective_tenant

## Invariants
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- cache.py:TENANT_CACHE_TTL = 300
- cache.py:_L1_TENANT_CACHE
- cache.py:_L1_TENANT_NEGATIVE
- cache.py:_L1_TENANT_PARSED
- cache.py:_TENANT_LOCKS
- cache.py:_L1_INVALIDATION_CHANNEL = 'tenant:l1_invalidate'
- context.py:NO_TENANT = _NoTenantContext(tenant_id=UUID(int=0), tenant_slug='no-tena
- context.py: raise TenantContextError("No tenant context available")
- context.py: raise TenantContextError("Tenant is not active")
- context.py: raise ModelNotFoundError(resource, key)
- context.py: raise ModelNotFoundError(entity_name, entity_id if entity_id is not None else "tenant")
- lifecycle.py:TENANT_WIRE_KEYS
- lifecycle.py: raise TenantWireError(f"Missing or null wire keys {missing} in tenant_info: {data}")
- lifecycle.py: raise TenantWireError(f"Malformed tenant wire payload: {e}") from e
- models.py: raise RuntimeError("reset_tenant_model is test-only and blocked in production")
- models.py: raise RuntimeError(
- query.py: raise ValueError(f"Invalid tenant UUID in context: {tenant_id}") from e
- query.py: raise ValueError(f"Invalid tenant UUID in context: {tenant_id!r}") from e
- resolver.py:_UNSET

## Side Effects
- resolver.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- cache.py: uses publish( - publishes events/messages

## Verification
- Run: `uv run pytest`
