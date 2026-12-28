"""Tenant Invitation service — create, list, revoke, and accept workspace invitations (P1.7.1)."""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.config import settings
from src.app.core.db.rls import bypass_rls, rls_context
from src.app.core.db.scoped import execute_scoped
from src.app.core.events.notifications import build_frontend_token_url, request_notification
from src.app.core.logger import get_logger
from src.app.core.pagination import (
    DEFAULT_PER_PAGE,
    build_paginated_response,
    validate_offset_limit,
)
from src.app.core.rbac.dependencies import get_user_permissions
from src.app.core.security import get_password_hash
from src.app.core.security.tokens import hash_token
from src.app.core.tenancy.context import TenantContext, get_current_tenant
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.core.tenancy.resolver import is_reserved_tenant
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.modules.audit_logs import AuditGuarantee, audit
from src.app.modules.rbac import Role, UserRole, crud_permissions
from src.app.modules.tenants.membership_schemas import MembershipStatus
from src.app.modules.tenants.models import Tenant, TenantInvitation, TenantMembership
from src.app.modules.tenants.schemas import (
    InvitationStatus,
    TenantInvitationAccept,
    TenantInvitationAcceptResponse,
    TenantInvitationCreate,
    TenantInvitationCreatedResponse,
    TenantInvitationRead,
)
from src.app.modules.tiers.models import Tier
from src.app.modules.users import User
from src.app.modules.users.schemas import UserCreate
from src.app.shared.exceptions import (
    DuplicateError,
    ForbiddenError,
    ModelNotFoundError,
    ValidationError,
)

logger = get_logger(__name__)


def _invitation_status(invitation: TenantInvitation, *, now: datetime | None = None) -> InvitationStatus:
    """Derive canonical lifecycle status for an invitation row (P2 R1-69).

    An invitation auto-closed after expiry (``revoked_at >= expires_at``) so a
    replacement invite can be issued still reports ``"expired"`` rather than
    ``"revoked"``, preserving accurate audit/workspace history without deleting rows.
    """
    if invitation.accepted_at is not None:
        return "accepted"
    exp = invitation.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=UTC)
    if invitation.revoked_at is not None:
        rev = invitation.revoked_at
        if rev.tzinfo is None:
            rev = rev.replace(tzinfo=UTC)
        if rev >= exp:
            return "expired"
        return "revoked"
    ref = now or datetime.now(UTC)
    if exp <= ref:
        return "expired"
    return "pending"


def _is_duplicate_invitation_integrity_error(exc: IntegrityError) -> bool:
    """Return True only when ``IntegrityError`` is a pending-invitation unique conflict (P2 R1-70 + Wave 3 P3-7)."""
    orig = getattr(exc, "orig", exc)
    pgcode = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    # Match driver error (`orig`) only — `str(exc)` embeds the INSERT SQL statement
    # containing the table name `tenant_invitations` on every integrity error.
    orig_msg = str(orig).lower()
    if pgcode == "23505":
        return "uq_tenant_invitations_pending_tenant_email" in orig_msg
    return (
        "uq_tenant_invitations_pending_tenant_email" in orig_msg
        or "unique constraint failed: tenant_invitations.tenant_id, tenant_invitations.email" in orig_msg
        or (
            "unique constraint failed" in orig_msg
            and "tenant_invitations" in orig_msg
            and "token_hash" not in orig_msg
        )
    )


def _to_read(invitation: TenantInvitation) -> TenantInvitationRead:
    return TenantInvitationRead(
        id=invitation.id,
        tenant_id=invitation.tenant_id,
        email=invitation.email,
        role_id=invitation.role_id,
        invited_by_user_id=invitation.invited_by_user_id,
        expires_at=invitation.expires_at,
        accepted_at=invitation.accepted_at,
        revoked_at=invitation.revoked_at,
        status=_invitation_status(invitation),
        created_at=invitation.created_at,
        updated_at=invitation.updated_at,
    )


class TenantInvitationService:
    """Manages signed single-use workspace invitations under tenant RLS isolation.

    Deliberately does not inherit ``BaseService`` because invitation creation
    and acceptance coordinate role ceiling checks, token hashing, and user
    provisioning across tables rather than single-model CRUD.
    """

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def create_invitation(
        self,
        *,
        tenant_id: UUID,
        tenant_name: str,
        inviter_user_id: int,
        inviter_is_superuser: bool,
        data: TenantInvitationCreate,
    ) -> TenantInvitationCreatedResponse:
        """Create a signed invitation, persist its hashed token, and queue invite email."""
        email = str(data.email).strip().lower()
        role_name: str | None = None

        if data.role_id is not None:
            role_stmt = select(Role).where(Role.id == data.role_id)
            role_res = await execute_scoped(
                role_stmt,
                db=self.db,
                model=Role,
                scope=ExplicitTenant(tenant_id=tenant_id, reason="invitations:validate_role"),
            )
            role = role_res.scalar_one_or_none()
            if role is None:
                raise ModelNotFoundError("Role", data.role_id)
            if role.is_system and not inviter_is_superuser:
                raise ForbiddenError("System roles cannot be assigned via invitations.", reason="system_role")

            # Enforce P1.4.1 permission ceiling: non-superusers cannot invite with
            # a role carrying permissions they do not themselves hold.
            if not inviter_is_superuser:
                inviter_perms = await get_user_permissions(inviter_user_id, tenant_id, self.db)
                role_perms = {p.slug for p in await crud_permissions.get_by_role(self.db, role.id)}
                if not role_perms.issubset(inviter_perms):
                    raise ForbiddenError(
                        "Cannot invite a user with a role containing permissions you do not hold.",
                        reason="permission_ceiling",
                    )
            role_name = role.name

        # Reject if an active member with this email already exists in the tenant.
        existing_user_stmt = select(User.id).where(
            func.lower(User.email) == email,
            User.is_deleted.is_(False),
        )
        existing_user = (
            await execute_scoped(
                existing_user_stmt,
                db=self.db,
                model=User,
                scope=ExplicitTenant(tenant_id=tenant_id, reason="invitations:check_member"),
            )
        ).scalar_one_or_none()
        if existing_user is not None:
            raise DuplicateError("email", message="A member with this email already belongs to this workspace.")

        # Reject if a live pending invitation already exists for (tenant, email).
        now = datetime.now(UTC)
        pending_stmt = select(TenantInvitation.id).where(
            func.lower(TenantInvitation.email) == email,
            TenantInvitation.accepted_at.is_(None),
            TenantInvitation.revoked_at.is_(None),
            TenantInvitation.expires_at > now,
        )
        existing_invite = (
            await execute_scoped(
                pending_stmt,
                db=self.db,
                model=TenantInvitation,
                scope=ExplicitTenant(tenant_id=tenant_id, reason="invitations:check_pending"),
            )
        ).scalar_one_or_none()
        if existing_invite is not None:
            raise DuplicateError("email", message="An active invitation already exists for this email.")

        # P1-5 (11.3): Close out any expired open invitations for this (tenant, email)
        # before inserting the replacement so uq_tenant_invitations_pending_tenant_email
        # permits clean re-invitations after expiry.
        await execute_scoped(
            update(TenantInvitation)
            .where(
                func.lower(TenantInvitation.email) == email,
                TenantInvitation.accepted_at.is_(None),
                TenantInvitation.revoked_at.is_(None),
                TenantInvitation.expires_at <= now,
            )
            .values(revoked_at=now),
            db=self.db,
            model=TenantInvitation,
            scope=ExplicitTenant(tenant_id=tenant_id, reason="invitations:expire_stale_pending"),
        )

        raw_token = secrets.token_urlsafe(32)
        token_hash = hash_token(raw_token)
        expires_at = now + timedelta(hours=data.expires_in_hours)

        invitation = TenantInvitation(
            tenant_id=tenant_id,
            email=email,
            token_hash=token_hash,
            role_id=data.role_id,
            invited_by_user_id=inviter_user_id,
            expires_at=expires_at,
        )
        self.db.add(invitation)
        try:
            await self.db.flush()
        except IntegrityError as exc:
            await self.db.rollback()
            if _is_duplicate_invitation_integrity_error(exc):
                raise DuplicateError(
                    "email", message="An active invitation already exists for this email."
                ) from exc
            raise

        # P1-5 (11.3) + P0-C (42.2) + P2 (R1-70): Stage the invitation email inside
        # the SAME ACID transaction via the transactional outbox (`db=self.db`) BEFORE
        # commit; roll back ONCE on any uncommitted exit and only map unique pending
        # invitation conflicts to DuplicateError.
        invite_url = build_frontend_token_url(settings.app.FRONTEND_URL, "/accept-invitation", raw_token)
        committed = False
        try:
            await request_notification(
                to_email=email,
                template_name="invitation",
                context={
                    "tenant_name": tenant_name,
                    "invite_url": invite_url,
                    "expires_hours": data.expires_in_hours,
                    "role_name": role_name or "",
                },
                tenant_id=str(tenant_id),
                actor_user_id=inviter_user_id,
                recipient_user_id=None,
                db=self.db,
                idempotency_key=f"invitation:{invitation.id}",
            )
            await self.db.commit()
            committed = True
        except IntegrityError as exc:
            if _is_duplicate_invitation_integrity_error(exc):
                raise DuplicateError(
                    "email", message="An active invitation already exists for this email."
                ) from exc
            raise
        finally:
            if not committed:
                await self.db.rollback()
        await self.db.refresh(invitation)

        await audit(
            action="tenant.invitation.created",
            entity_type="tenant_invitation",
            entity_id=str(invitation.id),
            tenant_id=tenant_id,
            user_id=inviter_user_id,
            details={"email": email, "role_id": data.role_id, "expires_at": expires_at.isoformat()},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

        base = _to_read(invitation)
        return TenantInvitationCreatedResponse(
            **base.model_dump(),
            invitation_token=raw_token,
        )

    async def list_invitations(
        self,
        *,
        tenant_id: UUID,
        page: int = 1,
        per_page: int = DEFAULT_PER_PAGE,
        pending_only: bool = False,
    ) -> dict[str, Any]:
        """List paginated invitations scoped to ``tenant_id`` (single-RTT COUNT(*) OVER())."""
        offset = (page - 1) * per_page
        validate_offset_limit(offset, per_page)
        total_col = func.count().over().label("total")
        windowed_stmt = select(TenantInvitation, total_col).order_by(
            TenantInvitation.created_at.desc(),
            TenantInvitation.id.desc(),
        )
        count_stmt = select(func.count()).select_from(TenantInvitation)

        if pending_only:
            now = datetime.now(UTC)
            predicates = (
                TenantInvitation.accepted_at.is_(None),
                TenantInvitation.revoked_at.is_(None),
                TenantInvitation.expires_at > now,
            )
            windowed_stmt = windowed_stmt.where(*predicates)
            count_stmt = count_stmt.where(*predicates)

        scope = ExplicitTenant(tenant_id=tenant_id, reason="invitations:list")
        rows_res = await execute_scoped(
            windowed_stmt.offset(offset).limit(per_page),
            db=self.db,
            model=TenantInvitation,
            scope=scope,
        )
        rows: Sequence[Any] = rows_res.all()
        if rows:
            invitations = [row[0] for row in rows]
            total = int(rows[0][1])
        elif offset == 0:
            invitations = []
            total = 0
        else:
            total_res = await execute_scoped(count_stmt, db=self.db, model=TenantInvitation, scope=scope)
            invitations = []
            total = int(total_res.scalar() or 0)

        items = [_to_read(inv) for inv in invitations]
        return build_paginated_response(items=items, total=total, page=page, per_page=per_page)

    async def revoke_invitation(
        self,
        *,
        tenant_id: UUID,
        invitation_id: UUID,
        actor_user_id: int,
    ) -> TenantInvitationRead:
        """Revoke a pending invitation inside ``tenant_id``."""
        stmt = select(TenantInvitation).where(TenantInvitation.id == invitation_id)
        res = await execute_scoped(
            stmt,
            db=self.db,
            model=TenantInvitation,
            scope=ExplicitTenant(tenant_id=tenant_id, reason="invitations:revoke"),
        )
        invitation = res.scalar_one_or_none()
        if invitation is None:
            raise ModelNotFoundError("TenantInvitation", invitation_id)

        if invitation.accepted_at is not None:
            raise ValidationError("Cannot revoke an invitation that has already been accepted.")

        if invitation.revoked_at is None:
            invitation.revoked_at = datetime.now(UTC)
            await self.db.commit()
            await self.db.refresh(invitation)

            await audit(
                action="tenant.invitation.revoked",
                entity_type="tenant_invitation",
                entity_id=str(invitation.id),
                tenant_id=tenant_id,
                user_id=actor_user_id,
                details={"email": invitation.email},
                guarantee=AuditGuarantee.BEST_EFFORT,
            )

        return _to_read(invitation)

    async def accept_invitation(self, data: TenantInvitationAccept) -> TenantInvitationAcceptResponse:
        """Atomically redeem a signed single-use invitation and provision the user + role."""
        try:
            UserCreate.validate_password_complexity(data.password)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        if data.username.lower() in settings.app.RESERVED_USERNAMES:
            raise ValidationError(f"Username '{data.username}' is reserved and cannot be used.")

        token_digest = hash_token(data.token)
        ambient_tenant = get_current_tenant()

        # Phase 1: Locate invitation & target tenant by hashed token (bypass RLS
        # because an unauthenticated invitee does not hold a tenant session yet).
        async with bypass_rls(self.db, reason="Tenant invitation token resolution"):
            inv_lookup = (
                await self.db.execute(
                    select(TenantInvitation).where(TenantInvitation.token_hash == token_digest)
                )
            ).scalar_one_or_none()

            if inv_lookup is None:
                raise ValidationError("Invalid or expired invitation token.")

            target_tenant_id = inv_lookup.tenant_id
            if ambient_tenant and ambient_tenant.tenant_id != target_tenant_id:
                raise ValidationError("Invitation does not belong to the requested workspace.")

            tenant = await self.db.get(Tenant, target_tenant_id)
            if tenant is None or not tenant.is_active or is_reserved_tenant(slug=tenant.slug, tenant_id=tenant.id):
                raise ValidationError("Workspace for this invitation is no longer active.")

            tenant_ctx = TenantContext.from_model(tenant)

        # Phase 2: Lock invitation row and create User + UserRole atomically inside
        # the target tenant's RLS context.
        hashed_pw = await get_password_hash(data.password)
        free_tier_id = await self._resolve_free_tier_id()

        with bound_tenant(tenant_ctx):
            async with rls_context(self.db, str(tenant_ctx.tenant_id)):
                locked_inv = (
                    await self.db.execute(
                        select(TenantInvitation)
                        .where(
                            TenantInvitation.id == inv_lookup.id,
                            TenantInvitation.tenant_id == tenant_ctx.tenant_id,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()

                if locked_inv is None:
                    raise ValidationError("Invalid or expired invitation token.")

                status_now = _invitation_status(locked_inv)
                if status_now == "accepted":
                    raise ValidationError("This invitation has already been accepted.")
                if status_now == "revoked":
                    raise ValidationError("This invitation has been revoked.")
                if status_now == "expired":
                    raise ValidationError("This invitation has expired.")

                dup_stmt = select(User.id).where(
                    or_(
                        func.lower(User.email) == locked_inv.email.lower(),
                        func.lower(User.username) == data.username.lower(),
                    ),
                    User.is_deleted.is_(False),
                )
                dup_user = (
                    await execute_scoped(
                        dup_stmt,
                        db=self.db,
                        model=User,
                        scope=ExplicitTenant(tenant_id=tenant_ctx.tenant_id, reason="invitations:accept_dup_check"),
                    )
                ).scalar_one_or_none()
                if dup_user is not None:
                    raise DuplicateError(
                        "credentials", message="An account with these credentials already exists in this workspace."
                    )

                new_user = User(
                    tenant_id=tenant_ctx.tenant_id,
                    name=data.name.strip(),
                    username=data.username.strip().lower(),
                    email=locked_inv.email.strip().lower(),
                    hashed_password=hashed_pw,
                    is_active=True,
                    is_email_verified=True,
                )
                new_user.tier_id = free_tier_id
                self.db.add(new_user)
                try:
                    await self.db.flush()
                except IntegrityError as exc:
                    await self.db.rollback()
                    raise DuplicateError(
                        "credentials", message="An account with these credentials already exists in this workspace."
                    ) from exc

                assigned_role_id: int | None = None
                if locked_inv.role_id is not None:
                    role_res = await execute_scoped(
                        select(Role.id).where(Role.id == locked_inv.role_id),
                        db=self.db,
                        model=Role,
                        scope=ExplicitTenant(tenant_id=tenant_ctx.tenant_id, reason="invitations:accept_role_verify"),
                    )
                    if role_res.scalar_one_or_none() is not None:
                        self.db.add(
                            UserRole(
                                user_id=new_user.id,
                                tenant_id=tenant_ctx.tenant_id,
                                role_id=locked_inv.role_id,
                            )
                        )
                        assigned_role_id = locked_inv.role_id

                # P1-5 (11.3): Provision an explicit active TenantMembership row
                # alongside User + UserRole so list_user_workspaces and multi-org
                # workspace switching reflect the invited user's assigned role.
                self.db.add(
                    TenantMembership(
                        tenant_id=tenant_ctx.tenant_id,
                        user_id=new_user.id,
                        role_id=assigned_role_id,
                        status=MembershipStatus.ACTIVE.value,
                        is_default=True,
                    )
                )

                locked_inv.accepted_at = datetime.now(UTC)
                await self.db.commit()

                user_id = new_user.id
                user_email = new_user.email
                user_username = new_user.username

        await audit(
            action="tenant.invitation.accepted",
            entity_type="tenant_invitation",
            entity_id=str(inv_lookup.id),
            tenant_id=tenant_ctx.tenant_id,
            user_id=user_id,
            details={"email": user_email, "role_id": assigned_role_id},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

        return TenantInvitationAcceptResponse(
            user_id=user_id,
            tenant_id=tenant_ctx.tenant_id,
            tenant_slug=tenant_ctx.tenant_slug,
            email=user_email,
            username=user_username,
            role_id=assigned_role_id,
        )

    async def _resolve_free_tier_id(self) -> int | None:
        free_name = settings.billing.DEFAULT_FREE_TIER_NAME.strip().lower()
        res = await self.db.execute(select(Tier.id).where(func.lower(Tier.name) == free_name))
        tier_id = res.scalar_one_or_none()
        return int(tier_id) if tier_id is not None else None


__all__ = ["TenantInvitationService"]
