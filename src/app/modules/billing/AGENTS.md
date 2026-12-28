# Billing Module - Agent Guidance

## Package identity

Stripe-integrated billing service handling subscriptions, checkout sessions, payment webhooks, and billing history. Manages subscription lifecycle including trials, cancellations, and plan changes.

## Setup & run

```bash
uv run pytest tests/unit/modules/billing/ -v
uv run pytest tests/integration/modules/billing/ -v
```

## Patterns & conventions

Create checkout sessions through `CheckoutService` — there is no `BillingService`; `service.py` holds `StripeSettingsService`, `ProductService` and `PricingService`:

```python
from src.app.modules.billing.checkout_service import get_checkout_service
from src.app.modules.billing.schemas import CheckoutCreate

service = get_checkout_service(db)
session = await service.create_session(
    user_id=ctx.user_id,
    user_email=ctx.user.email,
    data=CheckoutCreate(
        plan_id=plan_id,
        billing_interval="monthly",
        success_url="http://localhost:3000/success",
        cancel_url="http://localhost:3000/cancel",
    ),
)
```

`CheckoutCreate` takes a `plan_id` plus a `billing_interval` of `"monthly"`/`"yearly"` — there is no free-form `price_id`.

Never call Stripe directly from routers. Handle webhooks with proper signature verification:

```python
from src.app.modules.billing.webhook import (
    ingest_webhook, verify_webhook_signature,
)

@router.post("/webhook")
async def webhook(request: Request):
    payload = await request.body()
    sig_header = request.headers.get("Stripe-Signature")
    return await ingest_webhook(payload, sig_header, verify_fn=verify_webhook_signature)
```

`ingest_webhook` verifies against the global platform secret first, then derives the tenant from the verified payload — never from a query param.

## HTTP Idempotency-Key contract

Opt-in `Idempotency-Key` replay protection (`src/app/api/deps/idempotency.py` + `src/app/core/idempotency/`) is wired on four mutating `POST` routes:

- `POST /api/v1/billing/plans`, `POST /api/v1/billing/products`, and `POST /api/v1/billing/products/{product_id}/pricing` (Pattern A — atomic DB): `create_plan`, `create_product`, and `add_pricing` accept `commit: bool = True` and forward it directly to `FastCRUD.create(..., commit=commit, schema_to_select=...)` so the domain insert and `idempotency_keys` completion commit atomically in TX2. All three routes inject `RequestContextDep`.
- `POST /api/v1/billing/checkout` (Pattern B — external Stripe, P1-14 compliant): accepts either the `Idempotency-Key` header or legacy `CheckoutCreate.idempotency_key` body field (`400` on mismatch; empty string `""` treated as omitted; `idempotency_key` excluded from canonical body hash), forwarding a deterministic tenant- and actor-isolated Stripe key `co_<sha256[:48]>`. Non-canonical printable legacy body-only keys (e.g. spaces, `+`, `=`, `/`, `@`) bypass HTTP replay caching while still rejecting control characters and deriving the tenant- and actor-isolated Stripe key so existing callers are not broken.
- Refund delta reconciliation: partially consumed unattributed refund delta rows track state via `BillingRecord.is_partial_delta` (never appended to the public `description` field; `BillingRecordRead` also strips any legacy `[partial-delta-residual]` suffix). The shared `LEGACY_DELTA_RESIDUAL_MARKER: Final[str]` constant lives in dependency-free `src/app/modules/billing/constants.py` (re-exported from `src/app/modules/billing/models.py` for compatibility) so `schemas.py` stays decoupled from SQLAlchemy ORM models.

## Webhook idempotency contract

`_try_acquire_event_lock` returns `(EventLockResult, lock_token)` — a three-valued result, each needing a different HTTP answer:

| Result | Meaning | Route answers |
|--------|---------|---------------|
| `ACQUIRED` | this delivery owns the event | handler runs → 200 |
| `IN_FLIGHT` | another delivery holds a live claim | 409, Stripe retries |
| `ALREADY_DONE` | the event already settled | 200, no retry |

Never collapse these into a bool. `webhook_events` carries claim state (`completed_at`, `claimed_by`, `claimed_at`), not just an id. The DB fallback is the only mutual exclusion when Redis is down — its takeover is a single conditional `UPDATE` whose `rowcount` is the election. Releases are ownership-scoped on both legs (`compare_and_delete` in Redis, `claimed_by = lock_token` in the DB).

## Stripe-subscription uniqueness invariant

One Stripe subscription maps to exactly one local `user_subscriptions` row, enforced by a partial unique index:

```
uq_user_subscriptions_stripe_sub (stripe_subscription_id) UNIQUE
    WHERE stripe_subscription_id IS NOT NULL
```

The partial predicate is load-bearing — the column is nullable, and Postgres UNIQUE semantics allow any number of NULLs. Removing the predicate would make the second NULL-bearing insert fail. The index is declared in both migration layer `04_billing.py` and `UserSubscription.__table_args__` (ORM). Keep both layers in sync — `scripts/checks/index_definition_consistency.py` compares them by name.

## Cancel subscriptions

Cancel through `UserSubscriptionService`. `lifecycle.py` has no `SubscriptionLifecycleService` — it is a module of state-machine functions (`map_stripe_status`, `is_valid_transition`, `can_cancel`, …). The mutating API is on `UserSubscriptionService`, and the ownership check lives there:

```python
from src.app.modules.billing.subscription_service import (
    get_user_subscription_service,
)

service = get_user_subscription_service(db)
result = await service.cancel_subscription_for_user(
    subscription_id, user_id=ctx.user_id, is_superuser=ctx.is_superuser
)
```

## Handle billing exceptions

Billing domain exceptions declare their own `http_status`/`response_code`/`log_message`. `core/errors.py` registers one generic handler for the whole tree:

```python
from src.app.modules.billing.exceptions import (
    PaymentRequiredError, WebhookVerificationError,
)
```

## Module structure

```
src/app/modules/billing/
├── __init__.py               # Module exports
├── router.py                 # Primary /billing endpoint controller
├── service.py                # StripeSettingsService, ProductService, PricingService
├── subscription_service.py   # UserSubscriptionService, SubscriptionPlanService, BillingRecordService
├── tenant_scope.py           # TenantScopedService: the ONE tenant-resolution seam
├── checkout_service.py       # CheckoutService (checkout session + portal URL validation)
├── lifecycle.py              # State-machine functions (map_stripe_status, is_valid_transition, can_cancel)
├── webhook/                  # Stripe webhook ingest and processing subpackage
│   ├── client.py             # Wire-level signature validation
│   ├── idempotency.py        # Redis SET NX lock, atomic DB claim takeover
│   ├── ingest.py             # Webhook ingest entrypoint
│   ├── dispatch.py           # Event router and registry
│   ├── locks.py              # Subscription lookup + per-subscription row lock
│   └── handlers/             # Modular event processors (checkout, subscriptions, invoices, refunds)
├── crud.py                   # TenantAwareCRUD repositories
├── constants.py              # Dependency-free constants (LEGACY_DELTA_RESIDUAL_MARKER)
├── models.py                 # SQLAlchemy models (UserSubscription, Product, Pricing, BillingRecord)
├── schemas.py                # Pydantic DTOs
└── exceptions.py             # Billing domain exceptions
```

## Touch points

- Settings / catalog services: `modules/billing/service.py::StripeSettingsService` / `ProductService` / `PricingService`
- Billing gateway: `clients/billing/stripe.py::PaymentGateway` / `StripeGateway`
- Webhook ingest: `modules/billing/webhook/ingest.py::ingest_webhook`
- Checkout + portal: `modules/billing/checkout_service.py::CheckoutService`
- Subscription service: `modules/billing/subscription_service.py::UserSubscriptionService`
- Lifecycle state machine: `modules/billing/lifecycle.py::map_stripe_status`
- Tenant scoping seam: `modules/billing/tenant_scope.py::TenantScopedService`
- Product CRUD: `modules/billing/crud.py::crud_products`
- Pricing CRUD: `modules/billing/crud.py::crud_pricing`
- Subscription CRUD: `modules/billing/crud.py::crud_user_subscriptions`

## Common gotchas

- Always verify webhook signatures before processing
- Webhook events may be delivered multiple times — handle idempotency
- Use Stripe test keys in development
- Handle pending, active, past_due, canceled subscription states
- Always create billing records for completed invoices
- Handle trial_end events for subscription activation
- Deterministic pagination ordering: `SubscriptionPlanService.get_plans` orders by `(sort_order ASC, id ASC)`; `UserSubscriptionService.get_user_subscriptions` and `BillingRecordService.get_user_records` order by `(created_at DESC, id DESC)`; `ProductService` and `PricingService` inherit primary-key fallback ordering from `fetch_page_with_total`

## Environment variables

```bash
STRIPE_SECRET_KEY=sk_test_xxx
STRIPE_PUBLISHABLE_KEY=pk_test_xxx
STRIPE_WEBHOOK_SECRET=whsec_xxx
```

## Pre-PR checks

```bash
uv run pytest tests/unit/modules/billing/ -v && \
uv run ruff check src/app/modules/billing/ && \
uv run mypy src/app/modules/billing/
```
