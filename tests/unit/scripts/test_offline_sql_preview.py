"""Unit tests for `scripts/offline_sql_preview.py`."""

from __future__ import annotations

from pathlib import Path

from scripts.offline_sql_preview import build_sql_preview, extract_changed_revisions, write_step_summary


def test_extract_changed_revisions_skips_init_and_non_literal(tmp_path: Path) -> None:
    init_file = tmp_path / "__init__.py"
    init_file.write_text("", encoding="utf-8")

    good_file = tmp_path / "09_good.py"
    good_file.write_text('revision: str = "09_good"\ndown_revision = "08_enable_rls_policies"\n', encoding="utf-8")

    dynamic_file = tmp_path / "10_dynamic.py"
    dynamic_file.write_text('BASE = "10"\nrevision = f"{BASE}_dyn"\n', encoding="utf-8")

    assert extract_changed_revisions([init_file, good_file, dynamic_file, tmp_path / "missing.py"]) == ["09_good"]


def test_build_sql_preview_extracts_matching_section_only() -> None:
    sql = (
        "SET lock_timeout = '5000ms';\n"
        "-- Running upgrade 01_a -> 02_b\n"
        "CREATE TABLE b (id INT);\n"
        "-- Running upgrade 02_b -> 03_c\n"
        "CREATE TABLE c (id INT);\n"
    )
    preview = build_sql_preview(sql, ["02_b"])
    assert preview is not None
    assert "CREATE TABLE b" in preview
    assert "CREATE TABLE c" not in preview
    assert build_sql_preview(sql, ["99_missing"]) is None


def _read_summary(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_write_step_summary_skips_init_only_and_avoids_unrelated_fallback(tmp_path: Path) -> None:
    sql_path = tmp_path / "upgrade.sql"
    sql_path.write_text("-- Running upgrade 01 -> 02\nCREATE TABLE unrelated (id INT);\n", encoding="utf-8")
    summary_path = tmp_path / "summary.md"

    init_file = tmp_path / "__init__.py"
    init_file.write_text("", encoding="utf-8")
    assert write_step_summary([init_file], sql_path, summary_path) is False
    assert not summary_path.exists()

    unmatched = tmp_path / "99_unmatched.py"
    unmatched.write_text('revision = "99_unmatched"\n', encoding="utf-8")
    assert write_step_summary([unmatched], sql_path, summary_path) is True
    content = _read_summary(summary_path)
    assert "No matching upgrade SQL section found" in content
    assert "CREATE TABLE unrelated" not in content
