# billing

## Overview
Component package containing __init__.py, checkout_service.py, crud.py, exceptions.py, lifecycle.py, models.py, router.py, schemas.py, service.py, subscription_service.py, tenant_scope.py. Child subdirectories: routers, webhook.

## Interface
- __init__.py:__getattr__
- checkout_service.py:CheckoutService
- checkout_service.py:get_checkout_service
- crud.py:CRUDStripeSettingsClass
- exceptions.py:PaymentRequiredError
- exceptions.py:SubscriptionRequiredError
- exceptions.py:WebhookVerificationError
- exceptions.py:WebhookNotConfiguredError
- lifecycle.py:SubscriptionStatus
- lifecycle.py:SubscriptionLifecycleError
- lifecycle.py:is_valid_transition
- lifecycle.py:validate_transition
- lifecycle.py:map_stripe_status
- lifecycle.py:can_cancel
- lifecycle.py:is_access_granted
- lifecycle.py:get_terminal_states
- lifecycle.py:get_active_states
- lifecycle.py:extract_period_timestamps
- models.py:StripeSettings
- models.py:SubscriptionPlan
- models.py:Product
- models.py:Pricing
- models.py:UserSubscription
- models.py:BillingRecord
- models.py:WebhookEvent
- router.py:stripe_webhook
- router.py:get_stripe_settings
- router.py:update_stripe_settings
- router.py:create_subscription_plan
- router.py:list_subscription_plans
- router.py:get_subscription_plan
- router.py:update_subscription_plan
- router.py:delete_subscription_plan
- router.py:create_product
- router.py:list_products
- router.py:get_product
- router.py:update_product
- router.py:add_product_pricing
- router.py:get_my_subscriptions
- router.py:cancel_subscription
- [routers](./routers/README.md)
- [webhook](./webhook/README.md)

## Invariants
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- checkout_service.py: raise ValueError("Pass either gateway or gateway_factory, not both.")
- checkout_service.py: raise ValidationError(f"Plan {data.plan_id} is not available for checkout")
- checkout_service.py: raise ValidationError(f"Plan does not have a {data.billing_interval} price configured")
- checkout_service.py: raise StripeError("Stripe did not return a checkout URL", status_code=500)
- checkout_service.py: raise StripeError(f"Failed to initialize checkout session: {str(e)}") from e
- checkout_service.py: raise ValidationError("Invalid return_url form: Must be relative or match allowed origins.")
- checkout_service.py: raise StripeError(
- checkout_service.py: raise ValidationError("No Stripe customer ID found for this tenant")
- checkout_service.py: raise StripeError("Failed to initialize customer portal.", status_code=400) from e
- lifecycle.py:VALID_TRANSITIONS
- lifecycle.py:STRIPE_STATUS_MAP
- lifecycle.py: raise SubscriptionLifecycleError(current_status, target_status)
- router.py: raise ModelNotFoundError("StripeSettings", "current tenant")
- schemas.py: raise ValueError("FRONTEND_URL must be configured to validate checkout URLs")
- schemas.py: raise ValueError(f"{field_name} must match frontend domain")
- service.py: raise ModelNotFoundError("Product", product_id)
- service.py: raise ModelNotFoundError("Pricing", pricing_id)
- subscription_service.py: raise ModelNotFoundError("SubscriptionPlan", plan_id)

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- checkout_service.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- checkout_service.py: uses .commit( - commits database transactions

## Verification
- Run: `uv run pytest`
