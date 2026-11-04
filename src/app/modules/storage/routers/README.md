# routers

## Overview
Component package containing __init__.py, files.py, settings.py.

## Interface
- files.py:get_storage
- files.py:get_file_service
- files.py:upload_file
- files.py:list_files
- files.py:get_quota
- files.py:download_file
- files.py:get_file_info
- files.py:get_signed_url
- files.py:update_file
- files.py:delete_file
- files.py:upload_file [router.post('/upload', response_model=FileUploadResponse, status_code=status.HTT]
- files.py:list_files [router.get('', response_model=FileList, dependencies=[Depends(requires_permissio]
- files.py:get_quota [router.get('/quota', response_model=QuotaResponse, dependencies=[Depends(require]
- files.py:download_file [router.get('/{file_id}', response_class=StreamingResponse, dependencies=[Depends]
- files.py:get_file_info [router.get('/{file_id}/info', response_model=FileRead, dependencies=[Depends(req]
- files.py:get_signed_url [router.get('/{file_id}/url', response_model=SignedUrlResponse, dependencies=[Dep]
- files.py:update_file [router.patch('/{file_id}', response_model=FileRead, dependencies=[Depends(requir]
- files.py:delete_file [router.delete('/{file_id}', status_code=status.HTTP_204_NO_CONTENT, response_cla]
- settings.py:get_storage_admin
- settings.py:get_storage_settings_service
- settings.py:get_storage_settings
- settings.py:create_storage_settings
- settings.py:update_storage_settings
- settings.py:get_storage_settings [router.get('', response_model=StorageSettingsRead, dependencies=[Depends(require]
- settings.py:create_storage_settings [router.post('', response_model=StorageSettingsRead, status_code=status.HTTP_201_]
- settings.py:update_storage_settings [router.patch('', response_model=StorageSettingsRead, status_code=status.HTTP_200]

## Invariants
- files.py:MAX_ORIGINAL_NAME_LENGTH = 255
- settings.py: raise StorageNotConfiguredError("Storage settings not configured for this tenant")
- settings.py: raise DuplicateError(
- settings.py: raise ValidationError("Invalid storage settings payload.") from e

## Side Effects
- files.py: imports fastapi - FastAPI routing/middleware/response handling
- files.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
