# rate_limits

## Overview
Component package containing __init__.py, models.py, router.py, schemas.py, service.py.

## Interface
- __init__.py:_fetch_tier_policy_rows
- models.py:RateLimit
- router.py:get_rate_limit_service
- router.py:write_rate_limit
- router.py:read_rate_limits
- router.py:read_rate_limit
- router.py:patch_rate_limit
- router.py:erase_rate_limit
- router.py:write_rate_limit [router.post('/tiers/{tier_name}/rate-limits', response_model=RateLimitRead, depe]
- router.py:read_rate_limits [router.get('/tiers/{tier_name}/rate-limits', response_model=PaginatedListRespons]
- router.py:read_rate_limit [router.get('/tiers/{tier_name}/rate-limits/{id}', response_model=RateLimitRead)]
- router.py:patch_rate_limit [router.patch('/tiers/{tier_name}/rate-limits/{id}', response_model=MessageRespon]
- router.py:erase_rate_limit [router.delete('/tiers/{tier_name}/rate-limits/{id}', response_model=MessageRespo]
- schemas.py:RateLimitBase
- schemas.py:RateLimitInternal
- schemas.py:RateLimitRead
- schemas.py:RateLimitCreate
- schemas.py:RateLimitCreateInternal
- schemas.py:RateLimitUpdate
- schemas.py:RateLimitDelete
- service.py:RateLimitService

## Invariants
- service.py:_TIER_POLICY_CACHE_TTL = 3600
- service.py:_TIER_POLICY_GIVE_UP_SECONDS = 2.0
- service.py:_TIER_POLICY_LOCK_TTL_SECONDS = 10
- service.py:_RATE_LIMIT_INVALIDATION_POLICY = InvalidationPolicy(family='Rate limit', on_exhaustion=Exhaus
- service.py: raise DuplicateError("name", rate_limit_dict["name"])
- service.py: raise DuplicateError("path", f"Rate limit for path '{rate_limit_dict['path']}' already exists in this tier")
- service.py: raise ModelNotFoundError("RateLimit", "new")
- service.py: raise ModelNotFoundError("RateLimit", rate_limit_id)
- service.py: raise DuplicateError("name", values.name)

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- models.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
