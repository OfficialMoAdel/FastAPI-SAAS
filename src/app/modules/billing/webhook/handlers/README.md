# handlers

## Overview
Component package containing __init__.py, checkout.py, invoices.py, refunds.py, subscriptions.py.

## Interface
- checkout.py:handle_checkout_session_completed
- invoices.py:handle_invoice_payment_succeeded
- invoices.py:handle_invoice_payment_failed
- refunds.py:handle_charge_refunded
- subscriptions.py:handle_subscription_updated
- subscriptions.py:handle_subscription_deleted

## Invariants
- refunds.py: raise ValueError(f"Failed to retrieve invoice {stripe_invoice_id} from Stripe") from e
- subscriptions.py: raise ValueError(f"Missing critical timestamps in Stripe subscription {stripe_subscription_id}")

## Side Effects
- checkout.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- checkout.py: uses .commit( - commits database transactions

## Verification
- Run: `uv run pytest`
