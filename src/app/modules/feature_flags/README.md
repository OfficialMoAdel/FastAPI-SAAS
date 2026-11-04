# feature_flags

## Overview
Component package containing __init__.py, crud.py, models.py, router.py, schemas.py, service.py.

## Interface
- models.py:FeatureFlag
- models.py:FeatureFlagOverride
- router.py:get_feature_flag_service
- router.py:list_feature_flags
- router.py:check_feature_flag
- router.py:update_feature_flag
- router.py:delete_feature_flag
- router.py:bulk_update_flags
- router.py:list_feature_flags [router.get('', response_model=FeatureFlagsResponse, dependencies=[Depends(requir]
- router.py:check_feature_flag [router.get('/{flag_name}', response_model=FeatureFlagCheckResponse, dependencies]
- router.py:update_feature_flag [router.patch('/{flag_name}', response_model=FeatureFlagCheckResponse, dependenci]
- router.py:delete_feature_flag [router.delete('/{flag_name}', status_code=status.HTTP_204_NO_CONTENT, dependenci]
- router.py:bulk_update_flags [router.put('/bulk', response_model=FeatureFlagsResponse, dependencies=[Depends(r]
- schemas.py:FeatureFlagsResponse
- schemas.py:FeatureFlagCheckResponse
- schemas.py:FeatureFlagUpdateRequest
- schemas.py:FeatureFlagBulkUpdateRequest
- schemas.py:FeatureFlagBase
- schemas.py:FeatureFlagCreate
- schemas.py:FeatureFlagUpdate
- schemas.py:FeatureFlagRead
- schemas.py:FeatureFlagList
- schemas.py:FeatureFlagOverrideBase
- schemas.py:FeatureFlagOverrideCreate
- schemas.py:FeatureFlagOverrideUpdate
- schemas.py:FeatureFlagOverrideRead
- service.py:parse_flag_bool
- service.py:_override_effective_value
- service.py:_with_flag_lock
- service.py:reset_feature_flag_locks
- service.py:FeatureFlagService
- service.py:warm_feature_flags

## Invariants
- service.py:T = TypeVar('T')
- service.py:CACHE_TTL = 300
- service.py:_FLAG_LOCK_CAP = 4096
- service.py: raise ModelNotFoundError("FeatureFlag", key)
- service.py: raise ModelNotFoundError("FeatureFlag", data.key)
- service.py: raise ModelNotFoundError("FeatureFlag", flag_id)
- service.py: raise ModelNotFoundError("Tenant", tenant_id)
- service.py: raise ModelNotFoundError("FeatureFlag", flag_name)

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- models.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- service.py: uses .commit( - commits database transactions

## Verification
- Run: `uv run pytest`
