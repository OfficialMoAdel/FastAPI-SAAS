"""Regression tests for Priority 1 findings from review-report1.log (F23, F21, F22, F25, F24)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from redis.exceptions import ResponseError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from src.app.api.deps.idempotency import IdempotencyGuard
from src.app.api.deps.request_context import NO_TENANT, RequestContext, get_request_context
from src.app.core.config import settings
from src.app.core.db.database import Base, async_get_db
from src.app.core.errors import setup_exception_handlers
from src.app.core.idempotency.hashing import validate_legacy_body_idempotency_key
from src.app.core.idempotency.models import IdempotencyKey
from src.app.core.principal import AuthContext, AuthenticatedUser, get_auth_context
from src.app.core.rbac import dependencies as rbac_deps
from src.app.core.tenancy.context import TenantContext
from src.app.core.tenancy.lifecycle import bound_tenant
from src.app.modules.billing.models import BillingRecord, SubscriptionPlan
from src.app.modules.billing.router import router as billing_router
from src.app.modules.billing.schemas import BillingRecordRead
from src.app.modules.billing.webhook.handlers.refunds import handle_refund_updated
from src.app.modules.billing.webhook.locks import SubscriptionRef
from src.app.modules.tenants.models import Tenant
from src.app.modules.users.models import User
from src.app.shared.exceptions import IdempotencyKeyInvalidError, ValidationError


class _ItemOut(BaseModel):
    id: int
    name: str


def _make_request(*, path: str = "/api/v1/items", body: bytes = b'{"name":"x"}') -> Request:
    async def _receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    return Request(scope, _receive)


def _make_ctx(
    db: AsyncSession,
    *,
    tenant_id: UUID | None = None,
    user_id: int = 7,
    has_tenant: bool = True,
) -> RequestContext:
    tid = tenant_id or uuid4()
    user = SimpleNamespace(id=user_id, email="u@example.com", is_superuser=False)
    tenant = SimpleNamespace(id=tid, tenant_id=tid, is_active=True) if has_tenant else NO_TENANT
    return RequestContext(user=user, tenant=tenant, db=db)  # type: ignore[arg-type]


@pytest_asyncio.fixture
async def idem_session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: IdempotencyKey.__table__.create(sync_conn, checkfirst=True))
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# F23: RBAC WRONGTYPE atomic SET repair (no DEL gap) + fail-closed pre-join GET
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f23_single_user_wrongtype_repair_uses_atomic_set_without_deleting_gen_key() -> None:
    tid = uuid4()
    uid = 91
    gen_key = rbac_deps._get_bitmask_gen_key(uid, tid)
    mask_key = rbac_deps._get_bitmask_cache_key(uid, tid)

    ops: list[tuple[str, str]] = []
    store: dict[str, Any] = {mask_key: "15", gen_key: ["corrupt-list"]}

    async def _delete(key: str) -> None:
        ops.append(("delete", key))
        store.pop(key, None)

    async def _set(key: str, value: str, ex: int | None = None) -> None:
        ops.append(("set", key))
        store[key] = (value, ex)

    fake_redis = MagicMock()
    fake_redis.incr = AsyncMock(side_effect=ResponseError("WRONGTYPE Operation against a key holding wrong kind"))
    fake_redis.delete = AsyncMock(side_effect=_delete)
    fake_redis.set = AsyncMock(side_effect=_set)

    with (
        patch("src.app.core.redis_provider.get_redis", return_value=fake_redis),
        patch.object(rbac_deps, "_publish_bitmask_l1_invalidation", AsyncMock()) as pub_spy,
    ):
        await rbac_deps.invalidate_user_permissions_cache(uid, tid)

    assert ("delete", gen_key) not in ops
    assert ("set", gen_key) in ops
    assert ("delete", mask_key) in ops
    assert ops.index(("set", gen_key)) < ops.index(("delete", mask_key))
    assert mask_key not in store
    assert int(store[gen_key][0]) > 0
    assert store[gen_key][1] == rbac_deps.PERMISSIONS_CACHE_TTL * 2
    pub_spy.assert_awaited_once_with(uid, tid)


@pytest.mark.asyncio
async def test_f23_compute_bitmask_fails_closed_when_pre_join_gen_get_errors() -> None:
    tid = uuid4()
    uid = 92
    mask_key = rbac_deps._get_bitmask_cache_key(uid, tid)
    rbac_deps._bitmask_l1.clear()

    # Pre-join GET raises WRONGTYPE; post-join GET returns None (simulating absent key).
    # Without gen_before_failed, None == None would have written stale permissions to L2/L1.
    get_responses: list[Any] = [ResponseError("WRONGTYPE"), None]

    async def _flaky_get(_key: str) -> Any:
        nxt = get_responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(side_effect=_flaky_get)
    fake_redis.setex = AsyncMock()

    @asynccontextmanager
    async def _fake_session():
        yield AsyncMock()

    @asynccontextmanager
    async def _noop_rls(_sess: Any, _tid: str):
        yield

    with (
        patch("src.app.core.db.database.local_session", _fake_session),
        patch("src.app.core.db.rls.rls_context", _noop_rls),
        patch.object(rbac_deps, "get_user_permissions", AsyncMock(return_value={"users:read"})),
    ):
        mask = await rbac_deps._compute_and_cache_bitmask(uid, tid, fake_redis, mask_key)

    assert mask > 0
    fake_redis.setex.assert_not_awaited()
    assert rbac_deps._bitmask_l1_key(uid, tid) not in rbac_deps._bitmask_l1


# ---------------------------------------------------------------------------
# F21: _best_effort_cleanup absorbs arbitrary Exception without swallowing CancelledError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f21_cleanup_error_does_not_mask_domain_error_and_propagates_cancelled_error(
    idem_session_factory,
) -> None:
    tid = uuid4()
    async with idem_session_factory() as db:
        ctx = _make_ctx(db, tenant_id=tid)

        # 1. An unexpected AttributeError inside cleanup must NOT mask a 400 ValidationError from action().
        guard1 = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="mask-test")

        async def _domain_error() -> Any:
            raise ValidationError("Bad business input")

        with patch.object(guard1, "_do_release_claim", AsyncMock(side_effect=AttributeError("broken session"))):
            with pytest.raises(ValidationError, match="Bad business input"):
                await guard1.execute(_domain_error, status_code=201, response_model=_ItemOut)

        # 2. asyncio.CancelledError arriving during cleanup MUST propagate rather than being swallowed.
        guard2 = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="cancel-cleanup")

        async def _non_2xx() -> Response:
            return JSONResponse(content={"error": "bad"}, status_code=400)

        with patch.object(guard2, "_do_release_claim", AsyncMock(side_effect=asyncio.CancelledError())):
            with pytest.raises(asyncio.CancelledError):
                await guard2.execute(_non_2xx, status_code=201, response_model=_ItemOut)


# ---------------------------------------------------------------------------
# F22: 2xx JSONResponse / 204 Response caching & replay; StreamingResponse/non-JSON rejected safely
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f22_caches_and_replays_2xx_json_and_204_responses_and_rejects_streaming(
    idem_session_factory,
) -> None:
    tid = uuid4()
    async with idem_session_factory() as db:
        ctx = _make_ctx(db, tenant_id=tid)

        # 1. 2xx JSONResponse caches, commits, sets Idempotency-Key header, and replays identically.
        on_commit_json = AsyncMock()
        g_json1 = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="json-2xx")
        first_json = await g_json1.execute(
            lambda: asyncio.sleep(0, result=JSONResponse(content={"id": 10, "name": "Alpha"}, status_code=201)),
            status_code=200,
            response_model=_ItemOut,
            on_committed=on_commit_json,
        )
        assert isinstance(first_json, JSONResponse)
        assert first_json.status_code == 201
        assert first_json.headers["Idempotency-Key"] == "json-2xx"
        on_commit_json.assert_awaited_once()

        g_json2 = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="json-2xx")
        replay_json = await g_json2.execute(
            AsyncMock(side_effect=AssertionError("action must not run on replay")),
            status_code=200,
            response_model=_ItemOut,
            on_committed=on_commit_json,
        )
        assert isinstance(replay_json, JSONResponse)
        assert replay_json.status_code == 201
        assert replay_json.headers["Idempotent-Replayed"] == "true"
        assert replay_json.headers["Idempotency-Key"] == "json-2xx"
        assert replay_json.body == b'{"id":10,"name":"Alpha"}'
        on_commit_json.assert_awaited_once()

        # 2. 204 No Content caches and replays with an empty body (never b"null").
        g_204_1 = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="no-content-204")
        first_204 = await g_204_1.execute(
            lambda: asyncio.sleep(0, result=Response(status_code=204)),
            status_code=204,
            response_model=None,
        )
        assert isinstance(first_204, Response)
        assert first_204.status_code == 204
        assert first_204.headers["Idempotency-Key"] == "no-content-204"

        g_204_2 = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="no-content-204")
        replay_204 = await g_204_2.execute(
            AsyncMock(side_effect=AssertionError("action must not run on replay")),
            status_code=204,
            response_model=None,
        )
        assert isinstance(replay_204, Response)
        assert replay_204.status_code == 204
        assert replay_204.body == b""
        assert replay_204.headers["Idempotent-Replayed"] == "true"
        assert replay_204.headers["Idempotency-Key"] == "no-content-204"

        # 3. StreamingResponse and PlainTextResponse fail loudly with TypeError and release the claim.
        g_stream = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="stream-200")

        async def _stream() -> AsyncGenerator[bytes]:
            yield b"chunk"

        with pytest.raises(TypeError, match="StreamingResponse"):
            await g_stream.execute(
                lambda: asyncio.sleep(0, result=StreamingResponse(_stream(), media_type="text/plain")),
                status_code=200,
                response_model=_ItemOut,
            )
        assert (
            await db.execute(select(IdempotencyKey).where(IdempotencyKey.idempotency_key == "stream-200"))
        ).scalar_one_or_none() is None

        g_plain = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="plain-200")
        with pytest.raises(TypeError, match="non-JSON 2xx Response"):
            await g_plain.execute(
                lambda: asyncio.sleep(0, result=PlainTextResponse("hello", status_code=200)),
                status_code=200,
                response_model=_ItemOut,
            )
        assert (
            await db.execute(select(IdempotencyKey).where(IdempotencyKey.idempotency_key == "plain-200"))
        ).scalar_one_or_none() is None


# ---------------------------------------------------------------------------
# F25: Legacy non-canonical CheckoutCreate.idempotency_key compatibility
# ---------------------------------------------------------------------------


def test_f25_validate_legacy_body_idempotency_key_allows_printable_and_rejects_controls() -> None:
    assert validate_legacy_body_idempotency_key("legacy key with spaces") == "legacy key with spaces"
    assert validate_legacy_body_idempotency_key("order/42+a=b@acme.com") == "order/42+a=b@acme.com"

    for bad in (
        "",
        "   ",
        "bad\nkey",
        "bad\rkey",
        "bad\tkey",
        "bad\x00key",
        "bad\x7fkey",
        "bad\x85key",
        "bad\u2028key",
        "bad\u202ekey",
        "x" * 256,
    ):
        with pytest.raises(IdempotencyKeyInvalidError):
            validate_legacy_body_idempotency_key(bad)


@pytest.mark.asyncio
async def test_f25_checkout_accepts_legacy_non_canonical_body_key_with_tenant_actor_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.app.models  # noqa: F401

    monkeypatch.setattr(settings.idempotency, "IDEMPOTENCY_ENABLED", True)
    monkeypatch.setattr(settings.app, "FRONTEND_URL", "https://app.example.com")

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with session_factory() as seed_db:
            tenant = Tenant(name="Legacy Checkout Org", slug="legacy-checkout-org", is_active=True)
            seed_db.add(tenant)
            await seed_db.flush()

            user_1 = User(
                name="Buyer One",
                username="buyer_one",
                email="buyer1@example.com",
                hashed_password="x",
                is_superuser=True,
                is_active=True,
                tenant_id=tenant.id,
            )
            user_2 = User(
                name="Buyer Two",
                username="buyer_two",
                email="buyer2@example.com",
                hashed_password="x",
                is_superuser=True,
                is_active=True,
                tenant_id=tenant.id,
            )
            plan = SubscriptionPlan(
                tenant_id=tenant.id,
                name="Pro",
                stripe_price_id_monthly="price_pro_monthly",
                price_monthly_cents=2900,
                price_yearly_cents=29000,
                is_active=True,
            )
            seed_db.add_all([user_1, user_2, plan])
            await seed_db.commit()
            tenant_id = tenant.id
            user_1_id = user_1.id
            user_2_id = user_2.id
            plan_id = plan.id

        actor_state: dict[str, Any] = {
            "user_id": user_1_id,
            "email": "buyer1@example.com",
            "username": "buyer_one",
            "no_tenant": False,
        }

        app = FastAPI()
        setup_exception_handlers(app)
        app.include_router(billing_router, prefix="/api/v1")

        @app.middleware("http")
        async def _bind_tenant(request, call_next):
            tctx = (
                None
                if actor_state["no_tenant"]
                else TenantContext(
                    tenant_id=tenant_id,
                    tenant_slug="legacy-checkout-org",
                    tenant_name="Legacy Checkout Org",
                    is_active=True,
                )
            )
            with bound_tenant(tctx):
                return await call_next(request)

        def _principal() -> tuple[AuthenticatedUser, TenantContext]:
            user = AuthenticatedUser(
                id=actor_state["user_id"],
                email=actor_state["email"],
                username=actor_state["username"],
                is_superuser=True,
                is_active=True,
                tenant_id=None if actor_state["no_tenant"] else tenant_id,
            )
            tenant_ctx = (
                NO_TENANT
                if actor_state["no_tenant"]
                else TenantContext(
                    tenant_id=tenant_id,
                    tenant_slug="legacy-checkout-org",
                    tenant_name="Legacy Checkout Org",
                    is_active=True,
                )
            )
            return user, tenant_ctx

        async def _override_db() -> AsyncGenerator[AsyncSession]:
            async with session_factory() as db:
                yield db

        async def _override_auth() -> AuthContext:
            user, tenant_ctx = _principal()
            return AuthContext(user=user, token_data=None, tenant=None if tenant_ctx is NO_TENANT else tenant_ctx)

        async def _override_req_ctx() -> AsyncGenerator[RequestContext]:
            user, tenant_ctx = _principal()
            async with session_factory() as db:
                yield RequestContext(user=user, tenant=tenant_ctx, db=db)

        app.dependency_overrides[async_get_db] = _override_db
        app.dependency_overrides[get_auth_context] = _override_auth
        app.dependency_overrides[get_request_context] = _override_req_ctx

        seen_stripe_keys: list[str | None] = []

        async def _fake_checkout(*, tenant_id: UUID, **kwargs: Any) -> Any:
            seen_stripe_keys.append(kwargs.get("idempotency_key"))
            return SimpleNamespace(
                id=f"cs_{len(seen_stripe_keys)}",
                url=f"https://checkout.stripe.com/pay/cs_{len(seen_stripe_keys)}",
                expires_at=int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
            )

        fake_gateway = SimpleNamespace(create_checkout_session=_fake_checkout)
        base_payload = {
            "plan_id": plan_id,
            "billing_interval": "monthly",
            "success_url": "https://app.example.com/ok",
            "cancel_url": "https://app.example.com/cancel",
        }

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with patch("src.app.clients.billing.stripe.get_payment_gateway", return_value=fake_gateway):
                # 1. Legacy body key with spaces/symbols succeeds (200) with derived Stripe key, no 400 break.
                r1 = await client.post(
                    "/api/v1/billing/checkout",
                    json={**base_payload, "idempotency_key": "legacy key/42+a=b@acme.com"},
                )
                assert r1.status_code == 200
                assert "Idempotency-Key" not in r1.headers
                k1 = seen_stripe_keys[-1]
                assert isinstance(k1, str) and k1.startswith("co_") and len(k1) == 51
                assert k1 != "legacy key/42+a=b@acme.com"

                # 2. Same user retrying same legacy body key derives identical Stripe key.
                r1_retry = await client.post(
                    "/api/v1/billing/checkout",
                    json={**base_payload, "idempotency_key": "legacy key/42+a=b@acme.com"},
                )
                assert r1_retry.status_code == 200
                assert seen_stripe_keys[-1] == k1

                # 3. Different user in same tenant using same legacy key gets a distinct Stripe key.
                actor_state["user_id"] = user_2_id
                actor_state["email"] = "buyer2@example.com"
                actor_state["username"] = "buyer_two"
                r2 = await client.post(
                    "/api/v1/billing/checkout",
                    json={**base_payload, "idempotency_key": "legacy key/42+a=b@acme.com"},
                )
                assert r2.status_code == 200
                assert seen_stripe_keys[-1] != k1

                # 4. Control characters in legacy body key are still rejected with 400.
                r_ctrl = await client.post(
                    "/api/v1/billing/checkout",
                    json={**base_payload, "idempotency_key": "bad\nkey"},
                )
                assert r_ctrl.status_code == 400

                # 5. Header + mismatched legacy body key is rejected with 400.
                r_mismatch = await client.post(
                    "/api/v1/billing/checkout",
                    json={**base_payload, "idempotency_key": "legacy key with spaces"},
                    headers={"Idempotency-Key": "canonical-hdr"},
                )
                assert r_mismatch.status_code == 400

                # 6. Explicit empty Idempotency-Key header stays fail-closed (400).
                r_empty_hdr = await client.post(
                    "/api/v1/billing/checkout",
                    json=base_payload,
                    headers={"Idempotency-Key": ""},
                )
                assert r_empty_hdr.status_code == 400

                # 7. Legacy body key still requires active tenant (403, not 500).
                actor_state["no_tenant"] = True
                r_no_tenant = await client.post(
                    "/api/v1/billing/checkout",
                    json={**base_payload, "idempotency_key": "legacy key with spaces"},
                )
                assert r_no_tenant.status_code == 403

        async with session_factory() as check_db:
            assert int((await check_db.execute(select(func.count()).select_from(IdempotencyKey))).scalar_one()) == 0
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# F24: Dedicated BillingRecord.is_partial_delta column (no description leak)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f24_refund_residual_uses_is_partial_delta_column_without_leaking_marker_to_description() -> None:
    import src.app.models  # noqa: F401

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with session_factory() as session:
            tenant = Tenant(name="Clean Billing Org", slug="clean-billing-org", is_active=True)
            session.add(tenant)
            await session.commit()
            await session.refresh(tenant)

            session.add(
                BillingRecord(
                    tenant_id=tenant.id,
                    user_id=None,
                    user_subscription_id=None,
                    stripe_payment_intent_id="pi_clean_delta",
                    stripe_invoice_id=None,
                    stripe_refund_id=None,
                    amount_cents=-1500,
                    currency="usd",
                    status="refunded",
                    description="Refund processed for charge ch_clean",
                )
            )
            await session.commit()

            @asynccontextmanager
            async def _tenant_ctx(tid: Any):
                tctx = TenantContext(
                    tenant_id=tid,
                    tenant_slug="clean-billing-org",
                    tenant_name="Clean Billing Org",
                    is_active=True,
                )
                with bound_tenant(tctx):
                    yield session

            sub_ref = SubscriptionRef(tenant_id=tenant.id, user_id=None, subscription_id=None)

            def _refund_event(refund_id: str, amount: int) -> Any:
                return {
                    "id": f"evt_{refund_id}",
                    "type": "refund.updated",
                    "data": {
                        "object": {
                            "id": refund_id,
                            "status": "succeeded",
                            "amount": amount,
                            "currency": "usd",
                            "payment_intent": "pi_clean_delta",
                            "charge": "ch_clean",
                        }
                    },
                }

            with (
                patch(
                    "src.app.modules.billing.webhook.handlers.refunds.find_refund_owner_by_billing_record",
                    AsyncMock(return_value=(sub_ref, tenant.id)),
                ),
                patch("src.app.modules.billing.webhook.job_tenant_context", _tenant_ctx),
            ):
                # Partial consumption reduces -1500 -> -1250 with is_partial_delta=True and clean description.
                await handle_refund_updated(_refund_event("re_p1", 250))

                delta_row = (
                    await session.execute(
                        select(BillingRecord).where(
                            BillingRecord.stripe_payment_intent_id == "pi_clean_delta",
                            BillingRecord.stripe_refund_id.is_(None),
                        )
                    )
                ).scalar_one()
                assert delta_row.amount_cents == -1250
                assert delta_row.is_partial_delta is True
                assert delta_row.description == "Refund processed for charge ch_clean"
                assert "[partial-delta-residual]" not in (delta_row.description or "")

                # Public API DTO hides is_partial_delta and emits clean description.
                read_dto = BillingRecordRead.model_validate(delta_row)
                assert read_dto.description == "Refund processed for charge ch_clean"
                assert "is_partial_delta" not in read_dto.model_dump()

                # Complete reconciliation with A=1000 then B=500 -> residual -250 consumed cleanly.
                await handle_refund_updated(_refund_event("re_p2", 1000))
                await handle_refund_updated(_refund_event("re_p3", 500))

            rows = list(
                (
                    await session.execute(
                        select(BillingRecord)
                        .where(BillingRecord.stripe_payment_intent_id == "pi_clean_delta")
                        .order_by(BillingRecord.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            assert sum(r.amount_cents for r in rows) == -1750
            assert {r.stripe_refund_id: r.amount_cents for r in rows} == {
                "re_p1": -250,
                "re_p2": -1000,
                "re_p3": -500,
            }
            assert all(r.is_partial_delta is False for r in rows)

        # BillingRecordRead strips any legacy marker from pre-migration rows.
        legacy_dto = BillingRecordRead(
            id=1,
            tenant_id=tenant.id,
            user_id=None,
            user_subscription_id=None,
            stripe_payment_intent_id="pi_legacy",
            stripe_invoice_id=None,
            stripe_refund_id=None,
            amount_cents=-400,
            currency="usd",
            status="refunded",
            description="Refund processed for charge ch_old [partial-delta-residual]",
            created_at=datetime.now(UTC),
        )
        assert legacy_dto.description == "Refund processed for charge ch_old"
    finally:
        await engine.dispose()
