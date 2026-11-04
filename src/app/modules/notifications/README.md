# notifications

## Overview
Component package containing __init__.py, email_provider.py, models.py, router.py, schemas.py, service.py, template_cache.py.

## Interface
- email_provider.py:__getattr__
- models.py:Notification
- models.py:EmailTemplateOverride
- router.py:send_notification
- router.py:list_notifications
- router.py:list_template_overrides
- router.py:create_template_override
- router.py:delete_template_override
- router.py:get_notification
- router.py:send_notification [router.post('/send', response_model=NotificationResponse, status_code=status.HTT]
- router.py:list_notifications [router.get('', response_model=NotificationList, dependencies=[Depends(requires_p]
- router.py:list_template_overrides [router.get('/templates/overrides', response_model=list[EmailTemplateOverrideResp]
- router.py:create_template_override [router.post('/templates/overrides', response_model=EmailTemplateOverrideResponse]
- router.py:delete_template_override [router.delete('/templates/overrides/{template_name}', status_code=status.HTTP_20]
- router.py:get_notification [router.get('/{notification_id}', response_model=NotificationResponse, dependenci]
- schemas.py:NotificationBase
- schemas.py:NotificationCreate
- schemas.py:NotificationRead
- schemas.py:NotificationList
- schemas.py:NotificationSendRequest
- schemas.py:EmailTemplateOverrideBase
- schemas.py:EmailTemplateOverrideCreate
- schemas.py:EmailTemplateOverrideUpdate
- schemas.py:EmailTemplateOverrideRead
- service.py:_refusal_wait
- service.py:NotificationService
- service.py:send_email_task
- service.py:handle_notification_request_event
- service.py:_notification_job_is_live
- service.py:_notifications_jobs_live
- service.py:recover_stuck_notifications
- template_cache.py:template_cache_key
- template_cache.py:get_cached_template
- template_cache.py:store_cached_template
- template_cache.py:invalidate_template_cache

## Invariants
- email_provider.py:_DEPRECATED_NAMES = frozenset({'EmailAttachment', 'EmailMessage', 'EmailProvider
- email_provider.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- router.py: raise ModelNotFoundError("Email template override", template_name)
- router.py: raise ModelNotFoundError("Notification", notification_id)
- service.py:AUTH_CRITICAL_TEMPLATES
- service.py:EMAIL_RETRY_DELAYS
- service.py:EMAIL_RATE_LIMIT_PER_MINUTE
- service.py:EMAIL_RATE_LIMIT_MINUTE_WINDOW_SECONDS
- service.py:EMAIL_RATE_LIMIT_PER_HOUR
- service.py:EMAIL_RATE_LIMIT_HOUR_WINDOW_SECONDS
- service.py:NOTIFICATION_MAX_PENDING_AGE_HOURS
- service.py:NOTIFICATION_RECOVERY_BATCH_SIZE
- service.py:ERROR_KIND_RATE_LIMITED
- service.py:ERROR_KIND_ENQUEUE_ERROR
- service.py:ERROR_KIND_QUEUE_UNAVAILABLE
- service.py:ERROR_KIND_RECOVERY_EXHAUSTED
- service.py:ERROR_KIND_SEND_ERROR
- service.py:TEMPLATE_DIR = Path(__file__).parent.parent.parent / 'templates' / 'email'
- service.py:_MAX_CACHED_TEMPLATES = 256
- service.py:_COMPILED_TEMPLATE_CACHE

## Side Effects
- service.py: imports arq - ARQ job queue publish/enqueue
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- models.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- service.py: uses .commit( - commits database transactions
- models.py: uses enqueue - enqueues background jobs

## Verification
- Run: `uv run pytest`
