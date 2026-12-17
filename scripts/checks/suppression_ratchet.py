"""Ratchet inline suppressions (``# type: ignore`` / ``# noqa``) in production code.

Suppression comments silence a checker for one line. Each one is a small,
deliberate exception, so the count may fall but must not rise unnoticed.

The count comes from ``tokenize`` COMMENT tokens under ``src/``: a string
literal or docstring that merely contains the text ``# noqa`` is not a
suppression and is not counted. Tests are excluded - a test may legitimately
pin source text.

The baseline lives in ``suppression_baseline.json`` and is written from a live
scan by this script:

    uv run python scripts/checks/suppression_ratchet.py --write-baseline

Do not hand-edit the baseline file. The test suite asserts it matches the live
tree, so a copied or stale number fails instead of silently drifting.

Usage:
    uv run python scripts/checks/suppression_ratchet.py
    uv run python scripts/checks/suppression_ratchet.py --write-baseline

Exit codes:
    0 - suppression count is at or below the baseline
    1 - suppression count exceeds the baseline (or baseline is missing)
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROD_ROOT = ROOT / "src"
BASELINE_FILE = Path(__file__).with_name("suppression_baseline.json")

IGNORED_DIRS = frozenset({"__pycache__", ".venv", "node_modules", ".git"})

TYPE_IGNORE = re.compile(r"#\s*type:\s*ignore\b")
NOQA = re.compile(r"#\s*noqa\b", re.IGNORECASE)


@dataclass(frozen=True, order=True)
class Finding:
    """One inline suppression directive."""

    path: str
    lineno: int
    kind: str
    text: str

    def format(self) -> str:
        return f"{self.path}:{self.lineno}: [{self.kind}] {self.text}"


def _display_path(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def comment_tokens(source: str) -> list[tokenize.TokenInfo]:
    """Every COMMENT token in ``source`` (strings and docstrings excluded)."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (SyntaxError, tokenize.TokenError):
        return []
    return [token for token in tokens if token.type == tokenize.COMMENT]


def scan_file(path: Path, root: Path) -> list[Finding]:
    """Return every suppression directive in one production file."""
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []

    rel = _display_path(path, root)
    findings: list[Finding] = []
    for token in comment_tokens(source):
        text = token.string
        if TYPE_IGNORE.search(text):
            findings.append(Finding(rel, token.start[0], "type: ignore", text.strip()))
        if NOQA.search(text):
            findings.append(Finding(rel, token.start[0], "noqa", text.strip()))
    return findings


def iter_prod_files(root: Path = ROOT) -> list[Path]:
    """Every production ``.py`` file under ``root/src``."""
    prod_root = root / "src"
    if not prod_root.is_dir():
        return []
    return sorted(
        path
        for path in prod_root.rglob("*.py")
        if not any(part in IGNORED_DIRS for part in path.parts)
    )


def scan(root: Path = ROOT) -> list[Finding]:
    """All suppression directives in the production tree."""
    findings: list[Finding] = []
    for path in iter_prod_files(root):
        findings.extend(scan_file(path, root))
    return sorted(findings)


def load_baseline(path: Path = BASELINE_FILE) -> int:
    """Read the committed baseline count."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    total = payload["total"]
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise ValueError(f"invalid suppression baseline in {path}: {total!r}")
    return total


def write_baseline(root: Path = ROOT, path: Path = BASELINE_FILE) -> int:
    """Recompute the baseline from a live scan and write it to disk."""
    total = len(scan(root))
    path.write_text(json.dumps({"total": total}, indent=2) + "\n", encoding="utf-8")
    return total


def run(root: Path = ROOT, baseline_path: Path = BASELINE_FILE) -> int:
    """Compare the live scan with the baseline; return the process exit code."""
    findings = scan(root)
    try:
        baseline = load_baseline(baseline_path)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"FAIL: cannot read suppression baseline {baseline_path}: {exc}", file=sys.stderr)
        return 1

    if len(findings) <= baseline:
        print(f"OK: {len(findings)} suppression(s), baseline {baseline}")
        return 0

    excess = len(findings) - baseline
    print(
        f"FAIL: suppression count rose to {len(findings)} (baseline {baseline}, +{excess})\n"
        "Remove a suppression or replace it with an explicit check; if a new one is\n"
        "genuinely required, regenerate the baseline with --write-baseline and explain\n"
        "it in review.\n",
        file=sys.stderr,
    )
    for finding in findings:
        print(f"  {finding.format()}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="recompute and write suppression_baseline.json from the live tree",
    )
    args = parser.parse_args(argv)
    if args.write_baseline:
        total = write_baseline()
        print(f"Wrote suppression baseline: {total} directive(s) -> {BASELINE_FILE}")
        return 0
    return run()


if __name__ == "__main__":
    sys.exit(main())
