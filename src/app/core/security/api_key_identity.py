"""API-key identity: who a presented key belongs to, and whether it still grants.

ADR-0023. Admission runs before any auth dependency (RateLimit sits ahead of
routing in ``core/guard/ordering.py``), so when the rate limiter picks a budget
nothing has validated the presented ``X-API-Key``. Keyed traffic therefore gets
its own named budget (``API_KEY_LIMIT``, keyed by source IP): keying on an
unverified key would let brute force mint unlimited buckets.

The owner's tier was still invisible, though the identity is already cached
and every API-key request already reads it. So the cache-key format and grant
rules live here in ``core``, resolved once per request by admission and bound
on ``request.state`` for the auth path.

Three things are owned here and nowhere else:

* **the cache-key format** (``api_key_cache_key``) — ``api_keys/service.py``
  re-exports ``API_KEY_CACHE_PREFIX`` / ``API_KEY_CACHE_TTL``, so a rename
  cannot leave one writer behind.
* **the grant rules** (``read_cached_grant``) — "still a grant?" has three
  answers and the service needs the REASON, not a boolean: a revoked or
  expired entry is deleted on the spot, a not-yet-valid one is only refused.
* **the resolution itself** (``resolve_api_key_identity``) — a cache read and
  nothing else. A miss is a miss; the authoritative decision stays with
  ``APIKeyService.validate_api_key``, which still owns minting, revoking, and
  rotation.

It does not validate the key. It answers "the cache says this key belongs to
that owner, and the entry is still a grant".
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple

from cachetools import TTLCache

from src.app.core.cache.client import cache_client
from src.app.core.json_utils import json_dumps, json_loads
from src.app.core.security.tokens import token_digest_candidates

# One definition of the format; the service re-exports both names.
API_KEY_CACHE_PREFIX = "api_key"
API_KEY_CACHE_TTL = 300  # 5 minutes
# Wave 1 P1-4 (R1-74): Cap total sliding-TTL lifetime so a continuously polling
# key still forces periodic DB revalidation (bounding staleness if a revocation
# tombstone is lost during a Redis blip or if is_active/expires_at changes OOB).
API_KEY_CACHE_MAX_SLIDING_AGE = API_KEY_CACHE_TTL * 3  # 15 minutes

# P0-B (R0-31): Throttle sliding TTL refreshes to at most once per half-TTL
# per key per worker so continuously polling valid keys stay warm (avoiding
# periodic anonymous-bucket downgrades and auto-ban accumulation) without
# adding a Redis EXPIRE RTT on every request.
_API_KEY_TTL_REFRESH_THROTTLE: TTLCache[str, bool] = TTLCache(
    maxsize=4096,
    ttl=max(1, API_KEY_CACHE_TTL // 2),
)
# Fallback first-seen clock for pre-rollout cached payloads lacking `cached_at`.
_API_KEY_FIRST_SEEN: TTLCache[str, float] = TTLCache(
    maxsize=4096,
    ttl=API_KEY_CACHE_MAX_SLIDING_AGE + API_KEY_CACHE_TTL,
)

#: Why a cached payload is not a grant. ``""`` means it IS one.
Refusal = Literal["", "revoked", "expired", "not_yet_valid"]

__all__ = [
    "API_KEY_CACHE_MAX_SLIDING_AGE",
    "API_KEY_CACHE_PREFIX",
    "API_KEY_CACHE_TTL",
    "ApiKeyIdentity",
    "CachedGrant",
    "Refusal",
    "api_key_cache_key",
    "api_key_revocation_tombstone_payload",
    "read_cached_grant",
    "resolve_api_key_identity",
]


@dataclass(frozen=True, slots=True)
class ApiKeyIdentity:
    """The owner of a presented API key, as far as the cache knows.

    ``tier_id`` / ``tier_name`` are ``None`` for a cache entry written before
    ADR-0023, and for an owner with no tier. That is NOT the same as an absent
    identity: the key is valid either way. The distinction matters to admission,
    which meters an untiered identity on the per-source-IP budget rather than
    through ``resolve_rate_limits``' authenticated fallback (50/hour) - a 20x
    tightening presented as a feature.
    """

    user_id: int
    tenant_id: Any
    key_id: int
    scopes: list[str]
    tier_id: int | None
    tier_name: str | None

    def as_key_info(self) -> dict[str, Any]:
        """The shape ``APIKeyService.validate_api_key`` returns."""
        return {
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "scopes": self.scopes,
            "key_id": self.key_id,
        }


class CachedGrant(NamedTuple):
    """A cached payload read as either an identity or a refusal reason."""

    identity: ApiKeyIdentity | None
    refusal: Refusal


def api_key_cache_key(api_key_hash: str) -> str:
    """The Redis name of a key-digest entry.

    The FULL digest, never a prefix of it (S7): a truncated digest is
    forgeable, and a truncated key name would make two distinct keys share one
    entry.
    """
    return f"{API_KEY_CACHE_PREFIX}:{api_key_hash}"


def api_key_revocation_tombstone_payload() -> str:
    """Canonical serialized revocation tombstone shared by revoke and GDPR bulk-delete (Wave 3 P3-12 / R1-37)."""
    return str(json_dumps({"is_active": False, "revoked": True}, as_str=True))


def read_cached_grant(payload: dict[str, Any]) -> CachedGrant:
    """Read a cached API-key payload as an identity, or refuse with a reason.

    The three refusals are not interchangeable, because the caller acts on them
    differently:

    * ``revoked`` - the entry is a tombstone written by ``revoke_api_key``. The
      caller deletes it and refuses. This branch is the whole point of the
      tombstone: the only writer of a live grant hard-codes ``is_active: True``,
      so a deleted entry would keep authenticating for a full TTL.
    * ``expired`` - same, delete and refuse.
    * ``not_yet_valid`` - a rotation grace period. Refuse WITHOUT deleting: the
      entry becomes a grant on its own, and deleting it would only buy a
      database read.

    A payload with no ``is_active`` at all - written by a deploy older than the
    tombstone field - grants. Every such entry carries the TTL, so the exposure
    is bounded by one TTL from deploy; refusing would lock out every key in
    flight at deploy time.

    A payload with no tier grants too, carrying ``tier_id``/``tier_name`` as
    ``None``. See :class:`ApiKeyIdentity`.
    """
    if not isinstance(payload, dict):
        return CachedGrant(None, "")

    if payload.get("is_active") is False:
        return CachedGrant(None, "revoked")

    def _parse_utc_iso(raw: Any) -> datetime | None:
        if not isinstance(raw, str):
            return None
        try:
            dt = datetime.fromisoformat(raw)
        except (ValueError, TypeError):
            return None
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt

    expires_at = payload.get("expires_at")
    if expires_at:
        parsed_exp = _parse_utc_iso(expires_at)
        if parsed_exp is None:
            return CachedGrant(None, "")
        if parsed_exp < datetime.now(UTC):
            return CachedGrant(None, "expired")

    valid_from = payload.get("valid_from")
    if valid_from:
        parsed_vf = _parse_utc_iso(valid_from)
        if parsed_vf is None:
            return CachedGrant(None, "")
        if parsed_vf > datetime.now(UTC):
            return CachedGrant(None, "not_yet_valid")

    user_id = payload.get("user_id")
    tenant_id = payload.get("tenant_id")
    key_id = payload.get("key_id")
    if user_id is None or tenant_id is None or key_id is None:
        return CachedGrant(None, "")

    return CachedGrant(
        ApiKeyIdentity(
            user_id=user_id,
            tenant_id=tenant_id,
            key_id=key_id,
            scopes=payload.get("scopes") or [],
            tier_id=payload.get("tier_id"),
            tier_name=payload.get("tier_name"),
        ),
        "",
    )


async def resolve_api_key_identity(api_key: str) -> ApiKeyIdentity | None:
    """Resolve a presented key to its owner from the cache, or ``None``.

    Probes BOTH digest candidates in the order
    :func:`src.app.core.security.tokens.token_digest_candidates` returns them:
    the current peppered HMAC first, then the pre-I2 bare SHA-256 that keys
    minted before that change still hash to. A refusal on the first candidate is
    final - the second is the same key read under an older digest, so honouring
    one and ignoring the other would make a revoke depend on which digest hit.

    Costs one Redis GET on a warm entry. This is not an extra cost: the
    authentication path reads the same entry on the same request, and consumes
    this result instead (ADR-0023).
    """
    current_digest, legacy_digest = token_digest_candidates(api_key)
    for digest in (current_digest, legacy_digest):
        cache_key = api_key_cache_key(digest)
        cached = await cache_client.get(cache_key)
        if cached is None:
            continue
        try:
            parsed = json_loads(cached)
        except (ValueError, TypeError):
            continue
        grant = read_cached_grant(parsed)
        if grant.identity is not None:
            # P0-B (R0-31) + Wave 1 P1-4 (R1-74): Refresh TTL for active valid keys
            # (never tombstones or refusals) at most once per half-TTL, bounded by
            # API_KEY_CACHE_MAX_SLIDING_AGE so entries still force periodic DB revalidation.
            now_ts = time.time()
            raw_cached_at = parsed.get("cached_at") if isinstance(parsed, dict) else None
            if isinstance(raw_cached_at, int | float) and not isinstance(raw_cached_at, bool):
                first_seen = float(raw_cached_at)
            else:
                first_seen = _API_KEY_FIRST_SEEN.setdefault(cache_key, now_ts)
            if (
                now_ts - first_seen < API_KEY_CACHE_MAX_SLIDING_AGE
                and cache_key not in _API_KEY_TTL_REFRESH_THROTTLE
            ):
                _API_KEY_TTL_REFRESH_THROTTLE[cache_key] = True
                await cache_client.expire(cache_key, API_KEY_CACHE_TTL)
            return grant.identity
        if grant.refusal:
            return None
        continue
    return None
