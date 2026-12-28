"""Notifications API Router."""

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status

from src.app.api.deps import RequestContextDep
from src.app.core.pagination import (
    MAX_OFFSET,
    MAX_PER_PAGE,
    CursorPaginationParams,
    PaginationParams,
    build_paginated_response,
    cursor_pagination_dependency,
    pagination_dependency,
)
from src.app.core.rbac.dependencies import requires_permission
from src.app.core.rbac.permissions import Permission
from src.app.modules.notifications.models import NotificationStatus
from src.app.modules.notifications.schemas import (
    EmailTemplateOverrideCreate,
    EmailTemplateOverrideResponse,
    NotificationKeysetPage,
    NotificationList,
    NotificationResponse,
)
from src.app.modules.notifications.schemas import (
    NotificationSendRequest as SendEmailRequest,
)
from src.app.modules.notifications.service import NotificationService
from src.app.shared.exceptions import ModelNotFoundError

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.post(
    "/send",
    response_model=NotificationResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(requires_permission(Permission.NOTIFICATIONS_MANAGE))],
)
async def send_notification(
    request: SendEmailRequest,
    ctx: RequestContextDep,
) -> Any:
    """
    Send an email notification.

    Accepts:
    - template_name: Name of Jinja2 template
    - to_email: Recipient email
    - context: Template variables

    Returns notification record and queues email for background delivery.
    Status 202 indicates acceptance for processing, not delivery confirmation.

    Actor attribution: the sending user (ctx.user_id) is recorded on the
    notification so history and audit remain attributable per principal.
    """
    from src.app.modules.users.crud import crud_users

    service = NotificationService(ctx.db)
    # P0-C (28.1): Resolve recipient by email within the tenant so preference and
    # quiet-hour checks apply strictly to the recipient (or None for external
    # recipients), never to the sending admin (actor_user_id).
    recipient = await crud_users.get_user_with_tier_eager(
        db=ctx.db,
        email=request.to_email,
        require_active=False,
        tenant_id=ctx.tenant_id,
    )
    recipient_user_id = recipient["id"] if recipient is not None else None

    notification = await service.send_email(
        tenant_id=ctx.tenant_id,
        template_name=request.template_name,
        to_email=request.to_email,
        context=request.context,
        actor_user_id=ctx.user_id,
        recipient_user_id=recipient_user_id,
    )

    if notification is None:
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"message": "Notification skipped by user preferences.", "skipped": True},
        )

    return notification


@router.get(
    "",
    response_model=NotificationList,
    dependencies=[Depends(requires_permission(Permission.NOTIFICATIONS_READ))],
)
async def list_notifications(
    ctx: RequestContextDep,
    status: NotificationStatus | None = Query(None, description="Filter by status"),
    start_date: datetime | None = Query(None, description="Filter from date"),
    end_date: datetime | None = Query(None, description="Filter to date"),
    pagination: PaginationParams = Depends(pagination_dependency(default_per_page=100)),
) -> Any:
    """
    List notification history for the current tenant.

    Supports filtering by status and date range.
    """
    service = NotificationService(ctx.db)

    total, notifications = await service.get_notifications(
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        status=status,
        start_date=start_date,
        end_date=end_date,
        limit=pagination.limit,
        offset=pagination.offset,
    )

    return build_paginated_response(
        items=notifications, total=total, page=pagination.page, per_page=pagination.per_page
    )


# Declared BEFORE ``/{notification_id}`` so FastAPI does not capture "keyset" as a UUID.
@router.get(
    "/keyset",
    response_model=NotificationKeysetPage,
    dependencies=[Depends(requires_permission(Permission.NOTIFICATIONS_READ))],
)
async def list_notifications_keyset(
    ctx: RequestContextDep,
    status: NotificationStatus | None = Query(None, description="Filter by status"),
    start_date: datetime | None = Query(None, description="Filter from date"),
    end_date: datetime | None = Query(None, description="Filter to date"),
    pagination: CursorPaginationParams = Depends(cursor_pagination_dependency(id_type=UUID)),
) -> NotificationKeysetPage:
    """Keyset-paginated notification history for the current user and tenant."""
    service = NotificationService(ctx.db)
    page = await service.get_notifications_keyset(
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        status=status,
        start_date=start_date,
        end_date=end_date,
        cursor=pagination.cursor,
        limit=pagination.limit,
    )
    return NotificationKeysetPage(**page)


# Email Template Override endpoints
@router.get(
    "/templates/overrides",
    response_model=list[EmailTemplateOverrideResponse],
    dependencies=[Depends(requires_permission(Permission.NOTIFICATIONS_MANAGE))],
)
async def list_template_overrides(
    ctx: RequestContextDep,
    limit: int = Query(100, ge=1, le=MAX_PER_PAGE, description="Page size"),
    offset: int = Query(0, ge=0, le=MAX_OFFSET, description="Page offset"),
) -> Any:
    """List all email template overrides for the current tenant with pagination."""
    service = NotificationService(ctx.db)
    overrides = await service.list_template_overrides(ctx.tenant_id, limit, offset)

    return overrides


@router.post(
    "/templates/overrides",
    response_model=EmailTemplateOverrideResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(requires_permission(Permission.NOTIFICATIONS_MANAGE))],
)
async def create_template_override(
    request: EmailTemplateOverrideCreate,
    ctx: RequestContextDep,
) -> Any:
    """Create or update an email template override for the current tenant."""
    service = NotificationService(ctx.db)

    override = await service.create_template_override(
        tenant_id=ctx.tenant_id,
        template_name=request.template_name,
        subject_override=request.subject_override,
        content=request.content,
    )

    return override


@router.delete(
    "/templates/overrides/{template_name}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(requires_permission(Permission.NOTIFICATIONS_MANAGE))],
)
async def delete_template_override(
    template_name: str,
    ctx: RequestContextDep,
) -> None:
    """Delete an email template override (revert to default template)."""
    service = NotificationService(ctx.db)
    deleted = await service.delete_template_override(ctx.tenant_id, template_name)

    if not deleted:
        raise ModelNotFoundError("Email template override", template_name)


@router.get(
    "/{notification_id}",
    response_model=NotificationResponse,
    dependencies=[Depends(requires_permission(Permission.NOTIFICATIONS_READ))],
)
async def get_notification(
    notification_id: UUID,
    ctx: RequestContextDep,
) -> Any:
    """Get a single notification by ID."""
    service = NotificationService(ctx.db)
    notification = await service.get_notification(
        notification_id=notification_id,
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
    )

    if not notification:
        raise ModelNotFoundError("Notification", notification_id)

    return notification
