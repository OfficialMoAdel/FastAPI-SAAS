from __future__ import annotations

"""Azure Blob Storage provider implementation.

This module implements the StorageProvider interface for Azure Blob Storage,
providing async upload, download, delete, and signed URL generation.

Usage:
    from src.app.clients.storage.azure_storage import AzureBlobStorage

    storage = AzureBlobStorage(connection_string="...", container_name="files")
    result = await storage.upload(file, "path/to/file.pdf", "application/pdf")
"""


import asyncio
import posixpath
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import BinaryIO

from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import BlobSasPermissions, ContentSettings, generate_blob_sas
from azure.storage.blob.aio import BlobServiceClient, ContainerClient

from src.app.clients.storage.interfaces import StorageProvider, StorageResult
from src.app.core.logger import get_logger

logger = get_logger(__name__)


class AzureBlobStorage(StorageProvider):
    """Azure Blob Storage implementation of StorageProvider.

    Attributes:
        connection_string: Azure Storage connection string.
        container_name: Name of the blob container.
    """

    def __init__(self, connection_string: str, container_name: str) -> None:
        """Initialize Azure Blob Storage provider.

        Args:
            connection_string: Azure Storage connection string.
            container_name: Name of the blob container to use.
        """
        self._connection_string = connection_string
        self._container_name = container_name
        self._service_client: BlobServiceClient | None = None

        # Cache parsed connection string values to avoid repeated parsing
        self._account_name = self._parse_account_name(connection_string)
        self._account_key = self._parse_account_key(connection_string)

    async def _get_container_client(self) -> ContainerClient:
        """Get or create container client.

        Returns:
            ContainerClient for the configured container.
        """
        if self._service_client is None:
            self._service_client = BlobServiceClient.from_connection_string(self._connection_string)
        return self._service_client.get_container_client(self._container_name)

    @staticmethod
    def _validate_blob_path(path: str) -> str:
        """Validate and normalize Azure blob path against traversal/absolute-path escapes (P1-7 10.3 + P1 R1-03)."""
        if not path or path.startswith("/") or path.startswith("\\") or "\\" in path or "//" in path:
            raise ValueError(f"Invalid blob path: {path!r}")
        if any(seg == ".." for seg in path.split("/")):
            raise ValueError(f"Invalid blob path: {path!r}")
        normalized = posixpath.normpath(path)
        if normalized in (".", "..") or normalized.startswith("..") or "/../" in f"/{normalized}/":
            raise ValueError(f"Invalid blob path: {path!r}")
        if ".." in normalized.split("/"):
            raise ValueError(f"Invalid blob path: {path!r}")
        return normalized

    async def upload(
        self,
        file: BinaryIO,
        path: str,
        mime_type: str,
    ) -> StorageResult:
        """Upload a file to Azure Blob Storage."""
        try:
            safe_path = self._validate_blob_path(path)
            container = await self._get_container_client()
            blob_client = container.get_blob_client(safe_path)

            uploaded_bytes = 0

            # Stream the file in chunks to prevent memory exhaustion
            async def file_chunk_generator() -> AsyncGenerator[bytes]:
                nonlocal uploaded_bytes
                while True:
                    chunk = await asyncio.to_thread(file.read, 1024 * 1024)  # 1MB chunks
                    if not chunk:
                        break
                    uploaded_bytes += len(chunk)
                    yield chunk

            size: int | None = getattr(file, "size", None)
            if hasattr(file, "seek"):
                try:
                    await asyncio.to_thread(file.seek, 0)
                except (OSError, ValueError):
                    pass
                if size is None:
                    current_pos = await asyncio.to_thread(file.tell)
                    await asyncio.to_thread(file.seek, 0, 2)
                    end_pos = await asyncio.to_thread(file.tell)
                    size = end_pos - current_pos
                    await asyncio.to_thread(file.seek, current_pos)

            # Upload with content type
            await blob_client.upload_blob(
                file_chunk_generator(),
                length=size,
                overwrite=True,
                content_settings=ContentSettings(content_type=mime_type),
            )

            # P1 (R1-39): Never substitute declared ``size`` when 0 bytes were
            # actually streamed for a non-empty declaration; report ``None`` so
            # StorageService refuses to record an unverified/empty upload.
            actual_size = uploaded_bytes if (uploaded_bytes > 0 or size == 0) else None
            logger.info("Uploaded blob", path=safe_path, size=actual_size)
            return StorageResult(success=True, path=safe_path, size=actual_size)

        except Exception as e:
            logger.error("Failed to upload blob", path=path, error=e)
            return StorageResult(success=False, path=path, error=str(e))

    async def download(self, path: str) -> AsyncGenerator[bytes]:
        """Download a file from Azure Blob Storage."""
        safe_path = self._validate_blob_path(path)
        container = await self._get_container_client()
        blob_client = container.get_blob_client(safe_path)

        try:
            stream = await blob_client.download_blob()
        except ResourceNotFoundError as exc:
            raise FileNotFoundError(safe_path) from exc
        async for chunk in stream.chunks():
            yield chunk

    async def delete(self, path: str) -> StorageResult:
        """Delete a file from Azure Blob Storage."""
        try:
            safe_path = self._validate_blob_path(path)
            container = await self._get_container_client()
            blob_client = container.get_blob_client(safe_path)
            await blob_client.delete_blob()

            logger.info("Deleted blob:", path=safe_path)
            return StorageResult(success=True, path=safe_path)

        except ResourceNotFoundError:
            logger.warning("Blob not found for deletion:", path=path)
            return StorageResult(success=True, path=path)  # Idempotent delete

        except Exception as e:
            logger.error("Failed to delete blob", path=path, error=e)
            return StorageResult(success=False, path=path, error=str(e))

    async def exists(self, path: str) -> bool:
        """Check if a blob exists."""
        try:
            safe_path = self._validate_blob_path(path)
            container = await self._get_container_client()
            blob_client = container.get_blob_client(safe_path)
            await blob_client.get_blob_properties()
            return True
        except ResourceNotFoundError:
            return False

    async def get_url(self, path: str, expires_in: int = 3600) -> str:
        """Get a signed URL (SAS token) for temporary access."""
        safe_path = self._validate_blob_path(path)
        container = await self._get_container_client()
        blob_client = container.get_blob_client(safe_path)

        # Use cached account name and key (parsed once in __init__)
        # Generate SAS token
        sas_token = generate_blob_sas(
            account_name=self._account_name,
            container_name=self._container_name,
            blob_name=safe_path,
            account_key=self._account_key,
            permission=BlobSasPermissions(read=True),
            expiry=datetime.now(UTC) + timedelta(seconds=expires_in),
            # P2-5: force download — bearer SAS URLs must not render
            # tenant-controlled content (e.g. SVG) inline.
            content_disposition="attachment",
        )

        return f"{blob_client.url}?{sas_token}"

    @staticmethod
    def _parse_account_name(connection_string: str) -> str:
        """Parse account name from connection string.

        Args:
            connection_string: Azure Storage connection string.

        Returns:
            Account name extracted from connection string.

        Raises:
            ValueError: If AccountName not found in connection string.
        """
        for part in connection_string.split(";"):
            if part.startswith("AccountName="):
                return part.split("=", 1)[1]
        raise ValueError("AccountName not found in connection string")

    @staticmethod
    def _parse_account_key(connection_string: str) -> str:
        """Parse account key from connection string.

        Args:
            connection_string: Azure Storage connection string.

        Returns:
            Account key extracted from connection string.

        Raises:
            ValueError: If AccountKey not found in connection string.
        """
        for part in connection_string.split(";"):
            if part.startswith("AccountKey="):
                return part.split("=", 1)[1]
        raise ValueError("AccountKey not found in connection string")

    async def validate_connection(self) -> bool:
        """Validate storage connection by attempting to access the container.

        Returns:
            True if connection is valid, False otherwise.
        """
        try:
            container = await self._get_container_client()
            await container.get_container_properties()
            return True
        except Exception as e:
            logger.error("Azure connection validation failed", error=e)
            return False

    async def close(self) -> None:
        """Close the storage client connections."""
        if self._service_client:
            await self._service_client.close()
            self._service_client = None


__all__ = ["AzureBlobStorage"]
