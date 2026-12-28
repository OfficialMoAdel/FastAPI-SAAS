"""Refund webhook event handlers."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any, cast

from sqlalchemy import func as _func
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.app.clients.billing import StripeEvent
from src.app.core.db.scoped import ScopedResult, execute_scoped
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.modules.billing import webhook as _pkg
from src.app.modules.billing.lifecycle import extract_invoice_subscription_id
from src.app.modules.billing.models import LEGACY_DELTA_RESIDUAL_MARKER, BillingRecord
from src.app.modules.billing.schemas import (
    BillingRecordCreateInternal,
)
from src.app.modules.billing.webhook.locks import (
    find_refund_owner_by_billing_record,
    find_subscription_by_stripe_id,
    retrieve_invoice_with_optional_tenant,
)
from src.app.shared.exceptions import StripeError


async def handle_charge_refunded(event: StripeEvent) -> None:
    """Handle charge.refunded event.

    Creates a billing record with refunded status.
    T077: charge.refunded webhook handler

    Invariant (P0-2): refund rows never carry stripe_invoice_id — the
    succeeded/failed row owns the per-invoice unique slot
    (uq_billing_records_stripe_invoice). Refunds link via
    stripe_payment_intent_id / stripe_refund_id.
    """
    charge = event["data"]["object"]
    _pkg.logger.info("Processing charge.refunded:", val=charge["id"])

    # Get the invoice if available
    stripe_invoice_id = charge.get("invoice")
    stripe_payment_intent_id = charge.get("payment_intent")

    if not stripe_invoice_id and not stripe_payment_intent_id:
        _pkg.logger.info("Charge has no invoice or payment_intent, skipping", val=charge["id"])
        return

    # P1-5 (7.3): Resolve tenant/subscription locally via billing_records first
    # (routed through webhook.locks per P2-#12) so tenant-owned Stripe accounts
    # do not fail on a platform-key invoice lookup.
    subscription_ref, tenant_hint = await find_refund_owner_by_billing_record(
        stripe_invoice_id,
        stripe_payment_intent_id,
    )
    if tenant_hint is None:
        raw_meta = charge.get("metadata")
        if isinstance(raw_meta, dict) and raw_meta.get("tenant_id"):
            tenant_hint = raw_meta["tenant_id"]

    if subscription_ref is None:
        stripe_subscription_id = None
        if stripe_invoice_id:
            try:
                invoice = await retrieve_invoice_with_optional_tenant(
                    stripe_invoice_id,
                    tenant_hint=tenant_hint,
                )
                stripe_subscription_id = extract_invoice_subscription_id(cast(dict[str, Any], invoice))
            except StripeError as e:
                _pkg.logger.error("Error retrieving invoice", error=e)
                raise ValueError(f"Failed to retrieve invoice {stripe_invoice_id} from Stripe") from e

        if not stripe_subscription_id:
            _pkg.logger.warning("Could not determine subscription for charge", val=charge["id"])
            return

        # P2-#12: the lock dance lives in webhook.locks (refunds has no Phase-2
        # re-lock by design — it never mutates the subscription row).
        subscription_ref = await find_subscription_by_stripe_id(stripe_subscription_id)

    tenant_id = subscription_ref.tenant_id
    user_id = subscription_ref.user_id
    subscription_id = subscription_ref.subscription_id

    async with _pkg.job_tenant_context(tenant_id) as db:
        raw_refunds = charge.get("refunds", {}).get("data", [])

        if not raw_refunds:
            # B9 FIX: charge.amount_refunded is CUMULATIVE across all refunds
            # of the charge. Record only the delta vs refund amounts already persisted.
            if stripe_payment_intent_id is None and stripe_invoice_id is None:
                _pkg.logger.warning("Refund event lacks scoping identifiers, skipping", val=charge["id"])
                return

            scope_filters = [BillingRecord.status == "refunded"]
            if stripe_payment_intent_id is not None:
                scope_filters.append(BillingRecord.stripe_payment_intent_id == stripe_payment_intent_id)
            else:
                # No payment_intent: fall back to subscription scope. Refund
                # rows no longer carry stripe_invoice_id (see below), so an
                # invoice-scoped sum would miss them. Subscription scope can
                # over-count when sibling charges were refunded — that errs
                # toward skipping (safe direction), never toward a 500.
                scope_filters.append(BillingRecord.user_subscription_id == subscription_id)

            # P1.1.5: Route refund delta aggregation through execute_scoped()
            # so tenant scoping and db_circuit_guard apply consistently.
            recorded_result = await execute_scoped(
                select(_func.coalesce(_func.sum(BillingRecord.amount_cents), 0)).where(*scope_filters),
                db=db,
                model=BillingRecord,
                scope=ExplicitTenant(tenant_id=tenant_id, reason="billing:refund_delta_sum"),
            )
            # Stored refund amounts are negative.
            already_refunded_cents = -int(recorded_result.scalar_one() or 0)

            refund_amount = int(charge.get("amount_refunded", 0) or 0) - already_refunded_cents
            if refund_amount <= 0:
                _pkg.logger.info(
                    "Refund delta non-positive, skipping duplicate insert",
                    val=charge["id"],
                    cumulative=int(charge.get("amount_refunded", 0) or 0),
                    already_recorded=already_refunded_cents,
                )
                return

            billing_record = BillingRecordCreateInternal(
                tenant_id=tenant_id,
                user_id=user_id,
                user_subscription_id=subscription_id,
                stripe_payment_intent_id=stripe_payment_intent_id,
                # P0-2: refund rows must NOT carry stripe_invoice_id.
                # uq_billing_records_stripe_invoice allows exactly one row per
                # invoice (the succeeded/failed row owns it); writing it here
                # raised IntegrityError -> 500 -> Stripe retry storm. The
                # invoice stays recoverable via payment_intent + charge id
                # in the description.
                stripe_invoice_id=None,
                amount_cents=-refund_amount,
                currency=charge["currency"],
                status="refunded",
                description=f"Refund processed for charge {charge['id']}",
            )
            try:
                await _pkg.crud_billing_records.create(db=db, object=billing_record)
            except IntegrityError:
                # Concurrent redelivery already inserted the delta row.
                # Roll back and skip instead of 500ing the webhook.
                await db.rollback()
                _pkg.logger.info(
                    "Refund delta row already exists (race), skipping duplicate insert",
                    val=charge["id"],
                )
                return
        else:
            # P1-5 (7.3): Only record refunds that actually succeeded — never
            # persist failed, canceled, or pending refunds as financial credits.
            refunds = [r for r in raw_refunds if isinstance(r, dict) and r.get("status") == "succeeded"]
            if not refunds:
                _pkg.logger.info(
                    "No succeeded refunds in charge.refunded payload, skipping",
                    val=charge["id"],
                    raw_count=len(raw_refunds),
                )
                return

            # P1-11: bulk dedup — one SELECT ... WHERE stripe_refund_id IN
            # (...) replaces N per-refund exists() round-trips, and a single
            # add_all + flush replaces N INSERT round-trips. Set membership
            # over the same id list in the same txn is equivalent to per-id
            # exists(); same rows, same commit boundary.
            refund_ids = [refund["id"] for refund in refunds]
            existing_result = await execute_scoped(
                select(BillingRecord.stripe_refund_id).where(
                    BillingRecord.stripe_refund_id.in_(refund_ids),
                ),
                db=db,
                model=BillingRecord,
                scope=ExplicitTenant(
                    tenant_id=tenant_id, reason="legacy-criterion:BillingRecord"
                ),
            )
            already_recorded = set(existing_result.scalars().all())

            new_rows = [
                BillingRecord(
                    **BillingRecordCreateInternal(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        user_subscription_id=subscription_id,
                        stripe_payment_intent_id=stripe_payment_intent_id,
                        # P0-2: see above — the succeeded/failed row owns the
                        # invoice id; refund rows link via payment_intent +
                        # stripe_refund_id (which has its own unique index).
                        stripe_invoice_id=None,
                        stripe_refund_id=refund["id"],
                        amount_cents=-refund["amount"],
                        currency=charge["currency"],
                        status="refunded",
                        description=f"Refund {refund['id']} processed for charge {charge['id']}",
                    ).model_dump()
                )
                for refund in refunds
                if refund["id"] not in already_recorded
            ]
            if new_rows:
                db.add_all(new_rows)
                try:
                    await db.flush()
                except IntegrityError:
                    # Concurrent redelivery inside the stripe_refund_id dedup
                    # window inserted some of these rows between our IN query
                    # and the flush. Roll back and fall back to the per-row
                    # exists()+create path, which skips row-by-row.
                    await db.rollback()
                    _pkg.logger.info(
                        "Bulk refund insert raced redelivery, falling back to per-row dedup",
                        val=charge["id"],
                    )
                    for refund in refunds:
                        refund_id = refund["id"]
                        if await _pkg.crud_billing_records.exists(
                            db=db,
                            stripe_refund_id=refund_id,
                        ):
                            continue
                        billing_record = BillingRecordCreateInternal(
                            tenant_id=tenant_id,
                            user_id=user_id,
                            user_subscription_id=subscription_id,
                            stripe_payment_intent_id=stripe_payment_intent_id,
                            stripe_invoice_id=None,
                            stripe_refund_id=refund_id,
                            amount_cents=-refund["amount"],
                            currency=charge["currency"],
                            status="refunded",
                            description=f"Refund {refund_id} processed for charge {charge['id']}",
                        )
                        try:
                            await _pkg.crud_billing_records.create(db=db, object=billing_record)
                        except IntegrityError:
                            await db.rollback()
                            _pkg.logger.info(
                                "Refund row already exists (race), skipping duplicate insert",
                                val=refund_id,
                            )
                            continue

        await db.commit()

    _pkg.logger.info("Created refunded billing record(s) for charge", val=charge["id"])


_REFUND_OWNER_RETRY_MAX_AGE_SECONDS = 1800
_LEGACY_DELTA_RESIDUAL_MARKER = LEGACY_DELTA_RESIDUAL_MARKER


def _is_residual_delta_row(row: BillingRecord) -> bool:
    """Return True if an unattributed delta row was partially consumed by an earlier refund.

    Checks the dedicated ``is_partial_delta`` column first, falling back to the legacy
    description suffix only to preserve reconciliation for pre-existing rows.
    """
    return bool(getattr(row, "is_partial_delta", False)) or (
        isinstance(row.description, str) and _LEGACY_DELTA_RESIDUAL_MARKER in row.description
    )


def _mark_residual_delta_row(row: BillingRecord) -> None:
    """Mark an unattributed delta row as a partially consumed residual fragment."""
    row.is_partial_delta = True
    if isinstance(row.description, str) and _LEGACY_DELTA_RESIDUAL_MARKER in row.description:
        row.description = row.description.replace(_LEGACY_DELTA_RESIDUAL_MARKER, "")


def _get_event_created(event: StripeEvent) -> float | None:
    """Read numeric ``created`` timestamp from a dict-like StripeEvent or stripe.Event object."""
    raw: Any = event.get("created") if isinstance(event, Mapping) else getattr(event, "created", None)
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return float(raw)
    return None


def _is_refund_owner_retry_expired(event: StripeEvent) -> bool:
    """Return True when a Stripe refund event is older than the transient out-of-order retry window.

    Uses only the Stripe event's own ``created`` timestamp — never ``refund.created`` —
    because slow async refund rails (SEPA/ACH) routinely settle hours or days after
    the refund object was originally created.
    """
    created_ts = _get_event_created(event)
    if created_ts is None:
        return False
    return (time.time() - created_ts) > _REFUND_OWNER_RETRY_MAX_AGE_SECONDS


def _extract_delta_refund_rows(result: ScopedResult) -> list[BillingRecord]:
    """Extract negative-amount unattributed delta BillingRecord rows from a ScopedResult."""
    raw_rows = result.scalars().all()
    return [
        row
        for row in raw_rows
        if isinstance(row, BillingRecord)
        and isinstance(row.amount_cents, int)
        and not isinstance(row.amount_cents, bool)
        and row.amount_cents < 0
    ]


async def handle_refund_updated(event: StripeEvent) -> None:
    """Handle ``refund.updated`` events for async/off-card refund rails (P1 R1-46).

    ``charge.refunded`` filters out ``pending`` refunds so unsettled refunds are
    never booked as financial credits. When an async refund later transitions to
    ``succeeded``, Stripe delivers ``refund.updated``; this handler idempotently
    records the refund row keyed on ``stripe_refund_id``.
    """
    refund = event["data"]["object"]
    refund_id = refund.get("id")
    status = refund.get("status")
    # Wave 2 P2-8 (R1-43): Fail closed when refund_id is missing/empty; NULLs
    # never collide on a unique index, so an unkeyed insert would duplicate on
    # every Stripe redelivery.
    if not isinstance(refund_id, str) or not refund_id.strip():
        _pkg.logger.warning("refund.updated missing refund id, cannot dedup, skipping")
        return
    if status != "succeeded":
        _pkg.logger.info(
            "Skipping non-succeeded refund.updated event",
            val=refund_id,
            status=status,
        )
        return

    stripe_payment_intent_id = refund.get("payment_intent")
    charge_id = refund.get("charge")
    if not stripe_payment_intent_id:
        _pkg.logger.warning(
            "refund.updated missing payment_intent, cannot attribute billing record",
            val=refund_id,
            charge=charge_id,
        )
        return

    raw_currency = refund.get("currency")
    if not isinstance(raw_currency, str) or not raw_currency.strip():
        # Wave 2 P2-8 (R1-10): Never silently default a financial record to "usd".
        _pkg.logger.warning(
            "refund.updated missing currency, refusing to guess currency",
            val=refund_id,
            payment_intent=stripe_payment_intent_id,
        )
        return
    currency = raw_currency.strip().lower()

    subscription_ref, _tenant_hint = await find_refund_owner_by_billing_record(
        None,
        stripe_payment_intent_id,
    )
    if subscription_ref is None:
        # Wave 2 P2-8 (R1-44) + P1-9: Raise for Stripe retry only while the event is
        # within the transient out-of-order window; once aged past the window, stop
        # retrying permanently unresolvable charges so Stripe never disables the endpoint.
        if _is_refund_owner_retry_expired(event):
            _pkg.logger.error(
                "refund.updated owner permanently unresolvable after retry window; dropping",
                val=refund_id,
                payment_intent=stripe_payment_intent_id,
                event_created=_get_event_created(event),
                refund_created=refund.get("created"),
            )
            return
        _pkg.logger.warning(
            "Could not resolve billing owner for refund.updated; raising for retry",
            val=refund_id,
            payment_intent=stripe_payment_intent_id,
        )
        raise ValueError(
            f"Could not resolve billing owner for refund {refund_id} (payment_intent={stripe_payment_intent_id})"
        )

    tenant_id = subscription_ref.tenant_id
    user_id = subscription_ref.user_id
    subscription_id = subscription_ref.subscription_id

    async with _pkg.job_tenant_context(tenant_id) as db:
        if await _pkg.crud_billing_records.exists(db=db, stripe_refund_id=refund_id):
            _pkg.logger.info("Refund already recorded, skipping duplicate refund.updated", val=refund_id)
            return

        amount = int(refund.get("amount", 0) or 0)
        if amount <= 0:
            _pkg.logger.info("refund.updated has non-positive amount, skipping", val=refund_id, amount=amount)
            return

        # Reconcile against unattributed delta-booked refund rows (stripe_refund_id IS NULL)
        # created by handle_charge_refunded when refunds.data was omitted. Consuming or
        # attributing delta rows under FOR UPDATE guarantees exact ledger totals across
        # exact matches (delta == amount) and multi-refund charges (delta > amount)
        # without letting a second refund reuse the same delta row.
        # Because a single Stripe refund settles atomically (never partially),
        # 0 < delta < amount indicates the delta row belongs to an earlier distinct
        # refund on the same payment_intent — leave it untouched and insert a new row.
        delta_rows_res = await execute_scoped(
            select(BillingRecord)
            .where(
                BillingRecord.stripe_payment_intent_id == stripe_payment_intent_id,
                BillingRecord.status == "refunded",
                BillingRecord.stripe_refund_id.is_(None),
            )
            .order_by(BillingRecord.id.asc())
            .with_for_update(),
            db=db,
            model=BillingRecord,
            scope=ExplicitTenant(tenant_id=tenant_id, reason="billing:refund_updated_delta_check"),
        )
        delta_rows = _extract_delta_refund_rows(delta_rows_res)
        delta_booked_cents = sum(-row.amount_cents for row in delta_rows)
        refund_description = f"Refund {refund_id} processed for charge {charge_id or stripe_payment_intent_id}"

        if delta_rows and delta_booked_cents == amount:
            # Exact match: attribute the primary unattributed delta row to refund_id
            # and consolidate any extra unattributed delta rows into it (net delta = 0).
            primary_row = delta_rows[0]
            primary_row.stripe_refund_id = refund_id
            primary_row.amount_cents = -amount
            primary_row.currency = currency
            primary_row.description = refund_description
            primary_row.is_partial_delta = False
            for extra_row in delta_rows[1:]:
                await db.delete(extra_row)
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                _pkg.logger.info("Refund row already exists (race), skipping duplicate refund.updated", val=refund_id)
                return
            _pkg.logger.info(
                "Reconciled refund.updated against exact-match delta-booked refund row(s)",
                val=refund_id,
                amount=amount,
                delta_booked_cents=delta_booked_cents,
            )
            return

        if delta_rows and delta_booked_cents > amount:
            # Cumulative unattributed delta covers this refund plus additional refund(s)
            # on the same charge. Drain already-fragmented residual rows first so fresh
            # unreduced delta rows are preserved whenever possible, then reduce by
            # `amount` and mark any partially reduced row as a residual fragment so a
            # later refund larger than the leftover fragment consumes it instead of
            # over-crediting the ledger.
            ordered_deltas = sorted(delta_rows, key=lambda r: (0 if _is_residual_delta_row(r) else 1, r.id))
            to_consume = amount
            for row in ordered_deltas:
                if to_consume <= 0:
                    break
                row_credit = -row.amount_cents
                if row_credit <= to_consume:
                    to_consume -= row_credit
                    await db.delete(row)
                else:
                    row.amount_cents = -(row_credit - to_consume)
                    _mark_residual_delta_row(row)
                    to_consume = 0
        elif delta_rows and 0 < delta_booked_cents < amount:
            # Fresh unreduced delta rows smaller than `amount` belong to an earlier
            # distinct refund on the same payment_intent (leave untouched). Residual
            # fragments left behind by prior `delta > amount` reductions, however,
            # represent leftover coverage from an already-partially-consumed cumulative
            # delta — consume them here so the ledger converges to the exact refund total.
            residual_rows = [row for row in delta_rows if _is_residual_delta_row(row)]
            if residual_rows:
                deleted_residual_ids = [row.id for row in residual_rows]
                deleted_residual_cents = sum(-row.amount_cents for row in residual_rows)
                for row in residual_rows:
                    await db.delete(row)
                _pkg.logger.warning(
                    "Consumed residual refund delta row(s) during refund.updated reconciliation",
                    val=refund_id,
                    payment_intent=stripe_payment_intent_id,
                    refund_amount_cents=amount,
                    deleted_residual_ids=deleted_residual_ids,
                    deleted_residual_cents=deleted_residual_cents,
                )

        billing_record = BillingRecordCreateInternal(
            tenant_id=tenant_id,
            user_id=user_id,
            user_subscription_id=subscription_id,
            stripe_payment_intent_id=stripe_payment_intent_id,
            stripe_invoice_id=None,
            stripe_refund_id=refund_id,
            amount_cents=-amount,
            currency=currency,
            status="refunded",
            description=refund_description,
        )
        try:
            await _pkg.crud_billing_records.create(db=db, object=billing_record)
        except IntegrityError:
            await db.rollback()
            _pkg.logger.info("Refund row already exists (race), skipping duplicate refund.updated", val=refund_id)
            return
        await db.commit()

    _pkg.logger.info("Created refunded billing record from refund.updated", val=refund_id)


__all__ = ["handle_charge_refunded", "handle_refund_updated"]
