"""Unit tests for IdempotencyStore state machine and IdempotencyGuard adapter."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from src.app.api.deps.idempotency import IdempotencyGuard
from src.app.api.deps.request_context import NO_TENANT, RequestContext
from src.app.core.config import EnvironmentOption, settings
from src.app.core.idempotency.models import IdempotencyKey
from src.app.core.idempotency.store import (
    ClaimState,
    IdempotencyScope,
    IdempotencyStore,
    _ensure_utc,
)
from src.app.core.security.encryption import reset_encryption_caches
from src.app.shared.exceptions import (
    IdempotencyConflictError,
    IdempotencyKeyInvalidError,
    IdempotencyPayloadMismatchError,
    ServiceUnavailableError,
    TenantContextError,
)


@pytest_asyncio.fixture
async def idem_session_factory():
    """In-memory SQLite async engine creating only the IdempotencyKey table (proves NFR-6)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: IdempotencyKey.__table__.create(sync_conn, checkfirst=True))
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


def _make_scope(
    *, tenant_id=None, user_id: int = 1, key: str = "k-1", route: str = "/api/v1/billing/plans"
) -> IdempotencyScope:
    return IdempotencyScope(
        tenant_id=tenant_id or uuid4(),
        user_id=user_id,
        http_method="POST",
        route_path=route,
        key=key,
    )


def _make_request(
    *, method: str = "POST", path: str = "/api/v1/billing/plans", body: bytes = b'{"name":"Pro"}', query: bytes = b""
) -> Request:
    async def _receive():
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query,
        "root_path": "",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    return Request(scope, _receive)


def _make_ctx(db: AsyncSession, *, tenant_id=None, user_id: int = 42, has_tenant: bool = True) -> RequestContext:
    tid = tenant_id or uuid4()
    user = SimpleNamespace(id=user_id, email="u@example.com", is_superuser=False)
    tenant = SimpleNamespace(id=tid, tenant_id=tid, is_active=True) if has_tenant else NO_TENANT
    return RequestContext(user=user, tenant=tenant, db=db)  # type: ignore[arg-type]


class TestIdempotencyStoreStateMachine:
    @pytest.mark.asyncio
    async def test_fresh_acquire_complete_replay_and_explicit_updated_at(self, idem_session_factory) -> None:
        t0 = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=5)
        scope = _make_scope()

        async with idem_session_factory() as db:
            store = IdempotencyStore(db)
            outcome = await store.acquire(
                scope,
                request_hash="a" * 64,
                ttl_seconds=3600,
                lock_timeout_seconds=60,
                now=t0,
            )
            assert outcome.state == ClaimState.ACQUIRED
            assert outcome.lock_token is not None

            ok = await store.complete(
                record_id=outcome.record_id,
                lock_token=outcome.lock_token,
                status_code=201,
                body={"id": 1, "name": "Pro"},
                now=t1,
            )
            assert ok is True

            row = (await db.execute(select(IdempotencyKey).where(IdempotencyKey.id == outcome.record_id))).scalar_one()
            assert _ensure_utc(row.updated_at) == t1

            replay = await store.acquire(
                scope,
                request_hash="a" * 64,
                ttl_seconds=3600,
                lock_timeout_seconds=60,
                now=t1 + timedelta(seconds=1),
            )
            assert replay.state == ClaimState.REPLAY
            assert replay.response_status == 201
            assert replay.response_body == {"id": 1, "name": "Pro"}

    @pytest.mark.asyncio
    async def test_payload_mismatch_raises_422_with_details(self, idem_session_factory) -> None:
        scope = _make_scope(key="k-mismatch")
        async with idem_session_factory() as db:
            store = IdempotencyStore(db)
            outcome = await store.acquire(scope, request_hash="1" * 64, ttl_seconds=3600, lock_timeout_seconds=60)
            assert outcome.lock_token is not None
            await store.complete(
                record_id=outcome.record_id,
                lock_token=outcome.lock_token,
                status_code=201,
                body={"ok": True},
            )
            with pytest.raises(IdempotencyPayloadMismatchError) as exc_info:
                await store.acquire(scope, request_hash="2" * 64, ttl_seconds=3600, lock_timeout_seconds=60)
            assert exc_info.value.resolve_http_status() == 422
            assert exc_info.value.http_details() == {"idempotency_key": "k-mismatch"}

    @pytest.mark.asyncio
    async def test_active_inflight_raises_409_with_retry_after_and_details(self, idem_session_factory) -> None:
        t0 = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
        scope = _make_scope(key="k-inflight")
        async with idem_session_factory() as db:
            store = IdempotencyStore(db)
            await store.acquire(scope, request_hash="a" * 64, ttl_seconds=3600, lock_timeout_seconds=60, now=t0)
            with pytest.raises(IdempotencyConflictError) as exc_info:
                await store.acquire(
                    scope,
                    request_hash="a" * 64,
                    ttl_seconds=3600,
                    lock_timeout_seconds=60,
                    now=t0 + timedelta(seconds=10),
                )
            assert exc_info.value.resolve_http_status() == 409
            assert exc_info.value.http_headers() == {"Retry-After": "2"}
            assert exc_info.value.http_details() == {"idempotency_key": "k-inflight"}

    @pytest.mark.asyncio
    async def test_stale_takeover_and_fencing_token_rejects_slow_original(self, idem_session_factory) -> None:
        t0 = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
        t_stale = t0 + timedelta(seconds=61)
        scope = _make_scope(key="k-stale")

        async with idem_session_factory() as db1, idem_session_factory() as db2:
            store1 = IdempotencyStore(db1)
            store2 = IdempotencyStore(db2)

            first = await store1.acquire(scope, request_hash="a" * 64, ttl_seconds=300, lock_timeout_seconds=60, now=t0)
            assert first.lock_token is not None

            takeover = await store2.acquire(
                scope, request_hash="a" * 64, ttl_seconds=300, lock_timeout_seconds=60, now=t_stale
            )
            assert takeover.state == ClaimState.ACQUIRED
            assert takeover.record_id == first.record_id
            assert takeover.lock_token != first.lock_token

            # Original slow request loses fencing token: complete() returns False and does not overwrite
            slow_completed = await store1.complete(
                record_id=first.record_id,
                lock_token=first.lock_token,
                status_code=201,
                body={"winner": "slow"},
                now=t_stale + timedelta(seconds=1),
            )
            assert slow_completed is False

            # Winner commits cleanly
            winner_completed = await store2.complete(
                record_id=takeover.record_id,
                lock_token=takeover.lock_token or "",
                status_code=201,
                body={"winner": "takeover"},
                now=t_stale + timedelta(seconds=2),
            )
            assert winner_completed is True

            row = (await db2.execute(select(IdempotencyKey).where(IdempotencyKey.id == first.record_id))).scalar_one()
            assert row.response_body == {"winner": "takeover"}
            assert _ensure_utc(row.expires_at) == t_stale + timedelta(seconds=300)

    @pytest.mark.asyncio
    async def test_expired_completed_row_resets_and_accepts_new_payload(self, idem_session_factory) -> None:
        t0 = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
        t_exp = t0 + timedelta(seconds=120)
        scope = _make_scope(key="k-expired")

        async with idem_session_factory() as db:
            store = IdempotencyStore(db)
            first = await store.acquire(scope, request_hash="1" * 64, ttl_seconds=60, lock_timeout_seconds=60, now=t0)
            await store.complete(
                record_id=first.record_id,
                lock_token=first.lock_token or "",
                status_code=201,
                body={"v": 1},
                now=t0 + timedelta(seconds=1),
            )

            reclaimed = await store.acquire(
                scope, request_hash="2" * 64, ttl_seconds=60, lock_timeout_seconds=60, now=t_exp
            )
            assert reclaimed.state == ClaimState.ACQUIRED
            assert reclaimed.record_id == first.record_id
            assert reclaimed.lock_token != first.lock_token

    @pytest.mark.asyncio
    async def test_conflict_followed_by_concurrent_delete_retries_and_acquires(self, idem_session_factory) -> None:
        scope = _make_scope(key="k-race-delete")
        async with idem_session_factory() as db:
            store = IdempotencyStore(db)
            original_try_insert = store._try_insert_in_progress
            call_count = 0

            async def flaky_insert(**kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return None  # Simulate conflict whose owner releases before SELECT
                return await original_try_insert(**kwargs)

            with patch.object(store, "_try_insert_in_progress", side_effect=flaky_insert):
                outcome = await store.acquire(scope, request_hash="a" * 64, ttl_seconds=300, lock_timeout_seconds=60)
            assert outcome.state == ClaimState.ACQUIRED
            assert call_count == 2

    @pytest.mark.asyncio
    async def test_release_deletes_in_progress_only(self, idem_session_factory) -> None:
        scope = _make_scope(key="k-release")
        async with idem_session_factory() as db:
            store = IdempotencyStore(db)
            first = await store.acquire(scope, request_hash="a" * 64, ttl_seconds=300, lock_timeout_seconds=60)
            await store.release(record_id=first.record_id, lock_token="wrong-token")
            await db.commit()
            assert (
                await db.execute(select(IdempotencyKey).where(IdempotencyKey.id == first.record_id))
            ).scalar_one_or_none() is not None

            await store.release(record_id=first.record_id, lock_token=first.lock_token or "")
            await db.commit()
            assert (
                await db.execute(select(IdempotencyKey).where(IdempotencyKey.id == first.record_id))
            ).scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_fernet_encryption_roundtrip_local_fallback_fail_closed_and_decryption_error(
        self, idem_session_factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key1 = Fernet.generate_key().decode()
        key2 = Fernet.generate_key().decode()
        monkeypatch.setattr(settings.crypt, "ENCRYPTION_KEY", SecretStr(key1))
        monkeypatch.setattr(settings.crypt, "ENCRYPTION_KEY_OLD", None)
        reset_encryption_caches()

        scope = _make_scope(key="k-secret", route="/api/v1/webhooks")
        async with idem_session_factory() as db:
            store = IdempotencyStore(db)
            outcome = await store.acquire(scope, request_hash="s" * 64, ttl_seconds=900, lock_timeout_seconds=60)
            await store.complete(
                record_id=outcome.record_id,
                lock_token=outcome.lock_token or "",
                status_code=201,
                body={"secret": "whsec_super_secret"},
                encrypt_response=True,
            )

            row = (await db.execute(select(IdempotencyKey).where(IdempotencyKey.id == outcome.record_id))).scalar_one()
            assert row.is_encrypted is True
            assert isinstance(row.response_body, dict)
            assert "__idem_enc__" in row.response_body
            assert "whsec_super_secret" not in str(row.response_body)

            # Successful replay decryption
            replay = await store.acquire(scope, request_hash="s" * 64, ttl_seconds=900, lock_timeout_seconds=60)
            assert replay.state == ClaimState.REPLAY
            assert replay.response_body == {"secret": "whsec_super_secret"}

            # Rotate key without ENCRYPTION_KEY_OLD -> 503 ServiceUnavailableError
            monkeypatch.setattr(settings.crypt, "ENCRYPTION_KEY", SecretStr(key2))
            reset_encryption_caches()
            with pytest.raises(ServiceUnavailableError):
                await store.acquire(scope, request_hash="s" * 64, ttl_seconds=900, lock_timeout_seconds=60)

            # Missing key in LOCAL -> fallback plaintext with is_encrypted=False
            monkeypatch.setattr(settings.crypt, "ENCRYPTION_KEY", None)
            monkeypatch.setattr(settings.env, "ENVIRONMENT", EnvironmentOption.LOCAL)
            reset_encryption_caches()
            scope_local = _make_scope(key="k-local", route="/api/v1/webhooks")
            loc = await store.acquire(scope_local, request_hash="l" * 64, ttl_seconds=900, lock_timeout_seconds=60)
            await store.complete(
                record_id=loc.record_id,
                lock_token=loc.lock_token or "",
                status_code=201,
                body={"secret": "local_plain"},
                encrypt_response=True,
            )
            row_local = (
                await db.execute(select(IdempotencyKey).where(IdempotencyKey.id == loc.record_id))
            ).scalar_one()
            assert row_local.is_encrypted is False
            assert row_local.response_body == {"secret": "local_plain"}

            # Missing key in PRODUCTION -> fail-closed 503
            monkeypatch.setattr(settings.env, "ENVIRONMENT", EnvironmentOption.PRODUCTION)
            reset_encryption_caches()
            scope_prod = _make_scope(key="k-prod", route="/api/v1/webhooks")
            prod = await store.acquire(scope_prod, request_hash="p" * 64, ttl_seconds=900, lock_timeout_seconds=60)
            with pytest.raises(ServiceUnavailableError):
                await store.complete(
                    record_id=prod.record_id,
                    lock_token=prod.lock_token or "",
                    status_code=201,
                    body={"secret": "prod_secret"},
                    encrypt_response=True,
                )
        reset_encryption_caches()

    @pytest.mark.asyncio
    async def test_max_response_bytes_pattern_a_vs_pattern_b_sentinel(
        self, idem_session_factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings.idempotency, "IDEMPOTENCY_MAX_RESPONSE_BYTES", 64)
        big_body = {"blob": "x" * 200}

        async with idem_session_factory() as db:
            store = IdempotencyStore(db)
            # Pattern A: raises error instead of deleting protection silently
            scope_a = _make_scope(key="k-big-a")
            claim_a = await store.acquire(scope_a, request_hash="a" * 64, ttl_seconds=300, lock_timeout_seconds=60)
            with pytest.raises(RuntimeError, match="IDEMPOTENCY_MAX_RESPONSE_BYTES"):
                await store.complete(
                    record_id=claim_a.record_id,
                    lock_token=claim_a.lock_token or "",
                    status_code=201,
                    body=big_body,
                    allow_external_overflow_sentinel=False,
                )

            # Pattern B: stores sentinel and replay fails closed with 503 (never 200)
            scope_b = _make_scope(key="k-big-b", route="/api/v1/billing/checkout")
            claim_b = await store.acquire(scope_b, request_hash="b" * 64, ttl_seconds=300, lock_timeout_seconds=60)
            ok = await store.complete(
                record_id=claim_b.record_id,
                lock_token=claim_b.lock_token or "",
                status_code=200,
                body=big_body,
                allow_external_overflow_sentinel=True,
            )
            assert ok is True
            with pytest.raises(ServiceUnavailableError):
                await store.acquire(scope_b, request_hash="b" * 64, ttl_seconds=300, lock_timeout_seconds=60)

    @pytest.mark.asyncio
    async def test_purge_expired_removes_completed_and_abandoned_in_progress(self, idem_session_factory) -> None:
        t0 = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
        async with idem_session_factory() as db:
            store = IdempotencyStore(db)
            # Expired completed
            c1 = await store.acquire(
                _make_scope(key="exp-1"), request_hash="1" * 64, ttl_seconds=60, lock_timeout_seconds=60, now=t0
            )
            await store.complete(
                record_id=c1.record_id, lock_token=c1.lock_token or "", status_code=201, body={"ok": 1}, now=t0
            )
            # Expired abandoned in_progress
            await store.acquire(
                _make_scope(key="exp-2"), request_hash="2" * 64, ttl_seconds=60, lock_timeout_seconds=60, now=t0
            )
            # Active (unexpired)
            await store.acquire(
                _make_scope(key="live-1"), request_hash="3" * 64, ttl_seconds=3600, lock_timeout_seconds=60, now=t0
            )

            removed = await IdempotencyStore.purge_expired(
                db, batch_size=1, max_batches=10, max_duration_seconds=30.0, now=t0 + timedelta(seconds=120)
            )
            assert removed == 2
            remaining = list((await db.execute(select(IdempotencyKey.idempotency_key))).scalars().all())
            assert remaining == ["live-1"]


class _AliasedOut(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)
    item_id: int = Field(alias="itemId")
    name: str


class TestIdempotencyGuardAdapter:
    @pytest.mark.asyncio
    async def test_disabled_kill_switch_is_zero_query_passthrough(
        self, idem_session_factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings.idempotency, "IDEMPOTENCY_ENABLED", False)
        async with idem_session_factory() as db:
            guard = IdempotencyGuard(
                request=_make_request(),
                response=Response(),
                ctx=_make_ctx(db),
                header_key="bad key with spaces",
            )
            assert guard.active is False
            assert guard.resolve_key(body_key="also bad key") is None
            res = await guard.execute(
                lambda: asyncio.sleep(0, result={"itemId": 7, "name": "ok"}),
                status_code=201,
                response_model=_AliasedOut,
            )
            assert res == {"itemId": 7, "name": "ok"}
            rows = list((await db.execute(select(IdempotencyKey))).scalars().all())
            assert rows == []

    @pytest.mark.asyncio
    async def test_resolve_key_empty_body_compat_mismatch_and_no_tenant(self, idem_session_factory) -> None:
        async with idem_session_factory() as db:
            guard = IdempotencyGuard(
                request=_make_request(),
                response=Response(),
                ctx=_make_ctx(db),
                header_key=None,
            )
            assert guard.resolve_key(body_key="") is None
            assert guard.resolve_key(body_key="body-key-1") == "body-key-1"

            guard_both = IdempotencyGuard(
                request=_make_request(),
                response=Response(),
                ctx=_make_ctx(db),
                header_key="hdr-key",
            )
            with pytest.raises(IdempotencyKeyInvalidError):
                guard_both.resolve_key(body_key="other-key")

            guard_no_tenant = IdempotencyGuard(
                request=_make_request(),
                response=Response(),
                ctx=_make_ctx(db, has_tenant=False),
                header_key="hdr-key",
            )
            with pytest.raises(TenantContextError):
                guard_no_tenant.resolve_key()

    @pytest.mark.asyncio
    async def test_execute_by_alias_replay_on_committed_and_non_2xx_response(self, idem_session_factory) -> None:
        tid = uuid4()
        async with idem_session_factory() as db:
            ctx = _make_ctx(db, tenant_id=tid)
            resp1 = Response()
            on_commit_calls = 0

            async def _on_commit() -> None:
                nonlocal on_commit_calls
                on_commit_calls += 1

            guard1 = IdempotencyGuard(request=_make_request(), response=resp1, ctx=ctx, header_key="alias-key")
            orm_like = SimpleNamespace(item_id=9, name="Alpha", extra_secret="must_be_filtered")
            first = await guard1.execute(
                lambda: asyncio.sleep(0, result=orm_like),
                status_code=201,
                response_model=_AliasedOut,
                on_committed=_on_commit,
            )
            assert isinstance(first, _AliasedOut)
            assert resp1.headers["Idempotency-Key"] == "alias-key"
            assert on_commit_calls == 1

            # Replay returns JSONResponse with by_alias=True field name and filtered extra
            guard2 = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="alias-key")
            replayed = await guard2.execute(
                AsyncMock(side_effect=AssertionError("handler must not run on replay")),
                status_code=201,
                response_model=_AliasedOut,
                on_committed=_on_commit,
            )
            assert isinstance(replayed, JSONResponse)
            assert replayed.status_code == 201
            assert replayed.headers["Idempotent-Replayed"] == "true"
            assert replayed.headers["Idempotency-Key"] == "alias-key"
            assert replayed.body == b'{"itemId":9,"name":"Alpha"}'
            assert on_commit_calls == 1

            # Direct non-2xx Response releases claim and is never cached
            guard3 = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="non-2xx-key")
            non_2xx = await guard3.execute(
                lambda: asyncio.sleep(0, result=JSONResponse(content={"err": "bad"}, status_code=400)),
                status_code=201,
                response_model=_AliasedOut,
            )
            assert isinstance(non_2xx, JSONResponse)
            assert non_2xx.status_code == 400
            leftover = (
                await db.execute(select(IdempotencyKey).where(IdempotencyKey.idempotency_key == "non-2xx-key"))
            ).scalar_one_or_none()
            assert leftover is None

    @pytest.mark.asyncio
    async def test_execute_releases_claim_on_exception_and_cancelled_error(self, idem_session_factory) -> None:
        tid = uuid4()
        async with idem_session_factory() as db:
            ctx = _make_ctx(db, tenant_id=tid)

            guard_err = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="err-key")

            async def _boom():
                raise ValueError("transient boom")

            with pytest.raises(ValueError, match="transient boom"):
                await guard_err.execute(_boom, status_code=201, response_model=_AliasedOut)
            assert (
                await db.execute(select(IdempotencyKey).where(IdempotencyKey.idempotency_key == "err-key"))
            ).scalar_one_or_none() is None

            guard_cancel = IdempotencyGuard(
                request=_make_request(), response=Response(), ctx=ctx, header_key="cancel-key"
            )

            async def _cancel():
                raise asyncio.CancelledError()

            with pytest.raises(asyncio.CancelledError):
                await guard_cancel.execute(_cancel, status_code=201, response_model=_AliasedOut)
            assert (
                await db.execute(select(IdempotencyKey).where(IdempotencyKey.idempotency_key == "cancel-key"))
            ).scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_execute_fencing_loss_pattern_a_raises_409_and_skips_on_committed_while_pattern_b_returns_result(
        self, idem_session_factory
    ) -> None:
        tid = uuid4()
        async with idem_session_factory() as db:
            ctx = _make_ctx(db, tenant_id=tid)
            on_committed = AsyncMock()

            # Pattern A lock loss -> 409 and skip on_committed
            guard_a = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="lost-a")
            with patch.object(guard_a._store, "complete", new=AsyncMock(return_value=False)):
                with pytest.raises(IdempotencyConflictError):
                    await guard_a.execute(
                        lambda: asyncio.sleep(0, result={"itemId": 1, "name": "A"}),
                        status_code=201,
                        response_model=_AliasedOut,
                        on_committed=on_committed,
                        allow_external_overflow_sentinel=False,
                    )
            on_committed.assert_not_awaited()

            # Pattern B lock loss -> returns validated result, invokes on_committed (F-08), sets header
            resp_b = Response()
            on_committed_b = AsyncMock()
            guard_b = IdempotencyGuard(request=_make_request(), response=resp_b, ctx=ctx, header_key="lost-b")
            with patch.object(guard_b._store, "complete", new=AsyncMock(return_value=False)):
                result_b = await guard_b.execute(
                    lambda: asyncio.sleep(0, result={"itemId": 2, "name": "B"}),
                    status_code=200,
                    response_model=_AliasedOut,
                    on_committed=on_committed_b,
                    allow_external_overflow_sentinel=True,
                )
            assert isinstance(result_b, _AliasedOut)
            assert result_b.item_id == 2
            assert resp_b.headers["Idempotency-Key"] == "lost-b"
            on_committed_b.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_resolve_key_with_legacy_fallback_all_branches(
        self, idem_session_factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with idem_session_factory() as db:
            guard = IdempotencyGuard(
                request=_make_request(),
                response=Response(),
                ctx=_make_ctx(db),
                header_key=None,
            )
            assert guard.resolve_key_with_legacy_fallback(body_key=None) == (None, None)
            assert guard.resolve_key_with_legacy_fallback(body_key="") == (None, None)
            assert guard.resolve_key_with_legacy_fallback(body_key="canonical-1") == (
                "canonical-1",
                "canonical-1",
            )

            with patch("src.app.api.deps.idempotency.logger.warning") as warn_mock:
                assert guard.resolve_key_with_legacy_fallback(body_key="legacy key+1@acme") == (
                    None,
                    "legacy key+1@acme",
                )
            warn_mock.assert_called_once()

            guard_hdr = IdempotencyGuard(
                request=_make_request(),
                response=Response(),
                ctx=_make_ctx(db),
                header_key="hdr-key",
            )
            assert guard_hdr.resolve_key_with_legacy_fallback(body_key="hdr-key") == ("hdr-key", "hdr-key")
            with pytest.raises(IdempotencyKeyInvalidError):
                guard_hdr.resolve_key_with_legacy_fallback(body_key="different-key")

            guard_no_tenant = IdempotencyGuard(
                request=_make_request(),
                response=Response(),
                ctx=_make_ctx(db, has_tenant=False),
                header_key=None,
            )
            with pytest.raises(TenantContextError):
                guard_no_tenant.resolve_key_with_legacy_fallback(body_key="legacy key")

            monkeypatch.setattr(settings.idempotency, "IDEMPOTENCY_ENABLED", False)
            assert guard_hdr.resolve_key_with_legacy_fallback(body_key="different-key") == (None, None)

    @pytest.mark.asyncio
    async def test_execute_204_and_bodyless_2xx_response_replay_cleanly(self, idem_session_factory) -> None:
        tid = uuid4()
        async with idem_session_factory() as db:
            ctx = _make_ctx(db, tenant_id=tid)

            # 204 with accidental JSON body must still store/replay as a bodyless 204 Response.
            guard_204 = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="k-204")
            await guard_204.execute(
                lambda: asyncio.sleep(0, result=JSONResponse(content={"ignored": True}, status_code=204)),
                status_code=204,
                response_model=None,
            )
            replay_204 = await IdempotencyGuard(
                request=_make_request(), response=Response(), ctx=ctx, header_key="k-204"
            ).execute(
                AsyncMock(side_effect=AssertionError("must replay")),
                status_code=204,
                response_model=None,
            )
            assert isinstance(replay_204, Response)
            assert not isinstance(replay_204, JSONResponse)
            assert replay_204.status_code == 204
            assert replay_204.body == b""

            # Bodyless 202 Response (media_type=None) must replay as an empty 202 Response, not JSON "null".
            guard_202 = IdempotencyGuard(request=_make_request(), response=Response(), ctx=ctx, header_key="k-202")
            await guard_202.execute(
                lambda: asyncio.sleep(0, result=Response(status_code=202)),
                status_code=202,
                response_model=None,
            )
            replay_202 = await IdempotencyGuard(
                request=_make_request(), response=Response(), ctx=ctx, header_key="k-202"
            ).execute(
                AsyncMock(side_effect=AssertionError("must replay")),
                status_code=202,
                response_model=None,
            )
            assert isinstance(replay_202, Response)
            assert not isinstance(replay_202, JSONResponse)
            assert replay_202.status_code == 202
            assert replay_202.body == b""

    @pytest.mark.asyncio
    async def test_purge_expired_rejects_unbounded_configuration(self, idem_session_factory) -> None:
        async with idem_session_factory() as db:
            with pytest.raises(ValueError, match="max_batches"):
                await IdempotencyStore.purge_expired(db, max_batches=None, max_duration_seconds=0.0)

    @pytest.mark.asyncio
    async def test_purge_expired_does_not_delete_row_reclaimed_between_select_and_delete(
        self, idem_session_factory
    ) -> None:
        """F-01 regression: _cas_reset_expired reuses the row PK; purge DELETE must re-check expires_at."""
        t0 = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
        t_purge = t0 + timedelta(seconds=120)
        scope = _make_scope(key="reclaimed-race-key")

        async with idem_session_factory() as seed_db:
            seed_store = IdempotencyStore(seed_db)
            initial = await seed_store.acquire(
                scope,
                request_hash="1" * 64,
                ttl_seconds=60,
                lock_timeout_seconds=60,
                now=t0,
            )
            assert await seed_store.complete(
                record_id=initial.record_id,
                lock_token=initial.lock_token or "",
                status_code=201,
                body={"v": 1},
                now=t0,
            )

        reclaimed_outcome = None
        async with idem_session_factory() as purge_db:
            real_execute = purge_db.execute
            call_count = 0

            async def _execute_with_concurrent_reclaim(stmt, *args, **kwargs):
                nonlocal call_count, reclaimed_outcome
                call_count += 1
                res = await real_execute(stmt, *args, **kwargs)
                if call_count == 1:
                    # Immediately after SELECT id returns the expired row, a live request
                    # reclaims the same row in-place via _cas_reset_expired() before DELETE runs.
                    async with idem_session_factory() as live_db:
                        live_store = IdempotencyStore(live_db)
                        reclaimed_outcome = await live_store.acquire(
                            scope,
                            request_hash="2" * 64,
                            ttl_seconds=300,
                            lock_timeout_seconds=60,
                            now=t_purge,
                        )
                return res

            purge_db.execute = _execute_with_concurrent_reclaim  # type: ignore[method-assign]
            removed = await IdempotencyStore.purge_expired(
                purge_db,
                batch_size=10,
                max_batches=5,
                max_duration_seconds=30.0,
                now=t_purge,
            )

        assert reclaimed_outcome is not None
        assert reclaimed_outcome.state == ClaimState.ACQUIRED
        assert reclaimed_outcome.record_id == initial.record_id
        assert removed == 0

        async with idem_session_factory() as verify_db:
            verify_store = IdempotencyStore(verify_db)
            completed = await verify_store.complete(
                record_id=reclaimed_outcome.record_id,
                lock_token=reclaimed_outcome.lock_token or "",
                status_code=201,
                body={"v": 2},
                now=t_purge,
            )
            assert completed is True
