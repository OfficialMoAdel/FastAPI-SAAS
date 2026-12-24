"""P2-7: shared middleware exempt-path set.

Two of the three exempt-path sets (attack_detection, ip_filter) have drifted
before; this module owns the single source of truth for the *common* set.
Per-middleware modules may extend with their own additional paths but must
not redefine the common ones.

The constants are frozensets so consumers can check ``path in COMMON_EXEMPT_PATHS``
in O(1) and union cheaply with their own.
"""

from __future__ import annotations

import re
from functools import lru_cache

_MULTI_SLASH_RE = re.compile(r"/{2,}")

# P1-D (40.4): Exact-only endpoints (webhooks, openapi schema) must NEVER
# implicitly exempt arbitrary subpaths such as /api/v1/billing/webhook/anything.
COMMON_EXEMPT_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "/openapi.json",
        # S8 FIX: webhook endpoints receive third-party payloads that may
        # contain SQL-like strings. The receiving endpoints verify signatures
        # independently (e.g. Stripe HMAC).
        "/api/v1/billing/webhook",
        "/api/v1/webhooks/stripe",
    }
)

# Prefix-eligible common paths (docs assets, health probes).
COMMON_EXEMPT_PREFIX_PATHS: frozenset[str] = frozenset(
    {
        "/docs",
        "/redoc",
        # tenant.py and attack_detection.py diverge on whether health lives
        # at /health or /api/v1/health; we accept both.
        "/health",
        "/health/live",
        "/health/ready",
        "/api/v1/health",
        "/api/v1/health/live",
        "/api/v1/health/ready",
        "/api/v1/ready",
        "/ready",
    }
)

# Paths that are universally exempt from attack_detection, ip_filter, and
# tenant resolution: docs/openapi (unauthenticated), health/live/ready
# (orchestrator probes), and the well-known Stripe-style webhook receivers.
# H-1: /metrics REMOVED from the common exempt set (superuser-gated).
COMMON_EXEMPT_PATHS: frozenset[str] = COMMON_EXEMPT_EXACT_PATHS | COMMON_EXEMPT_PREFIX_PATHS


def _normalize_path(path: str) -> str:
    """Collapse repeated slashes and resolve dot-segments before exemption matching (P1-6)."""
    if "//" in path:
        path = _MULTI_SLASH_RE.sub("/", path)
    if "/." not in path and path != ".":
        return path
    leading_slash = path.startswith("/")
    parts: list[str] = []
    for segment in path.split("/"):
        if not segment or segment == ".":
            continue
        if segment == "..":
            if parts:
                parts.pop()
            continue
        parts.append(segment)
    normalized = "/".join(parts)
    if leading_slash:
        return f"/{normalized}"
    return normalized or "/"


def is_path_exempt(
    path: str,
    additional: frozenset[str] = frozenset(),
    base: frozenset[str] = COMMON_EXEMPT_PATHS,
) -> bool:
    """Return True if path is in the base set or the middleware's extras.

    Per-middleware modules call this with their own extra paths; the
    base set is checked once. Exact-only endpoints in
    :data:`COMMON_EXEMPT_EXACT_PATHS` never match arbitrary subpaths.
    """
    normalized = _normalize_path(path)
    if normalized in base or normalized in additional:
        return True
    if normalized.startswith(_prefix_tuple(base)):
        return True
    return bool(additional) and normalized.startswith(_prefix_tuple(additional))


@lru_cache(maxsize=16)
def _prefix_tuple(paths: frozenset[str]) -> tuple[str, ...]:
    """Memoized ``prefix + "/"`` tuple for C-speed startswith checks (excluding exact-only paths)."""
    return tuple(f"{prefix}/" for prefix in paths if prefix not in COMMON_EXEMPT_EXACT_PATHS)
