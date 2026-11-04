# audit_logs

## Overview
Component package containing __init__.py, models.py, router.py, schemas.py, service.py, trail.py.

## Interface
- __init__.py:_record_rls_bypass
- models.py:AuditLog
- router.py:list_audit_logs
- router.py:list_audit_logs_keyset
- router.py:list_available_actions
- router.py:get_export_count
- router.py:export_audit_logs
- router.py:get_audit_log
- router.py:list_audit_logs [router.get('', response_model=AuditLogList, dependencies=[Depends(requires_permi]
- router.py:list_audit_logs_keyset [router.get('/keyset', response_model=AuditLogKeysetPage, dependencies=[Depends(r]
- router.py:list_available_actions [router.get('/actions/list', response_model=list[str], dependencies=[Depends(requ]
- router.py:get_export_count [router.get('/export/count', response_model=ExportCountResponse, dependencies=[De]
- router.py:export_audit_logs [router.get('/export', response_model=None, responses={200: {'description': 'Audi]
- router.py:get_audit_log [router.get('/{log_id}', response_model=AuditLogResponse, dependencies=[Depends(r]
- schemas.py:AuditLogBase
- schemas.py:AuditLogCreate
- schemas.py:AuditLogRead
- schemas.py:AuditLogList
- schemas.py:AuditLogKeysetPage
- schemas.py:ExportCountResponse
- schemas.py:AuditExportCriteria
- schemas.py:AuditLogFilter
- schemas.py:AuditLogEventData
- service.py:_export_record
- service.py:_csv_cell
- service.py:AuditFilter
- service.py:_compose_filters
- service.py:AuditLogService
- service.py:buffer_audit_log
- service.py:_direct_insert_log
- service.py:flush_audit_log_buffer
- service.py:handle_audit_log_event
- service.py:handle_login_issued_event
- trail.py:AuditGuarantee
- trail.py:system_tenant_id
- trail.py:_resolve_tenant_id
- trail.py:_coerce_user_id
- trail.py:_coerce_entity_id
- trail.py:audit
- trail.py:login_activity_subquery

## Invariants
- router.py: raise UnprocessableRequestError(str(e)) from e
- router.py: raise ModelNotFoundError("Audit log", log_id)
- schemas.py: raise ValueError("start_date must be earlier than or equal to end_date")
- schemas.py: raise ValueError(f"Invalid UUID string for tenant_id: {v!r}") from e
- schemas.py: raise ValueError(f"tenant_id must be UUID, str, or int, got {type(v).__name__}")
- service.py:EXPORT_MAX_RECORDS = 100000
- service.py:_EXPORT_COLUMNS = ('id', 'action', 'user_id', 'entity_type', 'entity_id', 'det
- service.py:AUDIT_LOG_BUFFER_KEY = 'audit_log_buffer'
- service.py:AUDIT_LOG_DEAD_LETTER_KEY = 'audit_log_dead_letter'
- service.py:AUDIT_LOG_BATCH_SIZE = 100
- service.py:AUDIT_LOG_MAX_FLUSH_PER_RUN = 1000
- service.py:AUDIT_LOG_BUFFER_MAXLEN = 10000
- service.py: raise ValidationError(
- service.py: raise ValueError("audit payload missing required 'tenant_id'")
- service.py: raise ValueError("Audit payload must be an object")
- trail.py:SYSTEM_TENANT_ID = UUID(int=0)
- trail.py:ENTITY_ID_MAX_LENGTH = 36
- trail.py:LOGIN_AUDIT_ACTIONS

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- service.py: imports redis - Redis access
- models.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- service.py: uses .commit( - commits database transactions
- trail.py: uses publish( - publishes events/messages

## Verification
- Run: `uv run pytest`
