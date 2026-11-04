# rbac

## Overview
Component package containing __init__.py, catalog.py, crud.py, models.py, permissions_router.py, router.py, schemas.py, service.py.

## Interface
- catalog.py:PermissionCatalogReport
- catalog.py:_description
- catalog.py:missing_permission_slugs
- catalog.py:reconcile_permission_catalog
- catalog.py:migrate_successor_grants
- crud.py:CRUDRole
- crud.py:CRUDPermission
- crud.py:_rows_affected
- crud.py:CRUDAssociations
- models.py:Permission
- models.py:Role
- models.py:RolePermission
- models.py:UserRole
- permissions_router.py:list_permissions
- permissions_router.py:list_permissions [router.get('', response_model=PermissionList, dependencies=[Depends(requires_per]
- router.py:get_role_service
- router.py:list_roles
- router.py:get_role
- router.py:create_role
- router.py:update_role
- router.py:delete_role
- router.py:get_role_permissions
- router.py:add_permission_to_role
- router.py:remove_permission_from_role
- router.py:assign_role_to_user
- router.py:remove_role_from_user
- router.py:list_roles [router.get('', response_model=list[RoleRead], dependencies=[Depends(requires_per]
- router.py:get_role [router.get('/{role_id}', response_model=RoleRead, dependencies=[Depends(requires]
- router.py:create_role [router.post('', response_model=RoleRead, status_code=status.HTTP_201_CREATED, de]
- router.py:update_role [router.put('/{role_id}', response_model=RoleRead, dependencies=[Depends(requires]
- router.py:delete_role [router.delete('/{role_id}', status_code=status.HTTP_204_NO_CONTENT, dependencies]
- router.py:get_role_permissions [router.get('/{role_id}/permissions', response_model=list[PermissionRead], depend]
- router.py:add_permission_to_role [router.post('/{role_id}/permissions/{permission_slug}', status_code=status.HTTP_]
- router.py:remove_permission_from_role [router.delete('/{role_id}/permissions/{permission_slug}', status_code=status.HTT]
- router.py:assign_role_to_user [router.post('/{role_id}/users/{user_id}', status_code=status.HTTP_204_NO_CONTENT]
- router.py:remove_role_from_user [router.delete('/{role_id}/users/{user_id}', status_code=status.HTTP_204_NO_CONTE]
- schemas.py:PermissionBase
- schemas.py:PermissionRead
- schemas.py:RoleBase
- schemas.py:RoleCreate

## Invariants
- catalog.py:SUCCESSOR_SLUGS
- service.py:_L1_RBAC_CACHE
- service.py: raise ModelNotFoundError("Role", role_id)
- service.py: raise DuplicateError("name", role_in.name)
- service.py: raise ForbiddenError("System roles cannot be modified", reason="system_role")
- service.py: raise DuplicateError("name", role.name)
- service.py: raise ForbiddenError("System roles cannot be deleted", reason="system_role")
- service.py: raise ForbiddenError("System role permissions cannot be modified", reason="system_role")
- service.py: raise ModelNotFoundError("Permission", permission_slug)
- service.py: raise ForbiddenError("System roles cannot be assigned to users", reason="system_role")
- service.py: raise ModelNotFoundError("User", user_id)

## Side Effects
- permissions_router.py: imports fastapi - FastAPI routing/middleware/response handling
- service.py: imports redis - Redis access
- catalog.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- catalog.py: uses .commit( - commits database transactions

## Verification
- Run: `uv run pytest`
