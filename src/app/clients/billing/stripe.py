"""Stripe payment gateway integration client.

Provides the PaymentGateway protocol and StripeGateway implementation with
built-in retry resilience (with_retry) and credential injection.
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol
from uuid import uuid4

import stripe
from cachetools import TTLCache
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.cache.l1 import L1Cache, RawKeyCodec
from src.app.core.config import settings
from src.app.core.logger import get_logger
from src.app.core.utils.retry import with_retry
from src.app.shared.exceptions import StripeError

logger = get_logger(__name__)
_TRANSIENT_STRIPE_ERRORS: tuple[type[Exception], ...] = (
    stripe.APIConnectionError,
    stripe.RateLimitError,
)

# Inbound webhook event type, aliased once at the adapter boundary.
#
# This module is the ONLY place ``import stripe`` is sanctioned for outbound
# calls, but the INBOUND side has a second legitimate need: the verified
# event object. Stripe's SDK has no separate name for it, so feature code
# used to write ``import stripe`` in six webhook modules purely to spell the
# annotation ``stripe.Event``. That is a vendor-SDK dependency imported for a
# type and nothing else, and it is exactly the inbound leak the adapter
# boundary is supposed to prevent: a handler could reach any part of the SDK
# from there, and no gate could tell that apart from the real uses.
#
# So the type is aliased HERE, once, and callers import the alias:
#     from src.app.clients.billing import StripeEvent
# The alias is the SDK class itself (not a Protocol, not a wrapper) — a
# pass-by-reference alias, so isinstance checks and Stripe's own attribute
# access keep working identically.
#
# tests/core/test_stripe_adapter_boundary.py is the ratchet: it fails if any
# file under src/app/modules/ imports the stripe SDK again, or names
# ``stripe.Event`` outside this module.
StripeEvent = stripe.Event

# K5: per-tenant resolved Stripe API key cache. get_api_key() runs one SELECT
# + one decrypt per billing call; the key only changes via
# StripeSettingsService.update_settings, which invalidates this cache, so a
# short TTL is a safe second layer (not the correctness mechanism).
_STRIPE_API_KEY_CACHE_TTL_S = 300
_stripe_api_key_cache: TTLCache[str, str | None] = TTLCache[str, str | None](
    maxsize=1024, ttl=_STRIPE_API_KEY_CACHE_TTL_S
)
_STRIPE_API_KEY_L1_CHANNEL = "stripe:api_key_l1_invalidate"
_stripe_api_key_l1_seam = L1Cache(
    name="stripe_api_key_l1",
    channel=_STRIPE_API_KEY_L1_CHANNEL,
    codec=RawKeyCodec(),
    caches=[_stripe_api_key_cache],
    logger_name="stripe_api_key_l1",
)


def invalidate_stripe_api_key_cache(tenant_id: Any = None) -> None:
    """Drop cached Stripe API key(s) from this worker's process-local L1 cache.

    ``tenant_id=None`` clears the whole cache. For cross-worker key-rotation
    propagation, call :func:`invalidate_stripe_api_key_cache_distributed`.
    """
    if tenant_id is None:
        _stripe_api_key_l1_seam.clear()
    else:
        _stripe_api_key_l1_seam.drop(str(tenant_id))


async def invalidate_stripe_api_key_cache_distributed(tenant_id: Any = None) -> None:
    """Drop cached Stripe API key(s) locally AND broadcast invalidation to sibling workers (P0-C1 23.1)."""
    await _stripe_api_key_l1_seam.invalidate(None if tenant_id is None else str(tenant_id))


class PaymentGateway(Protocol):
    """Protocol for payment gateway integrations.

    P2-#12: returns are the concrete Stripe SDK objects (all subclass
    ``dict`` and ship ``py.typed``), so both ``obj["field"]`` and
    ``obj.attr`` access typecheck at call sites. ``Any`` returns hid
    contract drift between callers.
    """

    async def create_checkout_session(self, tenant_id: Any = None, **kwargs: Any) -> stripe.checkout.Session:
        """Create a checkout session."""
        ...

    async def create_portal_session(
        self, customer_id: str, return_url: str, tenant_id: Any = None, **kwargs: Any
    ) -> stripe.billing_portal.Session:
        """Create a customer portal session."""
        ...

    async def modify_subscription(
        self, subscription_id: str, tenant_id: Any = None, **kwargs: Any
    ) -> stripe.Subscription:
        """Modify a subscription."""
        ...

    async def retrieve_subscription(
        self, subscription_id: str, tenant_id: Any = None, **kwargs: Any
    ) -> stripe.Subscription:
        """Retrieve a subscription."""
        ...

    async def retrieve_invoice(self, invoice_id: str, tenant_id: Any = None, **kwargs: Any) -> stripe.Invoice:
        """Retrieve an invoice."""
        ...

    async def get_api_key(self, tenant_id: Any = None) -> str | None:
        """Resolve API key for tenant or global config."""
        ...


class StripeGateway:
    """Stripe implementation of PaymentGateway with built-in retry resilience."""

    def __init__(self, db: AsyncSession | None = None, api_key: str | None = None) -> None:
        """Initialize StripeGateway.

        Args:
            db: Optional database session for legacy tenant key resolution.
            api_key: Optional explicit Stripe API key to decouple from database access.
        """
        self.db = db
        self._api_key = api_key

    async def get_api_key(self, tenant_id: Any = None) -> str | None:
        """Resolve Stripe API key for a tenant, falling back to global config.

        If api_key was injected at construction, uses it directly without DB queries.
        """
        if self._api_key:
            return self._api_key

        api_key = None
        cache_key: str | None = None
        if tenant_id is not None and self.db is not None:
            from uuid import UUID

            from sqlalchemy import select

            from src.app.core.db.scoped import execute_scoped
            from src.app.core.security.encryption import get_encryption
            from src.app.core.tenancy.scope import ExplicitTenant
            from src.app.modules.billing.models import StripeSettings

            cache_key = str(tenant_id)
            cache_lookup_done = cache_key in _stripe_api_key_cache
            record: dict[str, Any] | None = None
            if cache_lookup_done:
                cached: str | None = _stripe_api_key_cache[cache_key]
                if cached:
                    return cached
                # Cached miss (None) — skip the SELECT, fall to global key below.
            else:
                # P0-C1 (23.1) + P1 (R0-09): Query via execute_scoped(ExplicitTenant)
                # only when tenant_id is a valid UUID. Non-UUID strings or ints can
                # never match the UUID(as_uuid=True) column and would raise a
                # SQLAlchemy bind ValueError (500) instead of failing closed to the
                # global/platform Stripe key.
                scope_tenant_id: UUID | None = None
                if isinstance(tenant_id, UUID):
                    scope_tenant_id = tenant_id
                elif isinstance(tenant_id, str):
                    try:
                        scope_tenant_id = UUID(tenant_id)
                    except ValueError:
                        scope_tenant_id = None
                if scope_tenant_id is not None:
                    res = await execute_scoped(
                        select(StripeSettings).limit(1),
                        db=self.db,
                        model=StripeSettings,
                        scope=ExplicitTenant(tenant_id=scope_tenant_id, reason="stripe:resolve_api_key"),
                    )
                    row = res.scalar_one_or_none()
                else:
                    row = None
                if isinstance(row, dict):
                    record = row
                elif row is not None:
                    record = {
                        "tenant_id": getattr(row, "tenant_id", None),
                        "encrypted_secret_key": getattr(row, "encrypted_secret_key", None),
                    }
            if record is not None and not self._record_belongs_to_tenant(record, tenant_id):
                # Fail closed to the global key — never use another tenant's key.
                logger.error(
                    "stripe_key_tenant_mismatch",
                    requested_tenant=str(tenant_id),
                    returned_tenant=str(record.get("tenant_id")),
                )
                record = None
            if record and record.get("encrypted_secret_key"):
                api_key = get_encryption().decrypt_column(record["encrypted_secret_key"])
            if cache_key is not None and not cache_lookup_done:
                # Cache hits AND misses (None = no tenant key). Invalidation
                # on update_settings is the correctness mechanism; TTL is backup.
                _stripe_api_key_cache[cache_key] = api_key

        if not api_key:
            secret_key_obj = settings.billing.STRIPE_SECRET_KEY
            if secret_key_obj is not None:
                val = (
                    secret_key_obj.get_secret_value()
                    if hasattr(secret_key_obj, "get_secret_value")
                    else str(secret_key_obj)
                )
                api_key = val or None
        return api_key

    @staticmethod
    def _record_belongs_to_tenant(record: dict[str, Any], tenant_id: Any) -> bool:
        """Verify a stripe_settings row belongs to the requesting tenant.

        String comparison tolerates UUID-vs-str drift between the row value
        and the caller's tenant id. A missing tenant_id on either side is a
        mismatch (fail closed).
        """
        record_tenant = record.get("tenant_id")
        return record_tenant is not None and tenant_id is not None and str(record_tenant) == str(tenant_id)

    async def _require_api_key(self, tenant_id: Any = None, provided_key: str | None = None) -> str:
        if provided_key:
            return provided_key
        api_key = await self.get_api_key(tenant_id)
        if not api_key:
            raise StripeError("Stripe API key not configured", status_code=500)
        return api_key

    async def create_checkout_session(self, tenant_id: Any = None, **kwargs: Any) -> stripe.checkout.Session:
        """Create a Stripe Checkout Session.

        Retries transient transport failures only (connection errors, rate
        limits). Permanent failures (auth, invalid params, card errors)
        surface immediately without backoff.
        """
        api_key = await self._require_api_key(tenant_id, kwargs.get("api_key"))
        kwargs["api_key"] = api_key
        # B16: idempotency key scoped to this logical create. with_retry's
        # retries reuse the same key, so a request that landed on Stripe's
        # side but whose response was lost (APIConnectionError) returns the
        # original session instead of creating an orphan duplicate. A fresh
        # key per call keeps distinct user checkouts distinct — an
        # attribute-derived key (tenant+plan+user) would wrongly hand a user
        # restarting checkout the same (possibly expired) session for 24h.
        kwargs.setdefault("idempotency_key", f"co_{uuid4().hex}")
        try:
            return await with_retry(
                fn=lambda: asyncio.to_thread(lambda: stripe.checkout.Session.create(**kwargs)),
                max_attempts=4,
                delay_seconds=0.5,
                # S-05a: the ladder slept only 0.2+0.4 = 0.6s, so a ~2s
                # Stripe 503 — routine, several times a week — exhausted every
                # attempt and surfaced as a permanent checkout failure. The
                # base ladder is now 0.5+1.0+2.0, but `with_retry` applies
                # jitter=True by default, so the ACTUAL wait is that sum
                # scaled by uniform(0.5, 1.5) — roughly 1.75s to 5.25s, not a
                # fixed 3.5s. The earlier comment here stated a fixed total and
                # was wrong about what the operator would observe.
                #
                # `max_elapsed` is a TOTAL wall-clock budget and DOES include
                # time spent inside the HTTP call, so 8s is the real ceiling.
                # It keeps a held request well inside
                # EVENT_HANDLER_TIMEOUT_SECONDS (30) and inside any typical
                # gateway read timeout.
                max_elapsed=8.0,
                exceptions=_TRANSIENT_STRIPE_ERRORS,
            )
        except stripe.StripeError as e:
            logger.error("Stripe checkout error", error=str(e))
            raise StripeError(f"Failed to initialize checkout session: {str(e)}") from e

    async def create_portal_session(
        self, customer_id: str, return_url: str, tenant_id: Any = None, **kwargs: Any
    ) -> stripe.billing_portal.Session:
        """Create a Stripe Customer Portal Session (retries transient failures only)."""
        api_key = await self._require_api_key(tenant_id, kwargs.get("api_key"))
        try:
            return await with_retry(
                fn=lambda: asyncio.to_thread(
                    lambda: stripe.billing_portal.Session.create(
                        api_key=api_key, customer=customer_id, return_url=return_url
                    )
                ),
                max_attempts=4,
                delay_seconds=0.5,
                # S-05a: the ladder slept only 0.2+0.4 = 0.6s, so a ~2s
                # Stripe 503 — routine, several times a week — exhausted every
                # attempt and surfaced as a permanent checkout failure. The
                # base ladder is now 0.5+1.0+2.0, but `with_retry` applies
                # jitter=True by default, so the ACTUAL wait is that sum
                # scaled by uniform(0.5, 1.5) — roughly 1.75s to 5.25s, not a
                # fixed 3.5s. The earlier comment here stated a fixed total and
                # was wrong about what the operator would observe.
                #
                # `max_elapsed` is a TOTAL wall-clock budget and DOES include
                # time spent inside the HTTP call, so 8s is the real ceiling.
                # It keeps a held request well inside
                # EVENT_HANDLER_TIMEOUT_SECONDS (30) and inside any typical
                # gateway read timeout.
                max_elapsed=8.0,
                exceptions=_TRANSIENT_STRIPE_ERRORS,
            )
        except stripe.StripeError as e:
            logger.error("Stripe portal error", error=str(e))
            raise StripeError("Failed to initialize customer portal.", status_code=400) from e

    async def modify_subscription(
        self, subscription_id: str, tenant_id: Any = None, **kwargs: Any
    ) -> stripe.Subscription:
        """Modify a Stripe Subscription (retries transient failures only)."""
        api_key = await self._require_api_key(tenant_id, kwargs.pop("api_key", None))
        # B16: idempotency key scoped to this logical modify — with_retry's
        # retries reuse it, so a lost-response retry re-applies the same
        # mutation instead of issuing a second one. Fresh per call: distinct
        # logical modifications (e.g. cancel now, then re-enable) must not
        # collide with a 24h-old key.
        kwargs.setdefault("idempotency_key", f"sm_{uuid4().hex}")
        try:
            return await with_retry(
                fn=lambda: asyncio.to_thread(
                    lambda: stripe.Subscription.modify(subscription_id, api_key=api_key, **kwargs)
                ),
                max_attempts=4,
                delay_seconds=0.5,
                # S-05a: the ladder slept only 0.2+0.4 = 0.6s, so a ~2s
                # Stripe 503 — routine, several times a week — exhausted every
                # attempt and surfaced as a permanent checkout failure. The
                # base ladder is now 0.5+1.0+2.0, but `with_retry` applies
                # jitter=True by default, so the ACTUAL wait is that sum
                # scaled by uniform(0.5, 1.5) — roughly 1.75s to 5.25s, not a
                # fixed 3.5s. The earlier comment here stated a fixed total and
                # was wrong about what the operator would observe.
                #
                # `max_elapsed` is a TOTAL wall-clock budget and DOES include
                # time spent inside the HTTP call, so 8s is the real ceiling.
                # It keeps a held request well inside
                # EVENT_HANDLER_TIMEOUT_SECONDS (30) and inside any typical
                # gateway read timeout.
                max_elapsed=8.0,
                exceptions=_TRANSIENT_STRIPE_ERRORS,
            )
        except stripe.StripeError as e:
            logger.error("Stripe subscription modify error", error=str(e))
            raise StripeError(f"Failed to modify subscription in Stripe: {str(e)}") from e

    async def retrieve_subscription(
        self, subscription_id: str, tenant_id: Any = None, **kwargs: Any
    ) -> stripe.Subscription:
        """Retrieve a Stripe Subscription (retries transient failures only)."""
        api_key = await self._require_api_key(tenant_id, kwargs.pop("api_key", None))
        try:
            return await with_retry(
                fn=lambda: asyncio.to_thread(
                    lambda: stripe.Subscription.retrieve(subscription_id, api_key=api_key, **kwargs)
                ),
                max_attempts=4,
                delay_seconds=0.5,
                # S-05a: the ladder slept only 0.2+0.4 = 0.6s, so a ~2s
                # Stripe 503 — routine, several times a week — exhausted every
                # attempt and surfaced as a permanent checkout failure. The
                # base ladder is now 0.5+1.0+2.0, but `with_retry` applies
                # jitter=True by default, so the ACTUAL wait is that sum
                # scaled by uniform(0.5, 1.5) — roughly 1.75s to 5.25s, not a
                # fixed 3.5s. The earlier comment here stated a fixed total and
                # was wrong about what the operator would observe.
                #
                # `max_elapsed` is a TOTAL wall-clock budget and DOES include
                # time spent inside the HTTP call, so 8s is the real ceiling.
                # It keeps a held request well inside
                # EVENT_HANDLER_TIMEOUT_SECONDS (30) and inside any typical
                # gateway read timeout.
                max_elapsed=8.0,
                exceptions=_TRANSIENT_STRIPE_ERRORS,
            )
        except stripe.StripeError as e:
            logger.error("Stripe subscription retrieve error", error=str(e))
            raise StripeError(f"Failed to retrieve subscription from Stripe: {str(e)}") from e

    async def retrieve_invoice(self, invoice_id: str, tenant_id: Any = None, **kwargs: Any) -> stripe.Invoice:
        """Retrieve a Stripe Invoice (retries transient failures only)."""
        api_key = await self._require_api_key(tenant_id, kwargs.pop("api_key", None))
        try:
            return await with_retry(
                fn=lambda: asyncio.to_thread(lambda: stripe.Invoice.retrieve(invoice_id, api_key=api_key, **kwargs)),
                max_attempts=4,
                delay_seconds=0.5,
                # S-05a: the ladder slept only 0.2+0.4 = 0.6s, so a ~2s
                # Stripe 503 — routine, several times a week — exhausted every
                # attempt and surfaced as a permanent checkout failure. The
                # base ladder is now 0.5+1.0+2.0, but `with_retry` applies
                # jitter=True by default, so the ACTUAL wait is that sum
                # scaled by uniform(0.5, 1.5) — roughly 1.75s to 5.25s, not a
                # fixed 3.5s. The earlier comment here stated a fixed total and
                # was wrong about what the operator would observe.
                #
                # `max_elapsed` is a TOTAL wall-clock budget and DOES include
                # time spent inside the HTTP call, so 8s is the real ceiling.
                # It keeps a held request well inside
                # EVENT_HANDLER_TIMEOUT_SECONDS (30) and inside any typical
                # gateway read timeout.
                max_elapsed=8.0,
                exceptions=_TRANSIENT_STRIPE_ERRORS,
            )
        except stripe.StripeError as e:
            logger.error("Stripe invoice retrieve error", error=str(e))
            raise StripeError(f"Failed to retrieve invoice from Stripe: {str(e)}") from e


def get_payment_gateway(
    db: AsyncSession | None = None,
    api_key: str | None = None,
) -> PaymentGateway:
    """Get PaymentGateway instance."""
    return StripeGateway(db=db, api_key=api_key)


__all__ = [
    "PaymentGateway",
    # The inbound verified-event type. Listed here so `import *` from this
    # module carries the ALIAS rather than forcing a caller back to the vendor
    # SDK name — the one path that would reintroduce the direct-SDK reach the
    # alias exists to remove.
    "StripeEvent",
    "StripeGateway",
    "get_payment_gateway",
]
