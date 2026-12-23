"""Behavioral & security verification suite for Phase 4.4.4 (Multi-Org Membership)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401
from src.app.core.db.database import Base
from src.app.core.security.jwt_utils import decode_verified_token
from src.app.modules.rbac.models import Role, UserRole
from src.app.modules.tenants import (
    MembershipStatus,
    TenantMembershipCreate,
    TenantMembershipService,
    TenantMembershipUpdate,
    tenants_router,
)
from src.app.modules.tenants.models import Tenant
from src.app.modules.users.models import User
from src.app.shared.exceptions import DuplicateError, ModelNotFoundError


@asynccontextmanager
async def _noop_bypass_rls(session, *, reason: str, user_id: str | None = None):
    yield session


@pytest.fixture
async def multi_org_world():
    """In-memory async SQLite DB with 3 tenants (Acme, Beta, Gamma-inactive), roles, and a user."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        acme = Tenant(name="Acme Corp", slug="acme", is_active=True)
        beta = Tenant(name="Beta Labs", slug="beta", is_active=True)
        gamma = Tenant(name="Gamma Inactive", slug="gamma", is_active=False)
        session.add_all([acme, beta, gamma])
        await session.flush()

        user = User(
            tenant_id=acme.id,
            name="Alice MultiOrg",
            username="alice_multi",
            email="alice@acme.example",
            hashed_password="$2b$12$fakehashedpassword",
            is_active=True,
            is_email_verified=True,
        )
        role_acme_admin = Role(tenant_id=acme.id, name="Acme Admin", description=None)
        role_beta_editor = Role(tenant_id=beta.id, name="Beta Editor", description=None)
        role_beta_viewer = Role(tenant_id=beta.id, name="Beta Viewer", description=None)
        session.add_all([user, role_acme_admin, role_beta_editor, role_beta_viewer])
        await session.commit()
        for obj in (acme, beta, gamma, user, role_acme_admin, role_beta_editor, role_beta_viewer):
            await session.refresh(obj)

        yield session, acme, beta, gamma, user, role_acme_admin, role_beta_editor, role_beta_viewer

    await engine.dispose()


class TestP444TenantMembershipCRUDAndRoleSync:
    @pytest.mark.asyncio
    async def test_add_update_remove_member_syncs_user_roles_and_enforces_tenant_boundaries(
        self, multi_org_world
    ) -> None:
        session, acme, beta, _gamma, user, role_acme_admin, role_beta_editor, role_beta_viewer = multi_org_world
        svc = TenantMembershipService(session)

        with (
            patch("src.app.modules.tenants.membership_service.bypass_rls", _noop_bypass_rls),
            patch("src.app.modules.tenants.membership_service.audit", new_callable=AsyncMock),
        ):
            # Cross-tenant role assignment is rejected (Acme role cannot be granted inside Beta).
            with pytest.raises(ModelNotFoundError):
                await svc.add_member(
                    tenant_id=beta.id,
                    data=TenantMembershipCreate(user_id=user.id, role_id=role_acme_admin.id),
                    actor_is_superuser=True,
                )

            # Non-superuser tenant admin cannot force-add a user from another tenant (anti-IDOR / enumeration).
            with pytest.raises(ModelNotFoundError):
                await svc.add_member(
                    tenant_id=beta.id,
                    data=TenantMembershipCreate(user_id=user.id, role_id=role_beta_editor.id),
                    actor_user_id=99,
                    actor_is_superuser=False,
                )

            # Superuser grants Alice membership in Beta with Beta Editor role.
            created = await svc.add_member(
                tenant_id=beta.id,
                data=TenantMembershipCreate(user_id=user.id, role_id=role_beta_editor.id),
                actor_user_id=1,
                actor_is_superuser=True,
            )
            assert created["tenant_id"] == beta.id
            assert created["user_id"] == user.id
            assert created["role_id"] == role_beta_editor.id
            assert created["status"] == MembershipStatus.ACTIVE

            # UserRole synchronized for (user, beta, editor).
            roles = list(
                (
                    await session.execute(
                        select(UserRole).where(UserRole.tenant_id == beta.id, UserRole.user_id == user.id)
                    )
                )
                .scalars()
                .all()
            )
            assert [r.role_id for r in roles] == [role_beta_editor.id]

            # Duplicate membership in the same tenant raises DuplicateError.
            with pytest.raises(DuplicateError):
                await svc.add_member(
                    tenant_id=beta.id,
                    data=TenantMembershipCreate(user_id=user.id, role_id=role_beta_viewer.id),
                    actor_is_superuser=True,
                )

            # Updating role replaces the UserRole grant cleanly.
            updated = await svc.update_member(
                tenant_id=beta.id,
                user_id=user.id,
                data=TenantMembershipUpdate(role_id=role_beta_viewer.id, is_default=True),
            )
            assert updated["role_id"] == role_beta_viewer.id
            assert updated["is_default"] is True

            roles_after = list(
                (
                    await session.execute(
                        select(UserRole).where(UserRole.tenant_id == beta.id, UserRole.user_id == user.id)
                    )
                )
                .scalars()
                .all()
            )
            assert [r.role_id for r in roles_after] == [role_beta_viewer.id]

            # Removing membership removes both TenantMembership and Beta's UserRole rows.
            await svc.remove_member(tenant_id=beta.id, user_id=user.id)
            listed = await svc.list_members(tenant_id=beta.id)
            assert listed["total"] == 0
            remaining_roles = list(
                (
                    await session.execute(
                        select(UserRole).where(UserRole.tenant_id == beta.id, UserRole.user_id == user.id)
                    )
                )
                .scalars()
                .all()
            )
            assert remaining_roles == []


class TestP444WorkspaceListingAndSwitching:
    @pytest.mark.asyncio
    async def test_list_workspaces_and_switch_mints_scoped_jwt(self, multi_org_world) -> None:
        session, acme, beta, gamma, user, _role_acme, role_beta_editor, _role_beta_viewer = multi_org_world
        svc = TenantMembershipService(session)

        with (
            patch("src.app.modules.tenants.membership_service.bypass_rls", _noop_bypass_rls),
            patch("src.app.modules.tenants.membership_service.audit", new_callable=AsyncMock),
        ):
            # Add active membership in Beta and active membership in inactive Gamma.
            await svc.add_member(
                tenant_id=beta.id,
                data=TenantMembershipCreate(user_id=user.id, role_id=role_beta_editor.id),
                actor_is_superuser=True,
            )
            await svc.add_member(
                tenant_id=gamma.id,
                data=TenantMembershipCreate(user_id=user.id),
                actor_is_superuser=True,
            )

            # Listing returns home Acme (additive back-compat) + active Beta, excludes inactive Gamma.
            workspaces = await svc.list_user_workspaces(user_id=user.id)
            slugs = {w["tenant_slug"] for w in workspaces["items"]}
            assert slugs == {"acme", "beta"}
            beta_entry = next(w for w in workspaces["items"] if w["tenant_slug"] == "beta")
            assert beta_entry["role_name"] == "Beta Editor"

            # Switching into Beta mints a verified JWT scoped to Beta's tenant_id.
            switched = await svc.switch_workspace(user_id=user.id, target_tenant_id=beta.id)
            assert switched["tenant_id"] == beta.id
            assert switched["tenant_slug"] == "beta"
            assert switched["token_type"] == "bearer"
            payload = await decode_verified_token(switched["access_token"])
            assert payload is not None
            assert payload["sub"] == "alice_multi"
            assert payload["tenant_id"] == str(beta.id)

            # Switching into inactive Gamma is refused with soft-404.
            with pytest.raises(ModelNotFoundError):
                await svc.switch_workspace(user_id=user.id, target_tenant_id=gamma.id)

            # Suspending Beta membership blocks switching into Beta, removes UserRole, and hides it from listing.
            await svc.update_member(
                tenant_id=beta.id,
                user_id=user.id,
                data=TenantMembershipUpdate(status=MembershipStatus.SUSPENDED),
            )
            with pytest.raises(ModelNotFoundError):
                await svc.switch_workspace(user_id=user.id, target_tenant_id=beta.id)

            beta_roles_after_suspend = list(
                (
                    await session.execute(
                        select(UserRole).where(UserRole.tenant_id == beta.id, UserRole.user_id == user.id)
                    )
                )
                .scalars()
                .all()
            )
            assert beta_roles_after_suspend == []

            after_suspend = await svc.list_user_workspaces(user_id=user.id)
            assert {w["tenant_slug"] for w in after_suspend["items"]} == {"acme"}

            # Explicit suspended membership on home tenant also hides it from list_user_workspaces.
            await svc.add_member(
                tenant_id=acme.id,
                data=TenantMembershipCreate(user_id=user.id),
                actor_is_superuser=True,
            )
            await svc.update_member(
                tenant_id=acme.id,
                user_id=user.id,
                data=TenantMembershipUpdate(status=MembershipStatus.SUSPENDED),
            )
            after_home_suspend = await svc.list_user_workspaces(user_id=user.id)
            assert after_home_suspend["items"] == []

    def test_membership_and_workspace_routes_registered_with_me_before_tenant_id(self) -> None:
        paths = [r.path for r in tenants_router.routes]
        assert paths.index("/tenants/me/workspaces") < paths.index("/tenants/{tenant_id}")
        assert paths.index("/tenants/me/switch") < paths.index("/tenants/{tenant_id}")

        methods_paths = {(m, r.path) for r in tenants_router.routes for m in getattr(r, "methods", set())}
        assert ("GET", "/tenants/me/workspaces") in methods_paths
        assert ("POST", "/tenants/me/switch") in methods_paths
        assert ("GET", "/tenants/{tenant_id}/memberships") in methods_paths
        assert ("POST", "/tenants/{tenant_id}/memberships") in methods_paths
        assert ("PATCH", "/tenants/{tenant_id}/memberships/{user_id}") in methods_paths
        assert ("DELETE", "/tenants/{tenant_id}/memberships/{user_id}") in methods_paths

    @pytest.mark.asyncio
    async def test_non_superuser_cannot_assign_system_role_or_exceed_permission_ceiling(self, multi_org_world) -> None:
        from src.app.shared.exceptions import ForbiddenError

        session, acme, _beta, _gamma, user, _role_acme, _role_beta_editor, _role_beta_viewer = multi_org_world
        system_role = Role(tenant_id=acme.id, name="System Owner", description=None, is_system=True)
        session.add(system_role)
        await session.commit()
        await session.refresh(system_role)

        svc = TenantMembershipService(session)
        with (
            patch("src.app.modules.tenants.membership_service.bypass_rls", _noop_bypass_rls),
            patch("src.app.modules.tenants.membership_service.audit", new_callable=AsyncMock),
        ):
            with pytest.raises(ForbiddenError):
                await svc.add_member(
                    tenant_id=acme.id,
                    data=TenantMembershipCreate(user_id=user.id, role_id=system_role.id),
                    actor_user_id=user.id,
                    actor_is_superuser=False,
                )

    @pytest.mark.asyncio
    async def test_setting_is_default_clears_previous_default(self, multi_org_world) -> None:
        session, acme, beta, _gamma, user, _role_acme, _role_beta_editor, _role_beta_viewer = multi_org_world
        svc = TenantMembershipService(session)
        with (
            patch("src.app.modules.tenants.membership_service.bypass_rls", _noop_bypass_rls),
            patch("src.app.modules.tenants.membership_service.audit", new_callable=AsyncMock),
        ):
            first = await svc.add_member(
                tenant_id=acme.id,
                data=TenantMembershipCreate(user_id=user.id, is_default=True),
                actor_is_superuser=True,
            )
            assert first["is_default"] is True
            second = await svc.add_member(
                tenant_id=beta.id,
                data=TenantMembershipCreate(user_id=user.id, is_default=True),
                actor_is_superuser=True,
            )
            assert second["is_default"] is True
            acme_members = await svc.list_members(tenant_id=acme.id)
            assert acme_members["items"][0]["is_default"] is False

    @pytest.mark.asyncio
    async def test_removing_home_tenant_membership_revokes_and_blocks_switch_then_readd_reactivates(
        self, multi_org_world
    ) -> None:
        """P0-B (11.1): removing a user from their home tenant must not fall back to User.tenant_id."""
        session, acme, beta, _gamma, user, role_acme_admin, _role_beta_editor, _role_beta_viewer = multi_org_world
        svc = TenantMembershipService(session)

        with (
            patch("src.app.modules.tenants.membership_service.bypass_rls", _noop_bypass_rls),
            patch("src.app.modules.tenants.membership_service.audit", new_callable=AsyncMock),
        ):
            await svc.add_member(
                tenant_id=acme.id,
                data=TenantMembershipCreate(user_id=user.id, role_id=role_acme_admin.id, is_default=True),
                actor_is_superuser=True,
            )
            await svc.add_member(
                tenant_id=beta.id,
                data=TenantMembershipCreate(user_id=user.id),
                actor_is_superuser=True,
            )

            # Evict user from their home tenant (acme).
            await svc.remove_member(tenant_id=acme.id, user_id=user.id, actor_is_superuser=True)

            # Home-tenant row is transitioned to REVOKED (not hard-deleted), blocking fallback.
            members = await svc.list_members(tenant_id=acme.id, actor_is_superuser=True)
            assert members["total"] == 1
            assert members["items"][0]["status"] == MembershipStatus.REVOKED
            assert members["items"][0]["role_id"] is None
            assert members["items"][0]["is_default"] is False

            # Home tenant no longer appears in list_user_workspaces and switch_workspace refuses it.
            workspaces = await svc.list_user_workspaces(user_id=user.id)
            assert {w["tenant_slug"] for w in workspaces["items"]} == {"beta"}
            with pytest.raises(ModelNotFoundError):
                await svc.switch_workspace(user_id=user.id, target_tenant_id=acme.id)

            # Re-adding the evicted user to their home tenant reactivates the revoked row cleanly.
            reactivated = await svc.add_member(
                tenant_id=acme.id,
                data=TenantMembershipCreate(user_id=user.id, role_id=role_acme_admin.id, is_default=True),
                actor_is_superuser=True,
            )
            assert reactivated["status"] == MembershipStatus.ACTIVE
            assert reactivated["role_id"] == role_acme_admin.id
            assert reactivated["is_default"] is True

            workspaces_after = await svc.list_user_workspaces(user_id=user.id)
            assert {w["tenant_slug"] for w in workspaces_after["items"]} == {"acme", "beta"}
            switched = await svc.switch_workspace(user_id=user.id, target_tenant_id=acme.id)
            assert switched["tenant_id"] == acme.id
