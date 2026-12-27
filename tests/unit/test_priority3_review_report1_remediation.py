"""Regression tests for Priority 3 findings from review-report1.log.

Covers F7, F15, F5, F2, F3, F10, F13, F14, F8, F19, F16, and F20.
"""

from __future__ import annotations

import inspect
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Annotated, Any, get_type_hints
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

import src.app.core.idempotency.store as store_mod
import src.app.modules.tenants.gdpr_service as gdpr_mod
from src.app.api.deps.idempotency import IdempotencyGuard, _cached_type_adapter, _get_type_adapter
from src.app.api.deps.request_context import RequestContext
from src.app.core.config import settings
from src.app.core.idempotency.models import IdempotencyKey
from src.app.core.idempotency.store import ClaimState, IdempotencyScope, IdempotencyStore
from src.app.modules.tenants.gdpr_service import GDPRService
from src.app.modules.tenants.membership_service import TenantMembershipService
from src.app.modules.webhooks.router import _create_webhook_response, create_webhook_endpoint
from src.app.modules.webhooks.service import WebhookService
from src.app.shared.exceptions import UnauthorizedError


class _SampleOut(BaseModel):
    value: int


def _make_request(*, path: str = "/api/v1/webhooks", body: bytes = b"{}") -> Request:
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


def _make_ctx(db: AsyncSession, *, tenant_id: UUID | None = None, user_id: int = 11) -> RequestContext:
    tid = tenant_id or uuid4()
    user = SimpleNamespace(id=user_id, email="u@example.com", is_superuser=False)
    tenant = SimpleNamespace(id=tid, tenant_id=tid, is_active=True)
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
# F7: TypeAdapter memoization with unhashable fallback
# ---------------------------------------------------------------------------


def test_f7_type_adapter_is_memoized_and_handles_unhashable_annotations() -> None:
    _cached_type_adapter.cache_clear()
    a1 = _get_type_adapter(_SampleOut)
    a2 = _get_type_adapter(_SampleOut)
    assert a1 is a2
    assert _cached_type_adapter.cache_info().hits >= 1

    # Unhashable Annotated metadata falls back cleanly instead of raising TypeError.
    unhashable_type = Annotated[int, {"meta": "unhashable"}]
    adapter = _get_type_adapter(unhashable_type)
    assert adapter.validate_python("42") == 42


# ---------------------------------------------------------------------------
# F15: POST /webhooks honors IDEMPOTENCY_SECRET_TTL_SECONDS instead of hardcoded 900
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f15_webhooks_create_route_uses_configured_secret_ttl(
    idem_session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    sig = inspect.signature(create_webhook_endpoint)
    idem_param = sig.parameters["idem"]
    # Extract the Depends() factory closure attached to Annotated[IdempotencyGuard, Depends(...)]
    depends_obj = idem_param.annotation.__metadata__[0]
    closure_vars = inspect.getclosurevars(depends_obj.dependency).nonlocals
    assert closure_vars["encrypt_response"] is True
    assert closure_vars["ttl_seconds"] is None

    monkeypatch.setattr(settings.idempotency, "IDEMPOTENCY_SECRET_TTL_SECONDS", 1234)
    monkeypatch.setattr(settings.idempotency, "IDEMPOTENCY_ENABLED", True)

    async with idem_session_factory() as db:
        guard = depends_obj.dependency(
            request=_make_request(),
            response=Response(),
            ctx=_make_ctx(db),
            idempotency_key="wh-ttl-config-key",
        )
        captured_ttls: list[int] = []
        orig_acquire = guard._store.acquire

        async def _spy_acquire(*args: Any, **kwargs: Any) -> Any:
            captured_ttls.append(kwargs["ttl_seconds"])
            return await orig_acquire(*args, **kwargs)

        with patch.object(guard._store, "acquire", side_effect=_spy_acquire):
            await guard.execute(
                lambda: _async_return(_SampleOut(value=1)),
                status_code=201,
                response_model=_SampleOut,
            )

    assert captured_ttls == [1234]


async def _async_return(val: Any) -> Any:
    return val


# ---------------------------------------------------------------------------
# F5: purge_expired drains past 50 batches by default and warns when explicit cap is hit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f5_purge_expired_unbounded_batches_by_default_and_warns_on_explicit_cap(
    idem_session_factory,
) -> None:
    t0 = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
    tid = uuid4()

    async with idem_session_factory() as db:
        store = IdempotencyStore(db)
        # Seed 5 expired rows.
        for i in range(5):
            scope = IdempotencyScope(
                tenant_id=tid,
                user_id=1,
                http_method="POST",
                route_path="/api/v1/billing/plans",
                key=f"exp-{i}",
            )
            await store.acquire(scope, request_hash="a" * 64, ttl_seconds=60, lock_timeout_seconds=60, now=t0)

        # Explicit max_batches=2 with batch_size=1 deletes 2 rows and logs batch-cap warning.
        with patch.object(store_mod.logger, "warning") as warn_spy:
            removed_capped = await IdempotencyStore.purge_expired(
                db,
                batch_size=1,
                max_batches=2,
                max_duration_seconds=30.0,
                now=t0 + timedelta(seconds=120),
            )
        assert removed_capped == 2
        warn_spy.assert_called_once_with(
            "idempotency_purge_batch_cap_reached",
            removed=2,
            max_batches=2,
        )

        # Default max_batches=None drains all remaining expired rows without artificial 50-batch stop.
        with patch.object(store_mod.logger, "warning") as warn_spy_full:
            removed_rest = await IdempotencyStore.purge_expired(
                db,
                batch_size=1,
                max_duration_seconds=30.0,
                now=t0 + timedelta(seconds=120),
            )
        assert removed_rest == 3
        warn_spy_full.assert_not_called()


# ---------------------------------------------------------------------------
# F2: GDPR _scrub_audit_logs_chunk warns strictly once when seen_cap_warned is omitted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f2_gdpr_scrub_audit_logs_chunk_default_seen_cap_warned_warns_once() -> None:
    tid = uuid4()
    audit_rows = [
        SimpleNamespace(
            id=uuid4(),
            tenant_id=tid,
            user_id=10,
            ip_address="198.51.100.1",
            user_agent="ua",
            details=None,
        )
        for _ in range(5)
    ]

    db = AsyncMock()
    exec_result = MagicMock()
    exec_result.scalars.return_value.all.return_value = audit_rows
    db.execute = AsyncMock(return_value=exec_result)
    db.flush = AsyncMock()

    svc = GDPRService(db)
    seen: set[UUID] = set()

    with (
        patch.object(gdpr_mod, "_AUDIT_SCRUB_SEEN_IDS_CAP", 2),
        patch.object(gdpr_mod.logger, "warning") as warn_spy,
    ):
        # Omit seen_cap_warned (defaults to None) — must still warn strictly once, not per remaining row.
        count = await svc._scrub_audit_logs_chunk(
            user_identities=[(10, "u@example.invalid", "", frozenset({tid}))],
            default_scoped_tenants=frozenset({tid}),
            seen_audit_ids=seen,
        )

    assert count == 5
    assert len(seen) == 2
    warn_spy.assert_called_once_with("gdpr_audit_scrub_seen_ids_cap_reached", cap=2)


# ---------------------------------------------------------------------------
# F3: TenantMembershipService.switch_workspace honors iat / exp fallbacks directly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f3_switch_workspace_honors_iat_and_exp_fallbacks_directly() -> None:
    svc = TenantMembershipService(AsyncMock())
    now_ts = time.time()

    # Expired legacy exp ceiling rejected directly by switch_workspace without router pre-resolution.
    with pytest.raises(UnauthorizedError, match="maximum duration"):
        await svc.switch_workspace(
            user_id=1,
            target_tenant_id=uuid4(),
            exp=now_ts - 10,
        )

    # Expired iat + MAX_SESSION_DURATION_DAYS rejected directly by switch_workspace.
    max_sec = settings.crypt.MAX_SESSION_DURATION_DAYS * 86400
    with pytest.raises(UnauthorizedError, match="maximum duration"):
        await svc.switch_workspace(
            user_id=1,
            target_tenant_id=uuid4(),
            iat=now_ts - max_sec - 10,
        )


# ---------------------------------------------------------------------------
# F10: IdempotencyStore.release commits by default (and supports commit=False)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f10_store_release_commits_by_default_and_respects_commit_false(idem_session_factory) -> None:
    scope_auto = IdempotencyScope(
        tenant_id=uuid4(),
        user_id=1,
        http_method="POST",
        route_path="/api/v1/billing/plans",
        key="rel-auto",
    )
    async with idem_session_factory() as db1:
        store1 = IdempotencyStore(db1)
        claim = await store1.acquire(scope_auto, request_hash="a" * 64, ttl_seconds=300, lock_timeout_seconds=60)
        # No manual db1.commit() needed — release commits durably by default.
        await store1.release(record_id=claim.record_id, lock_token=claim.lock_token or "")

    async with idem_session_factory() as db2:
        row = (
            await db2.execute(select(IdempotencyKey).where(IdempotencyKey.id == claim.record_id))
        ).scalar_one_or_none()
        assert row is None

    scope_manual = IdempotencyScope(
        tenant_id=uuid4(),
        user_id=1,
        http_method="POST",
        route_path="/api/v1/billing/plans",
        key="rel-manual",
    )
    async with idem_session_factory() as db3:
        store3 = IdempotencyStore(db3)
        claim2 = await store3.acquire(scope_manual, request_hash="b" * 64, ttl_seconds=300, lock_timeout_seconds=60)
        await store3.release(record_id=claim2.record_id, lock_token=claim2.lock_token or "", commit=False)
        await db3.rollback()

    async with idem_session_factory() as db4:
        row2 = (
            await db4.execute(select(IdempotencyKey).where(IdempotencyKey.id == claim2.record_id))
        ).scalar_one_or_none()
        assert row2 is not None


# ---------------------------------------------------------------------------
# F13: IdempotencyGuard.manages_commit tracks override_key and IDEMPOTENCY_ENABLED
# ---------------------------------------------------------------------------


def test_f13_guard_manages_commit_matches_execute_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings.idempotency, "IDEMPOTENCY_ENABLED", True)
    ctx = _make_ctx(MagicMock())

    guard_no_hdr = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key=None)
    assert guard_no_hdr.active is False
    assert guard_no_hdr.manages_commit() is False
    assert guard_no_hdr.manages_commit(override_key="body-override") is True

    guard_with_hdr = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="hdr-key")
    assert guard_with_hdr.active is True
    assert guard_with_hdr.manages_commit() is True

    monkeypatch.setattr(settings.idempotency, "IDEMPOTENCY_ENABLED", False)
    assert guard_no_hdr.manages_commit(override_key="body-override") is False
    assert guard_with_hdr.manages_commit() is False


# ---------------------------------------------------------------------------
# F14: WebhookService.create_endpoint skips cache eviction when commit=False
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f14_webhook_create_endpoint_never_evicts_cache_when_commit_false() -> None:
    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    svc = WebhookService(db)

    with (
        patch("src.app.modules.webhooks.utils.validate_url_ssrf", AsyncMock(return_value=None)),
        patch.object(svc, "_invalidate_endpoints_cache", AsyncMock()) as inv_spy,
    ):
        # Default invalidate_cache=True + commit=False MUST NOT evict cache pre-commit.
        await svc.create_endpoint(
            tenant_id=uuid4(),
            url="https://hooks.example.com/a",
            event_type="user.created",
            commit=False,
        )
        inv_spy.assert_not_awaited()
        db.flush.assert_awaited_once()
        db.commit.assert_not_awaited()

        # commit=True + invalidate_cache=True DOES evict cache post-commit.
        await svc.create_endpoint(
            tenant_id=uuid4(),
            url="https://hooks.example.com/b",
            event_type="user.created",
            commit=True,
            invalidate_cache=True,
        )
        inv_spy.assert_awaited_once()
        db.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# F8, F16, F19, F20: Typing, DI marker hygiene, scalar JSON replay, clean __all__
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f8_f16_f19_f20_typing_hygiene_scalar_replay_and_public_exports(idem_session_factory) -> None:
    # F8: record_id is strictly typed as UUID on both internal cleanup methods.
    rel_hints = get_type_hints(IdempotencyGuard._do_release_claim)
    cleanup_hints = get_type_hints(IdempotencyGuard._best_effort_cleanup)
    assert rel_hints["record_id"] is UUID
    assert cleanup_hints["record_id"] is UUID

    # F16: Plain helper & __init__ use RequestContext rather than FastAPI's Annotated RequestContextDep.
    helper_hints = get_type_hints(_create_webhook_response, include_extras=True)
    init_hints = get_type_hints(IdempotencyGuard.__init__, include_extras=True)
    assert helper_hints["ctx"] is RequestContext
    assert init_hints["ctx"] is RequestContext

    # F19: Scalar JSON values (str/int/bool) round-trip cleanly through IdempotencyKey.response_body.
    scope = IdempotencyScope(
        tenant_id=uuid4(),
        user_id=1,
        http_method="POST",
        route_path="/api/v1/scalar",
        key="scalar-key",
    )
    async with idem_session_factory() as db:
        store = IdempotencyStore(db)
        claim = await store.acquire(scope, request_hash="c" * 64, ttl_seconds=300, lock_timeout_seconds=60)
        ok = await store.complete(
            record_id=claim.record_id,
            lock_token=claim.lock_token or "",
            status_code=200,
            body="scalar-ok",
        )
        assert ok is True
        replay = await store.acquire(scope, request_hash="c" * 64, ttl_seconds=300, lock_timeout_seconds=60)
        assert replay.state == ClaimState.REPLAY
        assert replay.response_body == "scalar-ok"

    # F20: Private helpers are excluded from store.__all__.
    assert "_ensure_utc" not in store_mod.__all__
    assert "_resolve_idempotency_encryptor" not in store_mod.__all__
    assert set(store_mod.__all__) == {"ClaimOutcome", "ClaimState", "IdempotencyScope", "IdempotencyStore"}
