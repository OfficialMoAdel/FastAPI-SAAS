r"""Attack Detection Middleware for detecting and blocking malicious requests.

This middleware inspects incoming requests for attack patterns including:
- SQL Injection (UNION SELECT, OR 1=1, etc.)
- XSS attacks (script tags, javascript: URIs, event handlers)
- Path Traversal (../, ..\, encoded variants)

Three operation modes:
- log: Log attacks but allow request to continue (default)
- block: Block attacks with 400 Bad Request
- ban: Block attacks and add IP to blacklist (403 Forbidden)

Whitelist bypass: IPs in whitelist skip attack detection entirely.
"""

import asyncio
import logging
import posixpath
import re
import time
import unicodedata
from collections.abc import Iterator
from concurrent.futures import Executor, ProcessPoolExecutor
from enum import StrEnum

from fastapi import Request, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.app.core.config import settings
from src.app.core.guard.ip_rules import IpRules
from src.app.core.logger import get_logger
from src.app.core.monitoring.r1_unified_metrics import record_attack_scan_pool_failure, record_attack_subset_compiled
from src.app.core.observability.log_sanitizer import LogSanitizer
from src.app.core.security.logging import SecurityEventType, create_security_event, log_security_event
from src.app.core.utils.ip_utils import get_client_ip
from src.app.middleware.attack_scan_linear import (
    build_linear_pattern,
    build_priority_map,
    iter_combined_matches,
)
from src.app.middleware.body_limit import BodySizeLimitExceeded

logger = get_logger(__name__)


class AttackType(StrEnum):
    """Enumeration of attack types for categorization.

    Using str as base class for JSON serialization compatibility.
    """

    SQL_INJECTION = "sql_injection"
    XSS = "xss"
    PATH_TRAVERSAL = "path_traversal"
    COMMAND_INJECTION = "command_injection"
    SSRF = "ssrf"


from src.app.core.middleware_exempt import COMMON_EXEMPT_PATHS
from src.app.core.middleware_exempt import is_path_exempt as _shared_is_path_exempt

EXEMPT_PATHS: frozenset[str] = COMMON_EXEMPT_PATHS  # backward-compat re-export


# Named group → (pattern_name, AttackType) mapping for combined regex matches
_GROUP_TO_ATTACK: dict[str, tuple[str, AttackType]] = {
    "sql_union": ("sql_union_select", AttackType.SQL_INJECTION),
    "sql_or": ("sql_or_1_equals_1", AttackType.SQL_INJECTION),
    "sql_drop": ("sql_drop_table", AttackType.SQL_INJECTION),
    "sql_delete": ("sql_delete_from", AttackType.SQL_INJECTION),
    "sql_comment": ("sql_comment_end", AttackType.SQL_INJECTION),
    "sql_semicomment": ("sql_semicolon_comment", AttackType.SQL_INJECTION),
    "sql_exec": ("sql_exec_xp", AttackType.SQL_INJECTION),
    "xss_script": ("xss_script_tag", AttackType.XSS),
    "xss_jsuri": ("xss_javascript_uri", AttackType.XSS),
    "xss_event": ("xss_event_handler", AttackType.XSS),
    "xss_iframe_tag": ("xss_iframe", AttackType.XSS),
    "xss_object_tag": ("xss_object", AttackType.XSS),
    "path_dotdot": ("path_dotdot_slash", AttackType.PATH_TRAVERSAL),
    "path_enc": ("path_encoded", AttackType.PATH_TRAVERSAL),
    "path_penc": ("path_partial_encoded", AttackType.PATH_TRAVERSAL),
    "cmd_inj": ("command_injection", AttackType.COMMAND_INJECTION),
    "ssrf_cloud": ("ssrf_cloud_metadata", AttackType.SSRF),
}

# Combined bytes regex: single search() replaces 17 sequential pattern checks.
# Compiled as bytes pattern for zero-copy scanning of request body.
# P1-7 FP hardening: xss_event requires tag context (event handlers only
# execute inside <tag ...> — bare "only=" query/form params must not match);
# sql_comment requires SQL context (a quote or semicolon earlier on the same
# line — bare trailing "--" in prose/markdown must not match).
COMBINED_ATTACK_RE: re.Pattern[bytes] = re.compile(
    rb"(?P<sql_union>\bunion\b.*?\bselect\b)"
    rb"|(?P<sql_or>\bor\b\s+['\"]?\d+['\"]?\s*=\s*['\"]?\d+['\"]?)"
    rb"|(?P<sql_drop>\bdrop\b.*?\btable\b)"
    rb"|(?P<sql_delete>\bdelete\b.*?\bfrom\b)"
    rb"|(?P<sql_comment>(?:'[^'\r\n]{0,200}|;[^\r\n]{0,200}?)--[^\r\n]*$)"
    rb"|(?P<sql_semicomment>;\s*--)"
    rb"|(?P<sql_exec>\bexec\b.*?\bxp_)"
    rb"|(?P<xss_script><script[\s>])"
    rb"|(?P<xss_jsuri>javascript\s*:)"
    rb"|(?P<xss_event><[a-zA-Z][^<>]{0,512}?[\s/]on[a-zA-Z]+\s*=[\"']?)"
    rb"|(?P<xss_iframe_tag><iframe[\s>])"
    rb"|(?P<xss_object_tag><object[\s>])"
    rb"|(?P<path_dotdot>\.\.\/)"
    rb"|(?P<path_enc>%2e%2e%2f)"
    rb"|(?P<path_penc>%2e%2e\/)"
    rb"|(?P<cmd_inj>(?:;|\|\||&&)\s*(?:cat|ls|id|whoami|ping|curl|wget)\b)"
    rb"|(?P<ssrf_cloud>169\.254\.169\.254)",
    re.IGNORECASE | re.MULTILINE,
)

# F-1: the four branches whose `.*?` is UNBOUNDED are super-linear under `re`
# (each start position rescans to end-of-line -> O(n^2); 96 KB -> ~14 s, and
# the offload does not help because `re` holds the GIL). They are read by the
# linear scanner in attack_scan_linear.py instead; the remaining thirteen
# branches stay in `re` and are compiled here with the four REMOVED, so the
# pattern is derived from COMBINED_ATTACK_RE (it cannot drift) rather than
# re-spelled. `_GROUP_PRIORITY` restores the alternation order for the merge.
_LINEAR_ATTACK_RE: re.Pattern[bytes] = re.compile(
    build_linear_pattern(COMBINED_ATTACK_RE.pattern),
    re.IGNORECASE | re.MULTILINE,
)
_GROUP_PRIORITY: dict[str, int] = build_priority_map(COMBINED_ATTACK_RE.pattern)

# P1-7: necessary-literal prefilter for the combined regex. Each literal is a
# *necessary* (not sufficient) condition for its group — every byte-string the
# group can match contains the literal — so "no literal present" provably
# implies "regex cannot match" and we can skip the finditer entirely. What that
# saves scales with the content actually scanned, so it is NOT a fixed number:
# tests/benchmarks/test_nrgi3_scan_cost.py (min-of-N, CPython 3.13.7 / Windows /
# .venv, recorded 2026-10-01) records 47.8 us for a 77 B body and 1087 us for a
# 60 KB one. The old "~1.1 ms" here was the 60 KB figure quoted as though it
# applied to every request. Both figures are
# [Unverified - Needs-Linux-measure]: they were not re-measured on the Linux
# target. Any hit
# falls through to the unchanged full regex, so false positives only cost the
# regex run, never a missed verdict. Literals are lowercase ASCII and content
# is ASCII-folded via bytes.lower() (bytes IGNORECASE folds ASCII only), which
# keeps the implication sound.
#
# group -> literal: sql_union->"union" | sql_or->"or" | sql_drop->"drop" |
#   sql_delete->"delete" | sql_comment/sql_semicomment->"--" |
#   sql_exec->"exec" | xss_script/xss_event/xss_iframe/xss_object->"<" |
#   xss_jsuri->"javascript" | path_dotdot->"../" | path_enc->"%2e%2e%2f" |
#   path_penc->"%2e%2e/" | cmd_inj->";"/"||"/"&&" (one separator is required) |
#   ssrf_cloud->"169.254.169.254".
#
# C-2 (FastAPI_saas-niix): the cmd_inj entry is a CONJUNCTION, not a single
# literal.  The group matches a separator FOLLOWED BY a command word, so a
# separator alone is necessary but far from sufficient — and a browser
# user-agent carries ";" on nearly every request ("Linux; Android 14").  A
# prefilter that admitted on the bare separator therefore ran the full
# 17-group regex over ordinary traffic.  The three separators stay in the
# global set above (they remain NECESSARY for cmd_inj, and the global set is
# what the cross-group oracle `LC-C2-OR` reads); what changes is that they
# no longer admit content ON THEIR OWN.  The group's own gate below decides.
_CMD_INJ_SEPARATORS: frozenset[bytes] = frozenset({b";", b"||", b"&&"})
_PREFILTER_LITERALS_BYTES: frozenset[bytes] = frozenset(
    [
        b"union",
        b"or",
        b"drop",
        b"delete",
        b"--",
        b"exec",
        b"<",
        b"javascript",
        b"../",
        b"%2e%2e%2f",
        b"%2e%2e/",
        b";",
        b"||",
        b"&&",
        b"169.254.169.254",
    ]
)


def _extract_named_group(pattern: bytes, name: bytes) -> bytes | None:
    """The sub-pattern of the named group `name` inside `pattern`.

    Counts parentheses to find the group's end.  It does not understand
    character classes or escaped parentheses; it is used for the cmd_inj
    group, whose sub-pattern contains neither, and it returns None rather
    than guessing when the shape is not what it expects.
    """
    marker = b"(?P<" + name + b">"
    start = pattern.find(marker)
    if start < 0:
        return None
    body_start = start + len(marker)
    depth = 1
    index = body_start
    while index < len(pattern):
        char = pattern[index : index + 1]
        if char == b"(":
            depth += 1
        elif char == b")":
            depth -= 1
            if depth == 0:
                return pattern[body_start:index]
        index += 1
    return None


def _build_cmd_inj_gate() -> re.Pattern[bytes] | None:
    """Compile the cmd_inj group's own conjunction as a standalone pattern.

    It is EXTRACTED from the production regex rather than written out again
    here, so it cannot drift from the group it mirrors.  A second regex is
    used instead of a hand-written byte scan because the regex tries every
    POSITION: "|||cat" matches (the "||" at index 1), and a non-overlapping
    search for "||" would not find that occurrence — a missed verdict.
    """
    sub = _extract_named_group(COMBINED_ATTACK_RE.pattern, b"cmd_inj")
    if sub is None:
        return None
    try:
        return re.compile(b"(?:" + sub + b")", re.IGNORECASE | re.MULTILINE)
    except re.error:  # pragma: no cover - precaution: fail safe, never fail boot
        return None


_CMD_INJ_GATE: re.Pattern[bytes] | None = _build_cmd_inj_gate()

# The literals that admit content on their own — the global set minus the
# three separators, which the cmd_inj gate decides instead.  If the gate
# could not be built, this degrades to the FULL set, so the prefilter
# admits on the bare separator exactly as it did before: a degradation that
# is safe, and visible here rather than silent.
_PREFILTER_SINGLE_LITERALS: frozenset[bytes] = (
    _PREFILTER_LITERALS_BYTES
    if _CMD_INJ_GATE is None
    else _PREFILTER_LITERALS_BYTES - _CMD_INJ_SEPARATORS
)


def _cmd_inj_gate_hit(lowered: bytes) -> bool:
    """Does the content contain the cmd_inj conjunction (separator + command)?"""
    gate = _CMD_INJ_GATE
    if gate is None:  # pragma: no cover - precaution: admit and let the full regex decide
        return True
    try:
        return gate.search(lowered) is not None
    except Exception:  # pragma: no cover - precaution: admit and let the full regex decide
        return True

try:
    import ahocorasick as _ahocorasick
except ImportError:  # pragma: no cover - precaution: stdlib fallback below
    _ahocorasick = None  # type: ignore[assignment]


def _build_prefilter_automaton() -> object | None:
    """Build the Aho-Corasick automaton once, or None to use str.find fallback."""
    if _ahocorasick is None:
        return None
    try:
        automaton = _ahocorasick.Automaton()
        # str automaton over latin-1: pure-ASCII literals make a latin-1
        # decode of ASCII-folded bytes exactly equivalent to a bytes search.
        for literal in _PREFILTER_SINGLE_LITERALS:
            automaton.add_word(literal.decode("latin-1"), literal)
        automaton.make_automaton()
        return automaton  # type: ignore[no-any-return]  # untyped C extension
    except Exception:  # pragma: no cover - precaution: fall back, never fail boot
        return None


_PREFILTER_AUTOMATON: object | None = _build_prefilter_automaton()


def _attack_prefilter_hit(content: bytes) -> bool:
    """Return True if any necessary literal is present (regex may match).

    Prefers the C automaton; falls back to a short-circuiting bytes ``in``
    chain when pyahocorasick is unavailable or the automaton failed to build.
    Read-only against the shared automaton, so safe from request threads and
    the scan executor.

    The cmd_inj group is decided by its OWN gate (separator AND command
    word), so a separator on its own no longer admits content — see the C-2
    note above the literal set.
    """
    lowered = content.lower()
    automaton = _PREFILTER_AUTOMATON
    if automaton is not None:
        try:
            for _ in automaton.iter(lowered.decode("latin-1")):  # type: ignore[union-attr, attr-defined]  # untyped C extension
                return True
            return _cmd_inj_gate_hit(lowered)
        except Exception:  # pragma: no cover - precaution: degrade to fallback
            pass
    for literal in _PREFILTER_SINGLE_LITERALS:
        if literal in lowered:
            return True
    return _cmd_inj_gate_hit(lowered)


# Unicode characters commonly used to bypass regex-based detection.
# Zero-width joiners/non-joiners, directional overrides, BOM, etc.
_ZERO_WIDTH_RE = re.compile(
    "["
    "\u200b-\u200f"  # Zero-width space, ZWNJ, ZWJ, LRM, RLM
    "\u202a-\u202e"  # Directional overrides
    "\u2060-\u2064"  # Word joiner, invisible separators
    "\u2066-\u2069"  # Directional isolates
    "\ufeff"  # BOM / zero-width no-break space
    "\ufff9-\ufffb"  # Interlinear annotation anchors
    "]"
)


# P2-7: security-relevant headers scanned per request. Hoisted from a
# per-request list literal in _detect_attack_patterns — the rebuild cost was
# nanosecond-scale noise, but a module-level frozen tuple keeps the scanned
# set visible in one place and avoids re-allocating on every request.
_HEADERS_TO_CHECK: tuple[str, ...] = (
    "user-agent",
    "referer",
    "x-requested-with",
    "cookie",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "forwarded",
    "origin",
    "authorization",
    "x-originating-ip",
)


# P1-6: byte form of the scanned header set, so the native ASGI __call__
# can filter scope["headers"] in a single pass without per-name str lookups.
_HEADERS_TO_CHECK_BYTES: frozenset[bytes] = frozenset(h.encode("latin-1") for h in _HEADERS_TO_CHECK)

# §6: the scan location for each checked header is a pure function of its
# name, but it used to be rebuilt with an f-string + a latin-1 decode for
# every scanned header on every request (~6/request). Precomputed once; the
# membership test at the call site already guarantees the key exists.
_HEADER_LOCATIONS: dict[bytes, str] = {h.encode("latin-1"): f"header:{h}" for h in _HEADERS_TO_CHECK}


# nrgi.3: the only HTTP methods whose body is scanned. Hoisted from the
# inline tuple literal so the gate is a single named fact rather than a
# condition buried mid-function, and so the tests that pin it import the
# same object the middleware branches on. GET/HEAD/DELETE/OPTIONS are
# excluded: their attack surface is the path, query string and headers,
# all of which are scanned for EVERY method above the gate.
_BODY_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH"})


def _iter_scan_matches(content: bytes) -> Iterator[tuple[int, int, str]]:
    """``(start, end, group_name)`` in ``COMBINED_ATTACK_RE.finditer`` order.

    F-1: the four branches whose unbounded ``.*?`` makes ``re`` super-linear are
    read by the linear scanner; the other thirteen stay in ``re``. The merged
    sequence is identical to the original single-pattern scan (proven by
    ``tests/unit/middleware/test_attack_scan_linear_differential.py``).
    ``ATTACK_DETECTION_LINEAR_SCAN`` restores the original super-linear scan as
    a no-deploy kill switch.
    """
    if settings.attack_detection.ATTACK_DETECTION_LINEAR_SCAN:
        return iter_combined_matches(content, _LINEAR_ATTACK_RE, _GROUP_PRIORITY)
    return ((m.start(), m.end(), m.lastgroup or "") for m in COMBINED_ATTACK_RE.finditer(content))


def scan_content_for_attacks(content: bytes, location: str, log_full_request: bool = False) -> list[dict]:
    """Return every attack the scanner finds in ``content``.

    Module level, and it RETURNS its findings instead of appending them to a
    list the caller owns. That is not a style choice: a worker process cannot
    mutate the parent's list, so a scan that has to cross a process boundary
    must hand its result back (ADR-0016's A-8).
    """
    findings: list[dict] = []
    for start, end, group_name in _iter_scan_matches(content):
        if group_name and group_name in _GROUP_TO_ATTACK:
            pattern_name, attack_type = _GROUP_TO_ATTACK[group_name]

            # False positive mitigation for multipart/form-data boundaries
            if pattern_name == "sql_comment_end":
                line_start = content.rfind(b"\n", 0, start) + 1
                line = content[line_start:end]
                if line.startswith(b"--") and b" " not in line.strip() and len(line.strip()) > 10:
                    continue

            findings.append(
                {
                    "attack_type": attack_type.value,
                    "pattern_name": pattern_name,
                    "location": location,
                    "matched_content": (
                        LogSanitizer.sanitize_message(content[:100].decode("utf-8", errors="replace"))
                        if log_full_request
                        else "[redacted]"  # noqa: E501
                    ),
                }
            )
    return findings


def _scan_in_worker(payload: tuple[bytes, str, bool]) -> list[dict]:
    """Worker entry point for the A-8 body-scan process pool.

    Module level so it is picklable BY REFERENCE: a lambda or closure would not
    survive the pool's serialiser (L-13).
    """
    content, location, log_full_request = payload
    return scan_content_for_attacks(content, location, log_full_request)


class _BodyScanOffload:
    """A-8: run the request-body pattern scan in a worker process.

    ADR-0016's fail direction is FAIL-TO-CURRENT WITH A CIRCUIT BREAKER: any
    pool-side error (broken pool, pickling failure, dead worker) falls back to
    the in-process scan, so no request is left unscanned and none is rejected
    because the pool failed. The fallback is counted so it shows up in metrics
    during an incident.

    The breaker opens after more than ``_FAILURE_THRESHOLD`` failures inside
    ``_FAILURE_WINDOW_SECONDS``; the offload then stays off until restart. This
    is a CAPACITY lever, never a detection lever: the worker returns exactly the
    findings the in-process scan would have produced.

    The worker uses the platform default start method (``fork`` on Linux,
    ``spawn`` elsewhere, per A-11). The fork hazard — the child inheriting the
    parent's open sockets — is mitigated by the worker being a PURE function
    that opens no socket and returns its findings instead of mutating the
    parent's list. Start-up cost for either method is unmeasured here:
    ``[Unverified - Needs-Linux-measure]``.
    """

    _FAILURE_THRESHOLD = 5
    _FAILURE_WINDOW_SECONDS = 60.0

    def __init__(self, max_workers: int = 1, executor: Executor | None = None) -> None:
        """Create the offload. ``executor`` exists so a test can inject one."""
        self._executor = executor if executor is not None else ProcessPoolExecutor(max_workers=max_workers)
        self._failures: list[float] = []
        self._breaker_open = False

    @property
    def breaker_open(self) -> bool:
        """True once the circuit breaker has opened."""
        return self._breaker_open

    async def scan(self, content: bytes, location: str, log_full_request: bool = False) -> list[dict] | None:
        """Return the findings, or None when the caller must scan in-process."""
        if self._breaker_open:
            return None
        try:
            loop = asyncio.get_running_loop()
            findings: list[dict] = await loop.run_in_executor(
                self._executor,
                _scan_in_worker,
                (content, location, log_full_request),
            )
        except Exception as e:  # noqa: BLE001 - deliberate: ADR-0016's fail-to-current; ANY pool-side error falls back
            self._record_failure(e)
            return None
        return findings

    def _record_failure(self, error: Exception) -> None:
        """Count the failure and open the breaker when there are too many."""
        now = time.monotonic()
        self._failures = [stamp for stamp in self._failures if now - stamp < self._FAILURE_WINDOW_SECONDS]
        self._failures.append(now)
        record_attack_scan_pool_failure()
        if len(self._failures) > self._FAILURE_THRESHOLD and not self._breaker_open:
            self._breaker_open = True
            logger.error(
                "attack_scan_pool_offload_disabled",
                error=str(error),
                failures=len(self._failures),
                window_seconds=self._FAILURE_WINDOW_SECONDS,
            )
            return
        logger.warning("attack_scan_pool_failure", error=str(error), failures=len(self._failures))

    def shutdown(self) -> None:
        """Stop the worker process."""
        self._executor.shutdown(wait=False, cancel_futures=True)


class AttackDetectionMiddleware:
    """Native ASGI middleware (not BaseHTTPMiddleware) to detect malicious patterns.

    P1-6: converted from BaseHTTPMiddleware, which pays an anyio task-group +
    full-body buffer/replay per POST/PUT/PATCH. The native __call__ drains the
    body once and replays it downstream via a wrapped receive channel, so
    streaming responses are never buffered and no task-group hop is incurred.

    Modes: ``log`` continues the request, ``block`` returns 400, ``ban`` adds
    the IP to the blacklist and returns 403. When
    ``request.state.ip_whitelisted`` is set, detection is skipped entirely.

    Execution order is pinned by GUARD_ORDER (src/app/core/guard/ordering.py):
    this middleware runs AFTER RateLimit (a cheap 429 skips the expensive body
    scan) and AFTER BodyLimit (oversized payloads 413 before the scan buffers
    them). tests/unit/test_middleware_order.py pins the sequence.
    """

    # P1: bodies larger than this are scanned in the executor (bytes).
    _BODY_OFFLOAD_THRESHOLD = 16 * 1024
    # Cap on buffered body bytes held for the pattern scan. Bodies beyond
    # this are unscannable by policy (see _scan_request) — draining stops
    # early and the remainder streams to downstream live via delegation, so
    # a 10MB chunked upload never sits fully buffered here.
    _MAX_SCAN_SIZE = 128 * 1024

    def __init__(self, app: ASGIApp, ip_rules: IpRules | None = None) -> None:
        self.app = app
        # IP rules injected at the seam (default: Redis-backed service).
        # Middleware no longer reaches across into the security feature
        # module — the rules object owns that knowledge internally.
        from src.app.core.guard.ip_rules import RedisIpRules

        # `_filter_service` is the seam instance (RedisIpRules satisfies IpRules:
        # check_ip_status + ban_ip). Kept under the historical attribute name so
        # tests that patch/swap it keep exercising the ban path.
        self._filter_service: IpRules = ip_rules if ip_rules is not None else RedisIpRules()
        # Per-request flags: initialized here so unit tests that construct the
        # middleware directly (without running __call__) see the configured
        # defaults; __call__ refreshes them each request for dynamic overrides.
        self._mode = settings.attack_detection.ATTACK_DETECTION_MODE
        self._log_full_request = settings.attack_detection.ATTACK_DETECTION_LOG_FULL_REQUEST
        self._enabled = settings.attack_detection.ATTACK_DETECTION_ENABLED
        # A-1 kill switch, mitigation (b) in ADR-0009. Refreshed per request
        # below like the other three flags, so it can be flipped without a
        # restart -- a security control that needs a deploy to disable is not
        # a control you can use in an incident.
        self._branch_prune = settings.attack_detection.ATTACK_DETECTION_BRANCH_PRUNE

        # A-8: the body-scan offload is a STARTUP decision, and the worker
        # process is created once, here, and stays warm. It is never created
        # per request (perf E5's own correction). The setting defaults to
        # False, so a deployment that has not opted in starts no worker at
        # all and this attribute is None: the body scan then runs exactly as
        # it did before A-8 existed.
        self._offload: _BodyScanOffload | None = (
            _BodyScanOffload() if settings.attack_detection.ATTACK_DETECTION_BRANCH_PRUNE_OFFLOAD else None
        )

    def _is_exempt_path(self, path: str) -> bool:
        """True when ``path`` matches an exempt entry exactly or as a true sub-path.

        Prefix matching alone let ``/docs-attack`` bypass detection via the
        ``/docs`` exemption, so exempt + ``/`` is required for a sub-path.
        """
        normalized_path = posixpath.normpath(path)
        return _shared_is_path_exempt(normalized_path)

    @staticmethod
    def _sanitize_input(content: bytes) -> bytes:
        """NFKC-normalize and strip zero-width chars so regexes cannot be bypassed.

        Falls back to raw bytes when decoding fails (binary payloads). Pure-ASCII
        content cannot be altered by either step, so it skips the
        decode/normalize/re-encode cycle entirely — that early return is the
        per-request CPU saving, not a detection weakening.
        """
        if content.isascii():
            return content

        try:
            text = content.decode("utf-8")
        except (UnicodeDecodeError, ValueError):
            return content

        text = unicodedata.normalize("NFKC", text)
        text = _ZERO_WIDTH_RE.sub("", text)

        return text.encode("utf-8", errors="replace")

    @staticmethod
    async def _drain_body(receive: Receive) -> tuple[bytes | None, Receive]:
        """Drain the request body; return (body, replay_receive).

        Returns ``None`` as the body when the stream already exceeds
        ``_MAX_SCAN_SIZE``: only the prefix is buffered and the caller skips the
        pattern scan, while ``replay_receive`` serves that prefix then delegates
        live so the remainder streams downstream without being held in memory.

        The delegation is required, not incidental: swallowing
        ``http.disconnect`` breaks ``StreamingResponse.listen_for_disconnect``
        (hangs SSE under TestClient, zombie generators on real servers).
        """
        chunks: list[bytes] = []
        total = 0
        complete = False
        while True:
            message = await receive()
            if message["type"] != "http.request":
                complete = True  # disconnect or terminal frame: scan what we have
                break
            chunk = message.get("body", b"")
            if chunk:
                chunks.append(chunk)
                total += len(chunk)
            if not message.get("more_body", False):
                complete = True
                break
            if total > AttackDetectionMiddleware._MAX_SCAN_SIZE:
                break  # oversized: prefix buffered, rest streams via delegation
        body: bytes | None = (
            None if (not complete and total > AttackDetectionMiddleware._MAX_SCAN_SIZE) else b"".join(chunks)
        )

        pending = list(chunks)

        async def replay_receive() -> Message:
            if pending:
                chunk = pending.pop(0)
                return {
                    "type": "http.request",
                    "body": chunk,
                    "more_body": bool(pending) or not complete,
                }
            if complete:
                # Fully drained and replayed: mirror the old single-shot
                # replay (terminal empty frame), then delegate.
                complete_consumed = getattr(replay_receive, "_terminal_sent", False)
                if not complete_consumed:
                    setattr(replay_receive, "_terminal_sent", True)
                    return {"type": "http.request", "body": b"", "more_body": False}
            return await receive()

        return body, replay_receive

    async def _scan_request(
        self,
        path: str,
        query_string: bytes,
        raw_headers: list[tuple[bytes, bytes]],
        method: str,
        receive: Receive,
    ) -> tuple[list[dict[str, str]], Receive]:
        """Scan path, query, headers and body for attack patterns.

        Path, query string and headers are scanned as raw scope bytes for every
        method; only the body is method-gated. Returns (detected attacks,
        receive) where receive replays the body for POST/PUT/PATCH and is the
        original channel otherwise.
        """
        detected_attacks: list[dict] = []

        # Encode small strings to bytes (fast) instead of decoding large body (slow)
        path_bytes = self._sanitize_input(path.encode("utf-8", errors="replace"))
        self._check_for_patterns(path_bytes, "url_path", detected_attacks)

        if query_string:
            self._check_for_patterns(
                self._sanitize_input(query_string),
                "query_string",
                detected_attacks,
            )

        # Check security-relevant headers in a single pass (expanded from original 3)
        content_length: bytes | None = None
        for header_name, header_value in raw_headers:
            if header_name == b"content-length" and content_length is None:
                content_length = header_value
            if header_value and header_name in _HEADERS_TO_CHECK_BYTES:
                self._check_for_patterns(
                    self._sanitize_input(header_value),
                    _HEADER_LOCATIONS[header_name],
                    detected_attacks,
                )

        # The body scan is method-gated and this skip is the only silent one.
        # Path, query string and headers were scanned above for EVERY method,
        # so a GET carrying SQLi in its query string is still detected
        # (docs/adr/0008). The is_enabled_for guard really does gate here:
        # LevelAwareBoundLogger delegates to the stdlib logger, so it is False
        # at INFO. For cost figures cite scripts/s7_scan_cost_probe.py.
        if method not in _BODY_METHODS:
            if logger.is_enabled_for(logging.DEBUG):
                logger.debug(
                    "attack_detection_skipped_body_scan_for_method",
                    method=method,
                    path=path,
                )
        else:
            # Scan all content types; exempting multipart would be a bypass.
            skip_body = False
            # ATTACK_DETECTION_MAX_SCAN_SIZE has no Settings field (phantom
            # knob); the 128KB default lives on _MAX_SCAN_SIZE.
            MAX_SCAN_SIZE = self._MAX_SCAN_SIZE
            if content_length:
                try:
                    if int(content_length) > MAX_SCAN_SIZE:
                        skip_body = True
                        logger.debug(
                            "attack_scan_skipped_oversized_body",
                            source="content_length",
                            size=MAX_SCAN_SIZE,
                            content_length=content_length.decode("latin-1", errors="replace"),
                        )
                except ValueError:
                    pass  # Malformed Content-Length; proceed with body read

            if not skip_body:
                try:
                    body_to_scan, receive = await self._drain_body(receive)

                    if body_to_scan is None:
                        # Stream already exceeded MAX_SCAN_SIZE during drain:
                        # only the prefix was buffered, the rest is streaming
                        # downstream live. Same skip verdict as below.
                        logger.warning(
                            "attack_scan_skipped_oversized_body",
                            source="chunked_drain",
                            max_scan=MAX_SCAN_SIZE,
                        )
                    elif body_to_scan:
                        body_size = len(body_to_scan)
                        # Same verdict as the Content-Length pre-check: oversize
                        # skips the scan and continues. Rejecting here would
                        # close no gap (a declared large Content-Length reaches
                        # the same skip) and would break legitimate chunked
                        # uploads; RequestBodyLimitMiddleware still enforces the
                        # hard MAX_BODY_SIZE cap.
                        if body_size > MAX_SCAN_SIZE:
                            logger.warning(
                                "attack_scan_skipped_oversized_body",
                                source="buffered",
                                size=body_size,
                                max_scan=MAX_SCAN_SIZE,
                            )
                        else:
                            # ADR-0008: the thread arm above _BODY_OFFLOAD_THRESHOLD
                            # is BEST-EFFORT, not a real offload — `re` is pure
                            # Python and holds the GIL for the whole match. The
                            # only arm that recovers loop responsiveness is A-8's
                            # process pool, which is OFF by default, so on a
                            # default deployment this thread arm is what runs.
                            await self._scan_body(body_to_scan, detected_attacks)
                except BodySizeLimitExceeded:
                    # S-07: an oversized body is a SIZE violation, not an attack.
                    # The broad handler below used to swallow this and record a
                    # body_read_error verdict, so a client over the cap got
                    # 400/403 (or a 24h ban) instead of 413. Re-raise so
                    # RequestBodyLimitMiddleware's handler owns it; this clause
                    # MUST stay before the broad handler, which still fails
                    # closed on genuine body-read errors.
                    raise
                except Exception as e:
                    logger.error("attack_detection_body_read_failed", error=str(e))
                    # Fail closed on body read error
                    detected_attacks.append(
                        {
                            "attack_type": "invalid_body",
                            "pattern_name": "body_read_error",
                            "location": "request_body",
                            "matched_content": "Error reading body",
                        }
                    )

        return detected_attacks, receive

    async def _scan_body(self, content: bytes, attacks: list[dict]) -> None:
        """Scan a request body and record any findings in ``attacks``.

        Three arms, in order: A-8's worker process when the offload is enabled
        (the prefilter decision is made here, in the parent, because the counter
        lives there); the loop's default thread pool above
        ``_BODY_OFFLOAD_THRESHOLD``; and the event loop itself for everything
        else. Only the first is a real offload (ADR-0016) and it is off by
        default, so arms 2 and 3 are the whole story on a default deployment.
        """
        sanitized_body = self._sanitize_input(content)
        if self._offload is not None:
            if self._should_scan(sanitized_body):
                findings = await self._offload.scan(sanitized_body, "request_body", self._log_full_request)
                if findings is None:
                    # ADR-0016's fail direction: a pool-side failure falls
                    # back to the in-process scan. The prefilter decision is
                    # NOT re-made here, so the prune counter is not counted
                    # twice.
                    attacks.extend(
                        scan_content_for_attacks(sanitized_body, "request_body", self._log_full_request)
                    )
                else:
                    attacks.extend(findings)
            return
        if len(sanitized_body) > self._BODY_OFFLOAD_THRESHOLD:
            await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: self._check_for_patterns(sanitized_body, "request_body", attacks),
            )
            return
        self._check_for_patterns(sanitized_body, "request_body", attacks)

    def _should_scan(self, content: bytes) -> bool:
        """A-1's pruning decision (ADR-0009). True means run the regex.

        This is the ONLY pruning decision in the scan, so
        ``ATTACK_DETECTION_BRANCH_PRUNE`` governs it: False runs the full regex
        on every scan (the pre-P1 behaviour) and is the operator's fallback if
        the literal set is ever suspected too narrow. Prunes are counted because
        a prune is a detection-soundness judgement nothing else observes.

        It is a separate method because the A-8 offload must make the SAME
        decision in the parent process, where the counter lives.
        """
        if self._branch_prune and not _attack_prefilter_hit(content):
            record_attack_subset_compiled()
            return False
        return True

    def _check_for_patterns(self, content: bytes, location: str, attacks: list[dict]) -> None:
        """Scan ``content`` against the combined bytes regex and record findings.

        One compiled regex with named groups identifies the attack type; the
        A-1 prefilter (:meth:`_should_scan`) can skip it entirely.
        """
        if not self._should_scan(content):
            return
        attacks.extend(scan_content_for_attacks(content, location, self._log_full_request))

    async def _handle_attack_detection(
        self,
        path: str,
        client_ip: str,
        detected_attacks: list[dict],
    ) -> Response | None:
        """Return a response when the attack should be blocked or banned, else None."""

        # Log the attack
        for attack in detected_attacks:
            event = create_security_event(
                event_type=SecurityEventType.ATTACK_DETECTED,
                client_ip=client_ip,
                request_path=path,
                reason=f"{attack['attack_type']} detected via {attack['pattern_name']}",
                extra={
                    "attack_type": attack["attack_type"],
                    "pattern_name": attack["pattern_name"],
                    "location": attack["location"],
                    "matched_content": attack.get("matched_content", "[redacted]"),
                    "mode": self._mode,
                },
            )
            log_security_event(event)

            logger.warning(
                "attack_detected",
                type=attack["attack_type"],
                pattern=attack["pattern_name"],
                location=attack["location"],
                ip=client_ip,
                path=path,
                mode=self._mode,
            )

        # Mode: log - allow request to continue
        if self._mode == "log":
            return None

        # Mode: block - return 400 Bad Request
        if self._mode == "block":
            from src.app.core.errors import middleware_reject

            return middleware_reject("attack_blocked")

        # Mode: ban - add to blacklist and return 403 Forbidden
        if self._mode == "ban":
            from datetime import UTC, datetime, timedelta

            try:
                # Ban via the injected IpRules seam — never touch the
                # security feature module directly (layering).
                await self._filter_service.ban_ip(
                    ip_address=client_ip,
                    reason=f"Auto-banned for {detected_attacks[0]['attack_type']} attack",
                    expires_at=datetime.now(UTC) + timedelta(days=1),
                )
                logger.warning(
                    "ip_auto_banned",
                    ip=client_ip,
                    attack=detected_attacks[0]["attack_type"],
                    mode=self._mode,
                )
            except Exception as e:
                logger.error(
                    "ip_auto_ban_failed",
                    error=str(e),
                )
                # Fall back to block behavior but still return 403

            from src.app.core.errors import middleware_reject

            return middleware_reject("attack_banned")

        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Process request through attack detection (native ASGI)."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")

        # Refresh runtime-configurable flags each request so tests and
        # dynamic settings overrides are respected without app restart.
        self._mode = settings.attack_detection.ATTACK_DETECTION_MODE
        self._log_full_request = settings.attack_detection.ATTACK_DETECTION_LOG_FULL_REQUEST
        self._enabled = settings.attack_detection.ATTACK_DETECTION_ENABLED
        self._branch_prune = settings.attack_detection.ATTACK_DETECTION_BRANCH_PRUNE

        if self._mode not in ("log", "block", "ban"):
            # S-7 FIX: an invalid mode previously degraded SILENTLY to
            # log-only — a posture downgrade attackers could rely on. Fail
            # closed instead: 'block' keeps the service available while
            # refusing known-malicious payloads, and every worker logs the
            # misconfig loudly at startup.
            logger.error(
                "invalid_attack_detection_mode",
                mode=self._mode,
                allowed=["log", "block", "ban"],
                fell_back_to="block",
                fix="set ATTACK_DETECTION_MODE to one of log|block|ban",
            )
            self._mode = "block"

        # Skip if attack detection is disabled
        if not self._enabled:
            await self.app(scope, receive, send)
            return

        # Skip exempt paths
        if self._is_exempt_path(path):
            await self.app(scope, receive, send)
            return

        # Skip if IP is whitelisted (set by IPFilterMiddleware).
        # P1-6: read from scope state directly — same dict BaseHTTP's
        # Request.state was backed by, so cross-middleware semantics hold.
        scope_state = scope.get("state", {})
        if scope_state.get("ip_whitelisted", False):
            logger.debug(
                "attack_detection_skipped_whitelisted_ip",
                path=path,
            )
            await self.app(scope, receive, send)
            return

        client_ip = scope_state.get("client_ip") or get_client_ip(Request(scope))

        # Detect attack patterns (drains + replays body on POST/PUT/PATCH)
        detected_attacks, receive = await self._scan_request(
            path,
            scope.get("query_string", b""),
            scope.get("headers", []),
            scope.get("method", "GET"),
            receive,
        )

        if detected_attacks:
            # Handle based on mode
            block_response = await self._handle_attack_detection(path, client_ip, detected_attacks)

            if block_response is not None:
                await block_response(scope, receive, send)
                return

        # Allow request to continue
        await self.app(scope, receive, send)
