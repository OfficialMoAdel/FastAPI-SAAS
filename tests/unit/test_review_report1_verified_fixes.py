"""Regression tests for all verified Report 1 findings from review-report1.log.

Covers:
- F01 / F09 / F24: OpenAPI/ReDoc URL & title HTML escaping + staging docs HttpOnly cookie auth
- F02 / F03: Shutdown budget independent env parsing, warnings, and shared named constants
- F04 / F13 / F14 / F21 / F23: Coordinated auto-ban index backfill (per-batch TIME, leader lock,
  completion marker, iteration cap + truncation warning, narrow RedisError/OSError catch returning
  progress, background task scheduling, and bounded get_banned_ips_page fallback)
- F05: dispose_engines broad-catch justification comment (verified alongside existing tests)
- F07: async reject_when_draining dependency + shared sync _assert_not_draining guard
- F11: audit_logs entity_id filter parity across offset list, export count, and export stream
- F12 / F15 Part A / F16 / F17: billing/constants.py decoupling, Final[str], dead alias removal,
  and duplicate MAX_PER_PAGE local import removal
- F18: out-of-band has_response_body / response_media_type idempotency replay (including
  collision-free replay of literal {"__idem_empty_body__": true} and legacy row compatibility)
- F20: AppSettings pagination validator clamps implicit default while rejecting explicit conflict
- F22: _stop_observability catches and logs shutdown_opentelemetry errors inside daemon thread
"""

from __future__ import annotations

import asyncio
import inspect
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from src.app.api.deps.idempotency import _EMPTY_RESPONSE_SENTINEL_KEY, IdempotencyGuard
from src.app.api.deps.request_context import RequestContext
from src.app.api.openapi import (
    DOCS_SESSION_COOKIE_NAME,
    DOCS_SESSION_TTL_SECONDS,
    _render_inline_redoc_html,
    mount_docs_routes,
)
from src.app.core.config import EnvironmentOption
from src.app.core.config.app import AppSettings
from src.app.core.env_validator import EnvironmentValidator, ValidationSeverity
from src.app.core.errors import setup_exception_handlers
from src.app.core.idempotency.models import IdempotencyKey
from src.app.core.idempotency.store import IdempotencyScope, IdempotencyStore
from src.app.core.pagination import PaginationParams
from src.app.core.security.auto_ban import (
    BAN_INDEX_BACKFILL_LOCK_KEY,
    BAN_INDEX_BACKFILLED_KEY,
    BAN_INDEX_KEY,
    backfill_ban_index,
    get_banned_ips_page,
)
from src.app.core.shutdown import (
    DEFAULT_CONTAINER_STOP_GRACE_SECONDS,
    DEFAULT_SHUTDOWN_HEADROOM_SECONDS,
    DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS,
)
from src.app.server import parse_args

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# F01 / F09 / F24: OpenAPI escaping & staging docs cookie auth
# ---------------------------------------------------------------------------


def test_f01_inline_redoc_escapes_favicon_and_js_urls() -> None:
    resp = _render_inline_redoc_html(
        spec={"openapi": "3.1.0"},
        title='App "<script>"',
        redoc_js_url='https://cdn.example/redoc.js"><script>alert(1)</script>',
        redoc_favicon_url='https://cdn.example/fav.ico" onload="alert(1)',
    )
    body = resp.body.decode("utf-8")
    assert 'onload="alert(1)' not in body
    assert "<script>alert(1)</script>" not in body
    assert "&quot;" in body


@pytest.mark.asyncio
async def test_f09_swagger_and_local_redoc_escape_application_title() -> None:
    evil_title = 'App </title><script>alert("xss")</script>'
    local_app = FastAPI(title=evil_title, docs_url=None, redoc_url=None, openapi_url=None)
    mount_docs_routes(local_app, EnvironmentOption.LOCAL)

    async with AsyncClient(transport=ASGITransport(app=local_app), base_url="http://test") as client:
        swagger_resp = await client.get("/docs")
        assert swagger_resp.status_code == 200
        assert '<script>alert("xss")</script>' not in swagger_resp.text
        assert "&lt;/title&gt;&lt;script&gt;" in swagger_resp.text

        redoc_resp = await client.get("/redoc")
        assert redoc_resp.status_code == 200
        assert '<script>alert("xss")</script>' not in redoc_resp.text
        assert "&lt;/title&gt;&lt;script&gt;" in redoc_resp.text


@pytest.mark.asyncio
async def test_f24_staging_docs_cookie_session_flow_and_bearer_auth() -> None:
    from src.app.api.deps.auth import get_current_superuser
    from src.app.core.principal import AuthenticatedUser

    staging_app = FastAPI(title="StagingDocs", docs_url=None, redoc_url=None, openapi_url=None)
    setup_exception_handlers(staging_app)
    mount_docs_routes(staging_app, EnvironmentOption.STAGING)

    fake_superuser = AuthenticatedUser(
        id=1,
        email="root@example.com",
        username="root",
        name="Root",
        is_active=True,
        is_superuser=True,
        is_deleted=False,
        is_email_verified=True,
        token_version=1,
    )
    fake_auth_ctx = SimpleNamespace(user=fake_superuser, tenant=None)

    async with AsyncClient(transport=ASGITransport(app=staging_app), base_url="https://test") as client:
        # Unauthenticated browser navigation is rejected (401)
        assert (await client.get("/docs")).status_code == 401
        assert (await client.get("/redoc")).status_code == 401
        assert (await client.get("/openapi.json")).status_code == 401

        # Exchange superuser Bearer JWT for HttpOnly staging docs cookie
        staging_app.dependency_overrides[get_current_superuser] = lambda: fake_superuser
        auth_resp = await client.post("/docs/auth", headers={"Authorization": "Bearer superuser-jwt"})
        assert auth_resp.status_code == 200
        assert auth_resp.json() == {"authenticated": True, "expires_in": DOCS_SESSION_TTL_SECONDS}
        set_cookie_hdr = auth_resp.headers.get("set-cookie", "")
        assert DOCS_SESSION_COOKIE_NAME in set_cookie_hdr
        assert "HttpOnly" in set_cookie_hdr
        assert "Secure" in set_cookie_hdr
        assert "SameSite=strict" in set_cookie_hdr.lower() or "samesite=strict" in set_cookie_hdr.lower()

        # Remove dependency override so real cookie verification path executes
        staging_app.dependency_overrides.clear()

        mock_get_auth_ctx = AsyncMock(return_value=fake_auth_ctx)
        with patch("src.app.api.openapi.get_auth_context", new=mock_get_auth_ctx):
            docs_resp = await client.get("/docs")
            assert docs_resp.status_code == 200
            assert "StagingDocs - Swagger UI" in docs_resp.text
            mock_get_auth_ctx.assert_awaited_once()
            assert mock_get_auth_ctx.await_args.kwargs["token"] == "superuser-jwt"

            redoc_resp = await client.get("/redoc")
            assert redoc_resp.status_code == 200
            assert "Redoc.init(" in redoc_resp.text

            spec_resp = await client.get("/openapi.json")
            assert spec_resp.status_code == 200

        # Logout clears cookie and subsequent unauthenticated request fails with 401
        logout_resp = await client.post("/docs/logout")
        assert logout_resp.status_code == 200
        assert logout_resp.json() == {"authenticated": False, "expires_in": 0}
        assert (await client.get("/docs")).status_code == 401


# ---------------------------------------------------------------------------
# F02 / F03: Shutdown budget parsing & shared constants
# ---------------------------------------------------------------------------


def test_f02_f03_env_validator_parses_shutdown_budgets_independently_and_shares_constants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_headroom = DEFAULT_CONTAINER_STOP_GRACE_SECONDS - DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS
    assert DEFAULT_SHUTDOWN_HEADROOM_SECONDS == expected_headroom
    assert parse_args([]).timeout_graceful_shutdown == DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS

    # Empty SHUTDOWN_DRAIN_DELAY_SECONDS emits warning AND still evaluates SHUTDOWN_BG_TASK_TIMEOUT_SECONDS
    monkeypatch.setenv("SHUTDOWN_DRAIN_DELAY_SECONDS", "")
    monkeypatch.setenv("SHUTDOWN_BG_TASK_TIMEOUT_SECONDS", "30")
    results = EnvironmentValidator._check_shutdown_budgets()
    assert len(results) == 2
    assert all(r.severity == ValidationSeverity.WARNING for r in results)
    assert any("invalid numeric value" in r.message for r in results)
    assert any("exceeds 25s" in r.message for r in results)

    # Non-finite value ("nan") cannot silently bypass the headroom check
    monkeypatch.setenv("SHUTDOWN_DRAIN_DELAY_SECONDS", "nan")
    monkeypatch.setenv("SHUTDOWN_BG_TASK_TIMEOUT_SECONDS", "5")
    nan_results = EnvironmentValidator._check_shutdown_budgets()
    assert len(nan_results) == 1
    assert nan_results[0].key == "SHUTDOWN_DRAIN_DELAY_SECONDS"
    assert "non-negative finite" in nan_results[0].message


# ---------------------------------------------------------------------------
# F04 / F13 / F14 / F21 / F23: Coordinated auto-ban index backfill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f04_f13_f14_f21_backfill_ban_index_behaviors() -> None:
    # 1. Skips scan when completion marker is already set
    redis_done = AsyncMock()
    redis_done.get = AsyncMock(return_value=b"1")
    assert await backfill_ban_index(redis_done) == 0
    redis_done.scan.assert_not_awaited()

    # 2. Skips scan when another worker holds the leader lock
    redis_locked = AsyncMock()
    redis_locked.get = AsyncMock(return_value=None)
    redis_locked.set = AsyncMock(return_value=None)
    assert await backfill_ban_index(redis_locked) == 0
    redis_locked.scan.assert_not_awaited()

    # 3. F04: Re-samples Redis TIME per non-empty batch & sets completion marker when cursor wraps
    redis_clock = AsyncMock()
    redis_clock.get = AsyncMock(return_value=None)
    redis_clock.set = AsyncMock(return_value=True)
    redis_clock.delete = AsyncMock(return_value=1)
    redis_clock.scan = AsyncMock(
        side_effect=[
            (10, [b"security:ban:10.0.0.1"]),
            (20, []),  # empty batch must NOT waste a TIME RTT
            (0, [b"security:ban:10.0.0.2"]),
        ]
    )
    redis_clock.ttl = AsyncMock(side_effect=[100, 100])
    redis_clock.time = AsyncMock(side_effect=[(1_700_000_000, 0), (1_700_000_050, 0)])
    redis_clock.zadd = AsyncMock(return_value=1)

    indexed = await backfill_ban_index(redis_clock)
    assert indexed == 2
    assert redis_clock.time.await_count == 2
    assert redis_clock.zadd.await_args_list[0].args == (BAN_INDEX_KEY, {"10.0.0.1": 1_700_000_100})
    assert redis_clock.zadd.await_args_list[1].args == (BAN_INDEX_KEY, {"10.0.0.2": 1_700_000_150})
    redis_clock.set.assert_any_await(BAN_INDEX_BACKFILLED_KEY, "1")
    # F-19: lock release must use ownership-checked Lua (never blind DEL).
    lock_set_call = redis_clock.set.await_args_list[0]
    acquired_token = lock_set_call.args[1]
    redis_clock.delete.assert_not_awaited()
    redis_clock.evalsha.assert_awaited_once()
    assert redis_clock.evalsha.await_args.args[2] == BAN_INDEX_BACKFILL_LOCK_KEY
    assert redis_clock.evalsha.await_args.args[3] == acquired_token

    # 4. F13 + F21: Bounds scan iterations, logs truncation warning, does NOT set completion marker
    redis_trunc = AsyncMock()
    redis_trunc.get = AsyncMock(return_value=None)
    redis_trunc.set = AsyncMock(return_value=True)
    redis_trunc.delete = AsyncMock(return_value=1)
    redis_trunc.scan = AsyncMock(side_effect=[(1, []), (2, []), (3, [])])

    with patch("src.app.core.security.auto_ban.logger.warning") as warn_mock:
        assert await backfill_ban_index(redis_trunc, max_scan_iterations=2) == 0
    assert redis_trunc.scan.await_count == 2
    warn_mock.assert_called_once()
    assert warn_mock.call_args.args[0] == "auto_ban_index_backfill_truncated"
    # Only the leader-lock SET was called — never the completion marker
    assert redis_trunc.set.await_count == 1

    # 5. F14: Mid-scan RedisError returns progress already indexed and logs indexed count
    redis_mid_fail = AsyncMock()
    redis_mid_fail.get = AsyncMock(return_value=None)
    redis_mid_fail.set = AsyncMock(return_value=True)
    redis_mid_fail.delete = AsyncMock(return_value=1)
    redis_mid_fail.scan = AsyncMock(
        side_effect=[
            (1, [b"security:ban:10.0.0.3"]),
            RedisError("connection reset"),
        ]
    )
    redis_mid_fail.ttl = AsyncMock(return_value=300)
    redis_mid_fail.time = AsyncMock(return_value=(1_700_000_000, 0))
    redis_mid_fail.zadd = AsyncMock(return_value=1)

    with patch("src.app.core.security.auto_ban.logger.warning") as warn_fail:
        partial = await backfill_ban_index(redis_mid_fail)
    assert partial == 1
    warn_fail.assert_called_once()
    assert warn_fail.call_args.kwargs["indexed"] == 1


@pytest.mark.asyncio
async def test_f21_get_banned_ips_page_empty_zset_fallback_is_iteration_bounded() -> None:
    redis_client = AsyncMock()
    redis_client.time = AsyncMock(return_value=(1_700_000_000, 0))
    redis_client.zremrangebyscore = AsyncMock(return_value=0)
    redis_client.zcard = AsyncMock(return_value=0)
    # Never returns cursor == 0 and never matches keys
    redis_client.scan = AsyncMock(side_effect=lambda cur, **kw: (cur + 1, []))

    with patch("src.app.core.security.auto_ban.get_redis", return_value=redis_client):
        entries, total = await get_banned_ips_page(limit=10, offset=0)

    assert entries == []
    assert total == 0
    assert redis_client.scan.await_count == 250


@pytest.mark.asyncio
async def test_f23_lifecycle_schedules_backfill_as_non_blocking_background_task() -> None:
    from src.app import lifecycle

    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_backfill(_client):
        started.set()
        await release.wait()
        return 0

    fake_redis = AsyncMock()
    fake_lua = MagicMock()
    fake_lua.preload_scripts = AsyncMock(return_value=["s1"])

    with (
        patch("src.app.core.security.session_manager.session_manager.set_redis_client"),
        patch("src.app.core.utils.gcra_rate_limit.init_gcra_rate_limiter"),
        patch("src.app.core.utils.lua_manager.get_lua_manager", return_value=fake_lua),
        patch("src.app.core.security.auto_ban.backfill_ban_index", side_effect=_slow_backfill),
        patch("src.app.lifecycle.import_l1_owner_modules"),
        patch("src.app.core.cache.l1.start_all_l1_listeners"),
    ):
        # Must return immediately without waiting for _slow_backfill
        await asyncio.wait_for(lifecycle._init_rate_limiting_and_security(fake_redis), timeout=0.5)
        await asyncio.wait_for(started.wait(), timeout=0.5)
        release.set()
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# F07: Async reject_when_draining dependency
# ---------------------------------------------------------------------------


def test_f07_reject_when_draining_is_async_coroutine_function() -> None:
    from src.app.modules.ai.router import reject_when_draining

    assert inspect.iscoroutinefunction(reject_when_draining)


# ---------------------------------------------------------------------------
# F11: audit_logs entity_id parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@patch("src.app.modules.audit_logs.router.AuditLogService")
async def test_f11_audit_logs_entity_id_parity_across_list_and_export(mock_service_cls) -> None:
    from src.app.modules.audit_logs.router import export_audit_logs, get_export_count, list_audit_logs
    from src.app.modules.audit_logs.schemas import AuditExportCriteria
    from src.app.modules.audit_logs.service import AuditFilter

    ctx = MagicMock(spec=RequestContext)
    ctx.db = AsyncMock()
    ctx.tenant_id = uuid4()
    ctx.user_id = 7

    mock_svc = MagicMock()
    mock_svc.query_logs_with_total = AsyncMock(return_value=([], 0))
    mock_svc.export_count = AsyncMock(return_value=3)

    async def _empty_stream():
        if False:
            yield b""

    mock_svc.stream_export = AsyncMock(return_value=_empty_stream())
    mock_service_cls.return_value = mock_svc

    await list_audit_logs(ctx=ctx, entity_id="ent-99", pagination=PaginationParams(page=1, per_page=10))
    assert mock_svc.query_logs_with_total.await_args.kwargs["entity_id"] == "ent-99"

    await get_export_count(ctx=ctx, entity_id="ent-99")
    _, filter_arg = mock_svc.export_count.await_args.args
    assert isinstance(filter_arg, AuditFilter)
    assert filter_arg.entity_id == "ent-99"

    await export_audit_logs(
        ctx=ctx,
        format="csv",
        action=None,
        user_id=None,
        entity_type=None,
        entity_id="ent-99",
        start_date=None,
        end_date=None,
    )
    criteria_arg = mock_svc.stream_export.await_args.args[0]
    assert isinstance(criteria_arg, AuditExportCriteria)
    assert criteria_arg.entity_id == "ent-99"


# ---------------------------------------------------------------------------
# F12 / F15 Part A / F16 / F17: Billing constants decoupling & cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f12_f15a_f16_f17_billing_constants_and_clean_imports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.app.modules.billing import constants as billing_constants
    from src.app.modules.billing import models as billing_models
    from src.app.modules.billing import service as billing_service_mod
    from src.app.modules.billing.webhook.handlers import refunds

    assert billing_constants.LEGACY_DELTA_RESIDUAL_MARKER == " [partial-delta-residual]"
    assert billing_models.LEGACY_DELTA_RESIDUAL_MARKER is billing_constants.LEGACY_DELTA_RESIDUAL_MARKER
    assert not hasattr(refunds, "_LEGACY_DELTA_RESIDUAL_MARKER")

    # Behavioral check for F12: residual delta helpers use the shared marker directly
    fake_row = SimpleNamespace(
        is_partial_delta=False,
        description=f"Refund delta{billing_constants.LEGACY_DELTA_RESIDUAL_MARKER}",
    )
    assert refunds._is_residual_delta_row(fake_row) is True  # type: ignore[arg-type]
    refunds._mark_residual_delta_row(fake_row)  # type: ignore[arg-type]
    assert fake_row.is_partial_delta is True
    assert fake_row.description == "Refund delta"

    # Behavioral check for F17: billing.constants is dependency-free (no SQLAlchemy/DB), and
    # importing billing.schemas in a clean interpreter loads billing.constants without billing.models
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import src.app.modules.billing.constants; "
                "assert 'sqlalchemy' not in sys.modules; "
                "assert 'src.app.core.db.database' not in sys.modules; "
                "import src.app.modules.billing.schemas; "
                "assert 'src.app.modules.billing.constants' in sys.modules; "
                "assert 'src.app.modules.billing.models' not in sys.modules"
            ),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"billing.schemas/constants pulled billing.models or DB: {proc.stderr}"

    # Behavioral check for F15 Part A: get_product_pricing reads module-level MAX_PER_PAGE (no local shadow)
    monkeypatch.setattr(billing_service_mod, "MAX_PER_PAGE", 7)
    mock_fetch = AsyncMock(return_value={"data": [], "total_count": 0})
    mock_get_product = AsyncMock(return_value={"id": 10})
    svc = billing_service_mod.PricingService(AsyncMock())
    monkeypatch.setattr(svc, "_resolve_tenant", lambda *_args: uuid4())
    monkeypatch.setattr(billing_service_mod.crud_products, "get", mock_get_product)
    monkeypatch.setattr(billing_service_mod, "fetch_page_with_total", mock_fetch)

    await svc.get_product_pricing(product_id=10, limit=50)
    mock_fetch.assert_awaited_once()
    assert mock_fetch.await_args is not None
    assert mock_fetch.await_args.kwargs["limit"] == 7


# ---------------------------------------------------------------------------
# F18: Out-of-band bodyless & media-type idempotency replay
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def _idem_session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: IdempotencyKey.__table__.create(sync_conn, checkfirst=True))
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


def _make_req(path: str = "/api/v1/test") -> Request:
    async def _receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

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


@pytest.mark.asyncio
async def test_f18_idempotency_replays_literal_sentinel_json_and_empty_202_without_collision(
    _idem_session_factory,
) -> None:
    tid = uuid4()
    async with _idem_session_factory() as db:
        user = SimpleNamespace(id=42, email="u@example.com", is_superuser=False)
        tenant = SimpleNamespace(id=tid, tenant_id=tid, is_active=True)
        ctx = RequestContext(user=user, tenant=tenant, db=db)  # type: ignore[arg-type]

        # 1. Handler legitimately returning {"__idem_empty_body__": True} MUST replay the JSON payload!
        payload = {_EMPTY_RESPONSE_SENTINEL_KEY: True}
        g1 = IdempotencyGuard(request=_make_req(), response=Response(), ctx=ctx, header_key="literal-sentinel")
        first = await g1.execute(
            lambda: asyncio.sleep(0, result=JSONResponse(content=payload, status_code=200)),
            status_code=200,
            response_model=dict,
        )
        assert first.body == b'{"__idem_empty_body__":true}'

        g2 = IdempotencyGuard(request=_make_req(), response=Response(), ctx=ctx, header_key="literal-sentinel")
        replay = await g2.execute(
            AsyncMock(side_effect=AssertionError("must not rerun")),
            status_code=200,
            response_model=dict,
        )
        assert isinstance(replay, JSONResponse)
        assert replay.status_code == 200
        assert replay.body == b'{"__idem_empty_body__":true}'

        # 2. Bodyless 202 Response persists has_response_body=False and replays b"" with NULL response_body
        g3 = IdempotencyGuard(request=_make_req(), response=Response(), ctx=ctx, header_key="empty-202")
        await g3.execute(
            lambda: asyncio.sleep(0, result=Response(status_code=202)),
            status_code=202,
            response_model=None,
        )
        row = (
            await db.execute(select(IdempotencyKey).where(IdempotencyKey.idempotency_key == "empty-202"))
        ).scalar_one()
        assert row.has_response_body is False
        assert row.response_body is None

        g4 = IdempotencyGuard(request=_make_req(), response=Response(), ctx=ctx, header_key="empty-202")
        replay_202 = await g4.execute(
            AsyncMock(side_effect=AssertionError("must not rerun")),
            status_code=202,
            response_model=None,
        )
        assert isinstance(replay_202, Response)
        assert not isinstance(replay_202, JSONResponse)
        assert replay_202.status_code == 202
        assert replay_202.body == b""

        # 3. Legacy pre-migration row (has_response_body=None + sentinel dict) still replays as empty Response
        store = IdempotencyStore(db)
        from src.app.core.idempotency.hashing import canonical_request_hash, normalize_route_path

        req_hash = canonical_request_hash(method="POST", path="/api/v1/test", query_items=[], body=b"{}")
        scope = IdempotencyScope(
            tenant_id=tid,
            user_id=42,
            http_method="POST",
            route_path=normalize_route_path("/api/v1/test"),
            key="legacy-empty-row",
        )
        claimed = await store.acquire(scope, request_hash=req_hash, ttl_seconds=300, lock_timeout_seconds=60)
        assert claimed.lock_token is not None
        await store.complete(
            record_id=claimed.record_id,
            lock_token=claimed.lock_token,
            status_code=202,
            body={_EMPTY_RESPONSE_SENTINEL_KEY: True},
        )
        # Simulate pre-migration row where has_response_body was NULL
        legacy_row = (
            await db.execute(select(IdempotencyKey).where(IdempotencyKey.id == claimed.record_id))
        ).scalar_one()
        legacy_row.has_response_body = None
        await db.commit()

        g5 = IdempotencyGuard(request=_make_req(), response=Response(), ctx=ctx, header_key="legacy-empty-row")
        legacy_replay = await g5.execute(
            AsyncMock(side_effect=AssertionError("must not rerun")),
            status_code=202,
            response_model=None,
        )
        assert isinstance(legacy_replay, Response)
        assert not isinstance(legacy_replay, JSONResponse)
        assert legacy_replay.status_code == 202
        assert legacy_replay.body == b""


# ---------------------------------------------------------------------------
# F20: AppSettings pagination bounds backward compatibility
# ---------------------------------------------------------------------------


def test_f20_app_settings_clamps_implicit_default_but_rejects_explicit_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PAGINATION_DEFAULT_PER_PAGE", raising=False)
    monkeypatch.delenv("PAGINATION_MAX_PER_PAGE", raising=False)

    # Lowering only PAGINATION_MAX_PER_PAGE below implicit default 20 succeeds and clamps default
    clamped = AppSettings(PAGINATION_MAX_PER_PAGE=10)
    assert clamped.PAGINATION_MAX_PER_PAGE == 10
    assert clamped.PAGINATION_DEFAULT_PER_PAGE == 10

    # Same behavior when configured via environment variable alone
    monkeypatch.setenv("PAGINATION_MAX_PER_PAGE", "12")
    env_clamped = AppSettings()
    assert env_clamped.PAGINATION_MAX_PER_PAGE == 12
    assert env_clamped.PAGINATION_DEFAULT_PER_PAGE == 12

    # Explicitly setting default > max still fails loudly (even when default equals 20)
    with pytest.raises(ValidationError, match="PAGINATION_DEFAULT_PER_PAGE"):
        AppSettings(PAGINATION_DEFAULT_PER_PAGE=20, PAGINATION_MAX_PER_PAGE=10)
    with pytest.raises(ValidationError, match="PAGINATION_DEFAULT_PER_PAGE"):
        AppSettings(PAGINATION_DEFAULT_PER_PAGE=25, PAGINATION_MAX_PER_PAGE=10)


# ---------------------------------------------------------------------------
# F22: _stop_observability logs daemon-thread errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f22_stop_observability_logs_exception_from_daemon_thread() -> None:
    from src.app import lifecycle

    def _boom() -> None:
        raise RuntimeError("exporter exploded")

    with (
        patch("src.app.core.observability.shutdown_opentelemetry", side_effect=_boom),
        patch.object(lifecycle.logger, "warning") as warn_mock,
    ):
        await lifecycle._stop_observability()

    warn_mock.assert_called_once_with("observability_shutdown_failed", error="exporter exploded")
