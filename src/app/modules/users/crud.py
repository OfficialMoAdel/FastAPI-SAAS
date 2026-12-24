from typing import Any
from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from src.app.core.db.scoped import execute_scoped
from src.app.core.db.tenant_crud import TenantAwareCRUD
from src.app.core.tenancy.context import (
    get_current_tenant,  # noqa: F401 — re-exported for legacy callers of this module
)
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.modules.users.models import User
from src.app.modules.users.schemas import UserCreateInternal, UserDelete, UserRead, UserUpdate, UserUpdateInternal


class CRUDUser(TenantAwareCRUD[User, UserCreateInternal, UserUpdate, UserUpdateInternal, UserDelete, UserRead]):
    @staticmethod
    def _user_to_auth_dict(user: User) -> dict[str, Any]:
        """Convert an ORM User (with optional eagerly-loaded tier) to the auth payload dict."""
        user_dict: dict[str, Any] = {
            "id": user.id,
            "created_at": user.created_at,
            "updated_at": user.updated_at,
            "name": user.name,
            "username": user.username,
            "email": user.email,
            "profile_image_url": user.profile_image_url,
            "tenant_id": user.tenant_id,
            "tier_id": user.tier_id,
            "hashed_password": user.hashed_password,
            "is_superuser": user.is_superuser,
            "is_deleted": user.is_deleted,
            "is_active": user.is_active,
            "is_email_verified": user.is_email_verified,
            "token_version": user.token_version,
        }
        if user.tier:
            user_dict["tier"] = {
                "id": user.tier.id,
                "created_at": user.tier.created_at,
                "updated_at": user.tier.updated_at,
                "name": user.tier.name,
            }
        else:
            user_dict["tier"] = None
        return user_dict

    async def get_multi_org_member_with_tier_eager(
        self,
        db: AsyncSession,
        *,
        tenant_id: int | str | UUID | None,
        id: int | None = None,
        username: str | None = None,
        email: str | None = None,
        require_active: bool = False,
        bind_effective_tenant: bool = False,
        include_password: bool = True,
    ) -> dict[str, Any] | None:
        """Fetch a Multi-Org member via active TenantMembership under audited RLS bypass (P0-B 26.1 / P1-3)."""
        if tenant_id is None or (id is None and not username and not email):
            return None

        from src.app.core.db.rls import bypass_rls
        from src.app.modules.tenants.models import TenantMembership

        if id is not None:
            lookup_clause = User.id == id
        elif username is not None:
            lookup_clause = func.lower(User.username) == username.lower()
        else:
            email_val = email or ""
            lookup_clause = func.lower(User.email) == email_val.lower()

        stmt = (
            select(User)
            .options(joinedload(User.tier))
            .join(TenantMembership, TenantMembership.user_id == User.id)
            .where(
                lookup_clause,
                User.is_deleted.is_(False),
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.status == "active",
            )
            .limit(1)
        )
        if require_active:
            stmt = stmt.where(User.is_active.is_(True))

        async with bypass_rls(db, reason="Multi-org member lookup for active workspace membership"):
            result = await db.execute(stmt)
            user = result.unique().scalar_one_or_none()
        if not user:
            return None
        payload = self._user_to_auth_dict(user)
        if bind_effective_tenant:
            payload["tenant_id"] = tenant_id
        if not include_password:
            payload.pop("hashed_password", None)
        return payload

    async def get_user_with_tier_eager(
        self,
        db: AsyncSession,
        *,
        id: int | None = None,
        username: str | None = None,
        email: str | None = None,
        require_active: bool = False,
        tenant_id: int | str | UUID | None = None,
        exclude_revoked_membership: bool = False,
    ) -> dict[str, Any] | None:
        """Get user with tier in single query using LEFT JOIN.

        P1: Direct dict construction for ~30% faster serialization.

        Args:
            db: Database session
            id: User ID to look up
            username: Username to look up (mutually exclusive with email and id)
            email: Email to look up (mutually exclusive with username and id)
            require_active: When True, also require ``User.is_active`` (auth-gated
                reads). Defaults to False so the auth hot paths that enforce
                activity downstream keep their current behavior.
            tenant_id: Explicit tenant scope for worker paths without an active
                tenant context. Ignored when a context tenant is active
                (context always wins — see ``criterion``).

        Returns:
            User dict with tier included, or None if not found

        Security: Respects tenant isolation via tenant context.
        """
        if not id and not username and not email:
            return None

        # Lookup clause built first (case-insensitive on the pre-lowered
        # parameter so the planner can use the functional indexes).
        if id is not None:
            lookup_clause = User.id == id
        elif username is not None:
            lookup_clause = func.lower(User.username) == username.lower()
        else:
            email_val = email or ""
            lookup_clause = func.lower(User.email) == email_val.lower()

        # Tenant filter comes from the ONE seam: criterion resolves the
        # context itself and is fail-closed without one (usernames/emails
        # are only unique per-tenant — no global lookup without a tenant).
        stmt = select(User).options(joinedload(User.tier)).where(lookup_clause, User.is_deleted.is_(False))
        if require_active:
            stmt = stmt.where(User.is_active.is_(True))
        if exclude_revoked_membership:
            # P0-B (R0-27): Removing a user from their home tenant transitions their
            # TenantMembership row to REVOKED while keeping User.tenant_id intact for
            # FK/audit history. Enforce that explicit non-active block row on primary
            # home-tenant auth resolution so removed users cannot log back in.
            from src.app.modules.tenants.models import TenantMembership

            revoked_home_membership = exists(
                select(1).where(
                    TenantMembership.user_id == User.id,
                    TenantMembership.tenant_id == User.tenant_id,
                    TenantMembership.status != "active",
                )
            )
            stmt = stmt.where(~revoked_home_membership)
        scope = ExplicitTenant(tenant_id, reason='legacy-criterion:User') if tenant_id is not None else None
        result = await execute_scoped(stmt, db=db, model=User, scope=scope)
        user = result.unique().scalar_one_or_none()

        if not user:
            return None

        return self._user_to_auth_dict(user)


crud_users = CRUDUser(User)
