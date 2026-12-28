"""Billing & Payments router - HTTP handlers for billing operations."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.api.deps import IdempotencyGuard, RequestContextDep, idempotent_guard
from src.app.core.db.database import async_get_db
from src.app.core.logger import get_logger
from src.app.core.pagination import PaginationParams, build_paginated_response, get_pagination_params
from src.app.core.rbac.dependencies import requires_permission
from src.app.core.rbac.permissions import Permission
from src.app.core.security.auto_ban import increment_violations
from src.app.core.utils.ip_utils import get_client_ip
from src.app.modules.billing.checkout_service import get_checkout_service
from src.app.modules.billing.exceptions import WebhookVerificationError
from src.app.modules.billing.schemas import (
    BillingRecordList,
    BillingRecordRead,
    CheckoutCreate,
    CheckoutSession,
    PortalResponse,
    PricingCreate,
    PricingList,
    PricingRead,
    PricingUpdate,
    ProductCreate,
    ProductList,
    ProductRead,
    ProductUpdate,
    StripeSettingsRead,
    StripeSettingsReadFull,
    StripeSettingsUpdate,
    SubscriptionPlanCreate,
    SubscriptionPlanList,
    SubscriptionPlanRead,
    SubscriptionPlanUpdate,
    UserSubscriptionList,
    UserSubscriptionRead,
    WebhookResponse,
)
from src.app.modules.billing.service import (
    get_pricing_service,
    get_product_service,
    get_stripe_settings_service,
)
from src.app.modules.billing.subscription_service import (
    get_billing_record_service,
    get_subscription_plan_service,
    get_user_subscription_service,
)
from src.app.modules.billing.webhook import (
    ingest_webhook,
    verify_webhook_signature,
)
from src.app.modules.billing.webhook.ingest import WebhookInFlight
from src.app.shared.exceptions import ModelNotFoundError

router = APIRouter(prefix="/billing", tags=["billing"])
logger = get_logger(__name__)


# =============================================================================
# WEBHOOK ENDPOINT
# =============================================================================


@router.post("/webhook", response_model=WebhookResponse, status_code=status.HTTP_200_OK)
async def stripe_webhook(
    request: Request,
) -> Any:
    """Handle Stripe webhooks."""
    payload = await request.body()
    sig_header = request.headers.get("Stripe-Signature")
    client_ip = get_client_ip(request)
    try:
        return await ingest_webhook(payload, sig_header, verify_fn=verify_webhook_signature)
    except WebhookInFlight as inflight:
        # S-05: 409 Conflict — "try again", not "handled". Stripe retries
        # non-2xx, so the in-flight delivery gets a second chance to finish.
        # BREAKING CONTRACT CHANGE: this path previously returned 200.
        logger.info(
            "stripe_webhook_in_flight",
            client_ip=client_ip,
            event_id=inflight.event_id,
        )
        return Response(
            status_code=status.HTTP_409_CONFLICT,
            content=b'{"status":"in_flight"}',
            media_type="application/json",
        )
    except WebhookVerificationError:
        # S1 (SEC-08): per-IP invalid-signature meter via the auto-ban seam.
        # Repeated failures escalate to a ban (the ip_filter guard then blocks
        # the source entirely, bounding log/HMAC cost), while legitimate
        # Stripe retries (valid signatures) never touch this path and can
        # never be 429'd. The global BodyLimit guard already bounds the
        # body-read cost of each probe.
        logger.warning(
            "stripe_webhook_signature_invalid",
            client_ip=client_ip,
            has_signature=sig_header is not None,
            payload_size=len(payload),
        )
        # An unresolvable client IP falls back to a bounded, segregated bucket
        # rather than collapsing every anonymous source into one shared
        # counter that could trip a ban for unrelated traffic.
        accounting_key = client_ip if client_ip and client_ip != "unknown" else "unknown:no_client_ip"
        await increment_violations(accounting_key)
        raise


# =============================================================================
# STRIPE SETTINGS ENDPOINTS (Admin only)
# =============================================================================


@router.get(
    "/settings",
    response_model=StripeSettingsReadFull,
    dependencies=[Depends(requires_permission(Permission.MANAGE_BILLING))],
)
async def get_stripe_settings(
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> Any:
    """Get Stripe settings for the current tenant (admin only)."""
    service = get_stripe_settings_service(db)
    stripe_settings = await service.get_settings()
    if stripe_settings is None:
        # I13: no fabricated placeholder row — an unconfigured tenant gets the
        # canonical 404 envelope (NOT_FOUND), not id:0 / created_at:None under
        # a read schema (which poisons client caching/normalization logic).
        raise ModelNotFoundError("StripeSettings", "current tenant")
    return {
        **stripe_settings,
        "has_secret_key": bool(stripe_settings.get("encrypted_secret_key")),
    }


@router.patch(
    "/settings",
    response_model=StripeSettingsRead,
    dependencies=[Depends(requires_permission(Permission.MANAGE_BILLING))],
)
async def update_stripe_settings(
    data: StripeSettingsUpdate,
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> Any:
    """Update Stripe settings for the current tenant (admin only)."""
    service = get_stripe_settings_service(db)
    return await service.update_settings(data)


# =============================================================================
# SUBSCRIPTION PLAN ENDPOINTS
# =============================================================================


@router.post(
    "/plans",
    response_model=SubscriptionPlanRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(requires_permission(Permission.MANAGE_PRODUCTS))],
)
async def create_subscription_plan(
    data: SubscriptionPlanCreate,
    ctx: RequestContextDep,
    idem: Annotated[IdempotencyGuard, Depends(idempotent_guard())],
) -> Any:
    """Create a new subscription plan (admin only, idempotent when Idempotency-Key is sent)."""
    service = get_subscription_plan_service(ctx.db)
    return await idem.execute(
        lambda: service.create_plan(data, commit=not idem.manages_commit()),
        status_code=status.HTTP_201_CREATED,
        response_model=SubscriptionPlanRead,
    )


@router.get("/plans", response_model=SubscriptionPlanList)
async def list_subscription_plans(
    ctx: RequestContextDep,
    pagination: Annotated[PaginationParams, Depends(get_pagination_params)],
    is_active: bool | None = Query(None, description="Filter by active status"),
) -> Any:
    """List subscription plans for the authenticated tenant workspace.

    P1-5 (23.3): ``subscription_plans`` is tenant-scoped via both
    ``TenantAwareCRUD`` and PostgreSQL ``FORCE ROW LEVEL SECURITY``
    (``08_enable_rls_policies``). Authentication is required so every read is
    bound to a verified tenant context.
    """
    service = get_subscription_plan_service(ctx.db)
    result = await service.get_plans(page=pagination.page, limit=pagination.limit, is_active=is_active)
    data = result.get("data", [])
    total = result.get("total_count", len(data))
    return build_paginated_response(items=data, total=total, page=pagination.page, per_page=pagination.per_page)


@router.get("/plans/{plan_id}", response_model=SubscriptionPlanRead)
async def get_subscription_plan(
    plan_id: int,
    ctx: RequestContextDep,
) -> Any:
    """Get a subscription plan by ID for the authenticated tenant workspace."""
    service = get_subscription_plan_service(ctx.db)
    return await service.get_plan(plan_id)


@router.patch(
    "/plans/{plan_id}",
    response_model=SubscriptionPlanRead,
    dependencies=[Depends(requires_permission(Permission.MANAGE_PRODUCTS))],
)
async def update_subscription_plan(
    plan_id: int,
    data: SubscriptionPlanUpdate,
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> Any:
    """Update a subscription plan (admin only)."""
    service = get_subscription_plan_service(db)
    return await service.update_plan(plan_id, data)


@router.delete(
    "/plans/{plan_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(requires_permission(Permission.MANAGE_PRODUCTS))],
)
async def delete_subscription_plan(
    plan_id: int,
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> None:
    """Deactivate a subscription plan (admin only)."""
    service = get_subscription_plan_service(db)
    await service.delete_plan(plan_id)
    return None


# =============================================================================
# PRODUCT ENDPOINTS
# =============================================================================


@router.post(
    "/products",
    response_model=ProductRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(requires_permission(Permission.MANAGE_PRODUCTS))],
)
async def create_product(
    data: ProductCreate,
    ctx: RequestContextDep,
    idem: Annotated[IdempotencyGuard, Depends(idempotent_guard())],
) -> Any:
    """Create a new product (admin only, idempotent when Idempotency-Key is sent)."""
    service = get_product_service(ctx.db)
    return await idem.execute(
        lambda: service.create_product(data, commit=not idem.manages_commit()),
        status_code=status.HTTP_201_CREATED,
        response_model=ProductRead,
    )


@router.get("/products", response_model=ProductList)
async def list_products(
    ctx: RequestContextDep,
    pagination: Annotated[PaginationParams, Depends(get_pagination_params)],
    is_active: bool | None = Query(None, description="Filter by active status"),
) -> Any:
    """List products (authenticated, tenant-scoped)."""
    service = get_product_service(ctx.db)
    result = await service.get_products(page=pagination.page, limit=pagination.limit, is_active=is_active)
    data = result.get("data", [])
    total = result.get("total_count", len(data))
    return build_paginated_response(items=data, total=total, page=pagination.page, per_page=pagination.per_page)


@router.get("/products/{product_id}", response_model=ProductRead)
async def get_product(
    product_id: int,
    ctx: RequestContextDep,
) -> Any:
    """Get a product by ID (authenticated, tenant-scoped)."""
    service = get_product_service(ctx.db)
    return await service.get_product(product_id)


@router.patch(
    "/products/{product_id}",
    response_model=ProductRead,
    dependencies=[Depends(requires_permission(Permission.MANAGE_PRODUCTS))],
)
async def update_product(
    product_id: int,
    data: ProductUpdate,
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> Any:
    """Update a product (admin only)."""
    service = get_product_service(db)
    return await service.update_product(product_id, data)


@router.delete(
    "/products/{product_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(requires_permission(Permission.MANAGE_PRODUCTS))],
)
async def delete_product(
    product_id: int,
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> None:
    """Deactivate a product (admin only)."""
    service = get_product_service(db)
    await service.deactivate_product(product_id)
    return None


@router.post(
    "/products/{product_id}/pricing",
    response_model=PricingRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(requires_permission(Permission.MANAGE_PRODUCTS))],
)
async def add_product_pricing(
    product_id: int,
    data: PricingCreate,
    ctx: RequestContextDep,
    idem: Annotated[IdempotencyGuard, Depends(idempotent_guard())],
) -> Any:
    """Add a pricing tier to a product (admin only, idempotent when Idempotency-Key is sent)."""
    service = get_product_service(ctx.db)
    return await idem.execute(
        lambda: service.add_pricing(product_id, data, commit=not idem.manages_commit()),
        status_code=status.HTTP_201_CREATED,
        response_model=PricingRead,
    )


# =============================================================================
# PRICING ENDPOINTS (P3.4.2: consolidated from legacy /prices compat router)
# =============================================================================


@router.get("/prices", response_model=PricingList)
async def list_prices(
    ctx: RequestContextDep,
    pagination: Annotated[PaginationParams, Depends(get_pagination_params)],
    product_id: Annotated[int | None, Query(description="Filter by product ID")] = None,
    is_active: Annotated[bool | None, Query(description="Filter by active status")] = None,
) -> Any:
    """List pricing tiers for the current tenant (authenticated, paginated)."""
    service = get_pricing_service(ctx.db)
    result = await service.list_prices(
        page=pagination.page,
        limit=pagination.limit,
        product_id=product_id,
        is_active=is_active,
    )
    data = result.get("data", [])
    total = result.get("total_count", len(data))
    return build_paginated_response(items=data, total=total, page=pagination.page, per_page=pagination.per_page)


@router.get("/prices/{price_id}", response_model=PricingRead)
async def get_price(
    price_id: int,
    ctx: RequestContextDep,
) -> Any:
    """Get a pricing tier by ID (authenticated, tenant-scoped)."""
    service = get_pricing_service(ctx.db)
    return await service.get_pricing(price_id)


@router.patch(
    "/prices/{price_id}",
    response_model=PricingRead,
    dependencies=[Depends(requires_permission(Permission.MANAGE_PRODUCTS))],
)
async def update_price(
    price_id: int,
    data: PricingUpdate,
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> Any:
    """Update a pricing tier (admin only)."""
    service = get_pricing_service(db)
    return await service.update_pricing(price_id, data)


@router.delete(
    "/prices/{price_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(requires_permission(Permission.MANAGE_PRODUCTS))],
)
async def delete_price(
    price_id: int,
    db: Annotated[AsyncSession, Depends(async_get_db)],
) -> None:
    """Deactivate a pricing tier (admin only)."""
    service = get_pricing_service(db)
    await service.update_pricing(price_id, PricingUpdate(is_active=False))
    return None


# =============================================================================
# USER SUBSCRIPTION ENDPOINTS
# =============================================================================


@router.get("/subscriptions/me", response_model=UserSubscriptionList)
async def get_my_subscriptions(
    ctx: RequestContextDep,
    pagination: Annotated[PaginationParams, Depends(get_pagination_params)],
) -> Any:
    """Get current user's subscriptions (paginated)."""
    service = get_user_subscription_service(ctx.db)
    result = await service.get_user_subscriptions(ctx.user_id, page=pagination.page, limit=pagination.limit)
    data = result.get("data", [])
    total = result.get("total_count", len(data))
    return build_paginated_response(items=data, total=total, page=pagination.page, per_page=pagination.per_page)


@router.post("/subscriptions/{subscription_id}/cancel", response_model=UserSubscriptionRead)
async def cancel_subscription(
    subscription_id: int,
    ctx: RequestContextDep,
) -> Any:
    """Cancel a subscription at period end (ownership enforced in service)."""
    service = get_user_subscription_service(ctx.db)
    return await service.cancel_subscription_for_user(
        subscription_id, user_id=ctx.user_id, is_superuser=ctx.is_superuser
    )


# =============================================================================
# CHECKOUT & BILLING RECORD ENDPOINTS
# =============================================================================


@router.post("/checkout", response_model=CheckoutSession)
async def create_checkout_session(
    data: CheckoutCreate,
    ctx: RequestContextDep,
    idem: Annotated[
        IdempotencyGuard,
        Depends(idempotent_guard(exclude_body_fields=("idempotency_key",))),
    ],
) -> Any:
    """Create a Stripe checkout session (supports Idempotency-Key header and legacy body field)."""
    replay_key, external_seed = idem.resolve_key_with_legacy_fallback(body_key=data.idempotency_key)
    if external_seed is None and data.idempotency_key and data.idempotency_key.strip():
        # F-02: Even when IDEMPOTENCY_ENABLED=False disables DB replay caching, keep
        # caller-supplied Stripe keys isolated by tenant/actor/route so distinct tenants
        # sharing the platform Stripe key can never collide on raw client strings.
        external_seed = data.idempotency_key
    stripe_key = idem.derive_external_key(prefix="co", key=external_seed) if external_seed else None
    effective_data = data.model_copy(update={"idempotency_key": stripe_key})

    service = get_checkout_service(ctx.db)
    return await idem.execute(
        lambda: service.create_session(
            user_id=ctx.user_id,
            user_email=ctx.user.email,
            data=effective_data,
        ),
        status_code=status.HTTP_200_OK,
        response_model=CheckoutSession,
        override_key=replay_key,
        allow_external_overflow_sentinel=True,
    )


class PortalSessionRequest(BaseModel):
    """P2-C (38.4): Accept relative paths (e.g. '/billing') or same-origin URLs."""

    return_url: str = Field(..., min_length=1, max_length=2048)

    @field_validator("return_url")
    @classmethod
    def validate_return_url(cls, v: str) -> str:
        from src.app.core.config import settings as _settings
        from src.app.modules.billing.checkout_service import validate_portal_return_url
        from src.app.shared.exceptions import StripeError
        from src.app.shared.exceptions import ValidationError as DomainValidationError

        frontend_url = (_settings.app.FRONTEND_URL or "").strip()
        # P1-15 + Wave 3 P3-15 (R2-21): Delegate all syntax/security rules to
        # validate_portal_return_url() as the single owner; only pass through a
        # syntactically valid relative path when FRONTEND_URL is unconfigured so
        # CheckoutService surfaces the 500 StripeError.
        try:
            return validate_portal_return_url(v, frontend_url)
        except StripeError:
            if not frontend_url and v.startswith("/") and not v.startswith("//"):
                return v
            raise ValueError("Invalid return_url form: Must be relative or match allowed origins.") from None
        except DomainValidationError as exc:
            raise ValueError(str(exc)) from exc


@router.post(
    "/portal",
    response_model=PortalResponse,
    dependencies=[Depends(requires_permission(Permission.MANAGE_BILLING))],
)
async def create_portal_session(
    body: PortalSessionRequest,
    ctx: RequestContextDep,
) -> PortalResponse:
    """Create a Stripe Customer Portal session."""
    service = get_checkout_service(ctx.db)
    url = await service.create_portal_session(return_url=str(body.return_url))
    return PortalResponse(url=url)


@router.get("/records", response_model=BillingRecordList)
async def list_billing_records(
    ctx: RequestContextDep,
    pagination: Annotated[PaginationParams, Depends(get_pagination_params)],
    status: str | None = Query(None, description="Filter by status (succeeded, failed, pending, refunded)"),
) -> Any:
    """List billing records for the current user.

    Args:
        ctx: Request context (authenticated user, tenant, DB session)
        pagination: Standardized pagination params (R1-10)
        status: Optional filter by status (succeeded, failed, pending, refunded)
    """
    service = get_billing_record_service(ctx.db)
    result = await service.get_user_records(ctx.user_id, page=pagination.page, limit=pagination.limit, status=status)
    data = result.get("data", [])
    total = result.get("total_count", len(data))
    return build_paginated_response(items=data, total=total, page=pagination.page, per_page=pagination.per_page)


@router.get("/records/{record_id}", response_model=BillingRecordRead)
async def get_billing_record(
    record_id: int,
    ctx: RequestContextDep,
) -> Any:
    """Get a billing record by ID (ownership enforced in service)."""
    service = get_billing_record_service(ctx.db)
    return await service.get_record_for_user(record_id, user_id=ctx.user_id, is_superuser=ctx.is_superuser)
