# cache

## Overview
Component package containing __init__.py, decorator.py, index_policy.py, keys.py, patterns.py, stampede.py, tenant_index.py.

## Interface
- decorator.py:_record_read
- decorator.py:_resolve_user_id
- decorator.py:_scoped_invalidation_pattern
- decorator.py:scoped_invalidation_pattern
- decorator.py:_write_adapter
- decorator.py:_infer_resource_id
- decorator.py:_extract_data_inside_brackets
- decorator.py:_construct_data_dict
- decorator.py:_format_prefix
- decorator.py:_format_extra_data
- decorator.py:_delete_keys_by_pattern
- decorator.py:_build_cache_key
- decorator.py:_refresh_lock_key
- decorator.py:_claim_refresh_lock
- decorator.py:_await_refreshed_value
- decorator.py:_release_refresh_lock
- decorator.py:_try_get_cached
- decorator.py:cache
- index_policy.py:index_ttl
- keys.py:build_tenant_key
- keys.py:tenant_cache_key
- keys.py:tenant_cache_pattern
- patterns.py:_pattern_index_key
- patterns.py:register_key_patterns
- patterns.py:invalidate_by_pattern
- patterns.py:set_cache_with_patterns
- stampede.py:_make_lock_token
- stampede.py:_acquire_lock
- stampede.py:_release_lock
- stampede.py:get_with_stampede_protection
- stampede.py:_log_background_task_exception
- stampede.py:_refresh_cache_with_lock
- stampede.py:_refresh_cache
- tenant_index.py:_matches_prefix
- tenant_index.py:invalidate_tenant_cache
- tenant_index.py:_tenant_index_key
- tenant_index.py:_tenant_prefix_index_key
- tenant_index.py:add_to_tenant_index
- tenant_index.py:remove_from_tenant_index
- tenant_index.py:set_tenant_cache

## Invariants
- __init__.py:_BRACKET_PATTERN = re.compile('{(.*?)}')
- __init__.py:MAX_SCAN_ITERATIONS = 1000
- decorator.py:_CACHE_KEY_VERSION = 'v2'
- decorator.py:_REFRESH_CLAIM_TTL = 5
- decorator.py:_REFRESH_WAIT_TIMEOUT = 1.0
- decorator.py:_REFRESH_WAIT_BASE_DELAY = 0.05
- decorator.py:_REFRESH_WAIT_MAX_DELAY = 1.0
- decorator.py:_REFRESH_WAIT_JITTER = 0.25
- decorator.py:_NON_ID_ARG_NAMES = frozenset({'page', 'limit', 'offset', 'per_page', 'page_size
- decorator.py: raise _state.CacheIdentificationInferenceError
- decorator.py: raise ValueError(
- decorator.py: raise MissingClientError
- decorator.py: raise InvalidRequestError
- tenant_index.py:_DEFAULT_DATA_TTL = 3600

## Side Effects
- __init__.py: imports fastapi - FastAPI routing/middleware/response handling
- __init__.py: imports redis - Redis access

## Verification
- Run: `uv run pytest`
