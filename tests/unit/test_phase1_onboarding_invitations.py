"""End-to-end behavioral & DB integration tests for P1.7 (Workspace Signup + Team Invitations)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import src.app.models  # noqa: F401 — register every ORM mapper
from src.app.core.config import settings
from src.app.core.db.database import Base
from src.app.core.rbac.dependencies import get_user_permissions
from src.app.core.rbac.permissions import Permission as PermissionEnum
from src.app.core.tenancy.context import TenantContext
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.middleware.tenant import is_path_exempt
from src.app.modules.auth.schemas import WorkspaceSignupRequest
from src.app.modules.auth.services.workspace_signup import WorkspaceSignupService
from src.app.modules.billing.models import SubscriptionPlan, UserSubscription
from src.app.modules.notifications.service import NotificationService
from src.app.modules.rbac.models import Permission, Role, UserRole
from src.app.modules.tenants.invitations_service import TenantInvitationService
from src.app.modules.tenants.models import Tenant, TenantInvitation
from src.app.modules.tenants.schemas import TenantInvitationAccept, TenantInvitationCreate
from src.app.modules.tiers.models import Tier
from src.app.modules.users.models import User
from src.app.shared.exceptions import DuplicateError, ForbiddenError, ValidationError


@pytest.fixture
async def onboarding_db() -> AsyncSession:
    """Fresh in-memory async DB with full schema, permission catalog, and Free tier."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        session.add(Tier(name="free"))
        for perm in PermissionEnum:
            session.add(Permission(slug=perm.value, description=perm.name.replace("_", " ").title()))
        await session.commit()
        yield session

    await engine.dispose()


class TestP17SelfServeWorkspaceAndInvitations:
    def test_onboarding_endpoints_are_tenant_middleware_exempt(self) -> None:
        assert is_path_exempt("/api/v1/account/signup-workspace") is True
        assert is_path_exempt("/api/v1/invitations/accept") is True
        assert is_path_exempt("/api/v1/invitations") is False

    @pytest.mark.asyncio
    async def test_workspace_signup_is_disabled_by_default(self, onboarding_db: AsyncSession) -> None:
        svc = WorkspaceSignupService()
        req = WorkspaceSignupRequest(
            workspace_name="Acme Corp",
            workspace_slug="acme-corp",
            name="Alice Founder",
            username="alicefounder",
            email="alice@acme.org",
            password="Str0ng!Password123",
        )
        with (
            patch.object(settings.auth, "AUTH_SELF_SERVE_WORKSPACE_SIGNUP", False),
            pytest.raises(ForbiddenError, match="disabled"),
        ):
            await svc.signup_workspace(onboarding_db, req)

    @pytest.mark.asyncio
    async def test_full_b2b_onboarding_invite_accept_and_rbac_flow(self, onboarding_db: AsyncSession) -> None:
        signup_svc = WorkspaceSignupService()
        invite_svc = TenantInvitationService(onboarding_db)

        req = WorkspaceSignupRequest(
            workspace_name="Acme Workspace",
            workspace_slug="acme-ws",
            name="Alice Owner",
            username="aliceowner",
            email="alice@acme.org",
            password="Str0ng!Password123",
        )

        with (
            patch.object(settings.auth, "AUTH_SELF_SERVE_WORKSPACE_SIGNUP", True),
            patch("src.app.modules.auth.services.workspace_signup.audit", AsyncMock()),
            patch("src.app.modules.auth.services.workspace_signup.cache_client.delete", AsyncMock()),
            patch("src.app.modules.auth.services.workspace_signup.publish_tenant_l1_invalidation", AsyncMock()),
        ):
            created = await signup_svc.signup_workspace(onboarding_db, req)

        assert created.tenant_slug == "acme-ws"
        assert set(created.default_roles) == {"Owner", "Admin", "Member"}
        assert created.subscription_id is not None

        # Verify tenant, owner, free plan, active subscription, and owner permissions in DB
        tenant = await onboarding_db.get(Tenant, created.tenant_id)
        assert tenant is not None and tenant.is_active is True
        owner = await onboarding_db.get(User, created.user_id)
        assert owner is not None and owner.tenant_id == created.tenant_id
        sub = await onboarding_db.get(UserSubscription, created.subscription_id)
        assert sub is not None and sub.status == "active"
        plan = await onboarding_db.get(SubscriptionPlan, sub.subscription_plan_id)
        assert plan is not None and plan.price_monthly_cents == 0

        tenant_ctx = TenantContext.from_model(tenant)
        with bound_tenant(tenant_ctx):
            owner_perms = await get_user_permissions(owner.id, tenant.id, onboarding_db)
            assert PermissionEnum.USERS_MANAGE.value in owner_perms
            assert PermissionEnum.MANAGE_BILLING.value in owner_perms

            # Look up the assignable Member role
            member_role = (
                await onboarding_db.execute(
                    select(Role).where(Role.tenant_id == tenant.id, Role.name == "Member")
                )
            ).scalar_one()

            # Owner invites teammate as Member
            with (
                patch("src.app.modules.tenants.invitations_service.request_notification", AsyncMock()) as notif_spy,
                patch("src.app.modules.tenants.invitations_service.audit", AsyncMock()),
            ):
                invite = await invite_svc.create_invitation(
                    tenant_id=tenant.id,
                    tenant_name=tenant.name,
                    inviter_user_id=owner.id,
                    inviter_is_superuser=False,
                    data=TenantInvitationCreate(email="bob@acme.org", role_id=member_role.id, expires_in_hours=48),
                )

            assert invite.status == "pending"
            assert invite.email == "bob@acme.org"
            assert invite.role_id == member_role.id
            notif_spy.assert_awaited_once()
            assert notif_spy.await_args.kwargs["template_name"] == "invitation"

            # Raw token is never stored in DB
            stored_inv = await onboarding_db.get(TenantInvitation, invite.id)
            assert stored_inv is not None
            assert stored_inv.token_hash != invite.invitation_token

            listing = await invite_svc.list_invitations(tenant_id=tenant.id, pending_only=True)
            assert listing["total"] == 1

        # Invitee accepts invitation outside any ambient tenant context
        with patch("src.app.modules.tenants.invitations_service.audit", AsyncMock()):
            accepted = await invite_svc.accept_invitation(
                TenantInvitationAccept(
                    token=invite.invitation_token,
                    name="Bob Teammate",
                    username="bobteammate",
                    password="Str0ng!Password456",
                )
            )

        assert accepted.tenant_id == tenant.id
        assert accepted.email == "bob@acme.org"
        assert accepted.role_id == member_role.id

        # Teammate inherits exact Member permissions (not Owner/Billing)
        with bound_tenant(tenant_ctx):
            bob_perms = await get_user_permissions(accepted.user_id, tenant.id, onboarding_db)
            assert PermissionEnum.FILES_WRITE.value in bob_perms
            assert PermissionEnum.MANAGE_BILLING.value not in bob_perms
            assert PermissionEnum.USERS_MANAGE.value not in bob_perms

            # Replay of accepted token must fail
            with pytest.raises(ValidationError, match="already been accepted"):
                await invite_svc.accept_invitation(
                    TenantInvitationAccept(
                        token=invite.invitation_token,
                        name="Bob Replay",
                        username="bobreplay",
                        password="Str0ng!Password456",
                    )
                )

    @pytest.mark.asyncio
    async def test_invitation_permission_ceiling_and_revocation_and_expiry(
        self, onboarding_db: AsyncSession
    ) -> None:
        signup_svc = WorkspaceSignupService()
        invite_svc = TenantInvitationService(onboarding_db)

        with (
            patch.object(settings.auth, "AUTH_SELF_SERVE_WORKSPACE_SIGNUP", True),
            patch("src.app.modules.auth.services.workspace_signup.audit", AsyncMock()),
            patch("src.app.modules.auth.services.workspace_signup.cache_client.delete", AsyncMock()),
            patch("src.app.modules.auth.services.workspace_signup.publish_tenant_l1_invalidation", AsyncMock()),
        ):
            ws = await signup_svc.signup_workspace(
                onboarding_db,
                WorkspaceSignupRequest(
                    workspace_name="Beta Org",
                    workspace_slug="beta-org",
                    name="Owner One",
                    username="ownerone",
                    email="owner@beta.org",
                    password="Str0ng!Password123",
                ),
            )

        tenant = await onboarding_db.get(Tenant, ws.tenant_id)
        assert tenant is not None
        tenant_ctx = TenantContext.from_model(tenant)

        with bound_tenant(tenant_ctx):
            roles = {
                r.name: r
                for r in (
                    await onboarding_db.execute(select(Role).where(Role.tenant_id == tenant.id))
                ).scalars().all()
            }

            # Non-superuser cannot invite with system role (Owner)
            with pytest.raises(ForbiddenError, match="System roles"):
                await invite_svc.create_invitation(
                    tenant_id=tenant.id,
                    tenant_name=tenant.name,
                    inviter_user_id=ws.user_id,
                    inviter_is_superuser=False,
                    data=TenantInvitationCreate(email="sys@beta.org", role_id=roles["Owner"].id),
                )

            # Member user (without Admin perms) cannot invite with Admin role
            low_user = User(
                tenant_id=tenant.id,
                name="Low User",
                username="lowuser",
                email="low@beta.org",
                hashed_password="x",
                is_active=True,
            )
            onboarding_db.add(low_user)
            await onboarding_db.flush()
            onboarding_db.add(UserRole(user_id=low_user.id, tenant_id=tenant.id, role_id=roles["Member"].id))
            await onboarding_db.commit()

            with pytest.raises(ForbiddenError, match="permissions you do not hold"):
                await invite_svc.create_invitation(
                    tenant_id=tenant.id,
                    tenant_name=tenant.name,
                    inviter_user_id=low_user.id,
                    inviter_is_superuser=False,
                    data=TenantInvitationCreate(email="escalate@beta.org", role_id=roles["Admin"].id),
                )

            # Revoked invitation cannot be accepted
            with (
                patch("src.app.modules.tenants.invitations_service.request_notification", AsyncMock()),
                patch("src.app.modules.tenants.invitations_service.audit", AsyncMock()),
            ):
                inv = await invite_svc.create_invitation(
                    tenant_id=tenant.id,
                    tenant_name=tenant.name,
                    inviter_user_id=ws.user_id,
                    inviter_is_superuser=False,
                    data=TenantInvitationCreate(email="revoked@beta.org", role_id=roles["Member"].id),
                )
                revoked = await invite_svc.revoke_invitation(
                    tenant_id=tenant.id, invitation_id=inv.id, actor_user_id=ws.user_id
                )
                assert revoked.status == "revoked"

            with pytest.raises(ValidationError, match="revoked"):
                await invite_svc.accept_invitation(
                    TenantInvitationAccept(
                        token=inv.invitation_token,
                        name="Revoked User",
                        username="revokeduser",
                        password="Str0ng!Password123",
                    )
                )

            # Expired invitation cannot be accepted
            with (
                patch("src.app.modules.tenants.invitations_service.request_notification", AsyncMock()),
                patch("src.app.modules.tenants.invitations_service.audit", AsyncMock()),
            ):
                inv2 = await invite_svc.create_invitation(
                    tenant_id=tenant.id,
                    tenant_name=tenant.name,
                    inviter_user_id=ws.user_id,
                    inviter_is_superuser=False,
                    data=TenantInvitationCreate(email="expired@beta.org", role_id=roles["Member"].id),
                )
            row2 = await onboarding_db.get(TenantInvitation, inv2.id)
            assert row2 is not None
            row2.expires_at = datetime.now(UTC) - timedelta(hours=1)
            await onboarding_db.commit()

            with pytest.raises(ValidationError, match="expired"):
                await invite_svc.accept_invitation(
                    TenantInvitationAccept(
                        token=inv2.invitation_token,
                        name="Expired User",
                        username="expireduser",
                        password="Str0ng!Password123",
                    )
                )

    @pytest.mark.asyncio
    async def test_reserved_and_duplicate_workspace_slugs_rejected(self, onboarding_db: AsyncSession) -> None:
        svc = WorkspaceSignupService()
        with patch.object(settings.auth, "AUTH_SELF_SERVE_WORKSPACE_SIGNUP", True):
            with pytest.raises(ValidationError, match="reserved"):
                await svc.signup_workspace(
                    onboarding_db,
                    WorkspaceSignupRequest(
                        workspace_name="System",
                        workspace_slug="system",
                        name="Bad Actor",
                        username="badactor",
                        email="bad@acme.org",
                        password="Str0ng!Password123",
                    ),
                )

            with (
                patch("src.app.modules.auth.services.workspace_signup.audit", AsyncMock()),
                patch("src.app.modules.auth.services.workspace_signup.cache_client.delete", AsyncMock()),
                patch("src.app.modules.auth.services.workspace_signup.publish_tenant_l1_invalidation", AsyncMock()),
            ):
                await svc.signup_workspace(
                    onboarding_db,
                    WorkspaceSignupRequest(
                        workspace_name="Unique Co",
                        workspace_slug="unique-co",
                        name="Founder One",
                        username="founderone",
                        email="one@unique.org",
                        password="Str0ng!Password123",
                    ),
                )
                with pytest.raises(DuplicateError):
                    await svc.signup_workspace(
                        onboarding_db,
                        WorkspaceSignupRequest(
                            workspace_name="Unique Co 2",
                            workspace_slug="unique-co",
                            name="Founder Two",
                            username="foundertwo",
                            email="two@unique.org",
                            password="Str0ng!Password123",
                        ),
                    )

    @pytest.mark.asyncio
    async def test_invitation_email_template_renders_cleanly(self, onboarding_db: AsyncSession) -> None:
        notif_svc = NotificationService(onboarding_db)
        with (
            patch("src.app.modules.notifications.service.get_cached_template", AsyncMock(return_value=None)),
            patch("src.app.modules.notifications.service.store_cached_template", AsyncMock()),
        ):
            subject, html = await notif_svc.render_template(
                tenant_id=None,
                template_name="invitation",
                context={
                    "tenant_name": "Acme Workspace",
                    "invite_url": "http://localhost/accept-invitation?token=tok123",
                    "expires_hours": 72,
                    "role_name": "Member",
                },
            )
        assert subject == "Invitation"
        assert "Acme Workspace" in html
        assert "Member" in html
        assert "http://localhost/accept-invitation?token=tok123" in html
