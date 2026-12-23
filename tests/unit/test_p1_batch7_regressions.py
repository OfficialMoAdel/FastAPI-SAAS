"""Regression tests for P1 Batch 7 (9.1, 9.2, 9.3, 10.2, 10.3)."""

from __future__ import annotations

import io
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.app.clients.storage.azure_storage import AzureBlobStorage
from src.app.core.tenancy.context import TenantContext
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.modules.ai.completion import ChatCompletionService
from src.app.modules.ai.quotas import truncate_context
from src.app.modules.storage.service import StorageService

# ---------------------------------------------------------------------------
# 9.1: Fallback provider resolves compatible default_model instead of primary
# ---------------------------------------------------------------------------


class TestP1791FallbackModelResolution:
    def test_prefers_provider_default_model_and_falls_back_to_provider_map(self) -> None:
        explicit_provider = SimpleNamespace(provider_name="openai", default_model="gpt-4o-mini")
        assert ChatCompletionService._resolve_fallback_model(explicit_provider, "gemma3") == "gpt-4o-mini"

        mapped_provider = SimpleNamespace(provider_name="anthropic", default_model=None)
        assert (
            ChatCompletionService._resolve_fallback_model(mapped_provider, "gemma3")
            == "claude-3-5-haiku-latest"
        )

        unknown_provider = SimpleNamespace(provider_name="custom", default_model=None)
        assert ChatCompletionService._resolve_fallback_model(unknown_provider, "gemma3") == "gemma3"


# ---------------------------------------------------------------------------
# 9.2: truncate_context never returns [] when messages is non-empty
# ---------------------------------------------------------------------------


class TestP1792TruncateContextNonEmpty:
    def test_returns_newest_message_when_budget_smaller_than_newest_turn(self) -> None:
        messages = [
            {"role": "user", "content": "old message"},
            {"role": "user", "content": "x" * 5000},
        ]
        result = truncate_context(messages, max_tokens=200, reserve_for_response=150)
        assert result == [messages[-1]]


# ---------------------------------------------------------------------------
# 9.3: _save_response retries do not duplicate assistant message
# ---------------------------------------------------------------------------


class TestP1793StreamRetryDeduplication:
    @pytest.mark.asyncio
    async def test_persist_assistant_message_respects_persist_message_flag(self) -> None:
        db = AsyncMock()
        svc = ChatCompletionService(db)

        @asynccontextmanager
        async def _session_ctx():
            yield AsyncMock()

        mock_msg_svc = MagicMock()
        mock_msg_svc.add_message = AsyncMock()
        mock_sessions_crud = MagicMock()
        mock_sessions_crud.update = AsyncMock()

        with (
            bound_tenant(TenantContext(tenant_id=uuid4(), tenant_slug="ai", tenant_name="AI", is_active=True)),
            patch("src.app.modules.ai.completion.local_session", _session_ctx),
            patch("src.app.modules.ai.completion.ChatMessageService", return_value=mock_msg_svc),
            patch("src.app.modules.ai.completion.crud_chat_sessions", mock_sessions_crud),
        ):
            await svc._persist_assistant_message(1, "hello", 10, persist_message=True)
            await svc._persist_assistant_message(1, "hello", 10, persist_message=False)

        mock_msg_svc.add_message.assert_awaited_once()
        assert mock_sessions_crud.update.await_count == 2


# ---------------------------------------------------------------------------
# 10.2: StorageService persists effective_mime and rolls back db on failure
# ---------------------------------------------------------------------------


class TestP17102StorageUploadRollbackAndMime:
    @pytest.mark.asyncio
    async def test_upload_file_rolls_back_db_when_commit_fails(self) -> None:
        db = AsyncMock()
        db.add = MagicMock()
        db.commit = AsyncMock(side_effect=RuntimeError("db commit boom"))
        svc = StorageService(db)

        provider = MagicMock()
        provider.upload = AsyncMock(return_value=SimpleNamespace(success=True, size=6, error=None))
        provider.delete = AsyncMock(return_value=SimpleNamespace(success=True, error=None))

        resolved = SimpleNamespace(
            provider=provider,
            provider_name="local",
            allowed_file_types=["image/png", "image/jpeg"],
            max_file_count=100,
            max_file_size_mb=10,
            storage_quota_bytes=10_000_000,
        )

        file_obj = io.BytesIO(b"\x89PNG\r\n")

        with (
            patch.object(svc.admin, "resolve", AsyncMock(return_value=resolved)),
            patch("filetype.guess", return_value=SimpleNamespace(mime="image/png")),
            patch.object(svc, "_get_quota_stats", AsyncMock(return_value=(0, 0))),
            patch.object(svc, "_increment_quota_counters", AsyncMock()),
            patch("src.app.modules.storage.service.storage_metrics.record_upload"),
            pytest.raises(RuntimeError, match="db commit boom"),
        ):
            await svc.upload_file(
                tenant_id=uuid4(),
                user_id=1,
                file=file_obj,
                filename="avatar.jpg",
                mime_type="image/jpeg",
                size_bytes=6,
            )

        assert db.rollback.await_count >= 1
        provider.delete.assert_awaited_once()


# ---------------------------------------------------------------------------
# 10.3: AzureBlobStorage path traversal guard, seek(0), and byte counter
# ---------------------------------------------------------------------------


class TestP17103AzureBlobStorageHardening:
    def test_validate_blob_path_rejects_traversal_and_leading_slash(self) -> None:
        for bad in ("../secret", "a/../b", "/abs/path", "\\win\\path", ""):
            with pytest.raises(ValueError, match="Invalid blob path"):
                AzureBlobStorage._validate_blob_path(bad)

        assert AzureBlobStorage._validate_blob_path("tenants/1/files/a.bin") == "tenants/1/files/a.bin"

    @pytest.mark.asyncio
    async def test_upload_seeks_to_zero_and_returns_actual_streamed_bytes(self) -> None:
        storage = AzureBlobStorage(
            connection_string="AccountName=acct;AccountKey=a2V5;",
            container_name="files",
        )
        uploaded_chunks: list[bytes] = []

        blob_client = MagicMock()

        async def _upload_blob(stream: Any, **kwargs: Any) -> None:
            async for chunk in stream:
                uploaded_chunks.append(chunk)

        blob_client.upload_blob = AsyncMock(side_effect=_upload_blob)
        container = MagicMock()
        container.get_blob_client.return_value = blob_client

        buf = io.BytesIO(b"abcdef")
        buf.seek(3)

        with patch.object(storage, "_get_container_client", AsyncMock(return_value=container)):
            res = await storage.upload(buf, "tenants/1/files/doc.txt", "text/plain")

        assert res.success is True
        assert res.size == 6
        assert b"".join(uploaded_chunks) == b"abcdef"
