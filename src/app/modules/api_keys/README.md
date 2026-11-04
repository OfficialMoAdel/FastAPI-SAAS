# api_keys

## Overview
Component package containing __init__.py, models.py, router.py, schemas.py, service.py.

## Interface
- models.py:APIKey
- router.py:_get_api_key_service
- router.py:create_api_key
- router.py:list_api_keys
- router.py:revoke_api_key
- router.py:rotate_api_key
- router.py:create_api_key [router.post('', response_model=APIKeyResponse, status_code=status.HTTP_201_CREAT]
- router.py:list_api_keys [router.get('', response_model=APIKeyList)]
- router.py:revoke_api_key [router.delete('/{key_id}', response_model=APIKeyRevokeResponse)]
- router.py:rotate_api_key [router.post('/{key_id}/rotate', response_model=APIKeyRotateResponse)]
- schemas.py:APIKeyBase
- schemas.py:APIKeyCreate
- schemas.py:APIKeyRead
- schemas.py:APIKeyResponse
- schemas.py:APIKeyList
- schemas.py:APIKeyListResponse
- schemas.py:APIKeyRevokeResponse
- schemas.py:APIKeyRotateResponse
- service.py:APIKeyService
- service.py:get_api_key_service

## Invariants
- service.py:MAX_GRACE_PERIOD_DAYS
- service.py: raise ModelNotFoundError("User", target_user_id)
- service.py: raise ForbiddenError(f"User {target_user_id} is not active and cannot hold an API key")
- service.py: raise DuplicateError("name", api_key_data.name)
- service.py: raise DuplicateError("name", api_key_data.name) from None
- service.py: raise ModelNotFoundError("APIKey", key_id)
- service.py: raise ForbiddenError("Cannot rotate a revoked key")
- service.py: raise DuplicateError("name", new_name)
- service.py: raise DuplicateError("name", new_name) from None

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- models.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- service.py: uses .commit( - commits database transactions

## Verification
- Run: `uv run pytest`
