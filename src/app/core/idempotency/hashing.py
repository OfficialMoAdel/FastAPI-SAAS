"""Idempotency-Key validation, canonical request fingerprinting, and external key derivation."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Sequence
from urllib.parse import urlencode
from uuid import UUID

import orjson

from src.app.shared.exceptions import IdempotencyKeyInvalidError

IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9_\-:.]{1,255}$")


def validate_idempotency_key(key: str) -> str:
    """Validate an Idempotency-Key string against the canonical format.

    Rejects leading/trailing whitespace defensively (for direct callers and JSON body
    keys) and enforces ``^[A-Za-z0-9_\\-:.]{1,255}$``.
    """
    if not isinstance(key, str) or not key or key != key.strip() or not IDEMPOTENCY_KEY_RE.fullmatch(key):
        raise IdempotencyKeyInvalidError("Invalid Idempotency-Key header format.")
    return key


def validate_legacy_body_idempotency_key(key: str) -> str:
    """Validate a legacy body-supplied idempotency key (e.g. ``CheckoutCreate``).

    Permits printable non-canonical characters (such as spaces, ``+``, ``=``, ``/``,
    ``@``) sent by pre-idempotency clients while still rejecting empty/blank values,
    lengths over 255 characters, and non-printable/control Unicode characters
    (C0/DEL, C1 controls, line/paragraph separators, and bidi format controls).
    """
    if (
        not isinstance(key, str)
        or not key
        or len(key) > 255
        or not key.strip()
        or not key.isprintable()
    ):
        raise IdempotencyKeyInvalidError("Invalid idempotency_key body format.")
    return key


_MAX_ROUTE_PATH_LEN = 255
_ROUTE_PATH_PREFIX_LEN = 190  # 190 + 1 ('#') + 64 (sha256 hex) == 255


def normalize_route_path(path: str) -> str:
    """Normalize an HTTP request path while preserving concrete path parameters.

    Paths exceeding 255 characters are deterministically compacted to a 190-char
    readable prefix plus ``#<sha256>`` (255 chars total) so persisted values can
    never overflow ``idempotency_keys.route_path`` (``VARCHAR(255)``).
    """
    normalized = path.rstrip("/") or "/"
    if len(normalized) <= _MAX_ROUTE_PATH_LEN:
        return normalized
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"{normalized[:_ROUTE_PATH_PREFIX_LEN]}#{digest}"


def canonical_request_hash(
    *,
    method: str,
    path: str,
    query_items: Sequence[tuple[str, str]] = (),
    body: bytes = b"",
    exclude_body_fields: Collection[str] = (),
) -> str:
    """Compute a deterministic SHA-256 hex fingerprint for an HTTP request.

    Components joined by NUL bytes:
    1. Uppercase HTTP method
    2. Normalized URL path
    3. Sorted query parameter pairs (percent-encoded)
    4. Canonical JSON body with sorted keys (optionally stripping top-level keys in
       ``exclude_body_fields`` when body is a JSON object), falling back to raw bytes
       when the body is empty or non-JSON.
    """
    norm_method = method.strip().upper().encode("utf-8")
    norm_path = normalize_route_path(path).encode("utf-8")
    sorted_query = urlencode(sorted(query_items), doseq=True).encode("utf-8")

    canonical_body = body
    if body:
        try:
            parsed = orjson.loads(body)
        except (orjson.JSONDecodeError, TypeError):
            canonical_body = body
        else:
            if exclude_body_fields and isinstance(parsed, dict):
                excluded = set(exclude_body_fields)
                parsed = {k: v for k, v in parsed.items() if k not in excluded}
            canonical_body = orjson.dumps(parsed, option=orjson.OPT_SORT_KEYS)

    payload = b"\x00".join((norm_method, norm_path, sorted_query, canonical_body))
    return hashlib.sha256(payload).hexdigest()


def derive_external_idempotency_key(
    *,
    prefix: str,
    tenant_id: UUID,
    user_id: int,
    http_method: str,
    route_path: str,
    key: str,
) -> str:
    """Derive a deterministic, tenant- and actor-isolated external provider key.

    Format: ``{prefix}_{sha256(f"{tenant_id}:{user_id}:{method}:{path}:{key}")[:48]}``
    (51 chars for ``prefix="co"``, strictly within Stripe's 255-char limit).
    """
    material = f"{tenant_id}:{user_id}:{http_method.strip().upper()}:{normalize_route_path(route_path)}:{key}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:48]
    return f"{prefix}_{digest}"


__all__ = [
    "IDEMPOTENCY_KEY_RE",
    "canonical_request_hash",
    "derive_external_idempotency_key",
    "normalize_route_path",
    "validate_idempotency_key",
    "validate_legacy_body_idempotency_key",
]
