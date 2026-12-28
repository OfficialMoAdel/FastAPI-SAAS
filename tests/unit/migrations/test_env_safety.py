"""Unit and integration tests for Alembic runtime safety guards and env.py."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from alembic.runtime.migration import MigrationContext
from pydantic import SecretStr, ValidationError

from src.app.core.config.database import PostgresSettings
from src.migrations.runtime_guards import (
    apply_pg_timeouts,
    build_timeout_statements,
    emit_offline_pg_timeouts,
    resolve_timeout_ms,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_pg_settings(**overrides: object) -> PostgresSettings:
    defaults: dict[str, object] = {
        "POSTGRES_USER": "postgres",
        "POSTGRES_PASSWORD": SecretStr("SafeTestPass123!"),
    }
    defaults.update(overrides)
    return PostgresSettings(**defaults)  # type: ignore[arg-type]


class TestDatabaseTimeoutSettings:
    def test_defaults_and_valid_bounds(self) -> None:
        cfg = _make_pg_settings()
        assert cfg.ALEMBIC_LOCK_TIMEOUT_MS == 5000
        assert cfg.ALEMBIC_STATEMENT_TIMEOUT_MS == 30000

        zero_cfg = _make_pg_settings(ALEMBIC_LOCK_TIMEOUT_MS=0, ALEMBIC_STATEMENT_TIMEOUT_MS=0)
        assert zero_cfg.ALEMBIC_LOCK_TIMEOUT_MS == 0
        assert zero_cfg.ALEMBIC_STATEMENT_TIMEOUT_MS == 0

        max_cfg = _make_pg_settings(ALEMBIC_LOCK_TIMEOUT_MS=60000, ALEMBIC_STATEMENT_TIMEOUT_MS=3_600_000)
        assert max_cfg.ALEMBIC_LOCK_TIMEOUT_MS == 60000
        assert max_cfg.ALEMBIC_STATEMENT_TIMEOUT_MS == 3_600_000

    @pytest.mark.parametrize(
        ("field", "bad_value"),
        [
            ("ALEMBIC_LOCK_TIMEOUT_MS", -1),
            ("ALEMBIC_LOCK_TIMEOUT_MS", 60001),
            ("ALEMBIC_STATEMENT_TIMEOUT_MS", -1),
            ("ALEMBIC_STATEMENT_TIMEOUT_MS", 3_600_001),
        ],
    )
    def test_rejects_out_of_bounds_timeouts(self, field: str, bad_value: int) -> None:
        with pytest.raises(ValidationError):
            _make_pg_settings(**{field: bad_value})

    def test_env_example_declares_alembic_timeout_keys(self) -> None:
        env_example = (REPO_ROOT / "src" / ".env.example").read_text(encoding="utf-8")
        assert re.search(r"^\s*ALEMBIC_LOCK_TIMEOUT_MS=", env_example, re.MULTILINE)
        assert re.search(r"^\s*ALEMBIC_STATEMENT_TIMEOUT_MS=", env_example, re.MULTILINE)


class TestRuntimeGuardsHelpers:
    def test_resolve_timeout_ms_defaults_and_overrides(self) -> None:
        assert resolve_timeout_ms({}, "lock_timeout_ms", 5000) == 5000
        assert resolve_timeout_ms({"lock_timeout_ms": "0"}, "lock_timeout_ms", 5000) == 0
        assert resolve_timeout_ms({"statement_timeout_ms": "120000"}, "statement_timeout_ms", 30000) == 120000

    @pytest.mark.parametrize("raw", ["-5", "abc", "12.5", ""])
    def test_resolve_timeout_ms_rejects_invalid_values(self, raw: str) -> None:
        with pytest.raises(ValueError, match="lock_timeout_ms"):
            resolve_timeout_ms({"lock_timeout_ms": raw}, "lock_timeout_ms", 5000)

    def test_build_timeout_statements(self) -> None:
        assert build_timeout_statements(5000, 30000) == [
            "SET lock_timeout = '5000ms'",
            "SET statement_timeout = '30000ms'",
        ]
        assert build_timeout_statements(5000, 0) == ["SET lock_timeout = '5000ms'"]
        assert build_timeout_statements(0, 0) == []
        with pytest.raises(ValueError, match="non-negative"):
            build_timeout_statements(-1, 0)

    def test_apply_pg_timeouts_executes_and_commits_on_postgresql(self) -> None:
        conn = MagicMock()
        conn.dialect.name = "postgresql"
        conn.in_transaction.return_value = True

        applied = apply_pg_timeouts(conn, lock_ms=5000, stmt_ms=30000)
        assert applied == [
            "SET lock_timeout = '5000ms'",
            "SET statement_timeout = '30000ms'",
        ]
        assert conn.execute.call_count == 2
        executed_sql = [str(call.args[0]) for call in conn.execute.call_args_list]
        assert executed_sql == applied
        conn.commit.assert_called_once()

    def test_apply_pg_timeouts_noop_on_sqlite_or_zero(self) -> None:
        sqlite_conn = MagicMock()
        sqlite_conn.dialect.name = "sqlite"
        assert apply_pg_timeouts(sqlite_conn, lock_ms=5000, stmt_ms=30000) == []
        sqlite_conn.execute.assert_not_called()
        sqlite_conn.commit.assert_not_called()

        pg_conn = MagicMock()
        pg_conn.dialect.name = "postgresql"
        assert apply_pg_timeouts(pg_conn, lock_ms=0, stmt_ms=0) == []
        pg_conn.execute.assert_not_called()
        pg_conn.commit.assert_not_called()

    def test_emit_offline_pg_timeouts(self) -> None:
        emitted: list[str] = []
        result = emit_offline_pg_timeouts(emitted.append, lock_ms=5000, stmt_ms=30000)
        assert result == emitted == [
            "SET lock_timeout = '5000ms'",
            "SET statement_timeout = '30000ms'",
        ]

    def test_alembic_migration_context_autocommit_block_after_commit(self) -> None:
        """Simulates SQLAlchemy 2.0 autobegin cleared by commit() before configure()."""
        engine = sa.create_engine("sqlite:///:memory:")
        try:
            with engine.connect() as conn:
                # Trigger SQLAlchemy 2.0 autobegin, then commit as apply_pg_timeouts does.
                conn.execute(sa.text("SELECT 1"))
                assert conn.in_transaction() is True
                conn.commit()
                assert conn.in_transaction() is False

                ctx = MigrationContext.configure(
                    connection=conn,
                    opts={"transaction_per_migration": True},
                )
                assert ctx._in_external_transaction is False
                with ctx.begin_transaction():
                    with ctx.begin_transaction(_per_migration=True):
                        with ctx.autocommit_block():
                            conn.execute(sa.text("SELECT 1"))
        finally:
            engine.dispose()


class TestOfflineSqlSubprocess:
    def test_alembic_upgrade_head_sql_is_clean_postgresql(self) -> None:
        env = {
            **os.environ,
            "ENVIRONMENT": "local",
            "POSTGRES_USER": "postgres",
            "POSTGRES_PASSWORD": "postgres",
            "SECRET_KEY": "12345678901234567890123456789012",
            "ADMIN_PASSWORD": "OfflineSqlCheck1!",
        }
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", "src/alembic.ini", "upgrade", "head", "--sql"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, f"alembic --sql failed:\nSTDOUT:\n{proc.stdout[:500]}\nSTDERR:\n{proc.stderr}"
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        assert lines, "alembic --sql produced empty stdout"
        assert lines[0].startswith(("SET ", "BEGIN;", "--")), (
            f"stdout contaminated before SQL: {lines[0]!r}"
        )
        assert "SET lock_timeout = '5000ms';" in proc.stdout
        assert "SET statement_timeout = '30000ms';" in proc.stdout
        assert "Registered circuit breaker" not in proc.stdout
        assert "Registered cache warmer" not in proc.stdout
