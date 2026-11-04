# tenants

## Overview
Component package containing __init__.py, crud.py, models.py, router.py, schemas.py, service.py.

## Interface
- __init__.py:__getattr__
- models.py:Tenant
- router.py:get_tenant_service
- router.py:list_tenants
- router.py:create_tenant
- router.py:get_tenant
- router.py:update_tenant
- router.py:deactivate_tenant
- router.py:reactivate_tenant
- router.py:list_tenants [router.get('', response_model=TenantList, dependencies=[Depends(get_current_supe]
- router.py:create_tenant [router.post('', response_model=TenantResponse, status_code=status.HTTP_201_CREAT]
- router.py:get_tenant [router.get('/{tenant_id}', response_model=TenantResponse)]
- router.py:update_tenant [router.patch('/{tenant_id}', response_model=TenantResponse, dependencies=[Depend]
- router.py:deactivate_tenant [router.post('/{tenant_id}/deactivate', response_model=TenantResponse, dependenci]
- router.py:reactivate_tenant [router.post('/{tenant_id}/reactivate', response_model=TenantResponse, dependenci]
- schemas.py:TenantBase
- schemas.py:TenantCreate
- schemas.py:TenantUpdate
- schemas.py:TenantUpdateInternal
- schemas.py:TenantDelete
- schemas.py:TenantResponse
- schemas.py:TenantList
- schemas.py:TenantListResponse
- service.py:_tenant_to_dict
- service.py:_get_slug_cache_key
- service.py:TenantService

## Invariants
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- router.py: raise ForbiddenException("You do not have permission to access this tenant.")
- router.py: raise ForbiddenException("You do not have permission to update this tenant.")
- schemas.py:SLUG_PATTERN = re.compile('^[a-z0-9][a-z0-9-]*[a-z0-9]$')
- schemas.py:RESERVED_SLUGS = frozenset({'host', 'admin', 'api'})
- schemas.py: raise ValueError("Slug must be lowercase alphanumeric with hyphens, starting and ending with alphanumeric")
- schemas.py: raise ValueError(f"Slug '{v}' is reserved and cannot be used")
- schemas.py: raise ValueError("Name cannot be empty or whitespace only")
- service.py:_TENANT_INVALIDATION_POLICY = InvalidationPolicy(family='Tenant', on_exhaustion=Exhaustion
- service.py: raise DuplicateError("slug", tenant.slug)
- service.py: raise ModelNotFoundError("Tenant", tenant_id)

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- models.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- service.py: uses .commit( - commits database transactions

## Verification
- Run: `uv run pytest`
