# tiers

## Overview
Component package containing __init__.py, entitlement.py, models.py, router.py, schemas.py, service.py.

## Interface
- __init__.py:__getattr__
- entitlement.py:Entitlement
- entitlement.py:resolve_entitlement
- entitlement.py:resolve_path_limit
- models.py:TierName
- models.py:Tier
- router.py:get_tier_service
- router.py:write_tier
- router.py:read_tiers
- router.py:read_tier
- router.py:patch_tier
- router.py:erase_tier
- router.py:write_tier [router.post('/tiers', response_model=TierRead, dependencies=[Depends(get_current]
- router.py:read_tiers [router.get('/tiers', response_model=PaginatedListResponse[TierRead])]
- router.py:read_tier [router.get('/tiers/{name}', response_model=TierRead)]
- router.py:patch_tier [router.patch('/tiers/{name}', response_model=MessageResponse, dependencies=[Depe]
- router.py:erase_tier [router.delete('/tiers/{name}', response_model=MessageResponse, dependencies=[Dep]
- schemas.py:TierBase
- schemas.py:Tier
- schemas.py:TierRead
- schemas.py:TierCreate
- schemas.py:TierCreateInternal
- schemas.py:TierUpdate
- schemas.py:TierUpdateInternal
- schemas.py:TierDelete
- service.py:TierService

## Invariants
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- entitlement.py:DEFAULT_ENTITLEMENT = Entitlement()
- entitlement.py:ENTITLEMENTS
- service.py:_TIER_INVALIDATION_POLICY = InvalidationPolicy(family='Tier', on_exhaustion=ExhaustionMa
- service.py: raise DuplicateError("name", tier_dict["name"])
- service.py: raise ModelNotFoundError("Tier", "new")
- service.py: raise ModelNotFoundError("Tier", tier_id)
- service.py: raise ModelNotFoundError("Tier", name)
- service.py: raise DuplicateError("name", f"renaming tier '{name}' is not supported; create a new tier instead")
- service.py: raise RuntimeError(f"Failed to check referential integrity for tier '{name}': {e}") from e
- service.py: raise DuplicateError(

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- entitlement.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
