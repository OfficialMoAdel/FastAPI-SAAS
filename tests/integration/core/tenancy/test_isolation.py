"""Tenant Isolation Unit Tests for Worker RLS Context.

Legacy skipped tests for the retired ``posts`` module (Phase 3.4.2) were removed.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app.core.worker.rls_context import job_bypass_context, job_tenant_context


class TestRLSContext:
    """Unit tests for RLS context in background workers."""

    @pytest.mark.asyncio
    async def test_job_tenant_context_yields_session_with_rls(self):
        """Verify job_tenant_context yields session and sets RLS."""
        mock_session = AsyncMock()
        mock_connection = AsyncMock()
        mock_session.connection.return_value = mock_connection

        mock_session_cm = MagicMock()
        mock_session_cm.__aenter__.return_value = mock_session
        mock_session_cm.__aexit__.return_value = None

        valid_uuid = "12345678-1234-5678-1234-567812345678"

        with patch("src.app.core.worker.rls_context.local_session", return_value=mock_session_cm):
            async with job_tenant_context(tenant_id=valid_uuid, user_id=456) as db:
                assert db is mock_session

                assert mock_connection.execute.called
                calls = mock_connection.execute.call_args_list

                tenant_set = False
                for call in calls:
                    args, kwargs = call
                    sql = args[0] if args else None
                    params = args[1] if len(args) > 1 else kwargs
                    if "app.current_tenant_id" in str(sql) and str(params.get("tenant_id")) == valid_uuid:
                        tenant_set = True
                assert tenant_set, "Tenant ID not set in RLS"

    @pytest.mark.asyncio
    async def test_job_bypass_context_yields_session_with_bypass(self):
        """Verify job_bypass_context yields session and sets bypass."""
        mock_session = AsyncMock()
        mock_connection = AsyncMock()
        mock_session.connection.return_value = mock_connection

        mock_session_cm = MagicMock()
        mock_session_cm.__aenter__.return_value = mock_session
        mock_session_cm.__aexit__.return_value = None

        with patch("src.app.core.worker.rls_context.local_session", return_value=mock_session_cm):
            async with job_bypass_context("Test Reason") as db:
                assert db is mock_session
                assert mock_connection.execute.called
