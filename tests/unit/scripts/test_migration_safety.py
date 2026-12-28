"""Unit and CI-wiring tests for `scripts/checks/migration_safety.py` (`MS001`-`MS010`)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.checks import comment_grease, migration_safety, suppression_ratchet
from src.scripts.create_module import create_module_context, render_migration_template

REPO_ROOT = Path(__file__).resolve().parents[3]
VERSIONS_DIR = REPO_ROOT / "src" / "migrations" / "versions"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "tests.yml"
PRE_COMMIT_PATH = REPO_ROOT / ".pre-commit-config.yaml"


def _write_migration(
    tmp_path: Path,
    body: str,
    *,
    filename: str = "09_test_migration.py",
    revision: str = "09_test_migration",
    header: str = "",
) -> Path:
    content = (
        f'revision: str = "{revision}"\n'
        'down_revision: str | None = "08_enable_rls_policies"\n'
        "from alembic import op\n"
        "import sqlalchemy as sa\n"
        f"{header}\n"
        f"{body}\n"
    )
    path = tmp_path / filename
    path.write_text(content, encoding="utf-8")
    return path


def _blocking_codes(analysis: migration_safety.MigrationAnalysis) -> list[str]:
    return [
        f.rule_id
        for f in analysis.findings
        if f.severity == migration_safety.RuleSeverity.ERROR and f.suppressed_by is None
    ]


class TestRealTreeIsClean:
    def test_live_versions_tree_has_zero_findings_and_zero_overrides(self) -> None:
        report = migration_safety.check(versions_dir=VERSIONS_DIR)
        assert report.files_scanned == 8
        assert report.blocking_findings == []
        assert report.suppressed_findings == []

    def test_cli_subprocess_exits_zero_on_live_tree(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "checks" / "migration_safety.py")],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "0 blocking findings" in proc.stdout

    def test_run_all_discovers_migration_safety(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "checks" / "run_all.py"), "--list"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert "migration_safety" in proc.stdout.splitlines()

    def test_create_module_rendered_migration_passes_cleanly(self, tmp_path: Path) -> None:
        ctx = create_module_context("widgets", "name:str,price:Decimal", tenant_aware=True)
        rendered = render_migration_template(ctx, "08_enable_rls_policies")
        skeleton_path = tmp_path / "add_widgets.py"
        skeleton_path.write_text(rendered, encoding="utf-8")
        analysis = migration_safety.analyze_file(skeleton_path)
        assert analysis.is_origin_layer is False
        assert _blocking_codes(analysis) == []

        # Also verify after replacing placeholder with op.create_table + index.
        with_table = rendered.replace(
            'raise NotImplementedError("Fill in the table DDL from alembic autogenerate")',
            'op.create_table("widgets", sa.Column("id", sa.Integer(), primary_key=True))\n'
            '    op.create_index("ix_widgets_id", "widgets", ["id"])',
        )
        filled_path = tmp_path / "add_widgets_filled.py"
        filled_path.write_text(with_table, encoding="utf-8")
        filled_analysis = migration_safety.analyze_file(filled_path)
        assert "widgets" in filled_analysis.created_tables
        assert _blocking_codes(filled_analysis) == []


class TestDestructiveDdlRules:
    @pytest.mark.parametrize(
        "stmt",
        [
            'op.drop_table("users")',
            'op.execute("DROP TABLE users")',
            'op.execute("TRUNCATE TABLE audit_logs")',
            'op.execute("DROP SCHEMA legacy CASCADE")',
            'op.execute("DROP TYPE legacy_enum")',
        ],
    )
    def test_ms001_destructive_drops(self, tmp_path: Path, stmt: str) -> None:
        path = _write_migration(tmp_path, f"def upgrade() -> None:\n    {stmt}\n")
        assert "MS001" in _blocking_codes(migration_safety.analyze_file(path))

    @pytest.mark.parametrize(
        "stmt",
        [
            'op.drop_column("users", "legacy")',
            'with op.batch_alter_table("users") as batch_op:\n        batch_op.drop_column("legacy")',
            'op.execute("ALTER TABLE users DROP COLUMN legacy")',
            'op.execute("ALTER TABLE users DROP legacy")',
            'op.execute("ALTER TABLE users DROP IF EXISTS legacy")',
        ],
    )
    def test_ms002_column_drops(self, tmp_path: Path, stmt: str) -> None:
        path = _write_migration(tmp_path, f"def upgrade() -> None:\n    {stmt}\n")
        assert "MS002" in _blocking_codes(migration_safety.analyze_file(path))

    @pytest.mark.parametrize(
        "sql",
        [
            "ALTER TABLE users DROP CONSTRAINT ck_old",
            "ALTER TABLE users ALTER COLUMN bio DROP DEFAULT",
            "ALTER TABLE users ALTER COLUMN bio DROP NOT NULL",
        ],
    )
    def test_ms002_ignores_non_column_drops(self, tmp_path: Path, sql: str) -> None:
        path = _write_migration(tmp_path, f'def upgrade() -> None:\n    op.execute("{sql}")\n')
        assert "MS002" not in _blocking_codes(migration_safety.analyze_file(path))

    def test_ms003_type_rename_and_widening_semantics(self, tmp_path: Path) -> None:
        bad_cases = [
            'op.alter_column("users", "bio", existing_type=sa.Integer(), type_=sa.BigInteger())',
            'op.alter_column("users", "bio", new_column_name="biography")',
            'op.rename_table("users", "accounts")',
            'op.execute("ALTER TYPE status_enum RENAME VALUE \'a\' TO \'b\'")',
            'with op.batch_alter_table("users", recreate="always") as batch_op:\n        pass',
            # Unbounded String() -> String(255) is a narrowing rewrite (ERROR).
            'op.alter_column("users", "bio", existing_type=sa.String(), type_=sa.String(255))',
        ]
        for idx, stmt in enumerate(bad_cases):
            path = _write_migration(
                tmp_path,
                f"def upgrade() -> None:\n    {stmt}\n",
                filename=f"09_ms003_bad_{idx}.py",
            )
            assert "MS003" in _blocking_codes(migration_safety.analyze_file(path)), stmt

        # Provable string widenings (positional & keyword) emit INFO, not blocking ERROR.
        widen = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.alter_column("users", "a", existing_type=sa.String(50), type_=sa.String(255))\n'
            '    op.alter_column("users", "b", existing_type=sa.String(length=50), type_=sa.Text())\n',
            filename="09_ms003_widen.py",
        )
        analysis = migration_safety.analyze_file(widen)
        assert _blocking_codes(analysis) == []
        info_codes = [f.rule_id for f in analysis.findings if f.severity == migration_safety.RuleSeverity.INFO]
        assert info_codes == ["MS003", "MS003"]

        # Safe widening must NEVER mask new_column_name or nullable=False on same call.
        masked = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.alter_column("users", "a", existing_type=sa.String(50), type_=sa.String(255), '
            'new_column_name="a2", nullable=False)\n',
            filename="09_ms003_masked.py",
        )
        codes = _blocking_codes(migration_safety.analyze_file(masked))
        assert "MS003" in codes
        assert "MS004" in codes


class TestLiveTableZeroDowntimeRules:
    def test_ms004_not_null_defaults_and_validated_check(self, tmp_path: Path) -> None:
        bad = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.add_column("users", sa.Column("c1", sa.String(10), nullable=False))\n'
            '    op.add_column("users", sa.Column("c2", sa.String(10), nullable=False, server_default=None))\n'
            '    op.add_column("users", sa.Column("c3", sa.Integer(), primary_key=True))\n'
            '    op.add_column("users", sa.Column("c4", sa.UUID(), nullable=False, '
            'server_default=sa.text("gen_random_uuid()")))\n'
            '    op.add_column("users", sa.Column("c5", sa.Integer(), nullable=False, '
            'server_default=sa.text("nextval(\'s\')")))\n'
            '    op.add_column("users", sa.Column("c6", sa.UUID(), nullable=False, '
            'server_default=sa.text("uuidv7()")))\n'
            '    op.execute("ALTER TABLE users ADD COLUMN c7 INT DEFAULT 1, ADD COLUMN c8 INT NOT NULL")\n'
            '    op.execute("ALTER TABLE users ADD COLUMN c9 SERIAL")\n',
            filename="09_ms004_bad.py",
        )
        analysis = migration_safety.analyze_file(bad)
        ms004_findings = [f for f in analysis.findings if f.rule_id == "MS004"]
        assert len(ms004_findings) == 8
        assert all(f.hot_table for f in ms004_findings)

        # Safe constant server_default + multi-line CHECK (col IS\n  NOT NULL) NOT VALID + separate-tx VALIDATE.
        good = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.add_column("users", sa.Column("locale", sa.String(8), nullable=False, '
            'server_default=sa.text("\'en\'")))\n'
            '    op.execute("""ALTER TABLE users ADD CONSTRAINT ck_ext_nn CHECK (external_ref IS\n'
            '        NOT NULL) NOT VALID""")\n'
            "    with op.get_context().autocommit_block():\n"
            '        op.execute("ALTER TABLE users VALIDATE CONSTRAINT ck_ext_nn")\n'
            '    op.alter_column("users", "external_ref", nullable=False)\n',
            filename="09_ms004_good.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(good)) == []

        # Unrelated VALIDATE CONSTRAINT must NOT exempt SET NOT NULL on another column.
        unrelated = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.create_check_constraint("ck_other", "users", "other_col IS NOT NULL", postgresql_not_valid=True)\n'
            "    with op.get_context().autocommit_block():\n"
            '        op.execute("ALTER TABLE users VALIDATE CONSTRAINT ck_other")\n'
            '    op.alter_column("users", "external_ref", nullable=False)\n',
            filename="09_ms004_unrelated.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(unrelated)) == ["MS004"]

    def test_ms005_and_ms008_indexes_and_autocommit_block(self, tmp_path: Path) -> None:
        bad = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.create_index("ix_users_ext", "users", ["external_ref"])\n'
            '    op.drop_index("ix_old", "users")\n'
            '    op.execute("REINDEX TABLE users")\n'
            '    op.create_index("ix_bad_conc", "users", ["email"], postgresql_concurrently=True)\n'
            "def downgrade() -> None:\n"
            '    op.drop_index("ix_bad_conc", "users", postgresql_concurrently=True)\n',
            filename="09_ms005_008_bad.py",
        )
        analysis = migration_safety.analyze_file(bad)
        codes = _blocking_codes(analysis)
        assert codes.count("MS005") == 3
        assert codes.count("MS008") == 2
        assert any(f.hot_table for f in analysis.findings if f.rule_id == "MS005")

        good = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.create_table("new_tbl", sa.Column("id", sa.Integer(), primary_key=True))\n'
            '    op.create_index("ix_new_tbl_id", "new_tbl", ["id"])\n'
            '    op.drop_index("ix_new_tbl_id", "new_tbl")\n'
            "    with op.get_context().autocommit_block():\n"
            '        op.create_index("ix_users_ext", "users", ["external_ref"], postgresql_concurrently=True)\n'
            "def downgrade() -> None:\n"
            "    with op.get_context().autocommit_block():\n"
            '        op.drop_index("ix_users_ext", "users", postgresql_concurrently=True)\n',
            filename="09_ms005_008_good.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(good)) == []

    def test_ms007_constraints_inline_multi_action_and_same_tx_validate(self, tmp_path: Path) -> None:
        bad = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.create_foreign_key("fk_1", "users", "tenants", ["tenant_id"], ["id"])\n'
            '    op.create_check_constraint("ck_1", "users", "id > 0")\n'
            '    op.create_unique_constraint("uq_1", "users", ["email"])\n'
            '    op.add_column("users", sa.Column("code", sa.String(10), unique=True))\n'
            '    op.add_column("users", sa.Column("org_id", sa.Integer(), sa.ForeignKey("orgs.id")))\n'
            '    op.add_column("users", sa.Column("score", sa.Integer(), sa.CheckConstraint("score >= 0")))\n'
            '    op.execute("ALTER TABLE users ADD COLUMN ref INT REFERENCES orgs(id)")\n'
            '    op.execute("ALTER TABLE users ADD CONSTRAINT fk_a FOREIGN KEY (a) REFERENCES x(id) NOT VALID, '
            'ADD CONSTRAINT fk_b FOREIGN KEY (b) REFERENCES y(id)")\n'
            '    op.execute("ALTER TABLE users ADD CONSTRAINT uq_2 UNIQUE (code)")\n'
            '    op.create_foreign_key("fk_same_tx", "users", "tenants", ["t2"], ["id"], postgresql_not_valid=True)\n'
            '    op.execute("ALTER TABLE users VALIDATE CONSTRAINT fk_same_tx")\n',
            filename="09_ms007_bad.py",
        )
        codes = _blocking_codes(migration_safety.analyze_file(bad))
        assert codes.count("MS007") == 10

        good = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.create_foreign_key("fk_ok", "users", "tenants", ["t2"], ["id"], postgresql_not_valid=True)\n'
            "    with op.get_context().autocommit_block():\n"
            '        op.execute("ALTER TABLE users VALIDATE CONSTRAINT fk_ok")\n'
            '        op.create_index("uq_users_code", "users", ["code"], unique=True, postgresql_concurrently=True)\n'
            '    op.execute("ALTER TABLE users ADD CONSTRAINT uq_users_code UNIQUE USING INDEX uq_users_code")\n',
            filename="09_ms007_good.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(good)) == []

    def test_ms009_dynamic_vs_constant_folded_and_bindparams(self, tmp_path: Path) -> None:
        bad = _write_migration(
            tmp_path,
            'def upgrade() -> None:\n'
            '    dyn = get_sql()\n'
            '    op.execute(dyn)\n'
            '    op.execute(f"SELECT {TABLE_NAME!r}")\n',
            header='TABLE_NAME = "widgets"\n',
            filename="09_ms009_bad.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(bad)) == ["MS009", "MS009"]

        good = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            "    op.execute(RLS_SQL)\n"
            '    op.execute(sa.text("UPDATE users SET active = true WHERE id = :id").bindparams(id=1))\n',
            header='TABLE_NAME = "widgets"\nRLS_SQL = f\'ALTER TABLE "{TABLE_NAME}" ENABLE ROW LEVEL SECURITY;\'\n',
            filename="09_ms009_good.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(good)) == []

    def test_ms004_flags_volatile_default_on_nullable_add_column(self, tmp_path: Path) -> None:
        """F-13 regression: PG rewrites the table on volatile defaults even when column is nullable."""
        bad = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.add_column(\n'
            '        "users", sa.Column("trace_id", sa.UUID(), server_default=sa.text("gen_random_uuid()"))\n'
            "    )\n"
            '    op.add_column(\n'
            '        "users", sa.Column("rand_v", sa.Float(), nullable=True, server_default=sa.text("random()"))\n'
            "    )\n"
            '    op.execute("ALTER TABLE users ADD COLUMN token uuid DEFAULT gen_random_uuid()")\n',
            filename="09_ms004_nullable_volatile_bad.py",
        )
        analysis = migration_safety.analyze_file(bad)
        ms004_findings = [f for f in analysis.findings if f.rule_id == "MS004"]
        assert len(ms004_findings) == 3
        assert all(f.hot_table for f in ms004_findings)

        safe = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.add_column(\n'
            '        "users", sa.Column("flag", sa.Boolean(), nullable=True, server_default=sa.text("false"))\n'
            "    )\n"
            '    op.execute("ALTER TABLE users ADD COLUMN tag text DEFAULT \'none\'")\n',
            filename="09_ms004_nullable_const_good.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(safe)) == []

    def test_get_bind_and_connection_aliases_are_audited(self, tmp_path: Path) -> None:
        """F-14 regression: op.get_bind().execute(), connection aliases, and helper-passed binds are audited."""
        bad = _write_migration(
            tmp_path,
            "def _run_on(db) -> None:\n"
            '    db.execute(sa.text("DROP TABLE audit_logs"))\n'
            "def upgrade() -> None:\n"
            '    op.get_bind().execute(sa.text("DROP TABLE users"))\n'
            '    op.get_bind().exec_driver_sql("DELETE FROM users")\n'
            "    conn = op.get_bind()\n"
            '    conn.execute(sa.text("ALTER TABLE users DROP COLUMN legacy"))\n'
            '    conn.execute(statement=sa.text("TRUNCATE users"))\n'
            "    _run_on(conn)\n"
            "    dyn = get_sql()\n"
            "    op.get_context().connection.execute(dyn)\n",
            filename="09_get_bind_bad.py",
        )
        codes = _blocking_codes(migration_safety.analyze_file(bad))
        assert codes.count("MS001") == 3
        assert codes.count("MS002") == 1
        assert codes.count("MS006") == 1
        assert codes.count("MS009") == 1

        safe = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            "    conn = op.get_bind()\n"
            '    conn.execute(sa.text("SELECT 1"))\n'
            "    conn = other_client()\n"
            '    conn.execute("DROP TABLE users")\n',
            filename="09_get_bind_safe.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(safe)) == []

    def test_ms007_inline_constraints_after_check_not_valid_are_flagged(self, tmp_path: Path) -> None:
        """F-15 regression: .finditer() catches inline REFERENCES/UNIQUE after CHECK (...) NOT VALID."""
        bad = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.execute(\n'
            '        "ALTER TABLE users ADD COLUMN parent_id INT "\n'
            '        "CHECK (parent_id > 0) NOT VALID REFERENCES users(id)"\n'
            "    )\n"
            '    op.execute("ALTER TABLE users ADD COLUMN code TEXT CHECK (length(code) > 0) NOT VALID UNIQUE")\n'
            '    op.execute(\n'
            '        "ALTER TABLE users ADD COLUMN score INT "\n'
            '        "CHECK (score >= 0) CHECK (score < 100) NOT VALID"\n'
            "    )\n",
            filename="09_ms007_multi_inline_bad.py",
        )
        codes = _blocking_codes(migration_safety.analyze_file(bad))
        assert codes == ["MS007", "MS007", "MS007"]

        good = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.execute("ALTER TABLE users ADD COLUMN score INT CHECK (score >= 0) NOT VALID")\n',
            filename="09_ms007_inline_check_not_valid_good.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(good)) == []

    def test_sql_lexer_handles_double_quoted_identifiers_and_escape_strings(self, tmp_path: Path) -> None:
        """F-16 regression: double-quoted identifiers and E'...' escape strings cannot fool MS001/MS006."""
        bad = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.execute(\'UPDATE users SET "where" = \\\'x\\\'\')\n'
            "    op.execute(\"UPDATE users SET name = E'it\\\\'s; WHERE 1=1'\")\n"
            '    op.execute(\'CREATE TABLE "a;b" (id INT); DROP TABLE users;\')\n',
            filename="09_lexer_edge_cases_bad.py",
        )
        codes = _blocking_codes(migration_safety.analyze_file(bad))
        assert codes.count("MS006") == 2
        assert codes.count("MS001") == 1

    def test_f17_text_kwarg_composite_volatile_and_autocommit_separate_tx_validate(self, tmp_path: Path) -> None:
        """F-17 regression: sa.text(text=...), composite volatile default, and autocommit tx_epoch."""
        bad = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.execute(sa.text(text="DROP TABLE users"))\n'
            '    op.add_column(\n'
            '        "users",\n'
            '        sa.Column(\n'
            '            "exp",\n'
            "            sa.DateTime(),\n"
            '            server_default=sa.func.clock_timestamp() + sa.text("interval \'1 day\'"),\n'
            "        ),\n"
            "    )\n"
            '    op.add_column(\n'
            '        "users",\n'
            '        sa.Column("tok", sa.UUID(), server_default=sa.text(text="gen_random_uuid()")),\n'
            "    )\n",
            filename="09_f17_bad.py",
        )
        codes = _blocking_codes(migration_safety.analyze_file(bad))
        assert codes.count("MS001") == 1
        assert codes.count("MS004") == 2

        good = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            "    with op.get_context().autocommit_block():\n"
            '        op.execute("ALTER TABLE users ADD CONSTRAINT ck_ext CHECK (ext IS NOT NULL) NOT VALID")\n'
            '        op.execute("ALTER TABLE users VALIDATE CONSTRAINT ck_ext")\n'
            '    op.alter_column("users", "ext", nullable=False)\n',
            filename="09_f17_autocommit_good.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(good)) == []


class TestUnboundedDmlRule:
    @pytest.mark.parametrize(
        "sql",
        [
            "DELETE FROM users",
            "UPDATE users SET is_active = false",
            "WITH c AS (SELECT id FROM users) DELETE FROM users",
            "WITH d AS (DELETE FROM users) SELECT 1",
            "UPDATE users SET a = (SELECT x FROM y WHERE id = 1)",
            "DELETE FROM users WHERE true",
            "DELETE FROM users WHERE NOT false",
            "UPDATE users SET a = 1 WHERE 1 = 1 RETURNING id",
        ],
    )
    def test_ms006_catches_unbounded_dml(self, tmp_path: Path, sql: str) -> None:
        path = _write_migration(tmp_path, f'def upgrade() -> None:\n    op.execute("{sql}")\n')
        assert "MS006" in _blocking_codes(migration_safety.analyze_file(path))

    def test_ms006_checks_downgrade_and_ignores_comments_strings_dollar_quotes(self, tmp_path: Path) -> None:
        downgrade_bad = _write_migration(
            tmp_path,
            'def upgrade() -> None:\n    pass\n'
            'def downgrade() -> None:\n    op.execute("DELETE FROM users")\n',
            filename="09_ms006_down.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(downgrade_bad)) == ["MS006"]

        safe = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    op.execute("""\n'
            "        -- DROP TABLE users; DELETE FROM users;\n"
            "        /* UPDATE users SET active = false; */\n"
            "        COMMENT ON TABLE users IS 'DROP TABLE users; DELETE FROM users';\n"
            "        CREATE OR REPLACE FUNCTION f() RETURNS void LANGUAGE plpgsql AS $body$\n"
            "        BEGIN DELETE FROM temp_tbl; END;\n"
            "        $body$;\n"
            "        UPDATE users SET is_active = false WHERE id = 42;\n"
            '    """)\n',
            filename="09_ms006_safe.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(safe)) == []


class TestDowngradeHelpersAndOriginScoping:
    def test_downgrade_drops_allowed_and_reachable_helpers_scanned(self, tmp_path: Path) -> None:
        path = _write_migration(
            tmp_path,
            "def _shared_helper() -> None:\n"
            '    op.drop_column("users", "legacy")\n'
            "def _cycle_a() -> None:\n"
            "    _cycle_b()\n"
            "def _cycle_b() -> None:\n"
            "    _cycle_a()\n"
            "def upgrade() -> None:\n"
            "    _shared_helper()\n"
            "    _cycle_a()\n"
            "def downgrade() -> None:\n"
            "    _shared_helper()\n"
            '    op.drop_table("users")\n',
            filename="09_helpers.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(path)) == ["MS002"]

    def test_strict_origin_flags_layer_08(self) -> None:
        layer_08 = VERSIONS_DIR / "08_enable_rls_policies.py"
        assert _blocking_codes(migration_safety.analyze_file(layer_08, strict_origin=False)) == []
        strict_codes = _blocking_codes(migration_safety.analyze_file(layer_08, strict_origin=True))
        assert "MS005" in strict_codes
        assert "MS009" in strict_codes


class TestOverrideGovernanceAndRatchet:
    def test_multiline_inline_preceding_and_stacked_overrides(self, tmp_path: Path) -> None:
        path = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    # migration-safety: allow-MS002 reason="Contract phase: legacy_a removed in PR #412"\n'
            '    op.drop_column("users", "legacy_a")\n'
            "    op.alter_column(\n"
            '        "users",\n'
            '        "bio",\n'
            '        type_=sa.BigInteger(),  # migration-safety: allow-MS003 '
            'reason="Contract phase: type change verified offline"\n'
            '        nullable=False,  # migration-safety: allow-MS004 '
            'reason="Backed by ck_users_bio_nn validated in rev 10"\n'
            "    )\n"
            '    # migration-safety: allow-MS001 reason="Contract phase: retiring legacy_a and legacy_b tables"\n'
            '    op.execute("DROP TABLE legacy_a; DROP TABLE legacy_b;")\n',
            filename="09_overrides_ok.py",
        )
        analysis = migration_safety.analyze_file(path)
        assert _blocking_codes(analysis) == []
        suppressed = [f for f in analysis.findings if f.suppressed_by is not None]
        assert len(suppressed) == 5

        # Documented override comments must not trigger comment_grease or suppression_ratchet.
        assert comment_grease.check_file(path, tmp_path) == []
        assert suppression_ratchet.scan_file(path, tmp_path) == []

    @pytest.mark.parametrize(
        "comment",
        [
            '# migration-safety: allow-all reason="Wildcard should always be rejected"',
            '# migration-safety: allow-MS002 reason="short"',
            '# migration-safety: allow-MS002 reason="todo todo todo todo"',
            '# migration-safety: allow-MS999 reason="Unknown rule code must fail MS010"',
            '# migration-safety: allow-MS010 reason="Cannot override MS010 directive rule"',
        ],
    )
    def test_malformed_overrides_emit_ms010(self, tmp_path: Path, comment: str) -> None:
        path = _write_migration(
            tmp_path,
            f"def upgrade() -> None:\n    {comment}\n    op.drop_column('users', 'legacy')\n",
        )
        assert "MS010" in _blocking_codes(migration_safety.analyze_file(path))

    def test_stale_and_duplicate_overrides_emit_ms010_and_strings_ignored(self, tmp_path: Path) -> None:
        stale = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    # migration-safety: allow-MS002 reason="Contract phase: stale directive on clean line"\n'
            '    note = "# migration-safety: allow-all"\n'
            "    _ = note\n",
            filename="09_stale.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(stale)) == ["MS010"]

        dup = _write_migration(
            tmp_path,
            "def upgrade() -> None:\n"
            '    # migration-safety: allow-MS002 reason="Contract phase: first directive for drop"\n'
            '    # migration-safety: allow-MS002 reason="Contract phase: duplicate directive for drop"\n'
            '    op.drop_column("users", "legacy")\n',
            filename="09_dup.py",
        )
        assert _blocking_codes(migration_safety.analyze_file(dup)) == ["MS010"]


class TestCliAndWorkflowWiring:
    def test_cli_formats_list_rules_and_error_exits(self, tmp_path: Path) -> None:
        script = str(REPO_ROOT / "scripts" / "checks" / "migration_safety.py")

        rules_proc = subprocess.run(
            [sys.executable, script, "--list-rules"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert rules_proc.returncode == 0
        for code in [f"MS{i:03d}" for i in range(1, 11)]:
            assert code in rules_proc.stdout

        bad = _write_migration(tmp_path, 'def upgrade() -> None:\n    op.drop_table("users")\n')
        init_file = tmp_path / "__init__.py"
        init_file.write_text("", encoding="utf-8")

        json_proc = subprocess.run(
            [sys.executable, script, "--format", "json", str(init_file), str(bad)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert json_proc.returncode == 1
        payload = json.loads(json_proc.stdout)
        assert payload["files_scanned"] == 1
        assert payload["blocking_count"] == 1
        assert payload["findings"][0]["rule_id"] == "MS001"

        gh_proc = subprocess.run(
            [sys.executable, script, "--format", "github", str(bad)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert gh_proc.returncode == 1
        assert "::error file=" in gh_proc.stdout

        missing_proc = subprocess.run(
            [sys.executable, script, str(tmp_path / "does_not_exist.py")],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert missing_proc.returncode == 2

        syntax_bad = tmp_path / "09_syntax_err.py"
        syntax_bad.write_text("def upgrade(:\n", encoding="utf-8")
        syntax_proc = subprocess.run(
            [sys.executable, script, str(syntax_bad)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert syntax_proc.returncode == 2

    def test_ci_workflow_and_pre_commit_wire_migration_safety(self) -> None:
        workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        lint_steps = workflow["jobs"]["lint"]["steps"]
        gate_steps = [
            s for s in lint_steps if "scripts/checks/migration_safety.py" in str(s.get("run", ""))
        ]
        assert len(gate_steps) == 1
        assert gate_steps[0].get("continue-on-error") is not True

        sql_steps = [
            s for s in lint_steps if "alembic -c src/alembic.ini upgrade head --sql" in str(s.get("run", ""))
        ]
        assert len(sql_steps) == 1
        assert sql_steps[0].get("continue-on-error") is not True

        pre_commit = yaml.safe_load(PRE_COMMIT_PATH.read_text(encoding="utf-8"))
        local_hooks = [
            h
            for repo in pre_commit["repos"]
            if repo["repo"] == "local"
            for h in repo["hooks"]
            if h["id"] == "migration-safety"
        ]
        assert len(local_hooks) == 1
        assert "scripts/checks/migration_safety.py" in local_hooks[0]["entry"]
