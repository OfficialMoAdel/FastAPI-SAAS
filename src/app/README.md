# app

## Overview
Component package containing __init__.py, composition.py, events.py, main.py, worker.py. Child subdirectories: admin, api, clients, core, middleware, models, modules, schemas, shared.

## Interface
- composition.py:_start_redis_cache_pool
- composition.py:_stop_redis_cache_pool
- composition.py:_start_redis_queue_pool
- composition.py:_stop_redis_queue_pool
- composition.py:_start_create_tables
- composition.py:_start_users_security_lookups
- composition.py:_start_jwt_lookup_gate
- composition.py:_start_tenant_model_gate
- composition.py:_start_bypass_recorder_gate
- composition.py:_start_rate_policy_gate
- composition.py:_start_permission_graph_gate
- composition.py:_start_mfa_fernet_warm
- composition.py:_start_permission_catalog_reconcile
- composition.py:_start_security_budget_gate
- composition.py:_start_principal_provider_gate
- composition.py:_start_cache_warmer
- composition.py:_remove_init_event
- composition.py:_dispose_engine
- composition.py:_close_sso_http_client
- composition.py:_close_webhook_http_client
- composition.py:_shutdown_ai_providers
- composition.py:_start_pool_metrics
- composition.py:_start_event_bus_and_queue
- composition.py:_close_storage_providers
- composition.py:_teardown_logging
- composition.py:lifespan_factory
- composition.py:create_application
- composition.py:_warm_token_blacklist_cache
- composition.py:_init_pool_metrics
- composition.py:_init_event_bus_and_queue
- composition.py:_init_rate_limiting_and_security
- composition.py:import_l1_owner_modules
- composition.py:_load_security_runtime_config
- composition.py:_warm_startup_caches
- composition.py:_init_admin
- composition.py:_teardown_security_listeners
- composition.py:lifespan_with_admin
- composition.py:get_swagger_documentation [docs_router.get('/docs', include_in_schema=False)]
- composition.py:get_redoc_documentation [docs_router.get('/redoc', include_in_schema=False)]
- composition.py:openapi [docs_router.get('/openapi.json', include_in_schema=False)]
- [admin](./admin/README.md)
- [api](./api/README.md)
- [clients](./clients/README.md)
- [core](./core/README.md)
- [middleware](./middleware/README.md)
- [models](./models/README.md)
- [modules](./modules/README.md)
- [schemas](./schemas/README.md)
- [shared](./shared/README.md)

## Invariants
- composition.py: raise RuntimeError("Environment validation failed - refusing to start in production")
- worker.py:_EVERY_FIVE_MINUTES = {'minute': set(range(0, 60, 5))}

## Side Effects
- composition.py: imports fastapi - FastAPI routing/middleware/response handling
- composition.py: imports redis - Redis access
- composition.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- main.py: uses load_dotenv - loads .env file into environment

## Verification
- Run: `uv run pytest`
