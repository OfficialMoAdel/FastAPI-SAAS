# worker

## Overview
Component package containing __init__.py, audit.py, functions.py, main.py, registry.py, rls_context.py, settings.py.

## Interface
- audit.py:register_bypass_recorder
- audit.py:reset_bypass_recorder
- audit.py:require_bypass_recorder
- audit.py:ensure_bypass_recorder_registered
- functions.py:sample_background_task
- functions.py:deliver_webhook_task
- functions.py:migrate_sessions_task
- functions.py:flush_audit_logs_task
- functions.py:cleanup_expired_tokens_task
- functions.py:cleanup_leaked_webhook_lock
- functions.py:startup
- functions.py:shutdown
- functions.py:assert_all_jobs_registered
- main.py:main
- registry.py:FeatureTask
- registry.py:register_feature_tasks
- registry.py:reset_feature_tasks
- registry.py:registered_feature_tasks
- registry.py:ensure_feature_tasks_registered
- registry.py:FeatureCollaborators
- registry.py:register_feature_collaborators
- registry.py:require_feature_collaborators
- registry.py:ensure_feature_collaborators_registered
- rls_context.py:job_tenant_context
- rls_context.py:_validate_bypass_reason
- rls_context.py:_record_bypass_audit
- rls_context.py:job_bypass_context
- settings.py:WorkerSettings
- settings.py:LowPriorityWorkerSettings

## Invariants
- audit.py: raise RuntimeError("reset_bypass_recorder is test-only and blocked in production")
- audit.py: raise RuntimeError(
- functions.py:ENQUEUED_JOB_NAMES
- functions.py: raise ValueError(
- functions.py: raise ValueError(f"Webhook delivery {delivery_id} not found")
- functions.py: raise RuntimeError(f"Leaked webhook lock for {event_id} was not released")
- functions.py: raise RuntimeError(
- registry.py: raise RuntimeError("reset_feature_tasks is test-only and blocked in production")
- registry.py: raise RuntimeError(
- rls_context.py: raise ValueError("Reason is required for RLS bypass (audit trail)")
- settings.py:CORE_TASKS
- settings.py:REDIS_QUEUE_HOST = settings.redis_queue.REDIS_QUEUE_HOST
- settings.py:REDIS_QUEUE_PORT = settings.redis_queue.REDIS_QUEUE_PORT

## Side Effects
- functions.py: imports arq - ARQ job queue publish/enqueue
- functions.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- settings.py: uses load_dotenv - loads .env file into environment
- functions.py: uses enqueue - enqueues background jobs

## Verification
- Run: `uv run pytest`
