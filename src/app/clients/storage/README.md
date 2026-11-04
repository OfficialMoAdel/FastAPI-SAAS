# storage

## Overview
Component package containing __init__.py, azure_storage.py, interfaces.py, local_storage.py, provider_type.py, registry.py, s3_storage.py.

## Interface
- __init__.py:__getattr__
- azure_storage.py:AzureBlobStorage
- interfaces.py:StorageResult
- interfaces.py:StorageProvider
- local_storage.py:LocalStorage
- provider_type.py:StorageProviderType
- registry.py:StorageProviderRegistry
- registry.py:_s3_factory
- registry.py:_azure_factory
- registry.py:_local_factory
- s3_storage.py:S3Storage

## Invariants
- __init__.py:_LAZY
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- azure_storage.py: raise ValueError("AccountName not found in connection string")
- azure_storage.py: raise ValueError("AccountKey not found in connection string")
- local_storage.py:CHUNK_SIZE = 64 * 1024
- local_storage.py: raise ValueError("Invalid path: directory traversal detected")
- registry.py: raise ValueError(f"Unknown provider: {provider_type}")
- registry.py: raise TypeError(
- registry.py: raise ValueError(f"S3 storage credentials missing required key: {e}") from e
- registry.py: raise ValueError(
- registry.py: raise ValueError(f"Azure storage credentials missing required key: {e}") from e
- registry.py: raise ValueError(f"Local storage credentials missing required key: {e}") from e
- s3_storage.py: raise ValueError("Invalid S3 key: must be relative and not empty")
- s3_storage.py: raise ValueError("Invalid S3 key: directory traversal detected")
- s3_storage.py: raise StorageBackendError(f"Failed to generate presigned URL: {e}") from e

## Side Effects
- azure_storage.py: imports azure - Azure Blob Storage calls
- registry.py: imports boto3 - AWS S3 calls
- local_storage.py: uses open( - file I/O via open()

## Verification
- Run: `uv run pytest`
