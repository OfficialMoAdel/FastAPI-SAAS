"""Tier entitlement seam — the ONE capability + limit resolution interface.

The docs (``tiers/AGENTS.md``) claim tiers define tenant capabilities and
resource limits, but the ``Tier`` model holds only a name while each
consumer encoded its own limits (webhook test 10/60, email 100/1000,
storage schema defaults). This module is the seam the docs describe:

- :class:`TierName` — canonical tier identifiers (``free``/``basic`` /
  ``pro`` / ``enterprise``, matching the ``TIER_RATE_LIMITS`` settings
  keys; the free default mirrors
  ``settings.billing.DEFAULT_FREE_TIER_NAME``).
- :class:`Entitlement` — frozen value object carrying every non-HTTP
  limit (webhook test calls, email quotas, storage-quota defaults).
  HTTP path limits stay tier-row-driven via ``rate_policy`` /
  ``get_tier_policy_limits``; this module owns the *fallback/default*
  layer those paths consult.
- :func:`resolve_entitlement` — pure sync lookup by tier name
  (unknown/``None`` → default; every tier maps to today's effective
  values, so adopting the seam changes no behavior — per-tier tuning
  becomes a data change here instead of a code change per consumer).
- :func:`resolve_path_limit` — tier-indexed ``RateLimit``-row lookup
  with entitlement-default fallback (the query webhooks duplicated
  inline without the policy cache).

Import-order note: :class:`RateLimit` is imported at module top. This is
cycle-safe — ``rate_limits/models.py`` depends only on
``tiers/models.py`` (leaf), never on this module — but this module must
stay service-free (never import ``tiers.service`` / ``rate_limits.service``;
both compose *this* direction is forbidden by the facades' lazy guards).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.logger import get_logger
from src.app.modules.rate_limits.models import RateLimit
from src.app.modules.tiers.models import TierName

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Entitlement:
    """Non-HTTP limits for one tier (frozen value object).

    P1.1.4: Differentiated per tier (FREE < BASIC < PRO < ENTERPRISE) while
    keeping ``DEFAULT_ENTITLEMENT`` (FREE) equal to the historical safe defaults.
    """

    webhook_test_limit: int = 10
    webhook_test_period: int = 60
    emails_per_minute: int = 100
    email_minute_window_seconds: int = 60
    emails_per_hour: int = 1000
    email_hour_window_seconds: int = 3600
    storage_file_count: int = 10000
    storage_quota_bytes: int = 10 * 1024 * 1024 * 1024
    ai_max_sessions: int = 100
    ai_monthly_tokens: int = 250_000


DEFAULT_ENTITLEMENT = Entitlement()

# P1.1.4: Differentiated per-tier entitlement table.
ENTITLEMENTS: dict[str, Entitlement] = {
    TierName.FREE.value: DEFAULT_ENTITLEMENT,
    TierName.BASIC.value: Entitlement(
        webhook_test_limit=30,
        emails_per_minute=250,
        emails_per_hour=2500,
        storage_file_count=25_000,
        storage_quota_bytes=25 * 1024 * 1024 * 1024,
        ai_max_sessions=250,
        ai_monthly_tokens=1_000_000,
    ),
    TierName.PRO.value: Entitlement(
        webhook_test_limit=60,
        emails_per_minute=500,
        emails_per_hour=5000,
        storage_file_count=100_000,
        storage_quota_bytes=100 * 1024 * 1024 * 1024,
        ai_max_sessions=500,
        ai_monthly_tokens=5_000_000,
    ),
    TierName.ENTERPRISE.value: Entitlement(
        webhook_test_limit=300,
        emails_per_minute=2000,
        emails_per_hour=20_000,
        storage_file_count=1_000_000,
        storage_quota_bytes=1024 * 1024 * 1024 * 1024,
        ai_max_sessions=2000,
        ai_monthly_tokens=50_000_000,
    ),
}


def resolve_entitlement(tier_name: str | None) -> Entitlement:
    """Return the entitlement for a tier name (case-insensitive).

    Unknown, blank, or ``None`` names resolve to :data:`DEFAULT_ENTITLEMENT`
    — every quota surface stays fail-open with today's values instead of
    raising on tenants whose tier row is missing or renamed.
    """
    if tier_name:
        normalized = tier_name.strip().lower()
        entitlement = ENTITLEMENTS.get(normalized)
        if entitlement is not None:
            return entitlement
    return DEFAULT_ENTITLEMENT


async def resolve_path_limit(
    db: AsyncSession,
    tier_id: int | None,
    path: str,
    *,
    default: tuple[int, int] | None = None,
) -> tuple[int, int]:
    """Resolve ``(limit, period)`` for one tier-indexed path.

    A matching ``RateLimit`` row wins; otherwise ``default`` (the
    entitlement webhook-test default when omitted). ``tier_id=None``
    (principal without a tier) skips the lookup and returns the default —
    same fail-open posture as the previous inline copies.
    """
    if default is None:
        default = (DEFAULT_ENTITLEMENT.webhook_test_limit, DEFAULT_ENTITLEMENT.webhook_test_period)
    if tier_id is None:
        return default

    # P2-4 (21.4): Check the tier rate-limit policy cache first, and guard DB
    # fallback queries with db_circuit_guard() so DB outages fail fast.
    from redis.exceptions import RedisError

    from src.app.core.cache.client import cache_client
    from src.app.core.resilience.db_circuit_breaker import db_circuit_guard

    if cache_client.client is not None:
        try:
            cached = await cache_client.get_json(f"rate_limits:tier:{tier_id}")
        except (RedisError, OSError, ValueError, TypeError, RuntimeError, TimeoutError):
            cached = None
        if isinstance(cached, dict) and isinstance(cached.get("data"), list):
            for entry in cached["data"]:
                if isinstance(entry, dict) and entry.get("path") == path:
                    try:
                        # P2 (R1-57): Guard malformed cached limit/period entries
                        # so corrupt Redis payloads fall through to DB instead of 500.
                        return (int(entry["limit"]), int(entry["period"]))
                    except (KeyError, TypeError, ValueError):
                        # Wave 3 P3-8 (R1-21): Evict corrupt cached tier policy so
                        # subsequent requests do not keep falling through to DB.
                        try:
                            await cache_client.delete(f"rate_limits:tier:{tier_id}")
                        except (RedisError, OSError, ValueError, TypeError, RuntimeError, TimeoutError):
                            pass
                        break
            else:
                return default

    stmt = select(RateLimit).where(
        RateLimit.tier_id == tier_id,
        RateLimit.path == path,
    )
    async with db_circuit_guard():
        result = await db.execute(stmt)
    row: Any = result.scalar_one_or_none()
    if row is None:
        return default
    return (row.limit, row.period)


__all__ = [
    "DEFAULT_ENTITLEMENT",
    "ENTITLEMENTS",
    "Entitlement",
    "TierName",
    "resolve_entitlement",
    "resolve_path_limit",
]
