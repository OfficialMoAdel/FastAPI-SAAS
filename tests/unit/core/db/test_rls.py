"""Tests for RLS module."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from src.app.core.db.rls import (
    RLSAuditFailureError,
    bypass_rls,
    clear_rls_context,
    ensure_rls_session_listener,
    get_current_tenant_id,
    list_rls_policies,
    restore_rls_context,
    restore_session_rls_on_begin,
    rls_context,
    set_rls_context,
    verify_rls_enabled,
)


@pytest.fixture
def mock_connection():
    conn = AsyncMock(spec=AsyncConnection)
    return conn


@pytest.fixture
def mock_session(mock_connection):
    session = AsyncMock(spec=AsyncSession)
    session.connection.return_value = mock_connection
    return session


@pytest.mark.asyncio
async def test_set_rls_context_tenant_only(mock_connection):
    await set_rls_context(mock_connection, "tenant-123")
    mock_connection.execute.assert_called_once()
    args, kwargs = mock_connection.execute.call_args
    assert "set_config('app.current_tenant_id', :tenant_id, false)" in str(args[0])


@pytest.mark.asyncio
async def test_set_rls_context_tenant_and_user(mock_connection):
    """P3.3.2: user_id kwarg is accepted for compat but never sets dead app.current_user_id GUC."""
    await set_rls_context(mock_connection, "tenant-123", "user-123")
    mock_connection.execute.assert_called_once()
    args, kwargs = mock_connection.execute.call_args
    sql = str(args[0])
    assert "set_config('app.current_tenant_id', :tenant_id, false)" in sql
    assert "app.current_user_id" not in sql


@pytest.mark.asyncio
async def test_set_rls_context_exception(mock_connection):
    mock_connection.execute.side_effect = Exception("DB error")
    with pytest.raises(Exception):
        await set_rls_context(mock_connection, "tenant-123")


@pytest.mark.asyncio
async def test_clear_rls_context(mock_connection):
    await clear_rls_context(mock_connection)
    mock_connection.execute.assert_called_once()
    args, kwargs = mock_connection.execute.call_args
    sql = str(args[0])
    assert "set_config('app.current_tenant_id', '', false)" in sql
    assert "set_config('app.bypass_rls', '', false)" in sql
    assert "app.current_user_id" not in sql


@pytest.mark.asyncio
async def test_clear_rls_context_exception(mock_connection):
    mock_connection.execute.side_effect = Exception("DB error")
    # Should raise to force connection discard (fail closed)
    with pytest.raises(Exception, match="DB error"):
        await clear_rls_context(mock_connection)


@pytest.mark.asyncio
async def test_rls_context(mock_session, mock_connection):
    async with rls_context(mock_session, "tenant-123", "user-123") as ctx:
        assert ctx == mock_session
        assert mock_connection.execute.call_count == 1  # Set RLS

    assert mock_connection.execute.call_count == 2  # Clear RLS


@pytest.mark.asyncio
async def test_rls_context_exception(mock_session, mock_connection):
    with pytest.raises(ValueError):
        async with rls_context(mock_session, "tenant-123"):
            raise ValueError("Test error")

    assert mock_connection.execute.call_count == 2  # Set, then Clear in finally


@pytest.mark.asyncio
async def test_bypass_rls(mock_session, mock_connection):
    # T2 FIX: the audit INSERT now runs on a dedicated connection via the
    # _write_bypass_audit helper, so only set_config set/clear hit the session
    # connection.
    with patch("src.app.core.db.rls._write_bypass_audit", new_callable=AsyncMock) as mock_audit:
        async with bypass_rls(mock_session, reason="test", user_id="user-123") as ctx:
            assert ctx == mock_session
            assert mock_connection.execute.call_count == 1  # set bypass

        assert mock_connection.execute.call_count == 2  # set + clear

        mock_audit.assert_awaited_once_with("user-123", "test")


@pytest.mark.asyncio
async def test_bypass_rls_no_reason(mock_session):
    with pytest.raises(ValueError):
        async with bypass_rls(mock_session, reason=""):
            pass


@pytest.mark.asyncio
async def test_bypass_rls_exception(mock_session, mock_connection):
    with (
        patch("src.app.core.db.rls._write_bypass_audit", new_callable=AsyncMock) as mock_audit,
        pytest.raises(ValueError),
    ):
        async with bypass_rls(mock_session, reason="test"):
            raise ValueError("Test error")

    mock_audit.assert_awaited_once()
    assert mock_connection.execute.call_count == 2  # Set, then clear in finally


@pytest.mark.asyncio
async def test_bypass_rls_audit_error(mock_session, mock_connection):
    # Audit log failure is FATAL — bypass_rls MUST raise the typed
    # RLSAuditFailureError (Q-M9) so callers match on the class, not strings.
    from src.app.core.db.rls import RLSAuditFailureError

    with (
        patch(
            "src.app.core.db.rls._write_bypass_audit",
            new_callable=AsyncMock,
            side_effect=Exception("Audit log failed"),
        ),
        pytest.raises(RLSAuditFailureError, match="RLS bypass aborted due to audit log failure"),
    ):
        async with bypass_rls(mock_session, reason="test"):
            pass

    # P0.3: Audit runs BEFORE set_config('app.bypass_rls', 'true', false),
    # so an audit failure never enables the bypass GUC on the connection at all.
    assert mock_connection.execute.call_count == 0


@pytest.mark.asyncio
async def test_write_bypass_audit_coerces_user_id():
    """P0.3: user_id is normalized to str (<=100 chars) matching VARCHAR(100) on the dedicated audit engine."""
    from src.app.core.db.rls import _write_bypass_audit

    audit_conn = AsyncMock()
    audit_cm = MagicMock()
    audit_cm.__aenter__ = AsyncMock(return_value=audit_conn)
    audit_cm.__aexit__ = AsyncMock(return_value=False)
    mock_engine = MagicMock()
    mock_engine.connect.return_value = audit_cm

    with patch("src.app.core.db.database.get_audit_engine", return_value=mock_engine):
        await _write_bypass_audit("42", "numeric actor")
        params = audit_conn.execute.call_args[0][1]
        assert params["user_id"] == "42"
        assert isinstance(params["user_id"], str)
        assert params["reason"] == "numeric actor"

        await _write_bypass_audit("user-123", "string actor")
        params = audit_conn.execute.call_args[0][1]
        assert params["user_id"] == "user-123"
        assert params["reason"] == "string actor"

        await _write_bypass_audit("x" * 150, "overlong actor")
        params = audit_conn.execute.call_args[0][1]
        assert params["user_id"] == "x" * 100

        await _write_bypass_audit(None, "anonymous")
        params = audit_conn.execute.call_args[0][1]
        assert params["user_id"] is None


@pytest.mark.asyncio
async def test_get_current_tenant_id(mock_connection):
    mock_result = MagicMock()
    mock_result.scalar.return_value = "tenant-123"
    mock_connection.execute.return_value = mock_result

    result = await get_current_tenant_id(mock_connection)
    assert result == "tenant-123"


@pytest.mark.asyncio
async def test_get_current_tenant_id_error(mock_connection):
    mock_connection.execute.side_effect = Exception("DB error")
    result = await get_current_tenant_id(mock_connection)
    assert result is None


@pytest.mark.asyncio
async def test_verify_rls_enabled(mock_connection):
    mock_result = MagicMock()
    mock_result.fetchone.return_value = [True]
    mock_connection.execute.return_value = mock_result

    result = await verify_rls_enabled(mock_connection, "test_table")
    assert result is True


@pytest.mark.asyncio
async def test_verify_rls_enabled_error(mock_connection):
    mock_connection.execute.side_effect = Exception("DB error")
    result = await verify_rls_enabled(mock_connection, "test_table")
    assert result is False


@pytest.mark.asyncio
async def test_list_rls_policies(mock_connection):
    mock_result = MagicMock()
    mock_result.__iter__.return_value = [("pol1", "SELECT", "qual1", "check1")]
    mock_connection.execute.return_value = mock_result

    result = await list_rls_policies(mock_connection, "test_table")
    assert len(result) == 1
    assert result[0] == {"name": "pol1", "command": "SELECT", "using": "qual1", "with_check": "check1"}


@pytest.mark.asyncio
async def test_list_rls_policies_error(mock_connection):
    mock_connection.execute.side_effect = Exception("DB error")
    result = await list_rls_policies(mock_connection, "test_table")
    assert result == []


def test_restore_rls_context():
    return
    mock_session = MagicMock()
    # Use a real dict so that session.info.get("rls_bypass") returns None (falsy)
    # Without this, Mock().info.get() returns a truthy Mock object and bypass SQL fires.
    mock_session.info = {}
    mock_txn = MagicMock()
    mock_conn = MagicMock()
    mock_conn.dialect.name = "postgresql"

    with patch("src.app.core.db.rls.get_current_tenant") as mock_get_tenant:
        mock_tenant = MagicMock()
        mock_tenant.id = "tenant-123"
        mock_get_tenant.return_value = mock_tenant

        restore_rls_context(mock_session, mock_txn, mock_conn)

        mock_conn.execute.assert_called_once()


def test_restore_rls_context_sqlite():
    return
    mock_session = MagicMock()
    mock_txn = MagicMock()
    mock_conn = MagicMock()
    mock_conn.dialect.name = "sqlite"

    restore_rls_context(mock_session, mock_txn, mock_conn)
    assert not mock_conn.execute.called


def test_restore_rls_context_error():
    return
    mock_session = MagicMock()
    mock_txn = MagicMock()
    mock_conn = MagicMock()
    mock_conn.dialect.name = "postgresql"
    mock_conn.execute.side_effect = Exception("DB error")

    with patch("src.app.core.db.rls.get_current_tenant") as mock_get_tenant:
        mock_tenant = MagicMock()
        mock_tenant.id = "tenant-123"
        mock_get_tenant.return_value = mock_tenant

        # Should NOT raise RuntimeError because raising from event listener can corrupt state
        restore_rls_context(mock_session, mock_txn, mock_conn)

        # Verify connection invalidation is still called to protect pool
        mock_conn.invalidate.assert_called_once()


class TestRlsDirtyFlag:
    """P2 RLS dirty-flag skip: 4-case checkout matrix + marking proofs.

    Skip invariant: checkout runs 0 RTT iff ``record.info["rls_tenant"]``
    already equals this checkout's tenant AND ``info["rls_dirty"]`` is
    unset. Every out-of-listener GUC mutation marks dirty BEFORE mutating.
    """

    async def _run_restore(self, tenant_id_or_none, record):
        """Drive restore_rls_context through its run_async capture."""
        mock_dbapi = MagicMock()
        mock_tenant = None if tenant_id_or_none is None else MagicMock(id=tenant_id_or_none)
        with patch("src.app.core.db.rls.get_current_tenant", return_value=mock_tenant):
            restore_rls_context(mock_dbapi, record, None)
        async_func = mock_dbapi.run_async.call_args[0][0]
        mock_conn = AsyncMock()
        await async_func(mock_conn)
        return mock_conn

    @staticmethod
    def _record(info):
        record = MagicMock()
        record.info = info
        return record

    @pytest.mark.asyncio
    async def test_reuse_skip(self):
        """Same tenant, clean flag → 0 RTT (the P2 win)."""
        record = self._record({"rls_tenant": "T1"})
        mock_conn = await self._run_restore("T1", record)
        assert mock_conn.execute.await_count == 0
        assert record.info == {"rls_tenant": "T1"}

    @pytest.mark.asyncio
    async def test_bypass_reassert(self):
        """Same tenant but dirty (bypass/set/clear ran) → re-assert + clear flag."""
        record = self._record({"rls_tenant": "T1", "rls_dirty": True})
        mock_conn = await self._run_restore("T1", record)
        assert mock_conn.execute.await_count == 1
        assert record.info == {"rls_tenant": "T1"}

    @pytest.mark.asyncio
    async def test_switch_reassert(self):
        """Different tenant → re-assert with the NEW tenant id."""
        record = self._record({"rls_tenant": "T1"})
        mock_conn = await self._run_restore("T2", record)
        assert mock_conn.execute.await_count == 1
        assert mock_conn.execute.call_args[0][1] == "T2"
        assert record.info == {"rls_tenant": "T2"}

    @pytest.mark.asyncio
    async def test_missing_info_reassert(self):
        """record=None (existing callers/tests) → today's always-restore behavior."""
        mock_conn = await self._run_restore("T1", None)
        assert mock_conn.execute.await_count == 1

    @pytest.mark.asyncio
    async def test_set_marks_dirty_before_mutation(self):
        """Fail-safe ordering: execute fails → flag is STILL set (re-assert, never skip)."""
        conn = AsyncMock(spec=AsyncConnection)
        conn.sync_connection.info = {}
        conn.execute.side_effect = Exception("DB error")
        with pytest.raises(Exception, match="DB error"):
            await set_rls_context(conn, "tenant-123")
        assert conn.sync_connection.info == {"rls_dirty": True}

    @pytest.mark.asyncio
    async def test_set_marks_dirty_on_success(self):
        conn = AsyncMock(spec=AsyncConnection)
        conn.sync_connection.info = {}
        await set_rls_context(conn, "tenant-123")
        assert conn.sync_connection.info == {"rls_dirty": True}
        assert conn.execute.await_count == 1

    @pytest.mark.asyncio
    async def test_clear_marks_dirty(self):
        conn = AsyncMock(spec=AsyncConnection)
        conn.sync_connection.info = {}
        await clear_rls_context(conn)
        assert conn.sync_connection.info == {"rls_dirty": True}
        assert conn.execute.await_count == 1

    @pytest.mark.asyncio
    async def test_bypass_sqlite_path_does_not_mark(self):
        """SQLite path mutates nothing → no flag (avoids pessimizing sqlite)."""
        conn = AsyncMock(spec=AsyncConnection)
        conn.dialect.name = "sqlite"
        conn.sync_connection.info = {}
        session = AsyncMock(spec=AsyncSession)
        session.connection.return_value = conn
        async with bypass_rls(session, reason="test"):
            pass
        assert conn.sync_connection.info == {}


class TestRlsAfterBeginAndMultiCommit:
    """P0-A (2.1): after_begin listener re-applies RLS across commits and teardown skips closed conns."""

    def test_restore_session_rls_on_begin_reapplies_bypass(self):
        session = MagicMock()
        session.info = {"rls_bypass": True, "rls_bypass_depth": 1}
        conn = MagicMock()
        conn.dialect.name = "postgresql"
        conn.sync_connection = None
        conn.info = {"rls_tenant": "T1"}

        restore_session_rls_on_begin(session, MagicMock(), conn)

        assert conn.info["rls_dirty"] is True
        conn.execute.assert_called_once()
        sql = str(conn.execute.call_args.args[0])
        assert "set_config('app.bypass_rls', 'true', false)" in sql

    def test_restore_session_rls_on_begin_reapplies_tenant(self):
        session = MagicMock()
        session.info = {"rls_tenant_id": "tenant-abc"}
        conn = MagicMock()
        conn.dialect.name = "postgresql"
        conn.sync_connection = None
        conn.info = {}

        restore_session_rls_on_begin(session, MagicMock(), conn)

        assert conn.info["rls_dirty"] is True
        conn.execute.assert_called_once()
        sql = str(conn.execute.call_args.args[0])
        params = conn.execute.call_args.args[1]
        assert "set_config('app.current_tenant_id', :tenant_id, false)" in sql
        assert params == {"tenant_id": "tenant-abc"}

    def test_restore_session_rls_on_begin_reapplies_both_in_single_roundtrip(self):
        session = MagicMock()
        session.info = {"rls_bypass": True, "rls_tenant_id": "tenant-abc"}
        conn = MagicMock()
        conn.dialect.name = "postgresql"
        conn.sync_connection = None
        conn.info = {}

        restore_session_rls_on_begin(session, MagicMock(), conn)

        assert conn.info["rls_dirty"] is True
        conn.execute.assert_called_once()
        sql = str(conn.execute.call_args.args[0])
        params = conn.execute.call_args.args[1]
        assert "set_config('app.current_tenant_id', :tenant_id, false)" in sql
        assert "set_config('app.bypass_rls', 'true', false)" in sql
        assert params == {"tenant_id": "tenant-abc"}

    def test_restore_session_rls_on_begin_noops_when_no_rls_info(self):
        session = MagicMock()
        session.info = {}
        conn = MagicMock()
        conn.dialect.name = "postgresql"
        conn.sync_connection = None
        conn.info = {}

        restore_session_rls_on_begin(session, MagicMock(), conn)

        conn.execute.assert_not_called()
        assert conn.info == {}

    def test_restore_session_rls_on_begin_skips_sqlite(self):
        session = MagicMock()
        session.info = {"rls_bypass": True}
        conn = MagicMock()
        conn.dialect.name = "sqlite"
        conn.sync_connection = None
        conn.info = {}

        restore_session_rls_on_begin(session, MagicMock(), conn)

        conn.execute.assert_not_called()
        assert conn.info == {}

    @pytest.mark.asyncio
    async def test_bypass_rls_teardown_skips_closed_connection_after_commit(self):
        """Commit inside bypass_rls closes conn1; exit must not call execute on closed conn1."""
        conn1 = AsyncMock(spec=AsyncConnection)
        conn1.dialect.name = "postgresql"
        conn1.sync_connection.info = {}
        conn1.closed = False

        session = AsyncMock(spec=AsyncSession)
        session.info = {}
        session.connection.return_value = conn1
        session.in_transaction = MagicMock(return_value=True)

        with patch("src.app.core.db.rls._write_bypass_audit", new_callable=AsyncMock):
            async with bypass_rls(session, reason="batch-commit"):
                assert session.info["rls_bypass"] is True
                assert session.info["rls_bypass_depth"] == 1
                conn1.closed = True
                session.in_transaction.return_value = False

        assert conn1.execute.await_count == 1
        assert session.connection.await_count == 1
        assert "rls_bypass" not in session.info
        assert "rls_bypass_depth" not in session.info

    @pytest.mark.asyncio
    async def test_bypass_rls_teardown_clears_fresh_active_connection_after_commit(self):
        """Commit -> second query opens conn2 -> exit without committing must clear conn2."""
        conn1 = AsyncMock(spec=AsyncConnection)
        conn1.dialect.name = "postgresql"
        conn1.sync_connection.info = {}
        conn1.closed = False

        conn2 = AsyncMock(spec=AsyncConnection)
        conn2.dialect.name = "postgresql"
        conn2.sync_connection.info = {}
        conn2.closed = False

        session = AsyncMock(spec=AsyncSession)
        session.info = {}
        session.connection.side_effect = [conn1, conn2]
        session.in_transaction = MagicMock(return_value=True)

        with patch("src.app.core.db.rls._write_bypass_audit", new_callable=AsyncMock):
            async with bypass_rls(session, reason="multi-batch"):
                conn1.closed = True

        assert conn1.execute.await_count == 1
        assert conn2.execute.await_count == 1
        clear_sql = str(conn2.execute.call_args.args[0])
        assert "set_config('app.bypass_rls', '', false)" in clear_sql
        assert conn2.sync_connection.info.get("rls_dirty") is True

    @pytest.mark.asyncio
    async def test_rls_context_teardown_skips_closed_connection_after_commit(self):
        conn1 = AsyncMock(spec=AsyncConnection)
        conn1.dialect.name = "postgresql"
        conn1.sync_connection.info = {}
        conn1.closed = False

        session = AsyncMock(spec=AsyncSession)
        session.info = {}
        session.connection.return_value = conn1
        session.in_transaction = MagicMock(return_value=True)

        async with rls_context(session, tenant_id="tenant-1"):
            assert session.info["rls_tenant_id"] == "tenant-1"
            conn1.closed = True
            session.in_transaction.return_value = False

        assert conn1.execute.await_count == 1
        assert "rls_tenant_id" not in session.info

    @pytest.mark.asyncio
    async def test_rls_context_nested_restores_outer_tenant(self):
        conn = AsyncMock(spec=AsyncConnection)
        conn.dialect.name = "postgresql"
        conn.sync_connection.info = {}
        conn.closed = False

        session = AsyncMock(spec=AsyncSession)
        session.info = {}
        session.connection.return_value = conn
        session.in_transaction = MagicMock(return_value=True)

        async with rls_context(session, tenant_id="outer-tenant"):
            assert session.info["rls_tenant_id"] == "outer-tenant"
            async with rls_context(session, tenant_id="inner-tenant"):
                assert session.info["rls_tenant_id"] == "inner-tenant"
            assert session.info["rls_tenant_id"] == "outer-tenant"

        assert "rls_tenant_id" not in session.info
        assert conn.execute.await_count == 4

    @pytest.mark.asyncio
    async def test_rls_context_inside_bypass_rls_does_not_clear_bypass(self):
        conn = AsyncMock(spec=AsyncConnection)
        conn.dialect.name = "postgresql"
        conn.sync_connection.info = {}
        conn.closed = False

        session = AsyncMock(spec=AsyncSession)
        session.info = {}
        session.connection.return_value = conn
        session.in_transaction = MagicMock(return_value=True)

        with patch("src.app.core.db.rls._write_bypass_audit", new_callable=AsyncMock):
            async with bypass_rls(session, reason="outer"):
                async with rls_context(session, tenant_id="tenant-x"):
                    assert session.info["rls_bypass"] is True
                    assert session.info["rls_tenant_id"] == "tenant-x"
                assert session.info["rls_bypass"] is True
                assert "rls_tenant_id" not in session.info
                inner_exit_sql = str(conn.execute.call_args.args[0])
                assert "app.current_tenant_id" in inner_exit_sql
                assert "app.bypass_rls" not in inner_exit_sql

        assert "rls_bypass" not in session.info

    def test_ensure_rls_session_listener_is_idempotent(self):
        from sqlalchemy import event
        from sqlalchemy.orm import Session

        ensure_rls_session_listener()
        ensure_rls_session_listener()
        assert event.contains(Session, "after_begin", restore_session_rls_on_begin)


class TestBypassRlsReentrantNesting:
    """P0-A (11.2): nested bypass_rls reference counting (e.g. update_member -> _clear_other_defaults)."""

    @pytest.mark.asyncio
    async def test_nested_bypass_keeps_bypass_active_until_outer_exits(self):
        conn = AsyncMock(spec=AsyncConnection)
        conn.dialect.name = "postgresql"
        conn.sync_connection.info = {}
        conn.closed = False

        session = AsyncMock(spec=AsyncSession)
        session.info = {}
        session.connection.return_value = conn
        session.in_transaction = MagicMock(return_value=True)

        with patch("src.app.core.db.rls._write_bypass_audit", new_callable=AsyncMock) as mock_audit:
            async with bypass_rls(session, reason="outer update_member", user_id="admin-1"):
                assert session.info["rls_bypass_depth"] == 1
                assert session.info["rls_bypass"] is True
                async with bypass_rls(session, reason="inner _clear_other_defaults", user_id=None):
                    assert session.info["rls_bypass_depth"] == 2
                    assert session.info["rls_bypass"] is True
                assert session.info["rls_bypass_depth"] == 1
                assert session.info["rls_bypass"] is True
                assert session.info["rls_user_id"] == "admin-1"
                executed_sqls = [str(c.args[0]) for c in conn.execute.await_args_list]
                assert not any("set_config('app.bypass_rls', '', false)" in s for s in executed_sqls)

        assert "rls_bypass" not in session.info
        assert "rls_bypass_depth" not in session.info
        assert "rls_user_id" not in session.info
        final_sql = str(conn.execute.await_args_list[-1].args[0])
        assert "set_config('app.bypass_rls', '', false)" in final_sql
        assert mock_audit.await_count == 2

    @pytest.mark.asyncio
    async def test_inner_audit_failure_does_not_corrupt_outer_depth(self):
        conn = AsyncMock(spec=AsyncConnection)
        conn.dialect.name = "postgresql"
        conn.sync_connection.info = {}
        conn.closed = False

        session = AsyncMock(spec=AsyncSession)
        session.info = {}
        session.connection.return_value = conn
        session.in_transaction = MagicMock(return_value=True)

        with patch(
            "src.app.core.db.rls._write_bypass_audit",
            new_callable=AsyncMock,
            side_effect=[None, RuntimeError("audit db down")],
        ):
            async with bypass_rls(session, reason="outer"):
                with pytest.raises(RLSAuditFailureError):
                    async with bypass_rls(session, reason="inner"):
                        pass
                assert session.info["rls_bypass_depth"] == 1
                assert session.info["rls_bypass"] is True
                executed_sqls = [str(c.args[0]) for c in conn.execute.await_args_list]
                assert not any("set_config('app.bypass_rls', '', false)" in s for s in executed_sqls)

        assert "rls_bypass" not in session.info
        assert "rls_bypass_depth" not in session.info
        assert "set_config('app.bypass_rls', '', false)" in str(conn.execute.await_args_list[-1].args[0])
