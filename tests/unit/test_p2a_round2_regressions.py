"""Regression tests for Round 2 Priority 2-A (Auth, RBAC, Tenants & API Keys).

Covers all 5 verified P2-A items from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 25.4: WorkspaceSignupService creates active default TenantMembership, stages verification email
        via outbox, narrows IntegrityError mapping by constraint, and commits outside rls_context
- 26.4: GET /roles bounds skip>=0 and limit<=MAX_PER_PAGE; delete_role invalidates role cache post-commit
- 27.3: TenantService rolls back on IntegrityError in create_tenant, gates L1 publish on L2 success,
        and uses pre-rollback target_slug in update_tenant
- 32.4: API key create/revoke audit records actor_user_id; GET/DELETE /api-keys allow optional user_id
        for USERS_MANAGE admins while defaulting to caller
- 39.4: RESERVED_SLUGS includes "system" from core/tenancy and TenantCreate rejects "--" consecutive hyphens
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.exc import IntegrityError

from src.app.api.deps import get_request_context
from src.app.core.pagination import MAX_PER_PAGE
from src.app.modules.api_keys.router import _get_api_key_service
from src.app.modules.api_keys.router import router as api_keys_router
from src.app.modules.api_keys.schemas import APIKeyCreate
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.auth.models import EmailVerificationToken
from src.app.modules.auth.schemas import WorkspaceSignupRequest
from src.app.modules.auth.services.workspace_signup import WorkspaceSignupService
from src.app.modules.rbac.router import get_role_service
from src.app.modules.rbac.router import router as rbac_router
from src.app.modules.rbac.service import RoleService
from src.app.modules.tenants.models import TenantMembership
from src.app.modules.tenants.schemas import RESERVED_SLUGS, TenantCreate, TenantUpdate
from src.app.modules.tenants.service import TenantService
from src.app.shared.exceptions import DuplicateError

# ---------------------------------------------------------------------------
# 25.4: WorkspaceSignupService membership, verification outbox, narrow IntegrityError, commit placement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_25_4_workspace_signup_creates_membership_verification_and_commits_outside_rls() -> None:
    svc = WorkspaceSignupService()
    added: list[object] = []
    events: list[str] = []

    db = MagicMock()
    exec_none = MagicMock()
    exec_none.scalar_one_or_none.return_value = None
    exec_perms = MagicMock()
    exec_perms.all.return_value = [(1, "users:read")]
    db.execute = AsyncMock(side_effect=[exec_none, exec_none, exec_perms])

    def _add(obj: object) -> None:
        if getattr(obj, "id", None) is None:
            if hasattr(obj, "slug"):
                obj.id = uuid4()  # type: ignore[attr-defined]
            elif hasattr(obj, "username") or hasattr(obj, "billing_interval") or hasattr(obj, "price_monthly_cents"):
                obj.id = 10 + len(added)  # type: ignore[attr-defined]
        added.append(obj)

    def _add_all(objs: list[object]) -> None:
        for i, o in enumerate(objs):
            if getattr(o, "id", None) is None and hasattr(o, "name"):
                o.id = 100 + i  # type: ignore[attr-defined]
            added.append(o)

    db.add = MagicMock(side_effect=_add)
    db.add_all = MagicMock(side_effect=_add_all)
    db.flush = AsyncMock()
    db.commit = AsyncMock(side_effect=lambda: events.append("commit"))
    db.rollback = AsyncMock()

    @asynccontextmanager
    async def _fake_rls(_db, _tid):
        events.append("rls_enter")
        yield
        events.append("rls_exit")

    req = WorkspaceSignupRequest(
        workspace_name="Acme Inc",
        workspace_slug="acme-inc",
        name="Alice",
        username="alice",
        email="alice@acme-corp.com",
        password="StrongPassword123!",
    )

    with (
        patch("src.app.modules.auth.services.workspace_signup.settings.auth.AUTH_SELF_SERVE_WORKSPACE_SIGNUP", True),
        patch("src.app.modules.auth.services.workspace_signup.get_password_hash", AsyncMock(return_value="hashed")),
        patch("src.app.modules.auth.services.workspace_signup.rls_context", _fake_rls),
        patch(
            "src.app.modules.auth.services.workspace_signup.request_notification",
            AsyncMock(),
        ) as mock_notify,
        patch("src.app.modules.auth.services.workspace_signup.cache_client.delete", AsyncMock()),
        patch("src.app.modules.auth.services.workspace_signup.publish_tenant_l1_invalidation", AsyncMock()),
        patch("src.app.modules.auth.services.workspace_signup.audit", AsyncMock()),
    ):
        resp = await svc.signup_workspace(db, req)

    assert resp.tenant_slug == "acme-inc"
    # TenantMembership(active, is_default=True) created
    memberships = [o for o in added if isinstance(o, TenantMembership)]
    assert len(memberships) == 1
    assert memberships[0].status == "active"
    assert memberships[0].is_default is True

    # EmailVerificationToken created and verification email staged via outbox (db=db)
    tokens = [o for o in added if isinstance(o, EmailVerificationToken)]
    assert len(tokens) == 1
    mock_notify.assert_awaited_once()
    assert mock_notify.call_args.kwargs["template_name"] == "email_verification"
    assert mock_notify.call_args.kwargs["db"] is db

    # Commit happens AFTER exiting rls_context
    assert events == ["rls_enter", "rls_exit", "commit"]


@pytest.mark.asyncio
async def test_25_4_workspace_signup_narrows_integrity_error_by_constraint() -> None:
    svc = WorkspaceSignupService()
    db = MagicMock()
    exec_none = MagicMock()
    exec_none.scalar_one_or_none.return_value = None
    exec_perms = MagicMock()
    exec_perms.all.return_value = []
    db.execute = AsyncMock(side_effect=[exec_none, exec_none, exec_perms])
    db.add = MagicMock()
    db.flush = AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("duplicate key uq_user_email_tenant")))
    db.rollback = AsyncMock()

    req = WorkspaceSignupRequest(
        workspace_name="Acme Inc",
        workspace_slug="acme-inc",
        name="Alice",
        username="alice",
        email="alice@acme-corp.com",
        password="StrongPassword123!",
    )

    with (
        patch("src.app.modules.auth.services.workspace_signup.settings.auth.AUTH_SELF_SERVE_WORKSPACE_SIGNUP", True),
        patch("src.app.modules.auth.services.workspace_signup.get_password_hash", AsyncMock(return_value="hashed")),
        pytest.raises(DuplicateError) as exc_info,
    ):
        await svc.signup_workspace(db, req)

    assert exc_info.value.field == "email"
    db.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# 26.4: GET /roles pagination bounds + post-commit cache invalidation in delete_role
# ---------------------------------------------------------------------------


def test_26_4_list_roles_bounds_skip_and_limit() -> None:
    app = FastAPI()
    app.include_router(rbac_router)
    app.dependency_overrides[get_role_service] = lambda: MagicMock()
    for route in rbac_router.routes:
        for dep in getattr(route, "dependencies", []):
            app.dependency_overrides[dep.dependency] = lambda: None
    client = TestClient(app)

    assert client.get("/roles", params={"skip": -1}).status_code == 422
    assert client.get("/roles", params={"limit": MAX_PER_PAGE + 1}).status_code == 422
    assert client.get("/roles", params={"limit": 0}).status_code == 422


@pytest.mark.asyncio
async def test_26_4_delete_role_invalidates_role_cache_after_commit() -> None:
    order: list[str] = []
    db = MagicMock()
    db.delete = AsyncMock()
    db.commit = AsyncMock(side_effect=lambda: order.append("commit"))

    svc = RoleService(db=db, tenant_id=uuid4())
    role = SimpleNamespace(id=5, is_system=False)

    async def _inv_cache(role_id: int) -> None:
        order.append(f"invalidate:{role_id}")

    with (
        patch.object(svc, "get_role", AsyncMock(return_value=role)),
        patch.object(svc, "_enforce_role_permission_ceiling", AsyncMock()),
        patch.object(svc, "_invalidate_role_cache", side_effect=_inv_cache),
        patch("src.app.modules.rbac.service.crud_associations.get_role_affected_user_ids", AsyncMock(return_value=[])),
        patch("src.app.modules.rbac.service.crud_roles.delete_relations", AsyncMock()),
    ):
        await svc.delete_role(5)

    assert order == ["commit", "invalidate:5"]


# ---------------------------------------------------------------------------
# 27.3: TenantService rollback, gated L1 broadcast, and pre-rollback slug
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_27_3_create_tenant_rolls_back_on_integrity_error() -> None:
    db = AsyncMock()
    svc = TenantService(db)
    svc.crud = MagicMock()
    svc.crud.exists = AsyncMock(return_value=False)
    svc.crud.create = AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("dup")))

    with pytest.raises(DuplicateError):
        await svc.create_tenant(TenantCreate(name="Acme", slug="acme-corp"))

    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_27_3_invalidate_tenant_cache_skips_l1_broadcast_when_l2_fails() -> None:
    svc = TenantService(AsyncMock())
    fake_cache = MagicMock()
    fake_cache.client = MagicMock()

    with (
        patch("src.app.modules.tenants.service.cache_client", fake_cache),
        patch("src.app.core.tenancy.cache.invalidate_tenant_l1"),
        patch("src.app.modules.tenants.service.invalidate_with_exhaustion", AsyncMock(return_value=False)),
        patch("src.app.core.tenancy.cache.publish_tenant_l1_invalidation", AsyncMock()) as mock_pub,
    ):
        await svc._invalidate_tenant_cache(uuid4(), "acme")

    mock_pub.assert_not_awaited()


@pytest.mark.asyncio
async def test_27_3_update_tenant_does_not_read_expired_slug_after_rollback() -> None:
    db = AsyncMock()
    tid = uuid4()

    class _ExpiringTenant:
        def __init__(self) -> None:
            self._expired = False
            self._slug = "acme-old"
            self.name = "Old"
            self.updated_at = None

        @property
        def slug(self) -> str:
            if self._expired:
                raise RuntimeError("MissingGreenlet: accessed expired attribute after rollback")
            return self._slug

    tenant_obj = _ExpiringTenant()
    db.get = AsyncMock(return_value=tenant_obj)
    db.commit = AsyncMock(side_effect=IntegrityError("UPDATE", {}, Exception("dup")))

    async def _expire_on_rollback() -> None:
        tenant_obj._expired = True

    db.rollback = AsyncMock(side_effect=_expire_on_rollback)

    svc = TenantService(db)
    with pytest.raises(DuplicateError) as exc_info:
        await svc.update_tenant(tid, TenantUpdate(name="New"))

    assert exc_info.value.value == "acme-old"


# ---------------------------------------------------------------------------
# 32.4: API key audit actor_user_id + admin user_id targeting on GET/DELETE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_32_4_api_key_create_and_revoke_audit_include_actor_user_id() -> None:
    db = MagicMock()
    db.add = MagicMock(side_effect=lambda obj: setattr(obj, "id", 77))
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    svc = APIKeyService(db)
    svc.crud = MagicMock()
    svc.crud.update = AsyncMock()
    tid = uuid4()

    none_res = MagicMock()
    none_res.scalar_one_or_none.return_value = None

    with (
        patch.object(svc, "_resolve_key_owner", AsyncMock(return_value=99)),
        patch("src.app.modules.api_keys.service.execute_scoped", AsyncMock(return_value=none_res)),
        patch(
            "src.app.modules.api_keys.service.cache_client",
            SimpleNamespace(client=None, set=AsyncMock()),
        ),
        patch("src.app.modules.api_keys.service.audit", AsyncMock()) as mock_audit,
        patch("src.app.core.events.event_bus.publish", AsyncMock()),
    ):
        await svc.create_api_key(APIKeyCreate(name="svc-key", user_id=99), user_id=1, tenant_id=tid)

    create_details = mock_audit.call_args.kwargs["details"]
    assert create_details["actor_user_id"] == 1
    assert create_details["issued_for_user_id"] == 99

    # Revoke on behalf of owner=99 by admin actor=1
    key_row = SimpleNamespace(id=77, hashed_key="h", name="svc-key", key_prefix="sk_live_x", is_active=True)
    key_res = MagicMock()
    key_res.scalar_one_or_none.return_value = key_row

    with (
        patch("src.app.modules.api_keys.service.execute_scoped", AsyncMock(return_value=key_res)),
        patch("src.app.core.events.enqueue_outbox_event", AsyncMock()),
        patch("src.app.modules.api_keys.service.cache_client.set", AsyncMock()),
        patch("src.app.modules.api_keys.service.audit", AsyncMock()) as mock_revoke_audit,
    ):
        await svc.revoke_api_key(key_id=77, user_id=99, tenant_id=tid, actor_user_id=1)

    revoke_details = mock_revoke_audit.call_args.kwargs["details"]
    assert revoke_details["actor_user_id"] == 1
    assert revoke_details["owner_user_id"] == 99


def test_32_4_api_keys_router_supports_admin_user_id_query_param() -> None:
    app = FastAPI()
    app.include_router(api_keys_router)
    tid = uuid4()
    mock_svc = MagicMock()
    mock_svc.list_api_keys = AsyncMock(return_value={"data": [], "total_count": 0})
    mock_svc.revoke_api_key = AsyncMock(return_value={"message": "API key revoked successfully"})

    app.dependency_overrides[get_request_context] = lambda: SimpleNamespace(user_id=1, tenant_id=tid)
    app.dependency_overrides[_get_api_key_service] = lambda: mock_svc
    for route in api_keys_router.routes:
        for dep in getattr(route, "dependencies", []):
            app.dependency_overrides[dep.dependency] = lambda: None
    client = TestClient(app)

    r_list = client.get("/api-keys", params={"user_id": 99})
    assert r_list.status_code == 200
    assert mock_svc.list_api_keys.call_args.kwargs["user_id"] == 99

    r_del = client.delete("/api-keys/77", params={"user_id": 99})
    assert r_del.status_code == 200
    assert mock_svc.revoke_api_key.call_args.kwargs["user_id"] == 99
    assert mock_svc.revoke_api_key.call_args.kwargs["actor_user_id"] == 1


# ---------------------------------------------------------------------------
# 39.4: RESERVED_SLUGS includes "system" and rejects consecutive hyphens "--"
# ---------------------------------------------------------------------------


def test_39_4_tenant_slug_blocks_system_and_consecutive_hyphens() -> None:
    assert "system" in RESERVED_SLUGS
    with pytest.raises(PydanticValidationError, match="reserved"):
        TenantCreate(name="System", slug="system")
    with pytest.raises(PydanticValidationError, match="single hyphens"):
        TenantCreate(name="Bad", slug="acme--corp")
    ok = TenantCreate(name="Good", slug="acme-corp")
    assert ok.slug == "acme-corp"
