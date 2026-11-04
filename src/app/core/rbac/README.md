# rbac

## Overview
Component package containing __init__.py, bitmask.py, dependencies.py, models.py, permissions.py, superuser_tenant.py.

## Interface
- bitmask.py:_build_permission_bit_map
- bitmask.py:_compute_permission_version_hash
- bitmask.py:PermissionBitmask
- dependencies.py:_bitmask_l1_key
- dependencies.py:_publish_bitmask_l1_invalidation
- dependencies.py:get_user_permissions
- dependencies.py:_get_bitmask_cache_key
- dependencies.py:get_cached_permissions_bitmask
- dependencies.py:_compute_and_cache_bitmask
- dependencies.py:has_permission_cached
- dependencies.py:requires_permission
- dependencies.py:invalidate_user_permissions_cache
- dependencies.py:invalidate_users_permissions_cache_batch
- models.py:PermissionGraph
- models.py:register_permission_graph
- models.py:reset_permission_graph
- models.py:require_permission_graph
- models.py:ensure_permission_graph_registered
- permissions.py:Permission
- superuser_tenant.py:request_tenant_id
- superuser_tenant.py:enforce_superuser_tenant_rule

## Invariants
- bitmask.py:_PERMISSION_BIT_MAP
- bitmask.py:_BIT_PERMISSION_MAP
- bitmask.py:_PERMISSION_VERSION_HASH
- dependencies.py:PERMISSIONS_CACHE_TTL = 300
- dependencies.py:_PERMISSION_ROW_LIMIT = 1000
- dependencies.py:_BITMASK_L1_TTL = 30.0
- dependencies.py:_BITMASK_L1_MAXSIZE = 2048
- dependencies.py:_BITMASK_L1_INVALIDATION_CHANNEL = 'perms:bitmask:l1_invalidate'
- dependencies.py: raise ServiceUnavailableError(
- dependencies.py: raise denial(DenialReason.TENANT_CONTEXT_MISSING)
- dependencies.py: raise UnauthorizedException("User ID is required.")
- dependencies.py: raise ForbiddenException(f"Permission denied: {permission_slug}")
- models.py: raise RuntimeError("reset_permission_graph is test-only and blocked in production")
- models.py: raise RuntimeError(
- superuser_tenant.py: raise ForbiddenError("User does not belong to the current tenant.")

## Side Effects
- dependencies.py: imports fastapi - FastAPI routing/middleware/response handling
- dependencies.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- dependencies.py: uses publish( - publishes events/messages
- permissions.py: uses enqueue - enqueues background jobs

## Verification
- Run: `uv run pytest`
