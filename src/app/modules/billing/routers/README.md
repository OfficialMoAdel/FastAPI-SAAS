# routers

## Overview
Component package containing __init__.py, checkouts.py, invoices.py, prices.py, products.py.

## Interface
- checkouts.py:create_checkout
- checkouts.py:get_current_subscription
- checkouts.py:cancel_current_subscription
- checkouts.py:create_checkout [router.post('', response_model=CheckoutSessionSchema)]
- checkouts.py:get_current_subscription [router.get('/current', response_model=UserSubscriptionRead | None)]
- checkouts.py:cancel_current_subscription [router.post('/cancel', response_model=UserSubscriptionRead)]
- invoices.py:list_invoices
- invoices.py:get_invoice
- invoices.py:list_invoices [router.get('', response_model=BillingRecordList)]
- invoices.py:get_invoice [router.get('/{invoice_id}', response_model=BillingRecordRead)]
- prices.py:create_price
- prices.py:list_prices
- prices.py:get_price
- prices.py:update_price
- prices.py:delete_price
- prices.py:create_price [router.post('', response_model=PricingRead, status_code=status.HTTP_201_CREATED,]
- prices.py:list_prices [router.get('', response_model=PricingList)]
- prices.py:get_price [router.get('/{price_id}', response_model=PricingRead)]
- prices.py:update_price [router.patch('/{price_id}', response_model=PricingRead, dependencies=[Depends(re]
- prices.py:delete_price [router.delete('/{price_id}', response_model=MessageWithIdResponse, dependencies=]
- products.py:create_product
- products.py:list_products
- products.py:get_product
- products.py:update_product
- products.py:delete_product
- products.py:add_product_pricing
- products.py:create_product [router.post('', response_model=ProductRead, status_code=status.HTTP_201_CREATED,]
- products.py:list_products [router.get('', response_model=ProductList)]
- products.py:get_product [router.get('/{product_id:int}', response_model=ProductRead)]
- products.py:update_product [router.patch('/{product_id:int}', response_model=ProductRead, dependencies=[Depe]
- products.py:delete_product [router.delete('/{product_id:int}', dependencies=[Depends(requires_permission(Per]
- products.py:add_product_pricing [router.post('/{product_id:int}/pricing', response_model=PricingRead, status_code]

## Invariants
- checkouts.py: raise ModelNotFoundError("UserSubscription", message="No active subscription found")
- checkouts.py: raise ForbiddenError("Not authorized to cancel this subscription")
- invoices.py: raise ModelNotFoundError("Billing record", invoice_id, message="Invoice not found")
- invoices.py: raise ForbiddenError("Access denied to this invoice")

## Side Effects
- checkouts.py: imports fastapi - FastAPI routing/middleware/response handling
- checkouts.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
