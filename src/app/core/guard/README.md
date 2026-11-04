# guard

## Overview
Component package containing __init__.py, ip_rules.py, ordering.py.

## Interface
- ip_rules.py:IpRules
- ip_rules.py:get_redis_client
- ip_rules.py:invalidate_ip_status_cache
- ip_rules.py:IPFilterService
- ip_rules.py:RedisIpRules
- ordering.py:_request_timer_enabled
- ordering.py:_entry
- ordering.py:resolve_guard_order
- ordering.py:_cors_kwargs

## Invariants
- ip_rules.py:_IP_STATUS_NEGATIVE_TTL = 5
- ordering.py:GUARD_ORDER

## Side Effects
- ip_rules.py: imports redis - Redis access
- ordering.py: uses os.environ - reads/writes process environment variables

## Verification
- Run: `uv run pytest`
