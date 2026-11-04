# storage

## Overview
Component package containing __init__.py, admin.py, errors.py, metrics.py, models.py, router.py, schemas.py, service.py. Child subdirectories: routers.

## Interface
- __init__.py:__getattr__
- admin.py:ResolvedStorage
- admin.py:StorageAdminService
- admin.py:close_cached_providers
- errors.py:StorageError
- errors.py:StorageNotConfiguredError
- errors.py:InvalidCredentialsError
- errors.py:FileEntityNotFoundError
- errors.py:FileTypeNotAllowedError
- errors.py:QuotaExceededError
- errors.py:StorageBackendError
- metrics.py:StorageMetricsLabels
- metrics.py:StorageMetrics
- models.py:StorageSettings
- models.py:File
- schemas.py:StorageProviderType
- schemas.py:S3Credentials
- schemas.py:AzureCredentials
- schemas.py:LocalCredentials
- schemas.py:_storage_root
- schemas.py:StorageSettingsBase
- schemas.py:StorageSettingsCreate
- schemas.py:StorageSettingsUpdate
- schemas.py:StorageSettingsRead
- schemas.py:FileUploadResponse
- schemas.py:FileRead
- schemas.py:FileUpdate
- schemas.py:FileList
- schemas.py:FileListResponse
- schemas.py:SignedUrlResponse
- schemas.py:QuotaResponse
- service.py:Download
- service.py:StoredObject
- service.py:StorageService
- [routers](./routers/README.md)

## Invariants
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- admin.py:_PROVIDER_CACHE
- admin.py:_CREDENTIAL_PROBE_TIMEOUT = 10.0
- admin.py: raise StorageNotConfiguredError("Storage not configured. Contact your tenant administrator.")
- admin.py: raise DuplicateError(
- admin.py: raise InvalidCredentialsError(
- admin.py: raise InvalidCredentialsError("S3 credentials required for S3 provider")
- admin.py: raise InvalidCredentialsError("Azure credentials required for Azure provider")
- admin.py: raise InvalidCredentialsError("Local credentials required for Local provider")
- admin.py: raise ValueError(f"Unknown provider: {data.provider}")
- admin.py: raise InvalidCredentialsError(f"Failed to validate {provider.value} credentials: {e}") from e
- schemas.py: raise ValueError("base_path must be an absolute path")
- schemas.py: raise ValueError("base_path must not contain parent '..' segments")
- schemas.py: raise ValueError("base_path could not be resolved") from e
- schemas.py: raise ValueError(
- service.py: raise QuotaExceededError(f"File size {size_bytes} exceeds limit of {resolved.max_file_size_mb}MB")
- service.py: raise FileTypeNotAllowedError(
- service.py: raise FileTypeNotAllowedError("Invalid file content: missing expected file signature.")
- service.py: raise FileTypeNotAllowedError(f"Spoofed file detected. Actual type '{actual_mime}' is not allowed.")
- service.py: raise QuotaExceededError(f"File count limit reached ({resolved.max_file_count} files)")

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- admin.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- admin.py: uses .commit( - commits database transactions

## Verification
- Run: `uv run pytest`
