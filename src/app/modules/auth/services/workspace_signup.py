"""Atomic self-serve B2B workspace signup service (P1.7.2).

Provisions Tenant + Owner User + default workspace RBAC roles (Owner, Admin,
Member) + optional Free subscription in a single database transaction behind
``settings.auth.AUTH_SELF_SERVE_WORKSPACE_SIGNUP``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.cache.client import cache_client
from src.app.core.config import settings
from src.app.core.db.rls import rls_context
from src.app.core.events.notifications import build_frontend_token_url, request_notification
from src.app.core.logger import get_logger
from src.app.core.rbac.permissions import Permission as PermissionEnum
from src.app.core.security import get_password_hash
from src.app.core.security.tokens import hash_token
from src.app.core.tenancy.cache import invalidate_tenant_l1, publish_tenant_l1_invalidation
from src.app.core.tenancy.context import TenantContext
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.core.tenancy.resolver import is_reserved_tenant, negative_cache_key
from src.app.modules.audit_logs import AuditGuarantee, audit
from src.app.modules.auth.models import EmailVerificationToken, generate_verification_token
from src.app.modules.auth.schemas import WorkspaceSignupRequest, WorkspaceSignupResponse
from src.app.modules.billing import SubscriptionPlan, UserSubscription
from src.app.modules.rbac import Permission, Role, RolePermission, UserRole
from src.app.modules.tenants import Tenant, TenantMembership
from src.app.modules.tenants.schemas import RESERVED_SLUGS, SLUG_PATTERN
from src.app.modules.tiers import Tier
from src.app.modules.users import User
from src.app.modules.users.schemas import UserCreate
from src.app.shared.exceptions import DuplicateError, ForbiddenError, ValidationError

logger = get_logger(__name__)

_ADMIN_DEFAULT_SLUGS: frozenset[str] = frozenset(
    {
        PermissionEnum.USERS_READ.value,
        PermissionEnum.USERS_MANAGE.value,
        PermissionEnum.ROLES_READ.value,
        PermissionEnum.ROLES_MANAGE.value,
        PermissionEnum.ROLES_ASSIGN.value,
        PermissionEnum.TENANT_UPDATE.value,
        PermissionEnum.FILES_READ.value,
        PermissionEnum.FILES_WRITE.value,
        PermissionEnum.FILES_DELETE.value,
        PermissionEnum.WEBHOOKS_READ.value,
        PermissionEnum.WEBHOOKS_CREATE.value,
        PermissionEnum.WEBHOOKS_MANAGE.value,
        PermissionEnum.NOTIFICATIONS_READ.value,
        PermissionEnum.NOTIFICATIONS_MANAGE.value,
        PermissionEnum.AUDIT_LOGS_VIEW_ONLY.value,
        PermissionEnum.DASHBOARD_READ.value,
    }
)

_MEMBER_DEFAULT_SLUGS: frozenset[str] = frozenset(
    {
        PermissionEnum.USER_SELF_READ_AND_WRITE_ONLY.value,
        PermissionEnum.FILES_READ.value,
        PermissionEnum.FILES_WRITE.value,
        PermissionEnum.NOTIFICATIONS_READ.value,
    }
)


class WorkspaceSignupService:
    """Atomically bootstraps a new B2B tenant workspace and its owner account."""

    async def signup_workspace(
        self,
        db: AsyncSession,
        data: WorkspaceSignupRequest,
    ) -> WorkspaceSignupResponse:
        """Create Tenant, Owner User, default RBAC roles, and Free subscription atomically."""
        if not settings.auth.AUTH_SELF_SERVE_WORKSPACE_SIGNUP:
            raise ForbiddenError(
                "Self-service workspace signup is disabled.",
                reason="workspace_signup_disabled",
            )

        slug = data.workspace_slug.strip().lower()
        if not SLUG_PATTERN.match(slug) or slug in RESERVED_SLUGS or is_reserved_tenant(slug=slug):
            raise ValidationError(f"Workspace slug '{slug}' is reserved or invalid.")

        if data.username.lower() in settings.app.RESERVED_USERNAMES:
            raise ValidationError(f"Username '{data.username}' is reserved and cannot be used.")

        try:
            UserCreate.validate_password_complexity(data.password)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        existing_tenant = (
            await db.execute(select(Tenant.id).where(func.lower(Tenant.slug) == slug))
        ).scalar_one_or_none()
        if existing_tenant is not None:
            raise DuplicateError("slug", slug)

        # Resolve Free tier & catalog permissions before password hash/insert.
        free_tier_name = settings.billing.DEFAULT_FREE_TIER_NAME.strip().lower()
        free_tier_id = (
            await db.execute(select(Tier.id).where(func.lower(Tier.name) == free_tier_name))
        ).scalar_one_or_none()

        perm_rows = list((await db.execute(select(Permission.id, Permission.slug))).all())
        perm_by_slug: dict[str, int] = {str(p_slug): int(p_id) for p_id, p_slug in perm_rows}

        hashed_pw = await get_password_hash(data.password)

        try:
            tenant = Tenant(
                name=data.workspace_name.strip(),
                slug=slug,
                is_active=True,
            )
            db.add(tenant)
            await db.flush()

            tenant_ctx = TenantContext.from_model(tenant)

            with bound_tenant(tenant_ctx):
                async with rls_context(db, str(tenant.id)):
                    owner = User(
                        tenant_id=tenant.id,
                        name=data.name.strip(),
                        username=data.username.strip().lower(),
                        email=str(data.email).strip().lower(),
                        hashed_password=hashed_pw,
                        is_active=True,
                        is_email_verified=False,
                    )
                    owner.tier_id = int(free_tier_id) if free_tier_id is not None else None
                    db.add(owner)
                    await db.flush()

                    # Provision default tenant RBAC roles:
                    # - Owner (is_system=True): full tenant permission set
                    # - Admin (is_system=False): assignable admin role
                    # - Member (is_system=False): assignable member role
                    owner_role = Role(
                        tenant_id=tenant.id,
                        name="Owner",
                        description="Workspace owner with full tenant permissions",
                        is_system=True,
                    )
                    admin_role = Role(
                        tenant_id=tenant.id,
                        name="Admin",
                        description="Workspace administrator",
                        is_system=False,
                    )
                    member_role = Role(
                        tenant_id=tenant.id,
                        name="Member",
                        description="Standard workspace member",
                        is_system=False,
                    )
                    db.add_all([owner_role, admin_role, member_role])
                    await db.flush()

                    role_perm_rows: list[RolePermission] = []
                    for perm_id in perm_by_slug.values():
                        role_perm_rows.append(RolePermission(role_id=owner_role.id, permission_id=perm_id))
                    for p_slug in _ADMIN_DEFAULT_SLUGS:
                        if p_slug in perm_by_slug:
                            role_perm_rows.append(
                                RolePermission(role_id=admin_role.id, permission_id=perm_by_slug[p_slug])
                            )
                    for p_slug in _MEMBER_DEFAULT_SLUGS:
                        if p_slug in perm_by_slug:
                            role_perm_rows.append(
                                RolePermission(role_id=member_role.id, permission_id=perm_by_slug[p_slug])
                            )
                    if role_perm_rows:
                        db.add_all(role_perm_rows)

                    db.add(UserRole(user_id=owner.id, tenant_id=tenant.id, role_id=owner_role.id))

                    # P2-A (25.4): Provision active default TenantMembership for the workspace owner.
                    db.add(
                        TenantMembership(
                            tenant_id=tenant.id,
                            user_id=owner.id,
                            role_id=owner_role.id,
                            status="active",
                            is_default=True,
                        )
                    )

                    # Provision a Free SubscriptionPlan + active UserSubscription for this workspace.
                    now = datetime.now(UTC)
                    free_plan = SubscriptionPlan(
                        tenant_id=tenant.id,
                        tier_id=int(free_tier_id) if free_tier_id is not None else None,
                        name="Free",
                        description="Default free workspace plan",
                        price_monthly_cents=0,
                        price_yearly_cents=0,
                        is_active=True,
                        sort_order=0,
                    )
                    db.add(free_plan)
                    await db.flush()

                    subscription = UserSubscription(
                        tenant_id=tenant.id,
                        user_id=owner.id,
                        subscription_plan_id=free_plan.id,
                        billing_interval="monthly",
                        current_period_start=now,
                        current_period_end=now + timedelta(days=36500),
                        status="active",
                    )
                    db.add(subscription)

                    # P2-A (25.4): Create verification token and stage verification email via
                    # transactional outbox inside the same ACID transaction.
                    raw_verification_token = generate_verification_token()
                    db.add(
                        EmailVerificationToken(
                            user_id=owner.id,
                            token=hash_token(raw_verification_token),
                            tenant_id=tenant.id,
                        )
                    )
                    verification_link = build_frontend_token_url(
                        settings.app.FRONTEND_URL, "/verify-email", raw_verification_token
                    )
                    await request_notification(
                        to_email=owner.email,
                        template_name="email_verification",
                        context={
                            "username": owner.username,
                            "verification_link": verification_link,
                        },
                        tenant_id=tenant.id,
                        user_id=owner.id,
                        db=db,
                    )
                    await db.flush()

                    # Capture scalar fields before exiting rls_context / committing (commit expires ORM instances).
                    tenant_id = tenant.id
                    tenant_slug = tenant.slug
                    tenant_name = tenant.name
                    owner_id = owner.id
                    owner_email = owner.email
                    owner_username = owner.username
                    sub_id = subscription.id
                    role_names = [owner_role.name, admin_role.name, member_role.name]

                # P2-A (25.4): Commit AFTER exiting rls_context so RLS GUC teardown runs on
                # the active transaction rather than after commit() closes the connection (Round 2.1).
                await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            err_text = str(getattr(exc, "orig", exc)).lower()
            if "uq_user_email" in err_text or "users.email" in err_text or "key (email)" in err_text:
                raise DuplicateError("email", str(data.email).strip().lower()) from exc
            if "uq_user_username" in err_text or "users.username" in err_text or "key (username)" in err_text:
                raise DuplicateError("username", data.username.strip().lower()) from exc
            if "slug" in err_text or "tenants" in err_text:
                raise DuplicateError("slug", slug) from exc
            raise

        # Post-commit cache hygiene: drop any negative slug cache entry for the new workspace.
        try:
            await cache_client.delete(negative_cache_key(tenant_slug))
            invalidate_tenant_l1(tenant_slug)
            await publish_tenant_l1_invalidation(tenant_slug)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("workspace_signup_cache_invalidation_failed", slug=tenant_slug, error=str(exc))

        await audit(
            action="workspace.signup",
            entity_type="tenant",
            entity_id=str(tenant_id),
            tenant_id=tenant_id,
            user_id=owner_id,
            details={"slug": tenant_slug, "owner_email": owner_email, "subscription_id": sub_id},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

        return WorkspaceSignupResponse(
            tenant_id=tenant_id,
            tenant_slug=tenant_slug,
            tenant_name=tenant_name,
            user_id=owner_id,
            email=owner_email,
            username=owner_username,
            default_roles=role_names,
            subscription_id=sub_id,
        )


def get_workspace_signup_service() -> WorkspaceSignupService:
    """Factory for WorkspaceSignupService."""
    return WorkspaceSignupService()


__all__ = ["WorkspaceSignupService", "get_workspace_signup_service"]
