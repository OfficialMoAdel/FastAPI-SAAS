"""Contract tests for opt-in HTTP Idempotency-Key endpoints and GDPR cleanup."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.app.api.deps.request_context import NO_TENANT, RequestContext, get_request_context
from src.app.core.config import settings
from src.app.core.db.database import Base, async_get_db
from src.app.core.errors import setup_exception_handlers
from src.app.core.idempotency.models import IdempotencyKey
from src.app.core.principal import AuthContext, AuthenticatedUser, get_auth_context
from src.app.core.security.encryption import reset_encryption_caches
from src.app.core.tenancy.context import TenantContext
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.modules.billing.models import Pricing, Product, SubscriptionPlan
from src.app.modules.billing.router import router as billing_router
from src.app.modules.tenants.gdpr_service import GDPRService
from src.app.modules.tenants.models import Tenant
from src.app.modules.users.models import User
from src.app.modules.webhooks.models import WebhookEndpoint
from src.app.modules.webhooks.router import router as webhooks_router


@pytest_asyncio.fixture
async def idem_contract_env(monkeypatch: pytest.MonkeyPatch):
    """Isolated SQLite DB + FastAPI app mounting real billing/webhooks routers & error handlers."""
    import src.app.models  # noqa: F401 — ensure full mapper metadata

    monkeypatch.setattr(settings.idempotency, "IDEMPOTENCY_ENABLED", True)
    monkeypatch.setattr(settings.app, "FRONTEND_URL", "https://app.example.com")
    monkeypatch.setattr(settings.crypt, "ENCRYPTION_KEY", SecretStr(Fernet.generate_key().decode()))
    monkeypatch.setattr(settings.crypt, "ENCRYPTION_KEY_OLD", None)
    reset_encryption_caches()

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    # Seed two tenants and two users for cross-tenant & cross-user isolation tests.
    async with session_factory() as seed_db:
        tenant_a = Tenant(name="Tenant A", slug="tenant-a", is_active=True)
        tenant_b = Tenant(name="Tenant B", slug="tenant-b", is_active=True)
        seed_db.add_all([tenant_a, tenant_b])
        await seed_db.flush()

        user_1 = User(
            name="Admin One",
            username="admin_one",
            email="admin1@example.com",
            hashed_password="!hashed_password_placeholder_1",
            is_superuser=True,
            is_active=True,
            tenant_id=tenant_a.id,
        )
        user_2 = User(
            name="Admin Two",
            username="admin_two",
            email="admin2@example.com",
            hashed_password="!hashed_password_placeholder_2",
            is_superuser=True,
            is_active=True,
            tenant_id=tenant_a.id,
        )
        user_3 = User(
            name="Limited User",
            username="limited_user",
            email="limited@example.com",
            hashed_password="!hashed_password_placeholder_3",
            is_superuser=False,
            is_active=True,
            tenant_id=tenant_a.id,
        )
        user_b = User(
            name="Tenant B Admin",
            username="admin_b",
            email="adminb@example.com",
            hashed_password="!hashed_password_placeholder_b",
            is_superuser=True,
            is_active=True,
            tenant_id=tenant_b.id,
        )
        seed_db.add_all([user_1, user_2, user_3, user_b])
        await seed_db.commit()
        ids = {
            "tenant_a": tenant_a.id,
            "tenant_b": tenant_b.id,
            "user_1": user_1.id,
            "user_2": user_2.id,
            "user_3": user_3.id,
            "user_b": user_b.id,
        }

    actor_state: dict[str, object] = {
        "user_id": ids["user_1"],
        "email": "admin1@example.com",
        "username": "admin_one",
        "is_superuser": True,
        "tenant_id": ids["tenant_a"],
        "tenant_slug": "tenant-a",
        "tenant_name": "Tenant A",
        "no_tenant": False,
    }

    app = FastAPI()
    setup_exception_handlers(app)
    app.include_router(billing_router, prefix="/api/v1")
    app.include_router(webhooks_router, prefix="/api/v1")

    @app.middleware("http")
    async def _bind_tenant_context(request, call_next):
        tctx = (
            None
            if actor_state["no_tenant"]
            else TenantContext(
                tenant_id=actor_state["tenant_id"],  # type: ignore[arg-type]
                tenant_slug=str(actor_state["tenant_slug"]),
                tenant_name=str(actor_state["tenant_name"]),
                is_active=True,
            )
        )
        with bound_tenant(tctx):
            return await call_next(request)

    async def _override_db() -> AsyncGenerator[AsyncSession]:
        async with session_factory() as db:
            yield db

    def _build_principal() -> tuple[AuthenticatedUser, TenantContext]:
        tid = actor_state["tenant_id"]
        user = AuthenticatedUser(
            id=int(actor_state["user_id"]),  # type: ignore[arg-type]
            email=str(actor_state["email"]),
            username=str(actor_state["username"]),
            is_superuser=bool(actor_state["is_superuser"]),
            is_active=True,
            tenant_id=None if actor_state["no_tenant"] else tid,  # type: ignore[arg-type]
        )
        tenant = (
            NO_TENANT
            if actor_state["no_tenant"]
            else TenantContext(
                tenant_id=tid,  # type: ignore[arg-type]
                tenant_slug=str(actor_state["tenant_slug"]),
                tenant_name=str(actor_state["tenant_name"]),
                is_active=True,
            )
        )
        return user, tenant

    async def _override_auth_context() -> AuthContext:
        user, tenant = _build_principal()
        return AuthContext(user=user, token_data=None, tenant=None if tenant is NO_TENANT else tenant)

    async def _override_request_context() -> AsyncGenerator[RequestContext]:
        user, tenant = _build_principal()
        async with session_factory() as db:
            yield RequestContext(user=user, tenant=tenant, db=db)

    app.dependency_overrides[async_get_db] = _override_db
    app.dependency_overrides[get_auth_context] = _override_auth_context
    app.dependency_overrides[get_request_context] = _override_request_context

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            session_factory=session_factory,
            actor_state=actor_state,
            ids=ids,
        )

    await engine.dispose()
    reset_encryption_caches()


async def _count_rows(session_factory, model) -> int:
    async with session_factory() as db:
        return int((await db.execute(select(func.count()).select_from(model))).scalar_one())


class TestIdempotencyBillingPlansProductsPricing:
    @pytest.mark.asyncio
    async def test_plans_replay_mismatch_and_zero_overhead_without_header(self, idem_contract_env) -> None:
        client = idem_contract_env.client
        sf = idem_contract_env.session_factory
        payload = {
            "name": "Pro Plan",
            "description": "Monthly pro tier",
            "price_monthly_cents": 2900,
            "price_yearly_cents": 29000,
            "currency": "usd",
            "features": ["sso", "audit"],
        }

        # 1. Absence of header -> zero rows in idempotency_keys
        r_no_hdr = await client.post("/api/v1/billing/plans", json=payload)
        assert r_no_hdr.status_code == 201
        assert "Idempotency-Key" not in r_no_hdr.headers
        assert "Idempotent-Replayed" not in r_no_hdr.headers
        assert await _count_rows(sf, IdempotencyKey) == 0
        assert await _count_rows(sf, SubscriptionPlan) == 1

        # 2. First keyed request -> 201 + echoed key, creates 1 new plan
        key = f"plan_{uuid4().hex}"
        r1 = await client.post("/api/v1/billing/plans", json=payload, headers={"Idempotency-Key": key})
        assert r1.status_code == 201
        assert r1.headers["Idempotency-Key"] == key
        assert "Idempotent-Replayed" not in r1.headers
        assert len(r1.content) < settings.idempotency.IDEMPOTENCY_MAX_RESPONSE_BYTES
        assert await _count_rows(sf, SubscriptionPlan) == 2

        # 3. Replay with reordered JSON keys -> identical 201 + Idempotent-Replayed: true, DB row count unchanged
        reordered = {
            "features": ["sso", "audit"],
            "currency": "usd",
            "price_yearly_cents": 29000,
            "price_monthly_cents": 2900,
            "description": "Monthly pro tier",
            "name": "Pro Plan",
        }
        r2 = await client.post("/api/v1/billing/plans", json=reordered, headers={"Idempotency-Key": key})
        assert r2.status_code == 201
        assert r2.headers["Idempotent-Replayed"] == "true"
        assert r2.headers["Idempotency-Key"] == key
        assert r2.json() == r1.json()
        assert await _count_rows(sf, SubscriptionPlan) == 2

        # 4. Same key with different payload -> 422 IDEMPOTENCY_PAYLOAD_MISMATCH
        r3 = await client.post(
            "/api/v1/billing/plans",
            json={**payload, "name": "Enterprise Plan"},
            headers={"Idempotency-Key": key},
        )
        assert r3.status_code == 422
        body = r3.json()
        assert body["error"]["code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"
        assert body["error"]["details"] == {"idempotency_key": key}

    @pytest.mark.asyncio
    async def test_products_and_pricing_replay_and_path_param_isolation(self, idem_contract_env) -> None:
        client = idem_contract_env.client
        sf = idem_contract_env.session_factory

        p1_key = f"prod_{uuid4().hex}"
        prod_body = {"name": "Widget A", "description": "Core widget", "is_active": True}
        rp1 = await client.post("/api/v1/billing/products", json=prod_body, headers={"Idempotency-Key": p1_key})
        rp1_replay = await client.post("/api/v1/billing/products", json=prod_body, headers={"Idempotency-Key": p1_key})
        assert rp1.status_code == 201
        assert rp1_replay.status_code == 201
        assert rp1_replay.headers["Idempotent-Replayed"] == "true"
        assert rp1_replay.json() == rp1.json()
        assert len(rp1.content) < settings.idempotency.IDEMPOTENCY_MAX_RESPONSE_BYTES
        assert await _count_rows(sf, Product) == 1

        rp2 = await client.post(
            "/api/v1/billing/products",
            json={"name": "Widget B", "description": "Second widget"},
            headers={"Idempotency-Key": f"prod_{uuid4().hex}"},
        )
        assert rp2.status_code == 201
        pid1 = rp1.json()["id"]
        pid2 = rp2.json()["id"]

        # Same Idempotency-Key across two concrete product_ids isolates per path
        shared_pricing_key = "pricing-tier-1"
        price_body = {"name": "Standard", "amount_cents": 1500, "currency": "usd", "interval": "monthly"}
        r_pr1 = await client.post(
            f"/api/v1/billing/products/{pid1}/pricing",
            json=price_body,
            headers={"Idempotency-Key": shared_pricing_key},
        )
        r_pr1_replay = await client.post(
            f"/api/v1/billing/products/{pid1}/pricing",
            json=price_body,
            headers={"Idempotency-Key": shared_pricing_key},
        )
        r_pr2 = await client.post(
            f"/api/v1/billing/products/{pid2}/pricing",
            json=price_body,
            headers={"Idempotency-Key": shared_pricing_key},
        )
        assert r_pr1.status_code == 201
        assert r_pr1_replay.status_code == 201
        assert r_pr1_replay.headers["Idempotent-Replayed"] == "true"
        assert r_pr1_replay.json() == r_pr1.json()
        assert len(r_pr1.content) < settings.idempotency.IDEMPOTENCY_MAX_RESPONSE_BYTES

        assert r_pr2.status_code == 201
        assert "Idempotent-Replayed" not in r_pr2.headers
        assert r_pr2.json()["product_id"] == pid2
        assert r_pr2.json()["id"] != r_pr1.json()["id"]
        assert await _count_rows(sf, Pricing) == 2


class TestIdempotencySecurityAndIsolation:
    @pytest.mark.asyncio
    async def test_rbac_403_and_pydantic_422_leave_zero_rows_and_no_tenant_returns_403(
        self, idem_contract_env
    ) -> None:
        client = idem_contract_env.client
        sf = idem_contract_env.session_factory
        state = idem_contract_env.actor_state
        ids = idem_contract_env.ids

        # 1. Pydantic 422 leaves zero rows in idempotency_keys
        r_422 = await client.post(
            "/api/v1/billing/plans",
            json={"name": ""},  # invalid
            headers={"Idempotency-Key": "invalid-body-key"},
        )
        assert r_422.status_code == 422
        assert await _count_rows(sf, IdempotencyKey) == 0

        # 2. RBAC 403 leaves zero rows in idempotency_keys
        state["user_id"] = ids["user_3"]
        state["email"] = "limited@example.com"
        state["username"] = "limited_user"
        state["is_superuser"] = False
        r_403 = await client.post(
            "/api/v1/billing/plans",
            json={
                "name": "Unauthorized Plan",
                "price_monthly_cents": 100,
                "price_yearly_cents": 1000,
            },
            headers={"Idempotency-Key": "forbidden-key"},
        )
        assert r_403.status_code == 403
        assert await _count_rows(sf, IdempotencyKey) == 0

        # 3. NO_TENANT on checkout raises 403 TenantContextError (not 500)
        state["user_id"] = ids["user_1"]
        state["is_superuser"] = True
        state["no_tenant"] = True
        r_no_tenant = await client.post(
            "/api/v1/billing/checkout",
            json={
                "plan_id": 1,
                "billing_interval": "monthly",
                "success_url": "https://app.example.com/ok",
                "cancel_url": "https://app.example.com/cancel",
            },
            headers={"Idempotency-Key": "no-tenant-key"},
        )
        assert r_no_tenant.status_code == 403
        assert await _count_rows(sf, IdempotencyKey) == 0

    @pytest.mark.asyncio
    async def test_cross_user_and_cross_tenant_isolation_with_identical_key(self, idem_contract_env) -> None:
        client = idem_contract_env.client
        sf = idem_contract_env.session_factory
        state = idem_contract_env.actor_state
        ids = idem_contract_env.ids

        shared_key = "shared-key-isolation"
        plan_body = {
            "name": "Starter",
            "price_monthly_cents": 900,
            "price_yearly_cents": 9000,
        }

        # User 1 in Tenant A
        r_u1 = await client.post("/api/v1/billing/plans", json=plan_body, headers={"Idempotency-Key": shared_key})
        assert r_u1.status_code == 201

        # User 2 in Tenant A with same key -> isolated, creates separate row
        state["user_id"] = ids["user_2"]
        state["email"] = "admin2@example.com"
        state["username"] = "admin_two"
        r_u2 = await client.post("/api/v1/billing/plans", json=plan_body, headers={"Idempotency-Key": shared_key})
        assert r_u2.status_code == 201
        assert "Idempotent-Replayed" not in r_u2.headers
        assert r_u2.json()["id"] != r_u1.json()["id"]

        # Admin B in Tenant B with same key -> isolated, creates separate row
        state["user_id"] = ids["user_b"]
        state["email"] = "adminb@example.com"
        state["username"] = "admin_b"
        state["tenant_id"] = ids["tenant_b"]
        state["tenant_slug"] = "tenant-b"
        state["tenant_name"] = "Tenant B"
        r_tb = await client.post("/api/v1/billing/plans", json=plan_body, headers={"Idempotency-Key": shared_key})
        assert r_tb.status_code == 201
        assert "Idempotent-Replayed" not in r_tb.headers
        assert r_tb.json()["tenant_id"] == str(ids["tenant_b"])
        assert await _count_rows(sf, SubscriptionPlan) == 3
        assert await _count_rows(sf, IdempotencyKey) == 3


class TestIdempotencyCheckoutPatternB:
    @pytest.mark.asyncio
    async def test_checkout_header_body_precedence_cross_transport_replay_mismatch_user_isolation_and_kill_switch(
        self, idem_contract_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = idem_contract_env.client
        sf = idem_contract_env.session_factory
        state = idem_contract_env.actor_state
        ids = idem_contract_env.ids

        # Create an active plan with Stripe price ID
        r_plan = await client.post(
            "/api/v1/billing/plans",
            json={
                "name": "Growth",
                "stripe_price_id_monthly": "price_monthly_123",
                "price_monthly_cents": 4900,
                "price_yearly_cents": 49000,
            },
        )
        assert r_plan.status_code == 201
        plan_id = r_plan.json()["id"]

        seen_stripe_keys: list[str | None] = []
        session_counter = 0

        async def _fake_create_checkout_session(*, tenant_id: UUID, **kwargs):
            nonlocal session_counter
            session_counter += 1
            seen_stripe_keys.append(kwargs.get("idempotency_key"))
            return SimpleNamespace(
                id=f"cs_test_{session_counter}",
                url=f"https://checkout.stripe.com/pay/cs_test_{session_counter}",
                expires_at=int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
            )

        fake_gateway = SimpleNamespace(create_checkout_session=_fake_create_checkout_session)
        base_checkout = {
            "plan_id": plan_id,
            "billing_interval": "monthly",
            "success_url": "https://app.example.com/success",
            "cancel_url": "https://app.example.com/cancel",
        }

        with patch("src.app.clients.billing.stripe.get_payment_gateway", return_value=fake_gateway):
            # 1. Header != body mismatch -> 400 INVALID_INPUT with no untrusted echo in details
            r_bad = await client.post(
                "/api/v1/billing/checkout",
                json={**base_checkout, "idempotency_key": "body-k"},
                headers={"Idempotency-Key": "header-k"},
            )
            assert r_bad.status_code == 400
            bad_body = r_bad.json()
            assert bad_body["error"]["code"] == "INVALID_INPUT"
            assert bad_body["error"].get("details") is None
            assert session_counter == 0

            # 2. Legacy body key on first request -> Stripe called once with derived actor-scoped key
            shared_key = "chk_order_42"
            r_body = await client.post(
                "/api/v1/billing/checkout",
                json={**base_checkout, "idempotency_key": shared_key},
            )
            assert r_body.status_code == 200
            assert r_body.headers["Idempotency-Key"] == shared_key
            assert len(r_body.content) < settings.idempotency.IDEMPOTENCY_MAX_RESPONSE_BYTES
            assert session_counter == 1
            user1_stripe_key = seen_stripe_keys[-1]
            assert isinstance(user1_stripe_key, str) and user1_stripe_key.startswith("co_")
            assert len(user1_stripe_key) == 51

            # 3. Cross-transport retry moving key from body to header -> 200 replay, Stripe NOT called again
            r_hdr_replay = await client.post(
                "/api/v1/billing/checkout",
                json=base_checkout,
                headers={"Idempotency-Key": shared_key},
            )
            assert r_hdr_replay.status_code == 200
            assert r_hdr_replay.headers["Idempotent-Replayed"] == "true"
            assert r_hdr_replay.json() == r_body.json()
            assert session_counter == 1

            # 4. Different user in SAME tenant using identical key -> distinct Stripe key & fresh session
            state["user_id"] = ids["user_2"]
            state["email"] = "admin2@example.com"
            state["username"] = "admin_two"
            r_u2 = await client.post(
                "/api/v1/billing/checkout",
                json=base_checkout,
                headers={"Idempotency-Key": shared_key},
            )
            assert r_u2.status_code == 200
            assert "Idempotent-Replayed" not in r_u2.headers
            assert session_counter == 2
            user2_stripe_key = seen_stripe_keys[-1]
            assert user2_stripe_key != user1_stripe_key

            # 5. Legacy body_key="" treated as omitted (no 400, no idempotency row created)
            before_rows = await _count_rows(sf, IdempotencyKey)
            r_empty = await client.post(
                "/api/v1/billing/checkout",
                json={**base_checkout, "idempotency_key": ""},
            )
            assert r_empty.status_code == 200
            assert "Idempotency-Key" not in r_empty.headers
            assert await _count_rows(sf, IdempotencyKey) == before_rows

            # 6. IDEMPOTENCY_ENABLED=False skips DB replay caching and strict regex rejection,
            #    while still isolating caller-supplied Stripe keys by tenant/actor/route (F-02).
            from src.app.core.idempotency.hashing import derive_external_idempotency_key

            monkeypatch.setattr(settings.idempotency, "IDEMPOTENCY_ENABLED", False)
            r_disabled = await client.post(
                "/api/v1/billing/checkout",
                json={**base_checkout, "idempotency_key": "legacy key with spaces"},
            )
            assert r_disabled.status_code == 200
            expected_disabled_key = derive_external_idempotency_key(
                prefix="co",
                tenant_id=idem_contract_env.ids["tenant_a"],
                user_id=state["user_id"],
                http_method="POST",
                route_path="/api/v1/billing/checkout",
                key="legacy key with spaces",
            )
            assert seen_stripe_keys[-1] == expected_disabled_key
            assert seen_stripe_keys[-1] != "legacy key with spaces"
            assert await _count_rows(sf, IdempotencyKey) == before_rows

            r_disabled_blank = await client.post(
                "/api/v1/billing/checkout",
                json={**base_checkout, "idempotency_key": "   "},
            )
            assert r_disabled_blank.status_code == 200
            assert seen_stripe_keys[-1] is None
            assert await _count_rows(sf, IdempotencyKey) == before_rows


class TestIdempotencyWebhooksEncryptedAndGDPR:
    @pytest.mark.asyncio
    async def test_webhooks_encrypted_at_rest_replay_and_post_commit_cache_invalidation(
        self, idem_contract_env
    ) -> None:
        client = idem_contract_env.client
        sf = idem_contract_env.session_factory

        cache_invalidation = AsyncMock()
        webhook_body = {
            "url": "https://hooks.example.com/events",
            "event_type": "user.created",
            "is_active": True,
        }
        key = f"wh_{uuid4().hex}"

        with (
            patch("src.app.modules.webhooks.utils.validate_url_ssrf", new=AsyncMock(return_value=None)),
            patch(
                "src.app.modules.webhooks.service.WebhookService._invalidate_endpoints_cache",
                new=cache_invalidation,
            ),
        ):
            r1 = await client.post("/api/v1/webhooks", json=webhook_body, headers={"Idempotency-Key": key})
            assert r1.status_code == 201
            assert r1.headers["Idempotency-Key"] == key
            assert len(r1.content) < settings.idempotency.IDEMPOTENCY_MAX_RESPONSE_BYTES
            data1 = r1.json()
            assert data1["secret"]
            assert data1["signing_secret"]
            assert cache_invalidation.await_count == 1
            assert await _count_rows(sf, WebhookEndpoint) == 1

            # Verify ciphertext at rest in idempotency_keys (plaintext secrets absent)
            async with sf() as db:
                row = (
                    await db.execute(select(IdempotencyKey).where(IdempotencyKey.idempotency_key == key))
                ).scalar_one()
                assert row.is_encrypted is True
                assert isinstance(row.response_body, dict)
                assert "__idem_enc__" in row.response_body
                raw_stored = str(row.response_body)
                assert data1["secret"] not in raw_stored
                assert data1["signing_secret"] not in raw_stored

            # Replay returns identical plaintext secrets without calling service or cache invalidation
            r2 = await client.post("/api/v1/webhooks", json=webhook_body, headers={"Idempotency-Key": key})
            assert r2.status_code == 201
            assert r2.headers["Idempotent-Replayed"] == "true"
            assert r2.json() == data1
            assert cache_invalidation.await_count == 1
            assert await _count_rows(sf, WebhookEndpoint) == 1

            # Fencing-token loss on Pattern A rolls back webhook write and skips on_committed cache invalidation
            key_lost = f"wh_lost_{uuid4().hex}"
            with patch(
                "src.app.core.idempotency.store.IdempotencyStore.complete",
                new=AsyncMock(return_value=False),
            ):
                r_lost = await client.post(
                    "/api/v1/webhooks", json=webhook_body, headers={"Idempotency-Key": key_lost}
                )
            assert r_lost.status_code == 409
            assert r_lost.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
            assert cache_invalidation.await_count == 1

    @pytest.mark.asyncio
    async def test_gdpr_anonymize_user_and_offboard_tenant_purge_idempotency_keys(
        self, idem_contract_env
    ) -> None:
        client = idem_contract_env.client
        sf = idem_contract_env.session_factory
        state = idem_contract_env.actor_state
        ids = idem_contract_env.ids

        # Seed idempotency_keys rows for user_1 (tenant_a) and user_2 (tenant_a)
        r1 = await client.post(
            "/api/v1/billing/products",
            json={"name": "U1 Prod"},
            headers={"Idempotency-Key": "gdpr-u1-key"},
        )
        assert r1.status_code == 201

        state["user_id"] = ids["user_2"]
        state["email"] = "admin2@example.com"
        state["username"] = "admin_two"
        r2 = await client.post(
            "/api/v1/billing/products",
            json={"name": "U2 Prod"},
            headers={"Idempotency-Key": "gdpr-u2-key"},
        )
        assert r2.status_code == 201
        assert await _count_rows(sf, IdempotencyKey) == 2

        # 1. GDPR anonymize_user removes user_1's idempotency_keys while preserving user_2's
        async with sf() as db:
            gdpr = GDPRService(db)
            with (
                patch("src.app.modules.tenants.gdpr_service.invalidate_user_sessions", new=AsyncMock()),
                patch("src.app.modules.tenants.gdpr_service.invalidate_user_permissions_cache", new=AsyncMock()),
                patch("src.app.modules.tenants.gdpr_service.audit", new=AsyncMock()),
            ):
                await gdpr.anonymize_user(
                    user_id=ids["user_1"],
                    tenant_id=ids["tenant_a"],
                    actor_user_id=ids["user_2"],
                )

        async with sf() as db:
            remaining_keys = list((await db.execute(select(IdempotencyKey.idempotency_key))).scalars().all())
            assert remaining_keys == ["gdpr-u2-key"]

        # 2. GDPR offboard_tenant removes all remaining tenant_a idempotency_keys
        async with sf() as db:
            gdpr = GDPRService(db)
            with (
                patch("src.app.modules.tenants.gdpr_service.invalidate_user_sessions", new=AsyncMock()),
                patch("src.app.modules.tenants.gdpr_service.invalidate_user_permissions_cache", new=AsyncMock()),
                patch("src.app.modules.tenants.gdpr_service.audit", new=AsyncMock()),
                patch("src.app.modules.tenants.service.TenantService.invalidate_tenant_cache", new=AsyncMock()),
            ):
                await gdpr.offboard_tenant(
                    tenant_id=ids["tenant_a"],
                    actor_user_id=ids["user_b"],
                )

        assert await _count_rows(sf, IdempotencyKey) == 0
