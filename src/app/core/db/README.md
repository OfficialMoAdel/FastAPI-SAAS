# db

## Overview
Component package containing __init__.py, crud_token_blacklist.py, database.py, models.py, pk.py, profiler.py, rls.py, scoped.py, tenant_crud.py, token_blacklist.py.

## Interface
- crud_token_blacklist.py:CRUDTokenBlacklist
- database.py:Base
- database.py:receive_before_update
- database.py:get_database_url
- database.py:_create_engine
- database.py:get_async_engine
- database.py:_get_local_session
- database.py:__getattr__
- database.py:async_get_db
- database.py:get_db_context
- models.py:AuditAction
- models.py:NotificationStatus
- models.py:WebhookDeliveryStatus
- models.py:UUIDMixin
- models.py:TimestampMixin
- models.py:SoftDeleteMixin
- models.py:RLSAuditLog
- pk.py:cast_tenant_id
- pk.py:cast_user_id
- pk.py:new_uuid7
- profiler.py:track_global_query
- profiler.py:normalize_query_for_pattern
- profiler.py:_track_query
- profiler.py:reset_query_tracker
- profiler.py:_evict_stale_tracker_entries
- profiler.py:get_query_stats
- profiler.py:is_profiler_enabled
- rls.py:RLSAuditFailureError
- rls.py:_is_sqlite
- rls.py:mark_rls_dirty
- rls.py:restore_rls_context
- rls.py:set_rls_context
- rls.py:clear_rls_context
- rls.py:rls_context
- rls.py:_write_bypass_audit
- rls.py:bypass_rls
- rls.py:get_current_tenant_id
- rls.py:verify_rls_enabled
- rls.py:list_rls_policies
- scoped.py:_model_name

## Invariants
- database.py: raise RuntimeError("RLS event listener registration failed") from e
- database.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- pk.py:UUID = uuid.UUID
- profiler.py:_QUERY_TRACKER_MAX_AGE_SECONDS = 3600
- rls.py:RLS_TENANT_VAR = 'app.current_tenant_id'
- rls.py:RLS_USER_VAR = 'app.current_user_id'
- rls.py:RLS_BYPASS_VAR = 'app.bypass_rls'
- rls.py:F = TypeVar('F', bound=Callable[..., Any])
- rls.py: raise ValueError(f"Invalid RLS variable name (potential SQLi vector): {_var}")
- rls.py: raise ValueError("Reason is required for RLS bypass (audit trail)")
- rls.py: raise RLSAuditFailureError(f"RLS bypass aborted due to audit log failure: {audit_error}") from audit_error
- scoped.py:_CRUD_CACHE
- scoped.py: raise ValueError(
- tenant_crud.py: raise TenantContextError(
- tenant_crud.py: raise ValueError(
- tenant_crud.py: raise TypeError(
- tenant_crud.py: raise TenantContextError(f"Cannot enforce tenant on update payload: {e}") from e

## Side Effects
- crud_token_blacklist.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- database.py: uses os.environ - reads/writes process environment variables
- database.py: uses .commit( - commits database transactions

## Verification
- Run: `uv run pytest`
