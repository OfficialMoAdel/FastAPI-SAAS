"""Multi-Org Membership (tenant_memberships) & cross-workspace switching service (P4.4.4)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from redis.exceptions import RedisError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.config import settings
from src.app.core.db.rls import bypass_rls
from src.app.core.logger import get_logger
from src.app.core.pagination import MAX_PER_PAGE, build_paginated_response, validate_offset_limit
from src.app.core.rbac.dependencies import get_user_permissions, invalidate_user_permissions_cache
from src.app.core.security import create_access_token
from src.app.core.security.multi_org_auth_cache import publish_multi_org_member_auth_invalidation
from src.app.core.tenancy.context import get_current_tenant
from src.app.modules.audit_logs import AuditGuarantee, audit
from src.app.modules.rbac import Permission as PermissionModel
from src.app.modules.rbac import Role, RolePermission, UserRole
from src.app.modules.tenants.membership_schemas import (
    MembershipStatus,
    TenantMembershipCreate,
    TenantMembershipUpdate,
)
from src.app.modules.tenants.models import Tenant, TenantMembership
from src.app.modules.tiers.models import Tier
from src.app.modules.users import InvalidationReason, User
from src.app.modules.users.session_invalidation import invalidate_user_sessions
from src.app.shared.exceptions import DuplicateError, ForbiddenError, ModelNotFoundError, UnauthorizedError

logger = get_logger(__name__)


def resolve_workspace_session_absolute_exp(
    *,
    absolute_exp: float | None = None,
    auth_time: float | None = None,
    iat: float | None = None,
    exp: float | None = None,
) -> float | None:
    """Resolve the absolute session ceiling for a workspace-switch access token.

    Single source of truth shared by ``router.switch_my_workspace`` and
    ``TenantMembershipService.switch_workspace``:
    1. Explicit ``absolute_exp`` claim (modern tokens).
    2. ``auth_time + MAX_SESSION_DURATION_DAYS``.
    3. ``iat + MAX_SESSION_DURATION_DAYS``.
    4. Fail-closed ``exp`` ceiling for legacy tokens missing all session-origin claims.
    """
    if absolute_exp is not None:
        return absolute_exp
    max_session_seconds = settings.crypt.MAX_SESSION_DURATION_DAYS * 86400
    if auth_time is not None:
        return auth_time + max_session_seconds
    if iat is not None:
        return iat + max_session_seconds
    if exp is not None:
        return exp
    return None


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

    def _needs_cross_tenant_bypass(self, tenant_id: UUID, actor_is_superuser: bool) -> bool:
        if not actor_is_superuser:
            return False
        current = get_current_tenant()
        return not current or str(current.tenant_id) != str(tenant_id)

    async def _validate_role_in_tenant(
        self,
        tenant_id: UUID,
        role_id: int,
        *,
        actor_user_id: int | None = None,
        actor_is_superuser: bool = False,
    ) -> Role:
        role: Role | None = (
            await self.db.execute(select(Role).where(Role.id == role_id, Role.tenant_id == tenant_id))
        ).scalar_one_or_none()
        if role is None:
            raise ModelNotFoundError("Role", role_id)
        if not actor_is_superuser:
            if role.is_system:
                raise ForbiddenError(
                    "System roles cannot be assigned via memberships.",
                    reason="system_role",
                )
            if actor_user_id is not None:
                actor_perms = await get_user_permissions(actor_user_id, tenant_id, self.db)
                role_perm_rows = (
                    await self.db.execute(
                        select(PermissionModel.slug)
                        .join(RolePermission, RolePermission.permission_id == PermissionModel.id)
                        .where(RolePermission.role_id == role.id)
                    )
                ).scalars().all()
                role_perms = set(role_perm_rows)
                if not role_perms.issubset(actor_perms):
                    raise ForbiddenError(
                        "Cannot assign a role containing permissions you do not hold.",
                        reason="permission_ceiling",
                    )
        return role

    async def _clear_other_defaults(self, *, user_id: int, keep_tenant_id: UUID) -> None:
        async with bypass_rls(self.db, reason="Tenant membership: enforce single default workspace"):
            await self.db.execute(
                update(TenantMembership)
                .where(
                    TenantMembership.user_id == user_id,
                    TenantMembership.tenant_id != keep_tenant_id,
                    TenantMembership.is_default.is_(True),
                )
                .values(is_default=False)
            )

    async def _invalidate_member_auth_caches(
        self,
        *,
        user_id: int,
        tenant_id: UUID,
        revoke_sessions: bool,
    ) -> None:
        try:
            await publish_multi_org_member_auth_invalidation(user_id=user_id, tenant_id=tenant_id)
            await invalidate_user_permissions_cache(user_id, tenant_id)
            if revoke_sessions:
                async with bypass_rls(self.db, reason="Tenant membership: invalidate revoked member sessions"):
                    await invalidate_user_sessions(
                        self.db,
                        user_id,
                        InvalidationReason.CREDENTIAL_CHANGE,
                        tenant_id=None,
                        flush_permissions=False,
                        commit=True,
                    )
        except (RedisError, OSError, RuntimeError, TimeoutError, ModelNotFoundError) as exc:
            logger.warning(
                "tenant_membership_cache_invalidation_failed",
                user_id=user_id,
                tenant_id=str(tenant_id),
                error=str(exc),
            )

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
        actor_is_superuser: bool = False,
    ) -> dict[str, Any]:
        """Grant a user membership in ``tenant_id``.

        Cross-tenant user provisioning (adding a user whose home tenant differs from
        ``tenant_id``) requires a platform superuser; tenant admins may only manage
        memberships for users already belonging to ``tenant_id`` (external users must
        consent via the invitation flow).
        """
        actor_ref = str(actor_user_id) if actor_user_id is not None else None
        if actor_is_superuser:
            async with bypass_rls(
                self.db,
                reason="Tenant membership: superuser verify global user exists",
                user_id=actor_ref,
            ):
                user = (
                    await self.db.execute(
                        select(User).where(User.id == data.user_id, User.is_deleted.is_(False))
                    )
                ).scalar_one_or_none()
        else:
            user = (
                await self.db.execute(
                    select(User).where(
                        User.id == data.user_id,
                        User.tenant_id == tenant_id,
                        User.is_deleted.is_(False),
                    )
                )
            ).scalar_one_or_none()
        if user is None:
            raise ModelNotFoundError("User", data.user_id)

        async def _execute_add() -> TenantMembership:
            if data.role_id is not None:
                await self._validate_role_in_tenant(
                    tenant_id,
                    data.role_id,
                    actor_user_id=actor_user_id,
                    actor_is_superuser=actor_is_superuser,
                )

            existing = (
                await self.db.execute(
                    select(TenantMembership).where(
                        TenantMembership.tenant_id == tenant_id,
                        TenantMembership.user_id == data.user_id,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                if existing.status != MembershipStatus.REVOKED.value:
                    raise DuplicateError(
                        "user_id",
                        str(data.user_id),
                        message="User is already a member of this workspace",
                    )
                # P0-B (11.1): reactivate a previously revoked home-tenant membership
                # row cleanly instead of failing on the unique constraint.
                if data.is_default:
                    await self._clear_other_defaults(user_id=data.user_id, keep_tenant_id=tenant_id)
                now = datetime.now(UTC)
                existing.status = MembershipStatus.ACTIVE.value
                existing.role_id = data.role_id
                existing.is_default = data.is_default
                existing.joined_at = now
                existing.updated_at = now
                await self._sync_user_role(
                    tenant_id=tenant_id,
                    user_id=data.user_id,
                    old_role_id=None,
                    new_role_id=data.role_id,
                )
                await self.db.commit()
                await self.db.refresh(existing)
                return existing

            if data.is_default:
                await self._clear_other_defaults(user_id=data.user_id, keep_tenant_id=tenant_id)

            new_row = TenantMembership(
                tenant_id=tenant_id,
                user_id=data.user_id,
                role_id=data.role_id,
                status=MembershipStatus.ACTIVE.value,
                is_default=data.is_default,
            )
            self.db.add(new_row)
            await self._sync_user_role(
                tenant_id=tenant_id,
                user_id=data.user_id,
                old_role_id=None,
                new_role_id=data.role_id,
            )
            try:
                await self.db.commit()
            except IntegrityError as exc:
                await self.db.rollback()
                raise DuplicateError(
                    "user_id",
                    str(data.user_id),
                    message="User is already a member of this workspace",
                ) from exc
            await self.db.refresh(new_row)
            return new_row

        if self._needs_cross_tenant_bypass(tenant_id, actor_is_superuser):
            async with bypass_rls(
                self.db,
                reason="Tenant membership: superuser cross-tenant add_member",
                user_id=actor_ref,
            ):
                row = await _execute_add()
        else:
            row = await _execute_add()

        if data.role_id is not None:
            await self._invalidate_member_auth_caches(
                user_id=data.user_id,
                tenant_id=tenant_id,
                revoke_sessions=False,
            )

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
        page: int = 1,
        per_page: int = MAX_PER_PAGE,
        actor_user_id: int | None = None,
        actor_is_superuser: bool = False,
    ) -> dict[str, Any]:
        """List paginated memberships within ``tenant_id`` with deterministic ordering."""
        offset = (page - 1) * per_page
        validate_offset_limit(offset, per_page)

        predicates = [TenantMembership.tenant_id == tenant_id]
        if status is not None:
            predicates.append(TenantMembership.status == status.value)

        total_col = func.count().over().label("total")
        stmt = (
            select(TenantMembership, total_col)
            .where(*predicates)
            .order_by(TenantMembership.joined_at.desc(), TenantMembership.id.desc())
            .offset(offset)
            .limit(per_page)
        )
        count_stmt = select(func.count()).select_from(TenantMembership).where(*predicates)

        async def _execute_page() -> tuple[list[TenantMembership], int]:
            rows: Sequence[Any] = (await self.db.execute(stmt)).all()
            if rows:
                return [row[0] for row in rows], int(rows[0][1])
            if offset == 0:
                return [], 0
            total_val = int((await self.db.execute(count_stmt)).scalar() or 0)
            return [], total_val

        if self._needs_cross_tenant_bypass(tenant_id, actor_is_superuser):
            actor_ref = str(actor_user_id) if actor_user_id is not None else None
            async with bypass_rls(
                self.db,
                reason="Tenant membership: superuser cross-tenant list_members",
                user_id=actor_ref,
            ):
                members, total = await _execute_page()
        else:
            members, total = await _execute_page()

        items = [_serialize_membership(r) for r in members]
        return build_paginated_response(items=items, total=total, page=page, per_page=per_page)

    async def _get_membership(self, *, tenant_id: UUID, user_id: int) -> TenantMembership:
        row: TenantMembership | None = (
            await self.db.execute(
                select(TenantMembership).where(
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.user_id == user_id,
                )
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
        actor_is_superuser: bool = False,
    ) -> dict[str, Any]:
        """Update a member's role, status, or default flag inside ``tenant_id``."""
        fields = data.model_dump(exclude_unset=True)
        actor_ref = str(actor_user_id) if actor_user_id is not None else None

        async def _execute_update() -> tuple[TenantMembership, bool, bool]:
            row = await self._get_membership(tenant_id=tenant_id, user_id=user_id)
            old_role_id = row.role_id
            old_status = row.status
            role_changed = False
            deactivated = False

            if "role_id" in fields:
                new_role_id = fields["role_id"]
                if new_role_id is not None:
                    await self._validate_role_in_tenant(
                        tenant_id,
                        new_role_id,
                        actor_user_id=actor_user_id,
                        actor_is_superuser=actor_is_superuser,
                    )
                row.role_id = new_role_id
                role_changed = new_role_id != old_role_id
                if row.status == MembershipStatus.ACTIVE.value:
                    await self._sync_user_role(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        old_role_id=old_role_id,
                        new_role_id=new_role_id,
                    )
            if "status" in fields and fields["status"] is not None:
                status_val = fields["status"]
                new_status = status_val.value if isinstance(status_val, MembershipStatus) else str(status_val)
                row.status = new_status
                if new_status != MembershipStatus.ACTIVE.value:
                    await self.db.execute(
                        delete(UserRole).where(
                            UserRole.tenant_id == tenant_id,
                            UserRole.user_id == user_id,
                        )
                    )
                    deactivated = True
                elif old_status != MembershipStatus.ACTIVE.value and row.role_id is not None:
                    await self._sync_user_role(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        old_role_id=None,
                        new_role_id=row.role_id,
                    )
                    role_changed = True
            if "is_default" in fields and fields["is_default"] is not None:
                want_default = bool(fields["is_default"])
                if want_default:
                    await self._clear_other_defaults(user_id=user_id, keep_tenant_id=tenant_id)
                row.is_default = want_default

            row.updated_at = datetime.now(UTC)
            await self.db.commit()
            await self.db.refresh(row)
            return row, role_changed, deactivated

        if self._needs_cross_tenant_bypass(tenant_id, actor_is_superuser):
            async with bypass_rls(
                self.db,
                reason="Tenant membership: superuser cross-tenant update_member",
                user_id=actor_ref,
            ):
                row, role_changed, deactivated = await _execute_update()
        else:
            row, role_changed, deactivated = await _execute_update()

        if role_changed or deactivated:
            await self._invalidate_member_auth_caches(
                user_id=user_id,
                tenant_id=tenant_id,
                revoke_sessions=deactivated,
            )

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
        actor_is_superuser: bool = False,
    ) -> None:
        """Remove a user's membership and per-tenant role grants from ``tenant_id``."""
        actor_ref = str(actor_user_id) if actor_user_id is not None else None

        async def _execute_remove() -> UUID:
            row = await self._get_membership(tenant_id=tenant_id, user_id=user_id)
            mid = row.id
            await self.db.execute(
                delete(UserRole).where(UserRole.tenant_id == tenant_id, UserRole.user_id == user_id)
            )
            # P0-B (11.1): Hard-deleting the user's home-tenant membership row lets
            # list_user_workspaces / switch_workspace fall back to User.tenant_id
            # and immediately restore access. Transition home-tenant removals to
            # REVOKED so the explicit block row remains authoritative.
            user_home_tenant_id = (
                await self.db.execute(select(User.tenant_id).where(User.id == user_id))
            ).scalar_one_or_none()
            if user_home_tenant_id is not None and str(user_home_tenant_id) == str(tenant_id):
                row.status = MembershipStatus.REVOKED.value
                row.role_id = None
                row.is_default = False
                row.updated_at = datetime.now(UTC)
            else:
                await self.db.delete(row)
            await self.db.commit()
            return mid

        if self._needs_cross_tenant_bypass(tenant_id, actor_is_superuser):
            async with bypass_rls(
                self.db,
                reason="Tenant membership: superuser cross-tenant remove_member",
                user_id=actor_ref,
            ):
                membership_id = await _execute_remove()
        else:
            membership_id = await _execute_remove()

        await self._invalidate_member_auth_caches(
            user_id=user_id,
            tenant_id=tenant_id,
            revoke_sessions=True,
        )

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

            # Additive backward compatibility: include user's primary home tenant if active
            # and no explicit suspended/revoked membership row blocks it.
            if user.tenant_id not in seen_tenants:
                home_blocked = (
                    await self.db.execute(
                        select(TenantMembership.id).where(
                            TenantMembership.user_id == user_id,
                            TenantMembership.tenant_id == user.tenant_id,
                            TenantMembership.status != MembershipStatus.ACTIVE.value,
                        )
                    )
                ).scalar_one_or_none()
                if home_blocked is None:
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
        auth_time: float | None = None,
        session_id: str | None = None,
        absolute_exp: float | None = None,
        iat: float | None = None,
        exp: float | None = None,
    ) -> dict[str, Any]:
        """Verify active membership in ``target_tenant_id`` and mint a scoped access token."""
        now_ts = datetime.now(UTC).timestamp()
        absolute_exp = resolve_workspace_session_absolute_exp(
            absolute_exp=absolute_exp,
            auth_time=auth_time,
            iat=iat,
            exp=exp,
        )
        if absolute_exp is not None and absolute_exp <= now_ts:
            raise UnauthorizedError("Session has reached its maximum duration; please sign in again.")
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

            tier_name: str | None = None
            if user.tier_id is not None:
                tier_name = (
                    await self.db.execute(select(Tier.name).where(Tier.id == user.tier_id))
                ).scalar_one_or_none()

        expires_minutes = settings.crypt.ACCESS_TOKEN_EXPIRE_MINUTES
        expires_seconds = int(expires_minutes) * 60
        token_claims: dict[str, Any] = {
            "sub": user.username,
            "tenant_id": str(target_tenant.id),
            "tier_id": user.tier_id,
            "token_version": user.token_version,
        }
        if tier_name is not None:
            token_claims["tier_name"] = tier_name
        # Wave 1 P1-8 (R1-65) + P0-6: Carry original interactive-login auth_time,
        # session id, and absolute_exp across workspace switches so passwordless
        # users retain step-up freshness while repeated switches cannot outlive
        # MAX_SESSION_DURATION_DAYS.
        if auth_time is not None:
            token_claims["auth_time"] = auth_time
        if session_id:
            token_claims["sid"] = session_id
        if absolute_exp is not None:
            remaining_seconds = int(absolute_exp - datetime.now(UTC).timestamp())
            if remaining_seconds <= 0:
                raise UnauthorizedError("Session has reached its maximum duration; please sign in again.")
            expires_seconds = min(expires_seconds, remaining_seconds)
            token_claims["absolute_exp"] = absolute_exp
        access_token = await create_access_token(
            data=token_claims,
            expires_delta=timedelta(seconds=expires_seconds),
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
            "expires_in": expires_seconds,
            "tenant_id": target_tenant.id,
            "tenant_slug": target_tenant.slug,
            "tenant_name": target_tenant.name,
        }


def get_tenant_membership_service(db: AsyncSession) -> TenantMembershipService:
    """Factory for ``TenantMembershipService`` (Depends-free)."""
    return TenantMembershipService(db)


__all__ = [
    "TenantMembershipService",
    "get_tenant_membership_service",
    "resolve_workspace_session_absolute_exp",
]
