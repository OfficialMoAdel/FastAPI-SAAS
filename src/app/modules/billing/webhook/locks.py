"""Row-lock helpers for Stripe webhook subscription handlers.

P2-#12: every webhook handler repeats the same two-phase lock dance — a
bypass-context lookup by ``stripe_subscription_id`` to discover the tenant,
then a ``with_for_update`` re-lock by primary key inside the tenant context.
Extracting it here makes the invariant impossible to skip: no handler can
forget the ``with_for_update`` or capture row attributes after the bypass
session exits (the historical DetachedInstanceError / TOCTOU bug class).

Both helpers resolve shared names through the package object
(``_pkg.<name>``), preserving the late-binding semantics the tests rely on
(``mock.patch("...billing.webhook.<name>")`` keeps intercepting).
"""

from __future__ import annotations

from typing import Any, NamedTuple

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.modules.billing import webhook as _pkg
from src.app.modules.billing.models import BillingRecord


class SubscriptionRef(NamedTuple):
    """Tenant-scoped identity captured from the bypass-context row lock.

    Attributes are read INSIDE the bypass session — reading them after it
    exits risks DetachedInstanceError (see the P1 FIX in
    handle_subscription_deleted).
    """

    tenant_id: Any
    user_id: Any
    subscription_id: Any


async def find_subscription_by_stripe_id(stripe_subscription_id: str) -> SubscriptionRef:
    """Lock the subscription row by Stripe id in a bypass context.

    P0-1: the bypass context is used ONLY for the raw row lookup (RLS
    bypass, no tenant ContextVar — the webhook route is tenant-exempt).
    Tenant-scoped CRUD must run inside job_tenant_context afterwards.

    Raises:
        ValueError: row not found — propagates so Stripe retries delivery.
    """
    async with _pkg.job_bypass_context("Webhook subscription lookup") as db:
        result = await db.execute(
            select(_pkg.crud_user_subscriptions.model)
            .where(_pkg.crud_user_subscriptions.model.stripe_subscription_id == stripe_subscription_id)
            .with_for_update()
        )
        db_subscription = result.scalar_one_or_none()

        if not db_subscription:
            _pkg.logger.warning(
                f"Subscription not found for stripe_subscription_id: {stripe_subscription_id}. "
                f"Raising error to trigger Stripe retry."
            )
            raise ValueError(f"Subscription not found for {stripe_subscription_id}")

        return SubscriptionRef(
            tenant_id=db_subscription.tenant_id,
            user_id=db_subscription.user_id,
            subscription_id=db_subscription.id,
        )


async def lock_subscription_by_id(db: AsyncSession, subscription_id: Any) -> Any:
    """Re-lock the subscription row by primary key inside the tenant context.

    Phase-2 of the lock dance: the bypass-context lock is released when that
    session exits, so the row must be re-verified and locked here to prevent
    TOCTOU (a concurrently canceled subscription must not be resurrected).

    Returns the locked row, or ``None`` when it vanished in the race gap.
    """
    lock_result = await db.execute(
        select(_pkg.crud_user_subscriptions.model)
        .where(_pkg.crud_user_subscriptions.model.id == subscription_id)
        .with_for_update()
    )
    return lock_result.scalar_one_or_none()


async def find_refund_owner_by_billing_record(
    stripe_invoice_id: str | None,
    stripe_payment_intent_id: str | None,
) -> tuple[SubscriptionRef | None, Any | None]:
    """Resolve ``(SubscriptionRef, tenant_hint)`` from local ``billing_records`` (P1-5 7.3).

    Lives in ``webhook.locks`` (P2-#12) so webhook handlers never open
    ``job_bypass_context`` directly. Checking already-persisted invoice or
    payment_intent rows avoids platform-key Stripe API lookups for tenants that
    own their own Stripe accounts.
    """
    from uuid import UUID

    filters = []
    if stripe_invoice_id:
        filters.append(BillingRecord.stripe_invoice_id == stripe_invoice_id)
    if stripe_payment_intent_id:
        filters.append(BillingRecord.stripe_payment_intent_id == stripe_payment_intent_id)
    if not filters:
        return None, None

    async with _pkg.job_bypass_context("Webhook refund billing record lookup") as db:
        res = await db.execute(
            select(
                BillingRecord.tenant_id,
                BillingRecord.user_id,
                BillingRecord.user_subscription_id,
            )
            .where(or_(*filters), BillingRecord.status != "refunded")
            .limit(1)
        )
        row = res.first()
        if row is None or not hasattr(row, "__getitem__"):
            return None, None
        try:
            rec_tenant_id, rec_user_id, rec_sub_id = row[0], row[1], row[2]
        except (IndexError, KeyError, TypeError):
            return None, None
        if not isinstance(rec_tenant_id, UUID | str):
            return None, None
        if isinstance(rec_user_id, int) and isinstance(rec_sub_id, int):
            return (
                SubscriptionRef(
                    tenant_id=rec_tenant_id,
                    user_id=rec_user_id,
                    subscription_id=rec_sub_id,
                ),
                rec_tenant_id,
            )
        return None, rec_tenant_id


async def retrieve_invoice_with_optional_tenant(
    stripe_invoice_id: str,
    tenant_hint: Any | None = None,
) -> Any:
    """Retrieve a Stripe invoice using tenant-owned key when ``tenant_hint`` is known (P1-5 7.3)."""
    from src.app.clients.billing.stripe import get_payment_gateway

    if tenant_hint is not None:
        # P2 (R1-45): Resolve tenant Stripe API key inside a short bypass_rls
        # session, release the pooled DB connection, then perform Stripe HTTP I/O.
        async with _pkg.job_bypass_context("Webhook tenant Stripe key lookup") as key_db:
            api_key = await get_payment_gateway(key_db).get_api_key(tenant_hint)
        return await get_payment_gateway(api_key=api_key).retrieve_invoice(stripe_invoice_id)
    return await get_payment_gateway().retrieve_invoice(stripe_invoice_id)


__all__ = [
    "SubscriptionRef",
    "find_refund_owner_by_billing_record",
    "find_subscription_by_stripe_id",
    "lock_subscription_by_id",
    "retrieve_invoice_with_optional_tenant",
]
