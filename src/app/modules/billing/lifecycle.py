"""Subscription lifecycle state management.

T113: Subscription lifecycle state transitions for billing module.

Defines valid subscription states and transitions to ensure
consistent state management across the application.
"""

from collections.abc import Mapping
from enum import StrEnum
from typing import Any


class SubscriptionStatus(StrEnum):
    """Valid subscription statuses.

    Maps to UserSubscription.status field values.
    """

    ACTIVE = "active"
    TRIALING = "trialing"
    PAST_DUE = "past_due"
    CANCELED = "canceled"
    EXPIRED = "expired"


# Valid state transitions mapping
# Key: current state
# Value: set of valid next states
VALID_TRANSITIONS: dict[SubscriptionStatus, set[SubscriptionStatus]] = {
    SubscriptionStatus.TRIALING: {
        SubscriptionStatus.ACTIVE,  # Trial converted to paid
        SubscriptionStatus.CANCELED,  # Trial canceled
        SubscriptionStatus.EXPIRED,  # Trial expired without conversion
    },
    SubscriptionStatus.ACTIVE: {
        SubscriptionStatus.PAST_DUE,  # Payment failed
        SubscriptionStatus.CANCELED,  # User/system canceled
        SubscriptionStatus.EXPIRED,  # Subscription period ended
    },
    SubscriptionStatus.PAST_DUE: {
        SubscriptionStatus.ACTIVE,  # Payment recovered
        SubscriptionStatus.CANCELED,  # Max retries exceeded or user canceled
        SubscriptionStatus.EXPIRED,  # Grace period ended
    },
    SubscriptionStatus.CANCELED: {
        # Canceled is typically a terminal state
        # Reactivation requires new subscription
        SubscriptionStatus.EXPIRED,  # Final cleanup
    },
    # Expired is terminal - no valid transitions
    # User must create new subscription
    SubscriptionStatus.EXPIRED: set(),
}


# Stripe status to internal status mapping
# Used by webhook handlers
STRIPE_STATUS_MAP: dict[str, SubscriptionStatus] = {
    "active": SubscriptionStatus.ACTIVE,
    "trialing": SubscriptionStatus.TRIALING,
    "past_due": SubscriptionStatus.PAST_DUE,
    "canceled": SubscriptionStatus.CANCELED,
    "unpaid": SubscriptionStatus.PAST_DUE,
    "incomplete": SubscriptionStatus.PAST_DUE,
    "incomplete_expired": SubscriptionStatus.EXPIRED,
}


class SubscriptionLifecycleError(Exception):
    """Raised when an invalid state transition is attempted."""

    def __init__(self, current_status: str, target_status: str):
        self.current_status = current_status
        self.target_status = target_status
        super().__init__(f"Invalid subscription state transition: {current_status} -> {target_status}")


def is_valid_transition(current_status: str, target_status: str) -> bool:
    """Check if a state transition is valid.

    Args:
        current_status: Current subscription status
        target_status: Target subscription status

    Returns:
        True if transition is valid, False otherwise
    """
    try:
        current = SubscriptionStatus(current_status)
        target = SubscriptionStatus(target_status)
    except ValueError:
        # Invalid status values
        return False

    # Same state is always valid (no-op)
    if current == target:
        return True

    valid_next_states = VALID_TRANSITIONS.get(current, set())
    return target in valid_next_states


def validate_transition(current_status: str, target_status: str) -> None:
    """Validate a state transition, raising error if invalid.

    Args:
        current_status: Current subscription status
        target_status: Target subscription status

    Raises:
        SubscriptionLifecycleError: If transition is not valid
    """
    if not is_valid_transition(current_status, target_status):
        raise SubscriptionLifecycleError(current_status, target_status)


def map_stripe_status(stripe_status: str) -> str:
    """Map Stripe subscription status to internal status.

    Args:
        stripe_status: Stripe subscription status string

    Returns:
        Internal subscription status string
    """
    mapped = STRIPE_STATUS_MAP.get(stripe_status)
    if mapped:
        return mapped.value
    # BUG FIX: Unknown Stripe statuses should not silently default to ACTIVE.
    # Log a warning and treat unknown status as PAST_DUE (safe, conservative default)
    import structlog as _slog

    _slog.get_logger(__name__).warning(
        "Unknown Stripe status encountered, treating as past_due",
        stripe_status=stripe_status,
    )
    return SubscriptionStatus.PAST_DUE.value


def can_cancel(status: str) -> bool:
    """Check if a subscription can be canceled.

    Args:
        status: Current subscription status

    Returns:
        True if subscription can be canceled
    """
    cancelable_states = {
        SubscriptionStatus.ACTIVE.value,
        SubscriptionStatus.TRIALING.value,
        SubscriptionStatus.PAST_DUE.value,
    }
    return status in cancelable_states


def is_access_granted(status: str, cancel_at_period_end: bool = False) -> bool:
    """Check if subscription grants access to features.

    Args:
        status: Subscription status
        cancel_at_period_end: Whether subscription is set to cancel at period end

    Returns:
        True if user should have access
    """
    # Active and trialing always have access
    if status in {SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIALING.value}:
        return True

    # Past due may have grace period access (configurable)
    if status == SubscriptionStatus.PAST_DUE.value:
        return True  # Grace period - could be configurable

    return False


def get_terminal_states() -> set[str]:
    """Get set of terminal subscription states.

    Terminal states require new subscription to resume service.

    Returns:
        Set of terminal status values
    """
    return {
        SubscriptionStatus.CANCELED.value,
        SubscriptionStatus.EXPIRED.value,
    }


def get_active_states() -> set[str]:
    """Get set of active subscription states.

    Active states grant access to features.

    Returns:
        Set of active status values
    """
    return {
        SubscriptionStatus.ACTIVE.value,
        SubscriptionStatus.TRIALING.value,
    }


def extract_period_timestamps(subscription: Mapping[str, Any]) -> tuple[int | None, int | None]:
    """Extract (current_period_start, current_period_end) from a Stripe subscription payload.

    P1-4 FIX: Stripe API version 2025-03-31.basil (and later, incl. the pinned
    2025-12-15.clover) moved ``current_period_start``/``current_period_end``
    from the Subscription object to its first SubscriptionItem. Reading the
    top-level fields only returns ``None`` under the pinned SDK, which made
    every ``checkout.session.completed`` handler fail. Read from
    ``items.data[0]`` first, falling back to the top-level fields for older
    API versions.

    Args:
        subscription: Stripe Subscription payload (dict-like, e.g. from
            ``retrieve_subscription`` or a webhook event object).

    Returns:
        Tuple of (period_start, period_end) unix timestamps; either may be
        ``None`` when absent in both locations.
    """
    period_start = subscription.get("current_period_start")
    period_end = subscription.get("current_period_end")

    if period_start is None or period_end is None:
        items = subscription.get("items")
        if isinstance(items, Mapping):
            data = items.get("data")
            if isinstance(data, list) and data:
                first_item = data[0]
                if isinstance(first_item, Mapping):
                    period_start = period_start if period_start is not None else first_item.get("current_period_start")
                    period_end = period_end if period_end is not None else first_item.get("current_period_end")

    return period_start, period_end


def _extract_id(value: Any) -> str | None:
    """Return a non-empty string id from either a raw string or an expanded Stripe object mapping."""
    if isinstance(value, str) and value:
        return value
    if isinstance(value, Mapping):
        nested = value.get("id")
        if isinstance(nested, str) and nested:
            return nested
    return None


def extract_invoice_subscription_id(invoice: Mapping[str, Any]) -> str | None:
    """Extract the Stripe subscription id across legacy and 2025-03-31.basil+ / 2026-11-18.endive payloads.

    P0-C1 (7.1): Stripe removed top-level ``invoice.subscription`` in
    ``2025-03-31.basil`` (including the installed ``stripe 17.1.0`` /
    ``2026-11-18.endive`` SDK) and moved it under
    ``invoice.parent.subscription_details.subscription`` (and on line items at
    ``lines.data[*].parent.subscription_item_details.subscription``).

    Resolution order:
    1. Top-level ``invoice["subscription"]`` (legacy API versions / existing fixtures).
    2. ``invoice["parent"]["subscription_details"]["subscription"]``.
    3. ``invoice["lines"]["data"][*]["parent"]["subscription_item_details"]["subscription"]``
       (falling back to legacy ``line["subscription"]``).
    """
    direct = _extract_id(invoice.get("subscription"))
    if direct:
        return direct

    parent = invoice.get("parent")
    if isinstance(parent, Mapping):
        sub_details = parent.get("subscription_details")
        if isinstance(sub_details, Mapping):
            nested = _extract_id(sub_details.get("subscription"))
            if nested:
                return nested

    lines = invoice.get("lines")
    if isinstance(lines, Mapping):
        data = lines.get("data")
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, Mapping):
                    continue
                item_parent = item.get("parent")
                if isinstance(item_parent, Mapping):
                    sub_item_details = item_parent.get("subscription_item_details")
                    if isinstance(sub_item_details, Mapping):
                        nested = _extract_id(sub_item_details.get("subscription"))
                        if nested:
                            return nested
                legacy_line_sub = _extract_id(item.get("subscription"))
                if legacy_line_sub:
                    return legacy_line_sub

    return None


def extract_invoice_payment_intent_id(invoice: Mapping[str, Any]) -> str | None:
    """Extract the Stripe payment_intent id across legacy and 2025-03-31.basil+ / 2026-11-18.endive payloads.

    P0-C1 (7.1): Stripe also removed top-level ``invoice.payment_intent`` in
    ``2025-03-31.basil``+ (``stripe 17.1.0`` replaces it with
    ``invoice.payments.data[*].payment.payment_intent``).

    Resolution order:
    1. Top-level ``invoice["payment_intent"]`` (legacy API versions / fixtures).
    2. ``invoice["payments"]["data"][*]["payment"]["payment_intent"]``, preferring
       a ``paid`` or ``is_default`` payment entry when multiple payments exist.
    """
    direct = _extract_id(invoice.get("payment_intent"))
    if direct:
        return direct

    payments = invoice.get("payments")
    if isinstance(payments, Mapping):
        data = payments.get("data")
        if isinstance(data, list):
            fallback_pi: str | None = None
            for entry in data:
                if not isinstance(entry, Mapping):
                    continue
                payment = entry.get("payment")
                if not isinstance(payment, Mapping):
                    continue
                pi_id = _extract_id(payment.get("payment_intent"))
                if not pi_id:
                    continue
                if entry.get("status") == "paid" or entry.get("is_default") is True:
                    return pi_id
                if fallback_pi is None:
                    fallback_pi = pi_id
            if fallback_pi:
                return fallback_pi

    return None
