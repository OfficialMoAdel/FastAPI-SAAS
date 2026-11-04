# api

## Overview
Component package containing __init__.py, monitoring.py, monitoring_schemas.py, openapi.py. Child subdirectories: deps, v1.

## Interface
- __init__.py:get_router
- monitoring.py:_request_id_of
- monitoring.py:_log_probe_failure
- monitoring.py:_class_name_of
- monitoring.py:check_database
- monitoring.py:check_redis
- monitoring.py:check_worker_queue
- monitoring.py:check_cache_metrics
- monitoring.py:check_dlq_size
- monitoring.py:health_check
- monitoring.py:liveness_probe
- monitoring.py:_collect_readiness_results
- monitoring.py:readiness_probe
- monitoring.py:_metrics_error_response
- monitoring.py:metrics_export
- monitoring.py:metrics_json
- monitoring.py:health_check [router.get('/health', response_model=HealthCheckResponse, response_model_exclude]
- monitoring.py:liveness_probe [router.get('/health/live')]
- monitoring.py:readiness_probe [router.get('/health/ready', response_model=None)]
- monitoring.py:metrics_export [router.get('/metrics', response_class=PlainTextResponse, response_model=None, de]
- monitoring.py:metrics_json [router.get('/metrics/json', response_model=None, dependencies=[Depends(get_curre]
- monitoring_schemas.py:ProbeCheck
- monitoring_schemas.py:HealthCheckResponse
- monitoring_schemas.py:MetricsErrorResponse
- openapi.py:build_custom_openapi
- openapi.py:setup_custom_openapi
- [deps](./deps/README.md)
- [v1](./v1/README.md)

## Invariants
- monitoring.py: raise result

## Side Effects
- __init__.py: imports fastapi - FastAPI routing/middleware/response handling

## Verification
- Run: `uv run pytest`
