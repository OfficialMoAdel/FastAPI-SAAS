# billing

## Overview
Component package containing __init__.py, stripe.py.

## Interface
- stripe.py:invalidate_stripe_api_key_cache
- stripe.py:PaymentGateway
- stripe.py:StripeGateway
- stripe.py:get_payment_gateway

## Invariants
- stripe.py:_TRANSIENT_STRIPE_ERRORS
- stripe.py:_STRIPE_API_KEY_CACHE_TTL_S = 300
- stripe.py: raise StripeError("Stripe API key not configured", status_code=500)
- stripe.py: raise StripeError(f"Failed to initialize checkout session: {str(e)}") from e
- stripe.py: raise StripeError("Failed to initialize customer portal.", status_code=400) from e
- stripe.py: raise StripeError(f"Failed to modify subscription in Stripe: {str(e)}") from e
- stripe.py: raise StripeError(f"Failed to retrieve subscription from Stripe: {str(e)}") from e
- stripe.py: raise StripeError(f"Failed to retrieve invoice from Stripe: {str(e)}") from e

## Side Effects
- stripe.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- stripe.py: imports stripe - Stripe API calls

## Verification
- Run: `uv run pytest`
