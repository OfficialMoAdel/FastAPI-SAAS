"""Zero-DB static migration safety linter for Alembic revisions (`MS001`-`MS010`).

Inspects `src/migrations/versions/*.py` via Python AST, `tokenize`, and a
single-pass SQL lexer to block destructive DDL, lock-amplifying alters,
unbounded DML, invalid `CONCURRENTLY` usage, and stale override directives
without connecting to PostgreSQL or importing migration modules.

Usage:
    uv run python scripts/checks/migration_safety.py [options] [files...]

Exit codes:
    0 - no blocking violations (active overrides printed for audit visibility)
    1 - one or more blocking violations (including malformed/stale MS010)
    2 - invalid CLI usage, missing path, or unparseable Python syntax
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import sys
import tokenize
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_VERSIONS_DIR = REPO_ROOT / "src" / "migrations" / "versions"

ORIGIN_REVISIONS: frozenset[str] = frozenset(
    {
        "01_foundation",
        "02_authentication",
        "03_access_control",
        "04_billing",
        "05_content_storage",
        "06_ai_features",
        "07_observability",
        "08_enable_rls_policies",
    }
)

HOT_TABLES: frozenset[str] = frozenset(
    {
        "users",
        "tenants",
        "audit_logs",
        "api_keys",
        "token_blacklist",
        "notifications",
        "webhook_deliveries",
        "outbox_events",
        "idempotency_keys",
        "billing_records",
        "user_subscriptions",
        "ai_chat_messages",
        "ai_token_usage",
        "files",
    }
)

KNOWN_RULES: frozenset[str] = frozenset(f"MS00{i}" for i in range(1, 10))

VOLATILE_FUNCTIONS: frozenset[str] = frozenset(
    {
        "gen_random_uuid",
        "uuid_generate_v1",
        "uuid_generate_v1mc",
        "uuid_generate_v4",
        "uuidv7",
        "random",
        "clock_timestamp",
        "timeofday",
        "nextval",
        "setval",
        "txid_current",
        "pg_current_xact_id",
    }
)

PLACEHOLDER_REASONS: frozenset[str] = frozenset(
    {"todo", "fixme", "temp", "skip", "placeholder", "wip"}
)

RULE_CATALOG: dict[str, tuple[str, str]] = {
    "MS001": (
        "Destructive table/schema/type drop or truncate",
        "Use Expand-Contract: stop reading/writing in Release N, drop in Release N+1 with "
        '`# migration-safety: allow-MS001 reason="..."`.',
    ),
    "MS002": (
        "Destructive column drop breaks rolling deploys",
        "Remove ORM column references in Release N; drop in Release N+1 with "
        '`# migration-safety: allow-MS002 reason="..."`.',
    ),
    "MS003": (
        "Locking column type rewrite, table/column rename, or recreate='always'",
        "Use Expand-Contract (add new column, dual-write, backfill, switch reads, drop old) "
        'or justify metadata-only changes with `# migration-safety: allow-MS003 reason="..."`.',
    ),
    "MS004": (
        "Unsafe NOT NULL addition, volatile default, or unvalidated SET NOT NULL",
        "Use a constant non-volatile server_default, or expand nullable -> batch backfill -> "
        "ADD CHECK (col IS NOT NULL) NOT VALID -> separate-tx VALIDATE CONSTRAINT -> SET NOT NULL.",
    ),
    "MS005": (
        "Non-concurrent index create/drop or REINDEX on existing table",
        "Wrap in `with op.get_context().autocommit_block():` and use "
        "`postgresql_concurrently=True` (or `CONCURRENTLY`).",
    ),
    "MS006": (
        "Unbounded or tautological UPDATE/DELETE without selective WHERE",
        "Scope DML with a selective top-level WHERE predicate "
        "(batch large backfills by key/ctid ranges or run via ARQ).",
    ),
    "MS007": (
        "Blocking constraint addition or same-transaction VALIDATE CONSTRAINT",
        "Use `postgresql_not_valid=True` / `NOT VALID` and run `VALIDATE CONSTRAINT` in a "
        "separate revision or `autocommit_block()`; for UNIQUE use "
        "`CREATE UNIQUE INDEX CONCURRENTLY` + `ADD CONSTRAINT ... UNIQUE USING INDEX`.",
    ),
    "MS008": (
        "CONCURRENTLY executed inside a transaction block",
        "Wrap the call inside `with op.get_context().autocommit_block():`.",
    ),
    "MS009": (
        "Uninspectable dynamic SQL passed to op.execute()",
        'Use explicit `op.*` helpers, static SQL, parameterized `sa.text("...").bindparams(...)`, '
        "or constant-folded module constants; otherwise justify with "
        '`# migration-safety: allow-MS009 reason="..."`.',
    ),
    "MS010": (
        "Malformed, invalid, or stale `# migration-safety:` override directive",
        'Use `# migration-safety: allow-MS00X reason="<engineering rationale >= 12 chars>"` '
        "and remove stale or duplicate directives.",
    ),
}

_DIRECTIVE_PREFIX_RE = re.compile(r"#\s*migration-safety\s*:", re.IGNORECASE)
_OVERRIDE_RE = re.compile(
    r'#\s*migration-safety:\s*allow-(?P<code>MS\d{3})\s+reason="(?P<reason>[^"]+)"\s*$'
)

# SQL statement & action regexes (applied after whitespace normalization)
_CREATE_TABLE_RE = re.compile(
    r"^CREATE\s+(?:UNLOGGED\s+|TEMP(?:ORARY)?\s+)?TABLE\s+"
    r'(?:IF\s+NOT\s+EXISTS\s+)?(?:"?[\w]+"?\.)?"?(?P<table>[\w]+)"?\b',
    re.IGNORECASE,
)
_CREATE_INDEX_RE = re.compile(
    r"^CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
    r'(?:(?:"?[\w]+"?\.)?"?(?P<index>[\w]+)"?\s+)?ON\s+(?:ONLY\s+)?(?:"?[\w]+"?\.)?"?(?P<table>[\w]+)"?\b',
    re.IGNORECASE,
)
_DROP_INDEX_RE = re.compile(
    r'^DROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?(?:"?[\w]+"?\.)?"?(?P<index>[\w]+)"?\b',
    re.IGNORECASE,
)
_MS001_SQL_RE = re.compile(
    r"^(?:DROP\s+TABLE\b|TRUNCATE\b|DROP\s+SCHEMA\b.*\bCASCADE\b|DROP\s+TYPE\b)",
    re.IGNORECASE,
)
_ALTER_TABLE_HEAD_RE = re.compile(
    r'^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?:"?[\w]+"?\.)?"?(?P<table>[\w]+)"?\s+(?P<rest>.+)$',
    re.IGNORECASE,
)
_ALTER_TYPE_RENAME_RE = re.compile(r"^ALTER\s+TYPE\b.*?\bRENAME\b", re.IGNORECASE)
_MS002_ACTION_RE = re.compile(
    r'^DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?(?!(?:CONSTRAINT|DEFAULT|NOT\s+NULL|IDENTITY|EXPRESSION)\b)[A-Za-z_"`]',
    re.IGNORECASE,
)
_MS003_ACTION_RE = re.compile(
    r"^(?:ALTER\s+(?:COLUMN\s+)?\S+\s+(?:SET\s+DATA\s+)?TYPE\b|RENAME\s+(?:COLUMN\b|TO\b))",
    re.IGNORECASE,
)
_MS004_ADD_COL_RE = re.compile(
    r"^ADD\s+(?:COLUMN\s+)?(?!(?:CONSTRAINT|PRIMARY|FOREIGN|UNIQUE|CHECK|EXCLUDE)\b)"
    r'(?:IF\s+NOT\s+EXISTS\s+)?(?P<col>"?[\w]+"?)\s+(?P<spec>.+)$',
    re.IGNORECASE,
)
_MS004_NOT_NULL_RE = re.compile(r"(?<!\bIS\s)\bNOT\s+NULL\b", re.IGNORECASE)
_MS004_SERIAL_IDENTITY_RE = re.compile(
    r"\b(?:SMALL|BIG)?SERIAL\b|\bGENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY\b",
    re.IGNORECASE,
)
_MS004_SET_NOT_NULL_RE = re.compile(
    r'^ALTER\s+(?:COLUMN\s+)?(?:"?(?P<col>[\w]+)"?)\s+SET\s+NOT\s+NULL\b',
    re.IGNORECASE,
)
_MS005_SQL_RE = re.compile(
    r"^(?:CREATE\s+(?:UNIQUE\s+)?INDEX\b(?!\s+CONCURRENTLY\b)"
    r"|DROP\s+INDEX\b(?!\s+CONCURRENTLY\b)"
    r"|REINDEX\s+(?:INDEX|TABLE|SCHEMA|DATABASE)\b(?!\s+CONCURRENTLY\b))",
    re.IGNORECASE,
)
_MS007_ADD_FK_CHECK_RE = re.compile(
    r'^ADD\s+(?:CONSTRAINT\s+"?(?P<cname>[\w]+)"?\s+)?(?P<kind>FOREIGN\s+KEY|CHECK)\b(?P<rest>.*)$',
    re.IGNORECASE,
)
_MS007_ADD_UNIQUE_PK_RE = re.compile(
    r"^ADD\s+(?:CONSTRAINT\s+\S+\s+)?(?:UNIQUE|PRIMARY\s+KEY)\b",
    re.IGNORECASE,
)
_MS007_ADD_EXCLUDE_RE = re.compile(
    r"^ADD\s+(?:CONSTRAINT\s+\S+\s+)?EXCLUDE\b",
    re.IGNORECASE,
)
_MS007_INLINE_CONSTRAINT_RE = re.compile(
    r"\b(?:REFERENCES|UNIQUE|PRIMARY\s+KEY)\b|\bCHECK\s*\(",
    re.IGNORECASE,
)
_VALIDATE_CONSTRAINT_RE = re.compile(
    r'^VALIDATE\s+CONSTRAINT\s+"?(?P<cname>[\w]+)"?\b',
    re.IGNORECASE,
)
_CHECK_IS_NOT_NULL_RE = re.compile(
    r'^\s*\(?\s*"?(?P<col>[A-Za-z_]\w*)"?\s+IS\s+NOT\s+NULL\s*\)?\s*$',
    re.IGNORECASE,
)
_VOLATILE_CALL_RE = re.compile(
    r"\b(" + "|".join(sorted(VOLATILE_FUNCTIONS)) + r")\s*\(",
    re.IGNORECASE,
)
_TAUTOLOGY_WHERE_RE = re.compile(
    r"^(?:TRUE|NOT\s+FALSE|1\s*=\s*1)$",
    re.IGNORECASE,
)
_DML_HEAD_RE = re.compile(r"^(?:UPDATE\b|DELETE\s+FROM\b)", re.IGNORECASE)
_CONCURRENTLY_RE = re.compile(r"\bCONCURRENTLY\b", re.IGNORECASE)


class RuleSeverity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


@dataclass(frozen=True, order=True)
class SafetyFinding:
    """One migration safety violation or advisory."""

    path: str
    lineno: int
    end_lineno: int
    rule_id: str
    severity: RuleSeverity
    message: str
    remediation: str
    table: str | None = None
    hot_table: bool = False
    suppressed_by: str | None = None

    def format_text(self) -> str:
        hot_tag = " [HOT TABLE]" if self.hot_table else ""
        return (
            f"{self.path}:{self.lineno}: [{self.severity.value.upper()}] "
            f"{self.rule_id}{hot_tag}: {self.message}\n"
            f"  Remediation: {self.remediation}"
        )

    def format_github(self) -> str:
        level = "notice" if self.severity == RuleSeverity.INFO else self.severity.value
        hot_tag = " [HOT TABLE]" if self.hot_table else ""
        msg = f"{self.rule_id}{hot_tag}: {self.message} | Fix: {self.remediation}".replace("%", "%25").replace(
            "\n", "%0A"
        )
        return f"::{level} file={self.path},line={self.lineno},endLine={self.end_lineno}::{msg}"

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "lineno": self.lineno,
            "end_lineno": self.end_lineno,
            "rule_id": self.rule_id,
            "severity": self.severity.value,
            "message": self.message,
            "remediation": self.remediation,
            "table": self.table,
            "hot_table": self.hot_table,
            "suppressed_by": self.suppressed_by,
        }


@dataclass(frozen=True)
class OverrideDirective:
    """Parsed `# migration-safety: allow-MS0XX reason="..."` comment."""

    path: str
    comment_lineno: int
    is_comment_only_line: bool
    bound_start_lineno: int
    rule_id: str
    reason: str


@dataclass(frozen=True)
class MigrationAnalysis:
    """Complete analysis result for a single migration file."""

    path: Path
    revision: str | None
    is_origin_layer: bool
    created_tables: frozenset[str]
    created_indexes: frozenset[str]
    findings: tuple[SafetyFinding, ...]
    overrides: tuple[OverrideDirective, ...]


@dataclass
class SafetyReport:
    """Aggregate report across all scanned migration files."""

    files_scanned: int = 0
    analyses: list[MigrationAnalysis] = field(default_factory=list)

    @property
    def blocking_findings(self) -> list[SafetyFinding]:
        return [
            f
            for a in self.analyses
            for f in a.findings
            if f.severity == RuleSeverity.ERROR and f.suppressed_by is None
        ]

    @property
    def suppressed_findings(self) -> list[SafetyFinding]:
        return [f for a in self.analyses for f in a.findings if f.suppressed_by is not None]


def _display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _unquote_ident(raw: str) -> str:
    return raw.strip().strip('"').strip("`").lower()


# ---------------------------------------------------------------------------
# Override directive parsing & matching
# ---------------------------------------------------------------------------


def _validate_override_reason(reason: str) -> str | None:
    cleaned = reason.strip()
    if len(cleaned) < 12:
        return f"Override reason is too short ({len(cleaned)} < 12 chars): {cleaned!r}"
    lower = cleaned.lower()
    words = re.findall(r"[a-z]+", lower)
    if lower in PLACEHOLDER_REASONS or (words and all(w in PLACEHOLDER_REASONS for w in words)):
        return f"Override reason uses placeholder text: {cleaned!r}"
    return None


def _compute_bound_start(comment_lineno: int, comment_only_lines: set[int], lines: list[str]) -> int:
    idx = comment_lineno
    total = len(lines)
    while idx < total:
        next_lineno = idx + 1
        if next_lineno in comment_only_lines:
            idx = next_lineno
            continue
        if not lines[next_lineno - 1].strip():
            return comment_lineno
        return next_lineno
    return comment_lineno


def _parse_overrides(source: str, rel_path: str) -> tuple[list[OverrideDirective], list[SafetyFinding]]:
    directives: list[OverrideDirective] = []
    errors: list[SafetyFinding] = []
    lines = source.splitlines()

    code_lines: set[int] = set()
    comments: list[tokenize.TokenInfo] = []
    skip_types = {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENDMARKER,
        tokenize.ENCODING,
    }
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                comments.append(tok)
            elif tok.type not in skip_types and tok.string.strip():
                for ln in range(tok.start[0], tok.end[0] + 1):
                    code_lines.add(ln)
    except (SyntaxError, tokenize.TokenError):
        return directives, errors

    comment_only_lines = {c.start[0] for c in comments if c.start[0] not in code_lines}

    for tok in comments:
        if not _DIRECTIVE_PREFIX_RE.search(tok.string):
            continue
        lineno = tok.start[0]
        match = _OVERRIDE_RE.search(tok.string)
        if not match:
            errors.append(
                SafetyFinding(
                    path=rel_path,
                    lineno=lineno,
                    end_lineno=lineno,
                    rule_id="MS010",
                    severity=RuleSeverity.ERROR,
                    message=f"Malformed migration-safety directive: {tok.string.strip()}",
                    remediation=RULE_CATALOG["MS010"][1],
                )
            )
            continue

        code = match.group("code")
        reason = match.group("reason")
        if code not in KNOWN_RULES:
            errors.append(
                SafetyFinding(
                    path=rel_path,
                    lineno=lineno,
                    end_lineno=lineno,
                    rule_id="MS010",
                    severity=RuleSeverity.ERROR,
                    message=f"Unknown or non-overridable rule code {code!r} in directive",
                    remediation=RULE_CATALOG["MS010"][1],
                )
            )
            continue

        reason_err = _validate_override_reason(reason)
        if reason_err is not None:
            errors.append(
                SafetyFinding(
                    path=rel_path,
                    lineno=lineno,
                    end_lineno=lineno,
                    rule_id="MS010",
                    severity=RuleSeverity.ERROR,
                    message=reason_err,
                    remediation=RULE_CATALOG["MS010"][1],
                )
            )
            continue

        is_only = lineno in comment_only_lines
        bound = _compute_bound_start(lineno, comment_only_lines, lines) if is_only else lineno
        directives.append(
            OverrideDirective(
                path=rel_path,
                comment_lineno=lineno,
                is_comment_only_line=is_only,
                bound_start_lineno=bound,
                rule_id=code,
                reason=reason.strip(),
            )
        )

    return directives, errors


def _directive_matches(d: OverrideDirective, f: SafetyFinding) -> bool:
    if d.rule_id != f.rule_id:
        return False
    if f.lineno <= d.comment_lineno <= f.end_lineno:
        return True
    return d.is_comment_only_line and d.bound_start_lineno == f.lineno


def _apply_overrides(
    findings: list[SafetyFinding],
    directives: list[OverrideDirective],
    rel_path: str,
) -> list[SafetyFinding]:
    matched_indices: set[int] = set()
    resolved: list[SafetyFinding] = []

    for finding in findings:
        if finding.rule_id == "MS010" or finding.severity == RuleSeverity.INFO:
            resolved.append(finding)
            continue
        matched: OverrideDirective | None = None
        for idx, directive in enumerate(directives):
            if _directive_matches(directive, finding):
                matched = directive
                matched_indices.add(idx)
                break
        if matched is not None:
            resolved.append(
                SafetyFinding(
                    path=finding.path,
                    lineno=finding.lineno,
                    end_lineno=finding.end_lineno,
                    rule_id=finding.rule_id,
                    severity=finding.severity,
                    message=finding.message,
                    remediation=finding.remediation,
                    table=finding.table,
                    hot_table=finding.hot_table,
                    suppressed_by=matched.reason,
                )
            )
        else:
            resolved.append(finding)

    for idx, directive in enumerate(directives):
        if idx not in matched_indices:
            resolved.append(
                SafetyFinding(
                    path=rel_path,
                    lineno=directive.comment_lineno,
                    end_lineno=directive.comment_lineno,
                    rule_id="MS010",
                    severity=RuleSeverity.ERROR,
                    message=(
                        f"Stale or duplicate override directive `allow-{directive.rule_id}` "
                        "did not suppress any violation on its target statement"
                    ),
                    remediation=RULE_CATALOG["MS010"][1],
                )
            )

    return sorted(resolved)


# ---------------------------------------------------------------------------
# SQL lexical normalization & sub-parsing
# ---------------------------------------------------------------------------


def _match_dollar_tag(raw: str, pos: int) -> str | None:
    if raw[pos] != "$":
        return None
    end = pos + 1
    if end < len(raw) and raw[end] == "$":
        return "$$"
    if end < len(raw) and (raw[end].isalpha() or raw[end] == "_"):
        end += 1
        while end < len(raw) and (raw[end].isalnum() or raw[end] == "_"):
            end += 1
        if end < len(raw) and raw[end] == "$":
            return raw[pos : end + 1]
    return None


def _scan_block_comment(raw: str, pos: int) -> int:
    depth = 1
    i = pos + 2
    n = len(raw)
    while i < n and depth > 0:
        if raw[i : i + 2] == "/*":
            depth += 1
            i += 2
        elif raw[i : i + 2] == "*/":
            depth -= 1
            i += 2
        else:
            i += 1
    return i


def _scan_single_quoted(raw: str, pos: int, *, escape_string: bool = False) -> int:
    i = pos + 1
    n = len(raw)
    while i < n:
        if escape_string and raw[i] == "\\":
            i += 2
            continue
        if raw[i] == "'":
            if i + 1 < n and raw[i + 1] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    return n


def _scan_double_quoted(raw: str, pos: int) -> int:
    i = pos + 1
    n = len(raw)
    while i < n:
        if raw[i] == '"':
            if i + 1 < n and raw[i + 1] == '"':
                i += 2
                continue
            return i + 1
        i += 1
    return n


def _split_and_normalize_sql(raw: str) -> list[str]:
    """Strip SQL comments, string bodies, and dollar quotes; split on `;` and collapse whitespace."""
    stmts: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(raw)

    while i < n:
        ch = raw[i]
        if ch == "-" and i + 1 < n and raw[i + 1] == "-":
            nl = raw.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            buf.append(" ")
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i = _scan_block_comment(raw, i)
            buf.append(" ")
            continue
        if ch == '"':
            end = _scan_double_quoted(raw, i)
            buf.append(raw[i:end])
            i = end
            continue
        if (
            ch in ("E", "e")
            and i + 1 < n
            and raw[i + 1] == "'"
            and (i == 0 or not (raw[i - 1].isalnum() or raw[i - 1] == "_"))
        ):
            i = _scan_single_quoted(raw, i + 1, escape_string=True)
            buf.append("''")
            continue
        if ch == "'":
            i = _scan_single_quoted(raw, i)
            buf.append("''")
            continue
        if ch == "$":
            tag = _match_dollar_tag(raw, i)
            if tag is not None:
                close = raw.find(tag, i + len(tag))
                i = n if close == -1 else close + len(tag)
                buf.append(" $$ $$ ")
                continue
        if ch == ";":
            cleaned = re.sub(r"\s+", " ", "".join(buf)).strip()
            if cleaned:
                stmts.append(cleaned)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1

    tail = re.sub(r"\s+", " ", "".join(buf)).strip()
    if tail:
        stmts.append(tail)
    return stmts


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    for idx, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            part = text[start:idx].strip()
            if part:
                parts.append(part)
            start = idx + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _extract_ctes_and_main(stmt: str) -> tuple[list[str], str]:
    """Extract CTE bodies from a leading `WITH [RECURSIVE] ...` clause and return `(cte_bodies, main_stmt)`."""
    head = re.match(r"^WITH\s+(?:RECURSIVE\s+)?", stmt, re.IGNORECASE)
    if not head:
        return [], stmt

    cte_bodies: list[str] = []
    pos = head.end()
    n = len(stmt)

    while pos < n:
        as_match = re.match(
            r'^(?:"?[\w]+"?)\s*(?:\([^)]*\)\s*)?AS\s+(?:(?:NOT\s+)?MATERIALIZED\s+)?\(',
            stmt[pos:],
            re.IGNORECASE,
        )
        if not as_match:
            return cte_bodies, stmt[pos:].strip()
        body_start = pos + as_match.end()
        depth = 1
        i = body_start
        while i < n and depth > 0:
            if stmt[i] == "(":
                depth += 1
            elif stmt[i] == ")":
                depth -= 1
            i += 1
        cte_bodies.append(stmt[body_start : i - 1].strip())
        pos = i
        while pos < n and stmt[pos].isspace():
            pos += 1
        if pos < n and stmt[pos] == ",":
            pos += 1
            while pos < n and stmt[pos].isspace():
                pos += 1
            continue
        break

    return cte_bodies, stmt[pos:].strip()


def _find_top_level_where_clause(stmt: str) -> str | None:
    """Return text following a top-level WHERE (paren depth 0), or None if absent."""
    depth = 0
    i = 0
    n = len(stmt)
    while i < n:
        ch = stmt[i]
        if ch == '"':
            i = _scan_double_quoted(stmt, i)
            continue
        if ch == "'":
            i = _scan_single_quoted(stmt, i)
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")" and depth > 0:
            depth -= 1
            i += 1
            continue
        if depth == 0 and stmt[i : i + 5].upper() == "WHERE":
            prev_ok = i == 0 or not (stmt[i - 1].isalnum() or stmt[i - 1] == "_")
            next_ok = i + 5 == n or not (stmt[i + 5].isalnum() or stmt[i + 5] == "_")
            if prev_ok and next_ok:
                return stmt[i + 5 :].strip()
        i += 1
    return None


def _is_tautological_where(where_tail: str) -> bool:
    predicate = re.split(r"\bRETURNING\b", where_tail, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    while predicate.startswith("(") and predicate.endswith(")"):
        inner = predicate[1:-1].strip()
        if not inner:
            break
        depth = 0
        balanced = True
        for ch in inner:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    balanced = False
                    break
        if not balanced or depth != 0:
            break
        predicate = inner
    return bool(_TAUTOLOGY_WHERE_RE.match(predicate))


def _check_dml_statement(stmt: str) -> str | None:
    """Return an MS006 error message if `stmt` (or any CTE inside it) has unbounded UPDATE/DELETE."""
    cte_bodies, main_stmt = _extract_ctes_and_main(stmt)
    for body in cte_bodies:
        nested_err = _check_dml_statement(body)
        if nested_err is not None:
            return nested_err

    if not _DML_HEAD_RE.match(main_stmt):
        return None
    where_tail = _find_top_level_where_clause(main_stmt)
    if where_tail is None:
        return "Unbounded UPDATE/DELETE without a top-level WHERE clause"
    if _is_tautological_where(where_tail):
        return "Unbounded UPDATE/DELETE with tautological WHERE predicate"
    return None


# ---------------------------------------------------------------------------
# AST constant folding & SQLAlchemy helpers
# ---------------------------------------------------------------------------


def _resolve_string_node(node: ast.AST | None, const_env: dict[str, str]) -> str | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return const_env.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _resolve_string_node(node.left, const_env)
        right = _resolve_string_node(node.right, const_env)
        return None if (left is None or right is None) else left + right
    if isinstance(node, ast.JoinedStr):
        chunks: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                chunks.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                if (
                    isinstance(value.value, ast.Name)
                    and value.value.id in const_env
                    and value.conversion == -1
                    and value.format_spec is None
                ):
                    chunks.append(const_env[value.value.id])
                else:
                    return None
            else:
                return None
        return "".join(chunks)
    return None


def _unwrap_sql_text_expr(node: ast.AST, const_env: dict[str, str]) -> str | None:
    """Resolve string literal, constant/f-string, or `sa.text(<resolvable>).bindparams(...)`."""
    cur: ast.AST = node
    while (
        isinstance(cur, ast.Call)
        and isinstance(cur.func, ast.Attribute)
        and cur.func.attr == "bindparams"
    ):
        cur = cur.func.value

    if isinstance(cur, ast.Call):
        func_name = _call_tail_name(cur.func)
        if func_name == "text":
            text_arg = cur.args[0] if cur.args else _kwarg(cur, "text")
            if text_arg is not None:
                return _resolve_string_node(text_arg, const_env)
    return _resolve_string_node(cur, const_env)


def _call_tail_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _build_const_env(tree: ast.Module) -> dict[str, str]:
    env: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            val = _resolve_string_node(node.value, env)
            if val is not None:
                env[node.targets[0].id] = val
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            val = _resolve_string_node(node.value, env)
            if val is not None:
                env[node.target.id] = val
    return env


def _parse_revision(tree: ast.Module) -> str | None:
    for node in tree.body:
        if not isinstance(node, ast.Assign | ast.AnnAssign):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(isinstance(t, ast.Name) and t.id == "revision" for t in targets) and node.value is not None:
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return node.value.value
    return None


def _kwarg(call: ast.Call, name: str) -> ast.AST | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _is_const_bool(node: ast.AST | None, expected: bool) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, bool) and node.value is expected


def _is_const_none(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _parse_sa_string_type(node: ast.AST | None) -> tuple[str | None, int | None]:
    """Return `('string' | 'text', length | None)` for provable SQLAlchemy string types."""
    if node is None:
        return None, None
    if isinstance(node, ast.Call):
        name = _call_tail_name(node.func)
        if name is None:
            return None, None
        upper = name.upper()
        if upper == "TEXT":
            return "text", None
        if upper in {"STRING", "VARCHAR", "UNICODE"}:
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, int):
                return "string", node.args[0].value
            length_arg = _kwarg(node, "length")
            if isinstance(length_arg, ast.Constant) and isinstance(length_arg.value, int):
                return "string", length_arg.value
            return "string", None
        return None, None
    name = _call_tail_name(node)
    if name is None:
        return None, None
    upper = name.upper()
    if upper == "TEXT":
        return "text", None
    if upper in {"STRING", "VARCHAR", "UNICODE"}:
        return "string", None
    return None, None


def _is_safe_string_widening(existing_node: ast.AST | None, new_node: ast.AST | None) -> bool:
    old_kind, old_len = _parse_sa_string_type(existing_node)
    new_kind, new_len = _parse_sa_string_type(new_node)
    if old_kind is None or new_kind is None:
        return False
    if old_kind == "text":
        return new_kind == "text"
    # old_kind == "string"
    if new_kind == "text":
        return True
    # old_kind == "string" and new_kind == "string"
    if old_len is None:
        # Unbounded String() -> String(n) is a NARROWING (table rewrite)!
        return new_len is None
    return new_len is None or new_len >= old_len


def _server_default_is_volatile(node: ast.AST, const_env: dict[str, str]) -> str | None:
    sql_text = _unwrap_sql_text_expr(node, const_env)
    if sql_text is not None:
        match = _VOLATILE_CALL_RE.search(sql_text)
        return match.group(1) if match else None
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            func_name = _call_tail_name(sub.func)
            if func_name == "text":
                nested_sql = _unwrap_sql_text_expr(sub, const_env)
                if nested_sql is not None:
                    match = _VOLATILE_CALL_RE.search(nested_sql)
                    if match:
                        return match.group(1)
            elif func_name and func_name.lower() in VOLATILE_FUNCTIONS:
                return func_name
    return None


def _is_autocommit_block_expr(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _call_tail_name(node.func) == "autocommit_block"


def _is_get_bind_expr(node: ast.AST | None, bind_vars: set[str]) -> bool:
    """Return True when `node` evaluates to an Alembic/SQLAlchemy bind connection."""
    if node is None:
        return False
    if isinstance(node, ast.Name):
        return node.id in bind_vars
    if isinstance(node, ast.Call):
        return (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "get_bind"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "op"
        )
    if isinstance(node, ast.Attribute) and node.attr == "connection":
        return (
            isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "get_context"
            and isinstance(node.value.func.value, ast.Name)
            and node.value.func.value.id == "op"
        )
    return False


def _extract_batch_alter_table(node: ast.AST, const_env: dict[str, str]) -> tuple[str | None, bool]:
    if not isinstance(node, ast.Call):
        return None, False
    if not (isinstance(node.func, ast.Attribute) and node.func.attr == "batch_alter_table"):
        return None, False
    if not (isinstance(node.func.value, ast.Name) and node.func.value.id == "op"):
        return None, False
    table = _resolve_string_node(node.args[0], const_env) if node.args else _resolve_string_node(
        _kwarg(node, "table_name"), const_env
    )
    recreate_node = _kwarg(node, "recreate")
    recreate_always = isinstance(recreate_node, ast.Constant) and recreate_node.value == "always"
    return table, recreate_always


# ---------------------------------------------------------------------------
# AST migration analyzer
# ---------------------------------------------------------------------------


class _MigrationAnalyzer:
    def __init__(
        self,
        *,
        rel_path: str,
        tree: ast.Module,
        revision: str | None,
        strict_origin: bool,
    ) -> None:
        self.rel_path = rel_path
        self.tree = tree
        self.revision = revision
        self.is_origin_layer = revision in ORIGIN_REVISIONS
        self.enforce_live_rules = (not self.is_origin_layer) or strict_origin
        self.const_env = _build_const_env(tree)
        self.funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
            node.name: node
            for node in tree.body
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        self.created_tables: set[str] = set()
        self.created_indexes: set[str] = set()
        self.findings: list[SafetyFinding] = []
        self.in_autocommit_block = False
        self.tx_epoch = 0
        self.not_valid_constraints: dict[tuple[str, str], tuple[int, str | None]] = {}
        self.validated_not_null_cols: set[tuple[str, str]] = set()
        self.batch_tables: dict[str, str] = {}
        self.bind_vars: set[str] = set()

    def run(self) -> None:
        if "upgrade" in self.funcs:
            self.bind_vars = set()
            self._walk_stmts(self.funcs["upgrade"].body, mode="upgrade", call_stack={"upgrade"})
        if "downgrade" in self.funcs:
            self.bind_vars = set()
            self._walk_stmts(self.funcs["downgrade"].body, mode="downgrade", call_stack={"downgrade"})

    def _emit(
        self,
        node: ast.AST,
        rule_id: str,
        message: str,
        *,
        severity: RuleSeverity = RuleSeverity.ERROR,
        table: str | None = None,
        tag_hot: bool = False,
    ) -> None:
        lineno = getattr(node, "lineno", 1)
        end_lineno = getattr(node, "end_lineno", None) or lineno
        norm_table = _unquote_ident(table) if table else None
        hot = bool(tag_hot and norm_table and norm_table in HOT_TABLES)
        self.findings.append(
            SafetyFinding(
                path=self.rel_path,
                lineno=lineno,
                end_lineno=end_lineno,
                rule_id=rule_id,
                severity=severity,
                message=message,
                remediation=RULE_CATALOG[rule_id][1],
                table=norm_table,
                hot_table=hot,
            )
        )

    def _walk_stmts(self, stmts: list[ast.stmt], *, mode: str, call_stack: set[str]) -> None:
        for stmt in stmts:
            self._walk_stmt(stmt, mode=mode, call_stack=call_stack)

    def _walk_stmt(self, stmt: ast.stmt, *, mode: str, call_stack: set[str]) -> None:
        if isinstance(stmt, ast.With | ast.AsyncWith):
            self._walk_with(stmt, mode=mode, call_stack=call_stack)
            return
        if isinstance(stmt, ast.If | ast.For | ast.AsyncFor | ast.While):
            cond_expr = stmt.test if isinstance(stmt, ast.If | ast.While) else stmt.iter
            self._inspect_expr(cond_expr, mode=mode, call_stack=call_stack)
            self._walk_stmts(stmt.body, mode=mode, call_stack=call_stack)
            self._walk_stmts(stmt.orelse, mode=mode, call_stack=call_stack)
            return
        if isinstance(stmt, ast.Try | ast.TryStar):
            self._walk_stmts(stmt.body, mode=mode, call_stack=call_stack)
            for handler in stmt.handlers:
                self._walk_stmts(handler.body, mode=mode, call_stack=call_stack)
            self._walk_stmts(stmt.orelse, mode=mode, call_stack=call_stack)
            self._walk_stmts(stmt.finalbody, mode=mode, call_stack=call_stack)
            return
        if isinstance(stmt, ast.Match):
            for case in stmt.cases:
                self._walk_stmts(case.body, mode=mode, call_stack=call_stack)
            return
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            return
        if isinstance(stmt, ast.Assign):
            self._inspect_expr(stmt.value, mode=mode, call_stack=call_stack)
            is_bind = _is_get_bind_expr(stmt.value, self.bind_vars)
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    if is_bind:
                        self.bind_vars.add(target.id)
                    else:
                        self.bind_vars.discard(target.id)
            return
        if isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                self._inspect_expr(stmt.value, mode=mode, call_stack=call_stack)
            if isinstance(stmt.target, ast.Name):
                if _is_get_bind_expr(stmt.value, self.bind_vars):
                    self.bind_vars.add(stmt.target.id)
                else:
                    self.bind_vars.discard(stmt.target.id)
            return
        self._inspect_expr(stmt, mode=mode, call_stack=call_stack)

    def _walk_with(self, stmt: ast.With | ast.AsyncWith, *, mode: str, call_stack: set[str]) -> None:
        entered_autocommit = False
        added_batch_vars: list[tuple[str, str | None]] = []
        added_bind_vars: list[tuple[str, bool]] = []

        for item in stmt.items:
            if _is_autocommit_block_expr(item.context_expr):
                entered_autocommit = True
            else:
                table, recreate_always = _extract_batch_alter_table(item.context_expr, self.const_env)
                if table is not None:
                    norm_table = _unquote_ident(table)
                    if recreate_always and mode == "upgrade" and norm_table not in self.created_tables:
                        self._emit(
                            item.context_expr,
                            "MS003",
                            f"batch_alter_table({table!r}, recreate='always') copies and recreates the table",
                            table=norm_table,
                        )
                    if isinstance(item.optional_vars, ast.Name):
                        prev = self.batch_tables.get(item.optional_vars.id)
                        self.batch_tables[item.optional_vars.id] = norm_table
                        added_batch_vars.append((item.optional_vars.id, prev))
                elif isinstance(item.optional_vars, ast.Name) and _is_get_bind_expr(item.context_expr, self.bind_vars):
                    var_name = item.optional_vars.id
                    added_bind_vars.append((var_name, var_name in self.bind_vars))
                    self.bind_vars.add(var_name)

        prev_autocommit = self.in_autocommit_block
        if entered_autocommit:
            self.tx_epoch += 1
            self.in_autocommit_block = True
        try:
            self._walk_stmts(stmt.body, mode=mode, call_stack=call_stack)
        finally:
            if entered_autocommit:
                self.in_autocommit_block = prev_autocommit
                self.tx_epoch += 1
            for var_name, prev in reversed(added_batch_vars):
                if prev is None:
                    self.batch_tables.pop(var_name, None)
                else:
                    self.batch_tables[var_name] = prev
            for var_name, was_present in reversed(added_bind_vars):
                if not was_present:
                    self.bind_vars.discard(var_name)

    def _inspect_expr(self, node: ast.AST, *, mode: str, call_stack: set[str]) -> None:
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            self._handle_call(child, mode=mode, call_stack=call_stack)

    def _handle_call(self, call: ast.Call, *, mode: str, call_stack: set[str]) -> None:
        if isinstance(call.func, ast.Name) and call.func.id in self.funcs:
            helper_name = call.func.id
            if helper_name not in call_stack:
                helper_fn = self.funcs[helper_name]
                prev_bind_vars = self.bind_vars
                callee_bind_vars: set[str] = set()
                pos_params = list(helper_fn.args.posonlyargs) + list(helper_fn.args.args)
                for idx, arg in enumerate(call.args):
                    if idx < len(pos_params) and _is_get_bind_expr(arg, prev_bind_vars):
                        callee_bind_vars.add(pos_params[idx].arg)
                all_param_names = {p.arg for p in pos_params} | {p.arg for p in helper_fn.args.kwonlyargs}
                for kw in call.keywords:
                    if kw.arg and kw.arg in all_param_names and _is_get_bind_expr(kw.value, prev_bind_vars):
                        callee_bind_vars.add(kw.arg)
                call_stack.add(helper_name)
                self.bind_vars = callee_bind_vars
                try:
                    self._walk_stmts(helper_fn.body, mode=mode, call_stack=call_stack)
                finally:
                    self.bind_vars = prev_bind_vars
                    call_stack.remove(helper_name)
            return

        if not isinstance(call.func, ast.Attribute):
            return

        method = call.func.attr
        if method in {"execute", "exec_driver_sql"} and _is_get_bind_expr(call.func.value, self.bind_vars):
            self._check_op_execute(call, mode=mode)
            if self.in_autocommit_block:
                self.tx_epoch += 1
            return

        if not isinstance(call.func.value, ast.Name):
            return

        target_name = call.func.value.id

        if target_name == "op":
            self._dispatch_op_call(call, method, table_override=None, mode=mode)
            if self.in_autocommit_block:
                self.tx_epoch += 1
        elif target_name in self.batch_tables:
            self._dispatch_op_call(call, method, table_override=self.batch_tables[target_name], mode=mode)
            if self.in_autocommit_block:
                self.tx_epoch += 1

    def _dispatch_op_call(
        self,
        call: ast.Call,
        method: str,
        *,
        table_override: str | None,
        mode: str,
    ) -> None:
        if method == "execute":
            self._check_op_execute(call, mode=mode)
            return
        if method in {"create_index", "drop_index"}:
            self._check_index_op(call, method, table_override=table_override, mode=mode)
            return
        if mode != "upgrade":
            return
        if method == "create_table":
            self._record_create_table(call)
        elif method == "drop_table":
            table = self._arg_str(call, 0, "table_name")
            self._emit(call, "MS001", f"Destructive op.drop_table({table or '...'}) in upgrade()", table=table)
        elif method == "drop_column":
            table = table_override or self._arg_str(call, 0, "table_name")
            col = self._arg_str(call, 0 if table_override else 1, "column_name")
            self._emit(
                call,
                "MS002",
                f"Destructive drop_column({table or '...'}, {col or '...'}) in upgrade()",
                table=table,
            )
        elif method == "rename_table":
            table = self._arg_str(call, 0, "old_table_name")
            self._emit(call, "MS003", f"op.rename_table({table or '...'}) breaks in-flight queries", table=table)
        elif method == "alter_column":
            self._check_alter_column(call, table_override=table_override)
        elif method == "add_column":
            self._check_add_column(call, table_override=table_override)
        elif method in {"create_foreign_key", "create_check_constraint", "create_unique_constraint"}:
            self._check_constraint_op(call, method, table_override=table_override)

    def _arg_str(self, call: ast.Call, pos: int, kw: str) -> str | None:
        if len(call.args) > pos:
            val = _resolve_string_node(call.args[pos], self.const_env)
            if val is not None:
                return val
        return _resolve_string_node(_kwarg(call, kw), self.const_env)

    def _record_create_table(self, call: ast.Call) -> None:
        table = self._arg_str(call, 0, "table_name")
        if table:
            self.created_tables.add(_unquote_ident(table))

    def _check_alter_column(self, call: ast.Call, *, table_override: str | None) -> None:
        table = table_override or self._arg_str(call, 0, "table_name")
        col = self._arg_str(call, 0 if table_override else 1, "column_name")
        norm_table = _unquote_ident(table) if table else None

        type_node = _kwarg(call, "type_")
        if type_node is not None and not _is_const_none(type_node):
            existing_node = _kwarg(call, "existing_type")
            if _is_safe_string_widening(existing_node, type_node):
                self._emit(
                    call,
                    "MS003",
                    f"Metadata-only string widening on {table or '?'}.{col or '?'}",
                    severity=RuleSeverity.INFO,
                    table=norm_table,
                )
            else:
                self._emit(
                    call,
                    "MS003",
                    f"alter_column(..., type_=...) on {table or '?'}.{col or '?'} risks ACCESS EXCLUSIVE table rewrite",
                    table=norm_table,
                )

        new_name_node = _kwarg(call, "new_column_name")
        if new_name_node is not None and not _is_const_none(new_name_node):
            self._emit(
                call,
                "MS003",
                f"alter_column(..., new_column_name=...) on {table or '?'}.{col or '?'} breaks rolling deploys",
                table=norm_table,
            )

        nullable_node = _kwarg(call, "nullable")
        if (
            _is_const_bool(nullable_node, False)
            and self.enforce_live_rules
            and (norm_table is None or norm_table not in self.created_tables)
        ):
            col_key = (norm_table or "", (col or "").lower())
            if col_key not in self.validated_not_null_cols:
                self._emit(
                    call,
                    "MS004",
                    f"alter_column({table or '?'}, {col or '?'}, nullable=False) scans table "
                    "under ACCESS EXCLUSIVE lock without a separate-tx validated CHECK constraint",
                    table=norm_table,
                    tag_hot=True,
                )

    def _check_add_column(self, call: ast.Call, *, table_override: str | None) -> None:
        table = table_override or self._arg_str(call, 0, "table_name")
        norm_table = _unquote_ident(table) if table else None
        if not self.enforce_live_rules or (norm_table and norm_table in self.created_tables):
            return

        if table_override and call.args:
            col_node: ast.AST | None = call.args[0]
        elif len(call.args) > 1:
            col_node = call.args[1]
        else:
            col_node = _kwarg(call, "column")
        if not isinstance(col_node, ast.Call) or _call_tail_name(col_node.func) != "Column":
            return

        col_name = _resolve_string_node(col_node.args[0], self.const_env) if col_node.args else "?"
        primary_key = _is_const_bool(_kwarg(col_node, "primary_key"), True)
        unique = _is_const_bool(_kwarg(col_node, "unique"), True)
        nullable_false = _is_const_bool(_kwarg(col_node, "nullable"), False)
        server_default = _kwarg(col_node, "server_default")

        if primary_key:
            self._emit(
                call,
                "MS004",
                f"add_column({table or '?'}, {col_name}, primary_key=True) emits "
                "SERIAL NOT NULL and rewrites the table",
                table=norm_table,
                tag_hot=True,
            )
            self._emit(
                call,
                "MS007",
                f"add_column({table or '?'}, {col_name}, primary_key=True) adds an "
                "inline PRIMARY KEY constraint under blocking lock",
                table=norm_table,
                tag_hot=True,
            )

        if unique:
            self._emit(
                call,
                "MS007",
                f"add_column({table or '?'}, {col_name}, unique=True) emits blocking ALTER TABLE ... ADD UNIQUE",
                table=norm_table,
                tag_hot=True,
            )

        for arg in col_node.args[1:]:
            if isinstance(arg, ast.Call):
                arg_type = _call_tail_name(arg.func)
                if arg_type == "ForeignKey":
                    self._emit(
                        call,
                        "MS007",
                        f"add_column({table or '?'}, {col_name}, ForeignKey(...)) emits blocking validated FOREIGN KEY",
                        table=norm_table,
                        tag_hot=True,
                    )
                elif arg_type == "CheckConstraint" and not _is_const_bool(_kwarg(arg, "postgresql_not_valid"), True):
                    self._emit(
                        call,
                        "MS007",
                        f"add_column({table or '?'}, {col_name}, CheckConstraint(...)) emits blocking validated CHECK",
                        table=norm_table,
                        tag_hot=True,
                    )

        if not primary_key:
            has_default = server_default is not None and not _is_const_none(server_default)
            if nullable_false and not has_default:
                self._emit(
                    call,
                    "MS004",
                    f"add_column({table or '?'}, {col_name}, nullable=False) without a constant server_default",
                    table=norm_table,
                    tag_hot=True,
                )
            elif has_default and server_default is not None:
                volatile_fn = _server_default_is_volatile(server_default, self.const_env)
                if volatile_fn is not None:
                    nullability = "nullable=False" if nullable_false else "nullable=True"
                    self._emit(
                        call,
                        "MS004",
                        f"add_column({table or '?'}, {col_name}, {nullability}) uses "
                        f"volatile default `{volatile_fn}()` causing full table rewrite",
                        table=norm_table,
                        tag_hot=True,
                    )

    def _check_index_op(
        self,
        call: ast.Call,
        method: str,
        *,
        table_override: str | None,
        mode: str,
    ) -> None:
        index_name = self._arg_str(call, 0, "index_name")
        table = table_override or self._arg_str(call, 1, "table_name")
        norm_table = _unquote_ident(table) if table else None
        norm_index = _unquote_ident(index_name) if index_name else None
        concurrent = _is_const_bool(_kwarg(call, "postgresql_concurrently"), True)

        if method == "create_index" and mode == "upgrade" and norm_index:
            self.created_indexes.add(norm_index)

        if concurrent and not self.in_autocommit_block:
            self._emit(
                call,
                "MS008",
                f"{method}({index_name or '...'}, postgresql_concurrently=True) "
                "outside op.get_context().autocommit_block()",
                table=norm_table,
            )
            return

        if mode != "upgrade" or not self.enforce_live_rules or concurrent:
            return

        if method == "create_index":
            if norm_table and norm_table in self.created_tables:
                return
            self._emit(
                call,
                "MS005",
                f"create_index({index_name or '...'}) on existing table {table or '?'} "
                "without postgresql_concurrently=True",
                table=norm_table,
                tag_hot=True,
            )
        else:
            if (norm_index and norm_index in self.created_indexes) or (
                norm_table and norm_table in self.created_tables
            ):
                return
            self._emit(
                call,
                "MS005",
                f"drop_index({index_name or '...'}) without postgresql_concurrently=True "
                "acquires ACCESS EXCLUSIVE lock",
                table=norm_table,
                tag_hot=True,
            )

    def _check_constraint_op(self, call: ast.Call, method: str, *, table_override: str | None) -> None:
        if not self.enforce_live_rules:
            return
        cname = self._arg_str(call, 0, "constraint_name")
        if method == "create_foreign_key":
            table = table_override or self._arg_str(call, 1, "source_table")
        else:
            table = table_override or self._arg_str(call, 1, "table_name")
        norm_table = _unquote_ident(table) if table else None
        if norm_table and norm_table in self.created_tables:
            return

        if method == "create_unique_constraint":
            self._emit(
                call,
                "MS007",
                f"create_unique_constraint({cname or '...'}) on existing table "
                f"{table or '?'} locks table during index build",
                table=norm_table,
                tag_hot=True,
            )
            return

        not_valid = _is_const_bool(_kwarg(call, "postgresql_not_valid"), True)
        if not not_valid:
            self._emit(
                call,
                "MS007",
                f"{method}({cname or '...'}) on existing table {table or '?'} without postgresql_not_valid=True",
                table=norm_table,
                tag_hot=True,
            )
            return

        not_null_col: str | None = None
        if method == "create_check_constraint":
            cond_node = (
                call.args[1]
                if (table_override and len(call.args) > 1)
                else (call.args[2] if len(call.args) > 2 else _kwarg(call, "condition"))
            )
            cond_sql = _unwrap_sql_text_expr(cond_node, self.const_env) if cond_node is not None else None
            if cond_sql is not None:
                nn_match = _CHECK_IS_NOT_NULL_RE.match(cond_sql)
                if nn_match:
                    not_null_col = _unquote_ident(nn_match.group("col"))

        if norm_table and cname:
            self.not_valid_constraints[(norm_table, _unquote_ident(cname))] = (self.tx_epoch, not_null_col)

    def _check_op_execute(self, call: ast.Call, *, mode: str) -> None:
        sql_arg = (
            call.args[0]
            if call.args
            else (_kwarg(call, "sql") or _kwarg(call, "sqltext") or _kwarg(call, "statement"))
        )
        if sql_arg is None:
            return
        raw_sql = _unwrap_sql_text_expr(sql_arg, self.const_env)
        if raw_sql is None:
            if mode == "upgrade" and self.enforce_live_rules:
                self._emit(
                    call,
                    "MS009",
                    "Dynamic/unresolvable SQL passed to op.execute() cannot be statically audited",
                )
            return

        for stmt in _split_and_normalize_sql(raw_sql):
            self._check_sql_statement(call, stmt, mode=mode)

    def _check_sql_statement(self, call: ast.Call, stmt: str, *, mode: str) -> None:
        if mode == "upgrade":
            ct = _CREATE_TABLE_RE.match(stmt)
            if ct:
                self.created_tables.add(_unquote_ident(ct.group("table")))
                return
            ci = _CREATE_INDEX_RE.match(stmt)
            if ci and ci.group("index"):
                self.created_indexes.add(_unquote_ident(ci.group("index")))

        if _CONCURRENTLY_RE.search(stmt) and not self.in_autocommit_block:
            self._emit(
                call,
                "MS008",
                "Raw SQL uses CONCURRENTLY outside op.get_context().autocommit_block()",
            )

        dml_err = _check_dml_statement(stmt)
        if dml_err is not None:
            self._emit(call, "MS006", dml_err)

        if mode != "upgrade":
            return

        if _MS001_SQL_RE.match(stmt):
            self._emit(call, "MS001", f"Destructive SQL statement in upgrade(): {stmt[:80]}")
            return
        if _ALTER_TYPE_RENAME_RE.match(stmt):
            self._emit(call, "MS003", f"ALTER TYPE ... RENAME breaks running instances: {stmt[:80]}")
            return
        if _MS005_SQL_RE.match(stmt):
            self._check_raw_ms005(call, stmt)
            return

        alter_head = _ALTER_TABLE_HEAD_RE.match(stmt)
        if alter_head:
            norm_table = _unquote_ident(alter_head.group("table"))
            for action in _split_top_level_commas(alter_head.group("rest")):
                self._check_alter_table_action(call, norm_table, action)

    def _check_raw_ms005(self, call: ast.Call, stmt: str) -> None:
        if not self.enforce_live_rules:
            return
        ci = _CREATE_INDEX_RE.match(stmt)
        if ci:
            norm_table = _unquote_ident(ci.group("table"))
            if norm_table in self.created_tables:
                return
            self._emit(
                call,
                "MS005",
                f"CREATE INDEX without CONCURRENTLY on existing table `{norm_table}`",
                table=norm_table,
                tag_hot=True,
            )
            return
        di = _DROP_INDEX_RE.match(stmt)
        if di:
            norm_idx = _unquote_ident(di.group("index"))
            if norm_idx in self.created_indexes:
                return
            self._emit(call, "MS005", f"DROP INDEX `{norm_idx}` without CONCURRENTLY")
            return
        self._emit(call, "MS005", f"REINDEX without CONCURRENTLY: {stmt[:80]}")

    def _check_alter_table_action(self, call: ast.Call, norm_table: str, action: str) -> None:
        if _MS002_ACTION_RE.match(action):
            self._emit(call, "MS002", f"Destructive ALTER TABLE {norm_table} {action[:60]}", table=norm_table)
            return
        if _MS003_ACTION_RE.match(action):
            self._emit(call, "MS003", f"Locking/breaking ALTER TABLE {norm_table} {action[:60]}", table=norm_table)
            return

        if not self.enforce_live_rules or norm_table in self.created_tables:
            return

        val_match = _VALIDATE_CONSTRAINT_RE.match(action)
        if val_match:
            self._handle_validate_constraint(call, norm_table, _unquote_ident(val_match.group("cname")))
            return

        set_nn = _MS004_SET_NOT_NULL_RE.match(action)
        if set_nn:
            col = _unquote_ident(set_nn.group("col"))
            if (norm_table, col) not in self.validated_not_null_cols:
                self._emit(
                    call,
                    "MS004",
                    f"ALTER TABLE {norm_table} ALTER COLUMN {col} SET NOT NULL "
                    "without a separate-tx validated CHECK constraint",
                    table=norm_table,
                    tag_hot=True,
                )
            return

        add_col = _MS004_ADD_COL_RE.match(action)
        if add_col:
            self._check_raw_add_column(call, norm_table, _unquote_ident(add_col.group("col")), add_col.group("spec"))
            return

        self._check_raw_add_constraint(call, norm_table, action)

    def _handle_validate_constraint(self, call: ast.Call, norm_table: str, cname: str) -> None:
        recorded = self.not_valid_constraints.get((norm_table, cname))
        if recorded is None:
            return
        added_epoch, not_null_col = recorded
        if added_epoch == self.tx_epoch:
            self._emit(
                call,
                "MS007",
                f"VALIDATE CONSTRAINT {cname} on `{norm_table}` runs in the same transaction "
                "as ADD CONSTRAINT ... NOT VALID, holding the blocking lock across the full scan",
                table=norm_table,
                tag_hot=True,
            )
            return
        if not_null_col is not None:
            self.validated_not_null_cols.add((norm_table, not_null_col))

    @staticmethod
    def _check_clause_has_not_valid(spec: str, open_paren_pos: int) -> bool:
        """Return True when the ``CHECK (...)`` starting at ``open_paren_pos`` is followed by ``NOT VALID``."""
        depth = 0
        i = open_paren_pos
        n = len(spec)
        while i < n:
            ch = spec[i]
            if ch == '"':
                i = _scan_double_quoted(spec, i)
                continue
            if ch == "'":
                i = _scan_single_quoted(spec, i)
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    tail = spec[i + 1 :]
                    return bool(re.match(r"^\s*(?:NO\s+INHERIT\s+)?NOT\s+VALID\b", tail, re.IGNORECASE))
            i += 1
        return False

    def _check_raw_add_column(self, call: ast.Call, norm_table: str, col: str, spec: str) -> None:
        if _MS004_SERIAL_IDENTITY_RE.search(spec):
            self._emit(
                call,
                "MS004",
                f"ALTER TABLE {norm_table} ADD COLUMN {col} uses SERIAL/IDENTITY "
                "which rewrites existing rows under ACCESS EXCLUSIVE lock",
                table=norm_table,
                tag_hot=True,
            )
        else:
            has_not_null = bool(_MS004_NOT_NULL_RE.search(spec))
            default_match = re.search(r"\bDEFAULT\b", spec, re.IGNORECASE)
            if has_not_null and default_match is None:
                self._emit(
                    call,
                    "MS004",
                    f"ALTER TABLE {norm_table} ADD COLUMN {col} NOT NULL without DEFAULT",
                    table=norm_table,
                    tag_hot=True,
                )
            elif default_match is not None:
                vol = _VOLATILE_CALL_RE.search(spec[default_match.end() :])
                if vol:
                    self._emit(
                        call,
                        "MS004",
                        f"ALTER TABLE {norm_table} ADD COLUMN {col} uses volatile default `{vol.group(1)}()` "
                        "causing full table rewrite",
                        table=norm_table,
                        tag_hot=True,
                    )

        for inline in _MS007_INLINE_CONSTRAINT_RE.finditer(spec):
            kind = inline.group(0).strip().upper()
            if kind.startswith("CHECK") and self._check_clause_has_not_valid(spec, inline.end() - 1):
                continue
            self._emit(
                call,
                "MS007",
                f"ALTER TABLE {norm_table} ADD COLUMN {col} declares inline blocking constraint `{kind}`",
                table=norm_table,
                tag_hot=True,
            )

    def _check_raw_add_constraint(self, call: ast.Call, norm_table: str, action: str) -> None:
        fk_check = _MS007_ADD_FK_CHECK_RE.match(action)
        if fk_check:
            rest = fk_check.group("rest")
            if not re.search(r"\bNOT\s+VALID\b", rest, re.IGNORECASE):
                self._emit(
                    call,
                    "MS007",
                    f"ALTER TABLE {norm_table} {action[:70]} missing NOT VALID",
                    table=norm_table,
                    tag_hot=True,
                )
                return
            cname = fk_check.group("cname")
            not_null_col: str | None = None
            if fk_check.group("kind").upper() == "CHECK":
                body_match = re.search(r"\((.+)\)\s*NOT\s+VALID\b", rest, re.IGNORECASE)
                if body_match:
                    nn = _CHECK_IS_NOT_NULL_RE.match(body_match.group(1))
                    if nn:
                        not_null_col = _unquote_ident(nn.group("col"))
            if cname:
                self.not_valid_constraints[(norm_table, _unquote_ident(cname))] = (self.tx_epoch, not_null_col)
            return

        if _MS007_ADD_UNIQUE_PK_RE.match(action) and not re.search(r"\bUSING\s+INDEX\b", action, re.IGNORECASE):
            self._emit(
                call,
                "MS007",
                f"ALTER TABLE {norm_table} {action[:70]} missing USING INDEX",
                table=norm_table,
                tag_hot=True,
            )
            return

        if _MS007_ADD_EXCLUDE_RE.match(action):
            self._emit(
                call,
                "MS007",
                f"ALTER TABLE {norm_table} {action[:70]} acquires blocking lock for EXCLUDE constraint",
                table=norm_table,
                tag_hot=True,
            )


# ---------------------------------------------------------------------------
# Public API & CLI
# ---------------------------------------------------------------------------


def analyze_file(path: Path, *, strict_origin: bool = False) -> MigrationAnalysis:
    """Parse and audit a single Alembic migration file statically."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    rel_path = _display_path(path)
    revision = _parse_revision(tree)

    directives, directive_errors = _parse_overrides(source, rel_path)
    analyzer = _MigrationAnalyzer(
        rel_path=rel_path,
        tree=tree,
        revision=revision,
        strict_origin=strict_origin,
    )
    analyzer.run()

    all_findings = _apply_overrides(analyzer.findings + directive_errors, directives, rel_path)
    return MigrationAnalysis(
        path=path,
        revision=revision,
        is_origin_layer=analyzer.is_origin_layer,
        created_tables=frozenset(analyzer.created_tables),
        created_indexes=frozenset(analyzer.created_indexes),
        findings=tuple(all_findings),
        overrides=tuple(directives),
    )


def check(
    paths: list[Path] | None = None,
    *,
    versions_dir: Path = DEFAULT_VERSIONS_DIR,
    strict_origin: bool = False,
) -> SafetyReport:
    """Audit specified migration files or all revisions in `versions_dir`."""
    if paths is None:
        if not versions_dir.is_dir():
            raise FileNotFoundError(f"Migrations versions directory not found: {versions_dir}")
        targets = [p for p in sorted(versions_dir.glob("*.py")) if p.name != "__init__.py"]
    else:
        targets = []
        for p in paths:
            if p.name == "__init__.py":
                continue
            if not p.is_file():
                raise FileNotFoundError(f"Migration file not found: {p}")
            targets.append(p)

    report = SafetyReport(files_scanned=len(targets))
    for target in targets:
        report.analyses.append(analyze_file(target, strict_origin=strict_origin))
    return report


def _print_rule_catalog() -> None:
    for code, (summary, remediation) in sorted(RULE_CATALOG.items()):
        print(f"{code}: {summary}")
        print(f"  Fix: {remediation}")


def _emit_report(report: SafetyReport, output_format: str) -> None:
    blocking = report.blocking_findings
    suppressed = report.suppressed_findings

    if output_format == "json":
        payload = {
            "files_scanned": report.files_scanned,
            "blocking_count": len(blocking),
            "suppressed_count": len(suppressed),
            "findings": [f.to_dict() for a in report.analyses for f in a.findings],
        }
        print(json.dumps(payload, indent=2))
        return

    if output_format == "github":
        for analysis in report.analyses:
            for f in analysis.findings:
                if f.suppressed_by is None:
                    print(f.format_github())
    else:
        for f in blocking:
            print(f.format_text())
        for analysis in report.analyses:
            for f in analysis.findings:
                if f.severity == RuleSeverity.INFO and f.suppressed_by is None:
                    print(f.format_text())

    if suppressed:
        print(f"Active migration-safety overrides ({len(suppressed)}):")
        for f in suppressed:
            print(f"  {f.path}:{f.lineno}: {f.rule_id} — {f.suppressed_by}")

    if not blocking:
        print(f"OK: migration_safety scanned {report.files_scanned} file(s), 0 blocking findings")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Static safety linter for Alembic migrations (MS001-MS010).")
    parser.add_argument("files", nargs="*", help="Optional migration files to check (skips __init__.py).")
    parser.add_argument(
        "--format",
        choices=("text", "json", "github"),
        default="text",
        help="Output format (default: text).",
    )
    parser.add_argument(
        "--strict-origin",
        action="store_true",
        help="Also enforce incremental (09+) rules MS004/MS005/MS007/MS009 on origin layers 01..08.",
    )
    parser.add_argument(
        "--list-rules",
        action="store_true",
        help="Print the full MS001-MS010 rule catalog and exit 0.",
    )
    args = parser.parse_args(argv)

    if args.list_rules:
        _print_rule_catalog()
        return 0

    explicit_paths = [Path(f) for f in args.files] if args.files else None
    try:
        report = check(explicit_paths, strict_origin=args.strict_origin)
    except (FileNotFoundError, SyntaxError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    _emit_report(report, args.format)
    return 1 if report.blocking_findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
