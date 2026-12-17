"""Tests for the suppression ratchet (``scripts/checks/suppression_ratchet.py``).

The gate exists to stop inline ``# type: ignore`` / ``# noqa`` suppressions from
accumulating unnoticed. Like the comment-grease gate, it is only worth running
if it can fail, so these tests pin:

* real suppression comments are counted (including coded variants);
* strings, docstrings, and test files are NOT counted;
* the ratchet passes at or below baseline and fails above it;
* the baseline file is generated from a live scan, and the committed baseline
  matches the live tree rather than a stale copied number.

Deliberately NOT a source-text test: fixtures are written under ``tmp_path``,
not read from ``.py`` files in the repo.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.checks import suppression_ratchet as checker

ROOT = Path(__file__).resolve().parents[3]


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class TestCountsRealSuppressions:
    @pytest.mark.parametrize(
        ("source", "kind"),
        [
            ("x = 1  # type: ignore\n", "type: ignore"),
            ("x = 1  # type: ignore[arg-type]\n", "type: ignore"),
            ("x = 1  # noqa\n", "noqa"),
            ("x = 1  # noqa: BLE001\n", "noqa"),
            ("x = 1  # NOQA: E501\n", "noqa"),
        ],
    )
    def test_suppression_comment_is_counted(self, tmp_path: Path, source: str, kind: str) -> None:
        _write(tmp_path, "src/app/thing.py", source)
        findings = checker.scan(tmp_path)
        assert len(findings) == 1
        assert findings[0].kind == kind
        assert findings[0].path == "src/app/thing.py"
        assert findings[0].lineno == 1

    def test_multiple_lines_are_all_counted(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            "src/app/thing.py",
            "x = 1  # type: ignore[assignment]\n"
            "y = 2  # noqa: BLE001\n"
            "z = 3\n",
        )
        assert len(checker.scan(tmp_path)) == 2


class TestLeavesNonSuppressionsAlone:
    def test_strings_and_docstrings_are_not_comments(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            "src/app/thing.py",
            '"""Example: # noqa: BLE001"""\n'
            'MESSAGE = "# type: ignore[arg-type]"\n',
        )
        assert checker.scan(tmp_path) == []

    def test_plain_comments_are_not_counted(self, tmp_path: Path) -> None:
        _write(tmp_path, "src/app/thing.py", "# the word noqa in prose is not itself a suppression\n")
        assert checker.scan(tmp_path) == []

    def test_test_files_are_out_of_scope(self, tmp_path: Path) -> None:
        _write(tmp_path, "tests/test_thing.py", "x = 1  # noqa: BLE001\n")
        assert checker.scan(tmp_path) == []

    def test_non_python_files_are_ignored(self, tmp_path: Path) -> None:
        _write(tmp_path, "src/app/README.md", "# noqa\n")
        assert checker.scan(tmp_path) == []


class TestRatchet:
    def test_at_baseline_passes(self, tmp_path: Path) -> None:
        _write(tmp_path, "src/app/a.py", "x = 1  # noqa: BLE001\ny = 2  # type: ignore\n")
        baseline = tmp_path / "baseline.json"
        assert checker.write_baseline(tmp_path, baseline) == 2
        assert checker.load_baseline(baseline) == 2
        assert checker.run(tmp_path, baseline) == 0

    def test_below_baseline_passes(self, tmp_path: Path) -> None:
        _write(tmp_path, "src/app/a.py", "x = 1  # noqa: BLE001\n")
        baseline = tmp_path / "baseline.json"
        baseline.write_text('{"total": 2}\n', encoding="utf-8")
        assert checker.run(tmp_path, baseline) == 0

    def test_above_baseline_fails(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            "src/app/a.py",
            "x = 1  # noqa: BLE001\ny = 2  # type: ignore\nz = 3  # noqa\n",
        )
        baseline = tmp_path / "baseline.json"
        baseline.write_text('{"total": 2}\n', encoding="utf-8")
        assert checker.run(tmp_path, baseline) == 1

    def test_missing_baseline_fails_closed(self, tmp_path: Path) -> None:
        _write(tmp_path, "src/app/a.py", "x = 1\n")
        assert checker.run(tmp_path, tmp_path / "missing.json") == 1

    def test_write_baseline_computes_the_live_count(self, tmp_path: Path) -> None:
        _write(tmp_path, "src/app/a.py", "x = 1  # noqa\ny = 2  # type: ignore[arg-type]\n")
        baseline = tmp_path / "baseline.json"
        written = checker.write_baseline(tmp_path, baseline)
        assert written == len(checker.scan(tmp_path)) == 2
        assert checker.load_baseline(baseline) == written


class TestLiveRepository:
    """Guards the committed baseline against drift in either direction."""

    def test_repository_is_at_or_below_baseline(self) -> None:
        assert checker.main([]) == 0

    def test_committed_baseline_matches_live_tree(self) -> None:
        """The baseline must be the live scan, never a stale copied number."""
        live = len(checker.scan(ROOT))
        assert checker.load_baseline() == live, (
            "suppression_baseline.json is stale; regenerate it with "
            "`uv run python scripts/checks/suppression_ratchet.py --write-baseline`"
        )
