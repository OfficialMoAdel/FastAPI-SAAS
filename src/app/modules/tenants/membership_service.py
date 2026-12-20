"""Multi-Org Membership (tenant_memberships) & cross-workspace switching service (P4.4.4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.config import settings
from src.app.core.db.rls import bypass_rls
from src.app.core.db.scoped import execute_scoped
from src.app.core.logger import get_logger
from src.app.core.security import create_access_token
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.modules.audit_logs import AuditGuarantee, audit
from src.app.modules.rbac import Role, UserRole
from src.app.modules.tenants.membership_schemas import (
    MembershipStatus,
    TenantMembershipCreate,
    TenantMembershipUpdate,
)
from src.app.modules.tenants.models import Tenant, TenantMembership
from src.app.modules.users import User
from src.app.shared.exceptions import DuplicateError, ModelNotFoundError

logger = get_logger(__name__)


def _serialize_membership(row: TenantMembership) -> dict[str, Any]:
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "user_id": row.user_id,
        "role_id": row.role_id,
        "status": MembershipStatus(row.status),
        "is_default": row.is_default,
        "joined_at": row.joined_at,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


class TenantMembershipService:
    """Manages per-tenant user memberships and cross-workspace switching.

    Deliberately does not inherit ``BaseService`` because membership mutations
    synchronize ``user_roles`` and cross-tenant workspace queries run under
    explicit RLS bypass/scope boundaries rather than single-model CRUD.
    """

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def _validate_role_in_tenant(self, tenant_id: UUID, role_id: int) -> Role:
        scope = ExplicitTenant(tenant_id=tenant_id, reason="memberships:validate_role")
        role: Role | None = (
            await execute_scoped(
                select(Role).where(Role.id == role_id),
                db=self.db,
                model=Role,
                scope=scope,
            )
        ).scalar_one_or_none()
        if role is None:
            raise ModelNotFoundError("Role", role_id)
        return role

    async def _sync_user_role(
        self,
        *,
        tenant_id: UUID,
        user_id: int,
        old_role_id: int | None,
        new_role_id: int | None,
    ) -> None:
        """Keep ``user_roles`` synchronized with a membership's assigned role."""
        if old_role_id is not None and old_role_id != new_role_id:
            await self.db.execute(
                delete(UserRole).where(
                    UserRole.tenant_id == tenant_id,
                    UserRole.user_id == user_id,
                    UserRole.role_id == old_role_id,
                )
            )
        if new_role_id is not None:
            exists = (
                await self.db.execute(
                    select(UserRole).where(
                        UserRole.tenant_id == tenant_id,
                        UserRole.user_id == user_id,
                        UserRole.role_id == new_role_id,
                    )
                )
            ).scalar_one_or_none()
            if exists is None:
                self.db.add(UserRole(user_id=user_id, tenant_id=tenant_id, role_id=new_role_id))

    async def add_member(
        self,
        *,
        tenant_id: UUID,
        data: TenantMembershipCreate,
        actor_user_id: int | None = None,
    ) -> dict[str, Any]:
        """Grant an existing global user membership in ``tenant_id``."""
        async with bypass_rls(self.db, reason="Tenant membership: verify global user exists"):
            user = (
                await self.db.execute(
                    select(User).where(User.id == data.user_id, User.is_deleted.is_(False))
                )
            ).scalar_one_or_none()
        if user is None:
            raise ModelNotFoundError("User", data.user_id)

        if data.role_id is not None:
            await self._validate_role_in_tenant(tenant_id, data.role_id)

        scope = ExplicitTenant(tenant_id=tenant_id, reason="memberships:check_duplicate")
        existing = (
            await execute_scoped(
                select(TenantMembership).where(TenantMembership.user_id == data.user_id),
                db=self.db,
                model=TenantMembership,
                scope=scope,
            )
        ).scalar_one_or_none()
        if existing is not None:
            raise DuplicateError("user_id", str(data.user_id), message="User is already a member of this workspace")

        row = TenantMembership(
            tenant_id=tenant_id,
            user_id=data.user_id,
            role_id=data.role_id,
            status=MembershipStatus.ACTIVE.value,
            is_default=data.is_default,
        )
        self.db.add(row)
        await self._sync_user_role(
            tenant_id=tenant_id,
            user_id=data.user_id,
            old_role_id=None,
            new_role_id=data.role_id,
        )
        await self.db.commit()
        await self.db.refresh(row)

        await audit(
            action="tenant_membership.added",
            entity_type="tenant_membership",
            entity_id=str(row.id),
            tenant_id=tenant_id,
            user_id=actor_user_id,
            details={"member_user_id": data.user_id, "role_id": data.role_id},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )
        return _serialize_membership(row)

    async def list_members(
        self,
        *,
        tenant_id: UUID,
        status: MembershipStatus | None = None,
    ) -> dict[str, Any]:
        """List all memberships within ``tenant_id``."""
        scope = ExplicitTenant(tenant_id=tenant_id, reason="memberships:list_members")
        stmt = select(TenantMembership).order_by(TenantMembership.joined_at.desc())
        if status is not None:
            stmt = stmt.where(TenantMembership.status == status.value)
        rows = list((await execute_scoped(stmt, db=self.db, model=TenantMembership, scope=scope)).scalars().all())
        items = [_serialize_membership(r) for r in rows]
        return {"items": items, "total": len(items)}

    async def _get_membership(self, *, tenant_id: UUID, user_id: int) -> TenantMembership:
        scope = ExplicitTenant(tenant_id=tenant_id, reason="memberships:get_member")
        row: TenantMembership | None = (
            await execute_scoped(
                select(TenantMembership).where(TenantMembership.user_id == user_id),
                db=self.db,
                model=TenantMembership,
                scope=scope,
            )
        ).scalar_one_or_none()
        if row is None:
            raise ModelNotFoundError("TenantMembership", user_id)
        return row

    async def update_member(
        self,
        *,
        tenant_id: UUID,
        user_id: int,
        data: TenantMembershipUpdate,
        actor_user_id: int | None = None,
    ) -> dict[str, Any]:
        """Update a member's role, status, or default flag inside ``tenant_id``."""
        row = await self._get_membership(tenant_id=tenant_id, user_id=user_id)
        fields = data.model_dump(exclude_unset=True)

        old_role_id = row.role_id
        if "role_id" in fields:
            new_role_id = fields["role_id"]
            if new_role_id is not None:
                await self._validate_role_in_tenant(tenant_id, new_role_id)
            row.role_id = new_role_id
            await self._sync_user_role(
                tenant_id=tenant_id,
                user_id=user_id,
                old_role_id=old_role_id,
                new_role_id=new_role_id,
            )
        if "status" in fields and fields["status"] is not None:
            status_val = fields["status"]
            row.status = status_val.value if isinstance(status_val, MembershipStatus) else str(status_val)
        if "is_default" in fields and fields["is_default"] is not None:
            row.is_default = bool(fields["is_default"])

        row.updated_at = datetime.now(UTC)
        await self.db.commit()
        await self.db.refresh(row)

        await audit(
            action="tenant_membership.updated",
            entity_type="tenant_membership",
            entity_id=str(row.id),
            tenant_id=tenant_id,
            user_id=actor_user_id,
            details={"member_user_id": user_id, "updated_fields": sorted(fields.keys())},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )
        return _serialize_membership(row)

    async def remove_member(
        self,
        *,
        tenant_id: UUID,
        user_id: int,
        actor_user_id: int | None = None,
    ) -> None:
        """Remove a user's membership and per-tenant role grants from ``tenant_id``."""
        row = await self._get_membership(tenant_id=tenant_id, user_id=user_id)
        membership_id = row.id
        await self.db.execute(
            delete(UserRole).where(UserRole.tenant_id == tenant_id, UserRole.user_id == user_id)
        )
        await self.db.delete(row)
        await self.db.commit()

        await audit(
            action="tenant_membership.removed",
            entity_type="tenant_membership",
            entity_id=str(membership_id),
            tenant_id=tenant_id,
            user_id=actor_user_id,
            details={"member_user_id": user_id},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

    async def list_user_workspaces(self, *, user_id: int) -> dict[str, Any]:
        """List all active workspaces a user can switch into (includes home tenant for back-compat)."""
        async with bypass_rls(self.db, reason="Multi-org workspace listing for authenticated user"):
            user = (
                await self.db.execute(
                    select(User).where(User.id == user_id, User.is_deleted.is_(False), User.is_active.is_(True))
                )
            ).scalar_one_or_none()
            if user is None:
                raise ModelNotFoundError("User", user_id)

            stmt = (
                select(TenantMembership, Tenant, Role.name)
                .join(Tenant, Tenant.id == TenantMembership.tenant_id)
                .outerjoin(Role, Role.id == TenantMembership.role_id)
                .where(
                    TenantMembership.user_id == user_id,
                    TenantMembership.status == MembershipStatus.ACTIVE.value,
                    Tenant.is_active.is_(True),
                )
                .order_by(TenantMembership.is_default.desc(), TenantMembership.joined_at.asc())
            )
            rows = list((await self.db.execute(stmt)).all())

            seen_tenants: set[UUID] = set()
            items: list[dict[str, Any]] = []
            for membership, tenant, role_name in rows:
                seen_tenants.add(tenant.id)
                items.append(
                    {
                        "tenant_id": tenant.id,
                        "tenant_slug": tenant.slug,
                        "tenant_name": tenant.name,
                        "role_id": membership.role_id,
                        "role_name": role_name,
                        "status": MembershipStatus(membership.status),
                        "is_default": membership.is_default,
                        "joined_at": membership.joined_at,
                    }
                )

            # Additive backward compatibility: include user's primary home tenant if active and not yet backfilled.
            if user.tenant_id not in seen_tenants:
                home = (
                    await self.db.execute(
                        select(Tenant).where(Tenant.id == user.tenant_id, Tenant.is_active.is_(True))
                    )
                ).scalar_one_or_none()
                if home is not None:
                    items.insert(
                        0,
                        {
                            "tenant_id": home.id,
                            "tenant_slug": home.slug,
                            "tenant_name": home.name,
                            "role_id": None,
                            "role_name": None,
                            "status": MembershipStatus.ACTIVE,
                            "is_default": not any(i["is_default"] for i in items),
                            "joined_at": user.created_at,
                        },
                    )

        return {"items": items, "total": len(items)}

    async def switch_workspace(
        self,
        *,
        user_id: int,
        target_tenant_id: UUID,
    ) -> dict[str, Any]:
        """Verify active membership in ``target_tenant_id`` and mint a scoped access token."""
        async with bypass_rls(self.db, reason="Multi-org workspace switch verification"):
            user = (
                await self.db.execute(
                    select(User).where(User.id == user_id, User.is_deleted.is_(False), User.is_active.is_(True))
                )
            ).scalar_one_or_none()
            if user is None:
                raise ModelNotFoundError("User", user_id)

            target_tenant = (
                await self.db.execute(
                    select(Tenant).where(Tenant.id == target_tenant_id, Tenant.is_active.is_(True))
                )
            ).scalar_one_or_none()
            if target_tenant is None:
                raise ModelNotFoundError("Tenant", target_tenant_id)

            membership = (
                await self.db.execute(
                    select(TenantMembership).where(
                        TenantMembership.user_id == user_id,
                        TenantMembership.tenant_id == target_tenant_id,
                        TenantMembership.status == MembershipStatus.ACTIVE.value,
                    )
                )
            ).scalar_one_or_none()

            # Allow switching to home tenant even if not yet explicitly backfilled into tenant_memberships,
            # unless an explicit suspended/revoked membership row exists for it.
            if membership is None:
                if user.tenant_id != target_tenant_id:
                    raise ModelNotFoundError("Tenant", target_tenant_id)
                blocked = (
                    await self.db.execute(
                        select(TenantMembership.id).where(
                            TenantMembership.user_id == user_id,
                            TenantMembership.tenant_id == target_tenant_id,
                            TenantMembership.status != MembershipStatus.ACTIVE.value,
                        )
                    )
                ).scalar_one_or_none()
                if blocked is not None:
                    raise ModelNotFoundError("Tenant", target_tenant_id)

        expires_minutes = settings.crypt.ACCESS_TOKEN_EXPIRE_MINUTES
        access_token = await create_access_token(
            data={
                "sub": user.username,
                "tenant_id": str(target_tenant.id),
                "tier_id": user.tier_id,
                "token_version": user.token_version,
            },
            expires_delta=timedelta(minutes=expires_minutes),
        )

        await audit(
            action="tenant_membership.workspace_switched",
            entity_type="tenant",
            entity_id=str(target_tenant.id),
            tenant_id=target_tenant.id,
            user_id=user_id,
            details={"target_slug": target_tenant.slug},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

        return {
            "access_token": access_token,
            "token_type": "bearer",
            "expires_in": int(expires_minutes) * 60,
            "tenant_id": target_tenant.id,
            "tenant_slug": target_tenant.slug,
            "tenant_name": target_tenant.name,
        }


def get_tenant_membership_service(db: AsyncSession) -> TenantMembershipService:
    """Factory for ``TenantMembershipService`` (Depends-free)."""
    return TenantMembershipService(db)


__all__ = ["TenantMembershipService", "get_tenant_membership_service"]
