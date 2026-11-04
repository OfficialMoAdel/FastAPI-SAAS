# users

## Overview
Component package containing __init__.py, cache.py, cache_keys.py, crud.py, directory.py, models.py, router.py, schemas.py, service.py, session_invalidation.py.

## Interface
- __init__.py:_users_token_version_lookup
- __init__.py:_users_tenant_lookup
- __init__.py:get_user_tenant_id
- __init__.py:register_users_security_lookups
- __init__.py:__getattr__
- cache.py:_user_cache_poison_key
- cache.py:_write_batch_poison_marker
- cache.py:_two_level_copy
- cache.py:assert_user_payload_shape
- cache.py:UserCacheInvalidator
- cache_keys.py:_require_tenant_id
- cache_keys.py:_user_cache_key
- cache_keys.py:_email_key
- cache_keys.py:_username_key
- cache_keys.py:_auth_info_key
- cache_keys.py:_user_email_cache_key
- cache_keys.py:_user_username_cache_key
- cache_keys.py:_user_auth_cache_key
- cache_keys.py:build_user_invalidation_delete_keys
- crud.py:CRUDUser
- directory.py:UserDirectory
- directory.py:get_user_directory
- models.py:User
- router.py:get_user_directory
- router.py:get_user_service
- router.py:write_user
- router.py:read_users
- router.py:read_users_me
- router.py:read_user
- router.py:patch_user
- router.py:put_user
- router.py:erase_user
- router.py:erase_db_user
- router.py:read_user_rate_limits
- router.py:read_user_tier
- router.py:patch_user_tier
- router.py:patch_user_status
- router.py:write_user [router.post('', response_model=UserRead, status_code=status.HTTP_201_CREATED, de]
- router.py:read_users [router.get('', response_model=UserList, dependencies=[Depends(requires_permissio]
- router.py:read_users_me [router.get('/me', response_model=UserReadPublic)]

## Invariants
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- cache.py:USER_CACHE_TTL = 300
- cache.py:AUTH_INFO_CACHE_TTL = 3600
- cache.py:_USER_INVALIDATION_POLICY = InvalidationPolicy(family='User', on_exhaustion=ExhaustionMa
- cache.py:_AUTH_INFO_L1_TTL = 8.0
- cache.py:_AUTH_INFO_L1_MAXSIZE = 2048
- cache.py:_AUTH_INFO_L1_INVALIDATION_CHANNEL = 'user_auth:l1_invalidate'
- cache.py: raise TypeError(
- cache.py: raise ValueError(
- cache_keys.py:USER_CACHE_PREFIX = 'user:profile'
- cache_keys.py:AUTH_INFO_CACHE_PREFIX = 'user:auth'
- directory.py: raise ModelNotFoundError("User", username)
- directory.py: raise ModelNotFoundError("User", email)
- directory.py: raise ModelNotFoundError("User", identifier)
- router.py: raise UnauthorizedError("Invalid user context")
- router.py: raise ModelNotFoundError("User", user_id)
- schemas.py:_PASSWORD_LOWERCASE_RE = re.compile('[a-z]')
- schemas.py:_PASSWORD_UPPERCASE_RE = re.compile('[A-Z]')
- schemas.py:_PASSWORD_DIGIT_RE = re.compile('\\d')
- schemas.py:_PASSWORD_SPECIAL_RE = re.compile('[^a-zA-Z0-9]')

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- __init__.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- service.py: uses .commit( - commits database transactions
- service.py: uses publish( - publishes events/messages

## Verification
- Run: `uv run pytest`
