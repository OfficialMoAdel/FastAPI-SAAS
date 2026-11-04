# utils

## Overview
Component package containing __init__.py, background_task.py, cache_guard.py, circuit_breaker.py, gcra_rate_limit.py, ip_utils.py, job_wrapper.py, lua_manager.py, path_utils.py, pool_metrics.py, queue.py, rate_limit.py, retry.py, retry_policy.py, user_utils.py. Child subdirectories: cache.

## Interface
- background_task.py:_handle_task_result
- background_task.py:create_safe_task
- cache_guard.py:cache_guard
- circuit_breaker.py:CircuitState
- circuit_breaker.py:CircuitBreaker
- circuit_breaker.py:CircuitBreakerOpen
- circuit_breaker.py:circuit_breaker
- circuit_breaker.py:__getattr__
- gcra_rate_limit.py:GCRARateLimitResult
- gcra_rate_limit.py:GCRARateLimiter
- gcra_rate_limit.py:get_gcra_rate_limiter
- gcra_rate_limit.py:init_gcra_rate_limiter
- gcra_rate_limit.py:reset_gcra_rate_limiter
- ip_utils.py:_is_ip_in_trusted_networks
- ip_utils.py:_is_trusted_proxy_cached
- ip_utils.py:is_trusted_proxy
- ip_utils.py:get_client_ip
- job_wrapper.py:monitor_job
- lua_manager.py:ScriptNotFoundError
- lua_manager.py:LuaScript
- lua_manager.py:_gcra_tat
- lua_manager.py:_gcra_tat_branch
- lua_manager.py:LuaScriptManager
- lua_manager.py:get_lua_manager
- lua_manager.py:reset_lua_manager
- path_utils.py:sanitize_path
- pool_metrics.py:PoolMetrics
- pool_metrics.py:get_pool_metrics
- pool_metrics.py:setup_pool_metrics
- pool_metrics.py:log_pool_status
- queue.py:get_queue_size
- rate_limit.py:RateLimiter
- rate_limit.py:get_rate_limiter
- rate_limit.py:reset_rate_limiter
- retry.py:R1OptimizationError
- retry.py:LuaScriptError
- retry.py:with_retry
- retry.py:with_fallback
- retry.py:with_fallback_sync
- retry_policy.py:jittered_delay
- [cache](./cache/README.md)

## Invariants
- circuit_breaker.py:T = TypeVar('T')
- circuit_breaker.py:_LAZY_BREAKERS = ('arq_circuit', 'email_circuit', 'reset_all_circuit_breakers
- circuit_breaker.py: raise CircuitBreakerOpen(breaker.name, max(0, recovery_in))
- circuit_breaker.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- gcra_rate_limit.py: raise ValueError("Redis client not initialized")
- gcra_rate_limit.py: raise TypeError(f"Unexpected result type: {type(result)}, value: {result}")
- ip_utils.py:TRUSTED_PROXY_IPS
- job_wrapper.py:F = TypeVar('F', bound=Callable[..., Any])
- job_wrapper.py: raise e
- lua_manager.py:_GCRA_TAT_FRAGMENT = "\n            local tat_ms = tonumber(redis.call('GET', __G
- lua_manager.py:_REDIS_NOW_MS = "\n            local __now = redis.call('TIME')\n           
- lua_manager.py:_GCRA_TAT_BRANCH_FRAGMENT = "\n            local tat_ms = tonumber(redis.call('GET', __G
- lua_manager.py: raise ScriptNotFoundError(f"Script '{name}' not registered")
- lua_manager.py: raise LuaScriptError(f"Script '{script_name}' execution failed: {e}") from e
- lua_manager.py: raise LuaScriptError(f"Failed to load script '{script_name}' after NOSCRIPT: {load_err}") from load_err
- lua_manager.py: raise LuaScriptError(
- lua_manager.py: raise LuaScriptError(f"EVAL fallback failed for '{script_name}': {eval_error}") from eval_error
- path_utils.py:_SANITIZE_UUID_RE = re.compile('/[0-9a-fA-F-]{36}|/\\d+')
- path_utils.py:_SANITIZE_VERSION_RE = re.compile('^api/v\\d+/')
- path_utils.py: raise ValueError("max_len must be at least 18 to fit the truncation digest")

## Side Effects
- queue.py: imports arq - ARQ job queue publish/enqueue
- ip_utils.py: imports fastapi - FastAPI routing/middleware/response handling
- gcra_rate_limit.py: imports redis - Redis access
- pool_metrics.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- circuit_breaker.py: uses open( - file I/O via open()
- circuit_breaker.py: uses enqueue - enqueues background jobs

## Verification
- Run: `uv run pytest`
