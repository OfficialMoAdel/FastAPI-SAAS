# core

## Overview
Component package containing __init__.py, dead_letter.py, env_validator.py, errors.py, health.py, job_monitoring.py, json_utils.py, logger.py, middleware_exempt.py, middleware_state.py, pagination.py, principal.py, redis_provider.py, runtime.py, schemas.py, setup.py. Child subdirectories: cache, config, db, events, exceptions, guard, monitoring, observability, rbac, resilience, security, tenancy, utils, worker.

## Interface
- dead_letter.py:update_dlq_size
- dead_letter.py:DeadLetterQueue
- env_validator.py:ValidationSeverity
- env_validator.py:ValidationResult
- env_validator.py:EnvironmentValidator
- errors.py:middleware_error_response
- errors.py:RejectRow
- errors.py:_BannedIpParams
- errors.py:_AutoBannedParams
- errors.py:_TenantHeaderMissingParams
- errors.py:_MaxSizeParams
- errors.py:_MessageParams
- errors.py:_classify_ban_reason
- errors.py:_banned_ip_headers
- errors.py:_max_size_headers
- errors.py:middleware_reject
- errors.py:_json_safe
- errors.py:create_error_response
- errors.py:_register_framework_handlers
- errors.py:_make_app_exception_handler
- errors.py:_register_app_exception_fallback
- errors.py:_register_global_handler
- errors.py:setup_exception_handlers
- health.py:HealthResult
- health.py:resolve_readiness_status
- health.py:_elapsed_ms
- health.py:collect_readiness_results
- health.py:_settled
- health.py:_database_probe
- health.py:_redis_probe
- health.py:check_database_health
- health.py:check_redis_health
- health.py:check_redis_queue_health
- job_monitoring.py:JobMonitoringService
- job_monitoring.py:get_job_monitor
- json_utils.py:orjson_dumps_default
- json_utils.py:json_dumps
- json_utils.py:json_loads
- json_utils.py:json_dumps_sorted
- logger.py:_PassThroughQueueHandler
- [cache](./cache/README.md)
- [config](./config/README.md)
- [db](./db/README.md)
- [events](./events/README.md)
- [exceptions](./exceptions/README.md)
- [guard](./guard/README.md)
- [monitoring](./monitoring/README.md)
- [observability](./observability/README.md)
- [rbac](./rbac/README.md)
- [resilience](./resilience/README.md)
- [security](./security/README.md)
- [tenancy](./tenancy/README.md)
- [utils](./utils/README.md)
- [worker](./worker/README.md)

## Invariants
- dead_letter.py:_UNSET = object()
- dead_letter.py:DLQ_KEY = 'arq:dlq'
- dead_letter.py:LEGACY_DLQ_KEY = 'event_bus:dlq'
- dead_letter.py:DEFAULT_MAX_SIZE = 10000
- dead_letter.py:DEFAULT_ALERT_THRESHOLD_PCT = 80.0
- errors.py:BAN_REASON_AUTO_BAN = 'auto_ban'
- errors.py:BAN_REASON_MANUAL_BAN = 'manual_ban'
- errors.py:_AUTO_BAN_REASON_PREFIX = 'Auto-ban'
- errors.py:REJECT_CATALOG
- errors.py: raise ValueError(f"Reject row {self.message!r} declares neither an error family nor a status")
- errors.py: raise ValueError(f"Unknown middleware reject kind: {kind!r}") from None
- health.py:LOGGER = logging.getLogger(__name__)
- job_monitoring.py:JOB_PREFIX = 'arq:job:'
- job_monitoring.py:JOB_STATS_PREFIX = 'arq:stats:'
- job_monitoring.py:JOB_START_PREFIX = 'arq:job-start:'
- job_monitoring.py:JOB_START_TTL_SECONDS = 86400
- job_monitoring.py:DLQ_KEY = DeadLetterQueue.key
- json_utils.py:OPT_INDENT_2 = orjson.OPT_INDENT_2
- json_utils.py:OPT_SORT_KEYS = orjson.OPT_SORT_KEYS
- json_utils.py:OPT_APPEND_NEWLINE = orjson.OPT_APPEND_NEWLINE

## Side Effects
- job_monitoring.py: imports arq - ARQ job queue publish/enqueue
- errors.py: imports fastapi - FastAPI routing/middleware/response handling
- env_validator.py: imports httpx - outbound HTTP via httpx
- health.py: imports redis - Redis access
- errors.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- env_validator.py: uses os.environ - reads/writes process environment variables
- job_monitoring.py: uses enqueue - enqueues background jobs

## Verification
- Run: `uv run pytest`
