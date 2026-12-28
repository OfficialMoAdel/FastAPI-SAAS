"""Publish a GitHub Step Summary preview of Alembic offline SQL for changed revisions.

Extracted from `.github/workflows/tests.yml` so revision parsing and section matching
can be unit-tested like the static checks under `scripts/checks/`.

Usage:
    uv run python scripts/offline_sql_preview.py "<changed_files_newline_sep>" <sql_file> <summary_file>
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.checks.migration_graph import RevisionFileError, parse_revision

MAX_SUMMARY_PREVIEW_CHARS = 30_000


def extract_changed_revisions(changed_paths: Sequence[Path]) -> list[str]:
    """Return string Alembic `revision` identifiers from existing non-`__init__` files."""
    revisions: list[str] = []
    for path in changed_paths:
        if path.name == "__init__.py" or not path.is_file():
            continue
        try:
            parsed = parse_revision(path)
        except RevisionFileError:
            continue
        rev = parsed.get("revision")
        if isinstance(rev, str) and rev:
            revisions.append(rev)
    return revisions


def build_sql_preview(
    sql_text: str,
    revisions: Sequence[str],
    *,
    max_chars: int = MAX_SUMMARY_PREVIEW_CHARS,
) -> str | None:
    """Extract `-- Running upgrade ... -> <rev>` sections matching `revisions` (or None if none match)."""
    if not revisions:
        return None
    sections = re.split(r"(?m)(?=^-- Running upgrade )", sql_text)
    matched = [
        section
        for section in sections
        if any(f"-> {rev}\n" in section or f"-> {rev}\r\n" in section for rev in revisions)
    ]
    if not matched:
        return None
    preview = "\n".join(matched).strip()
    if len(preview) > max_chars:
        preview = preview[:max_chars] + "\n-- ... truncated (exceeds 30KB Step Summary budget) ..."
    return preview


def write_step_summary(
    changed_paths: Sequence[Path],
    sql_path: Path,
    summary_path: Path,
) -> bool:
    """Append an offline SQL preview section to `summary_path`. Returns True if written."""
    migration_paths = [p for p in changed_paths if p.name != "__init__.py"]
    if not migration_paths:
        return False

    sql_text = sql_path.read_text(encoding="utf-8")
    revisions = extract_changed_revisions(migration_paths)
    preview = build_sql_preview(sql_text, revisions)

    with summary_path.open("a", encoding="utf-8") as fh:
        fh.write("## Alembic Offline SQL Preview\n\n")
        fh.write("Changed migration files:\n```text\n" + "\n".join(str(p) for p in migration_paths) + "\n```\n\n")
        if preview is None:
            fh.write("_No matching upgrade SQL section found for the changed migration file(s)._\n")
        else:
            fh.write("<details><summary>Generated SQL for changed revision(s)</summary>\n\n```sql\n")
            fh.write(preview + "\n```\n</details>\n")
    return True


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3:
        print(
            "Usage: offline_sql_preview.py <changed_files_newline_sep> <sql_path> <summary_path>",
            file=sys.stderr,
        )
        return 2
    changed_paths = [Path(line.strip()) for line in args[0].splitlines() if line.strip()]
    write_step_summary(changed_paths, Path(args[1]), Path(args[2]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
