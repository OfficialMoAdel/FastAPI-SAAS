"""Outbound storage client exceptions (P2-3 10.4).

Owned by ``clients/storage`` so storage adapters (S3, Azure, Local) can raise
``StorageBackendError`` without importing from ``src.app.modules.storage``
(preserving strict ``modules -> clients -> shared`` dependency direction).
"""

from __future__ import annotations

from src.app.shared.error_codes import ErrorCode
from src.app.shared.exceptions import AppException


class StorageError(AppException):
    """Base exception for all storage-related errors."""

    http_status = 500
    response_code = ErrorCode.INTERNAL_ERROR
    log_message = "Storage operation failed"
    log_error = True


class StorageBackendError(StorageError):
    """Raised when underlying storage provider I/O fails."""

    http_status = 502
    response_code = ErrorCode.STORAGE_BACKEND_ERROR
    public_message = "Storage provider error during file operation."
    log_message = "Storage backend error"
    log_error = True


__all__ = [
    "StorageBackendError",
    "StorageError",
]
