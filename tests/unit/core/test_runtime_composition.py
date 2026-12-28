"""Contracts for the runtime mechanism, application composition, and LIFO teardown."""

from __future__ import annotations

import asyncio
import inspect
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI

from src.app import composition, lifecycle
from src.app.api.openapi import mount_docs_routes
from src.app.core import runtime, setup
from src.app.core.config import EnvironmentOption, settings
from src.app.core.security import password as password_mod
from src.app.core.shutdown import is_draining, mark_draining


def test_runtime_mechanism_is_owned_by_core_runtime() -> None:
    assert setup.StartupPhase is runtime.StartupPhase
    assert setup.compose_phases is runtime.compose_phases


def test_core_setup_exposes_only_reusable_runtime_hooks() -> None:
    setup_source = inspect.getsource(setup)
    assert "create_application" not in setup_source
    assert "lifespan_factory" not in setup_source
    assert "lifespan_with_admin" not in setup_source
    assert "src.app.api" not in setup_source
    assert "src.app.modules" not in setup_source


def test_application_composition_owns_the_web_phase_plan() -> None:
    composition_source = inspect.getsource(composition)
    assert "def lifespan_factory" in composition_source
    assert "def lifespan_with_admin" in composition_source
    assert 'StartupPhase("users_lookups"' in composition_source
    assert 'StartupPhase("admin"' in composition_source
    assert "compose_phases" in composition_source
    assert "close_redis_pool" not in composition_source


def _make_recorder(events: list[str], label: str):
    async def _cb(*_args, **_kwargs) -> None:
        events.append(label)

    return _cb


def _patch_factory_startups():
    """Patch all non-teardown startup hooks in lifespan_factory to no-ops."""
    noop = AsyncMock()
    return (
        patch.object(composition.runtime_setup, "set_threadpool_tokens", noop),
        patch.object(composition._lc, "_start_redis_cache_pool", noop),
        patch.object(composition._lc, "_start_redis_queue_pool", noop),
        patch.object(composition._lc, "_start_create_tables", noop),
        patch.object(composition._lc, "_start_users_security_lookups", noop),
        patch.object(composition._lc, "_start_jwt_lookup_gate", noop),
        patch.object(composition._lc, "_start_principal_provider_gate", noop),
        patch.object(composition._lc, "_start_security_budget_gate", noop),
        patch.object(composition._lc, "_start_tenant_model_gate", noop),
        patch.object(composition._lc, "_start_permission_graph_gate", noop),
        patch.object(composition._lc, "_start_permission_catalog_reconcile", noop),
        patch.object(composition._lc, "_start_email_templates_gate", noop),
        patch.object(composition._lc, "_start_mfa_fernet_warm", noop),
        patch.object(composition._lc, "_start_rate_policy_gate", noop),
        patch.object(composition._lc, "_start_bypass_recorder_gate", noop),
        patch.object(composition._lc, "_start_cache_warmer", noop),
        patch("src.app.core.db.database.get_async_engine", return_value=MagicMock()),
        patch("src.app.core.redis_provider.get_redis", return_value=None),
        patch("src.app.core.redis_provider.get_arq", return_value=None),
    )


@pytest.mark.asyncio
async def test_standalone_lifespan_factory_resets_draining_and_tears_down_in_strict_lifo_order() -> None:
    events: list[str] = []
    mark_draining()
    assert is_draining() is True

    app = FastAPI()
    close_redis_pool_spy = AsyncMock()

    orig_reset = lifecycle._reset_draining
    orig_mark = lifecycle._mark_draining

    async def _record_reset() -> None:
        await orig_reset()
        events.append("reset_draining")

    async def _record_mark() -> None:
        await orig_mark()
        events.append("mark_draining")

    from contextlib import ExitStack

    with ExitStack() as stack:
        for ctx in _patch_factory_startups():
            stack.enter_context(ctx)
        stack.enter_context(patch.object(composition.runtime_setup, "close_redis_pool", close_redis_pool_spy))
        stack.enter_context(patch.object(composition._lc, "_reset_draining", _record_reset))
        stack.enter_context(patch.object(composition._lc, "_mark_draining", _record_mark))
        stack.enter_context(patch.object(composition, "_drain_background_tasks", _make_recorder(events, "drain_bg")))
        stack.enter_context(patch.object(composition, "_shutdown_ai_providers", _make_recorder(events, "ai_providers")))
        stack.enter_context(
            patch.object(composition, "_close_webhook_http_client", _make_recorder(events, "webhook_http"))
        )
        stack.enter_context(patch.object(composition, "_close_sso_http_client", _make_recorder(events, "sso_http")))
        stack.enter_context(patch.object(composition, "_close_storage_providers", _make_recorder(events, "storage")))
        stack.enter_context(patch.object(composition, "_dispose_engine", _make_recorder(events, "dispose_engine")))
        stack.enter_context(
            patch.object(composition._lc, "_stop_redis_queue_pool", _make_recorder(events, "stop_redis_queue"))
        )
        stack.enter_context(
            patch.object(composition._lc, "_stop_redis_cache_pool", _make_recorder(events, "stop_redis_cache"))
        )
        stack.enter_context(patch.object(composition, "_remove_init_event", _make_recorder(events, "remove_init")))

        lifespan = composition.lifespan_factory(settings, create_tables_on_start=False)
        async with lifespan(app):
            assert is_draining() is False

    assert is_draining() is True
    close_redis_pool_spy.assert_not_awaited()
    assert events == [
        "reset_draining",
        "mark_draining",
        "drain_bg",
        "ai_providers",
        "webhook_http",
        "sso_http",
        "storage",
        "dispose_engine",
        "stop_redis_queue",
        "stop_redis_cache",
        "remove_init",
    ]


@pytest.mark.asyncio
async def test_lifespan_with_admin_strict_lifo_teardown_order() -> None:
    events: list[str] = []
    app = FastAPI()
    noop = AsyncMock()
    from contextlib import ExitStack

    with ExitStack() as stack:
        for ctx in _patch_factory_startups():
            stack.enter_context(ctx)
        stack.enter_context(patch("src.app.core.logger.setup_logging"))
        stack.enter_context(
            patch("src.app.core.env_validator.EnvironmentValidator.validate_and_log", return_value=True)
        )
        stack.enter_context(patch.object(composition._lc, "_start_pool_metrics", noop))
        stack.enter_context(patch.object(composition._lc, "_start_observability", noop))
        stack.enter_context(patch.object(composition._lc, "_start_event_bus_and_queue", noop))
        stack.enter_context(patch.object(composition._lc, "_init_rate_limiting_and_security", noop))
        stack.enter_context(patch.object(composition._lc, "_load_security_runtime_config", noop))
        stack.enter_context(patch.object(composition._lc, "_warm_startup_caches", noop))
        stack.enter_context(patch.object(composition._lc, "_init_admin", noop))

        stack.enter_context(patch.object(composition._lc, "_reset_draining", _make_recorder(events, "reset_draining")))
        stack.enter_context(patch.object(composition._lc, "_mark_draining", _make_recorder(events, "mark_draining")))
        stack.enter_context(patch.object(composition, "_drain_background_tasks", _make_recorder(events, "drain_bg")))
        stack.enter_context(
            patch.object(composition._lc, "_teardown_security_listeners", _make_recorder(events, "security_listeners"))
        )
        stack.enter_context(
            patch.object(composition._lc, "_stop_observability", _make_recorder(events, "stop_observability"))
        )
        stack.enter_context(patch.object(composition, "_shutdown_ai_providers", _make_recorder(events, "ai_providers")))
        stack.enter_context(
            patch.object(composition, "_close_webhook_http_client", _make_recorder(events, "webhook_http"))
        )
        stack.enter_context(patch.object(composition, "_close_sso_http_client", _make_recorder(events, "sso_http")))
        stack.enter_context(patch.object(composition, "_close_storage_providers", _make_recorder(events, "storage")))
        stack.enter_context(patch.object(composition, "_dispose_engine", _make_recorder(events, "dispose_engine")))
        stack.enter_context(
            patch.object(composition._lc, "_stop_redis_queue_pool", _make_recorder(events, "stop_redis_queue"))
        )
        stack.enter_context(
            patch.object(composition._lc, "_stop_redis_cache_pool", _make_recorder(events, "stop_redis_cache"))
        )
        stack.enter_context(patch.object(composition, "_remove_init_event", _make_recorder(events, "remove_init")))
        stack.enter_context(
            patch.object(composition._lc, "_teardown_logging", _make_recorder(events, "teardown_logging"))
        )

        async with composition.lifespan_with_admin(app):
            pass

    assert events == [
        "reset_draining",
        "mark_draining",
        "drain_bg",
        "security_listeners",
        "stop_observability",
        "ai_providers",
        "webhook_http",
        "sso_http",
        "storage",
        "dispose_engine",
        "stop_redis_queue",
        "stop_redis_cache",
        "remove_init",
        "teardown_logging",
    ]


@pytest.mark.asyncio
async def test_drain_background_tasks_honors_configured_timeout() -> None:
    with (
        patch.object(settings.app, "SHUTDOWN_BG_TASK_TIMEOUT_SECONDS", 12.5),
        patch("src.app.core.utils.background_task.drain_background_tasks", new=AsyncMock()) as drain_mock,
    ):
        await lifecycle._drain_background_tasks()
    drain_mock.assert_awaited_once_with(timeout=12.5)


@pytest.mark.asyncio
async def test_bcrypt_executor_bounded_timeout_cancels_futures_on_captured_executor() -> None:
    orig = password_mod._bcrypt_executor
    shutdown_calls: list[tuple[bool, bool]] = []
    release = asyncio.Event()

    class _SlowExecutor:
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            shutdown_calls.append((wait, cancel_futures))
            if wait:
                # Simulate a blocking wait=True call longer than our test timeout.
                import time

                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline and not release.is_set():
                    time.sleep(0.01)

    fake_executor = _SlowExecutor()
    password_mod._bcrypt_executor = fake_executor  # type: ignore[assignment]
    try:
        with patch.object(password_mod._jwt_logger, "warning") as warn_mock:
            result = await password_mod.shutdown_bcrypt_executor_bounded(timeout=0.05)
        release.set()
        assert result is True
        assert password_mod._bcrypt_executor is None
        assert (True, False) in shutdown_calls
        assert (False, True) in shutdown_calls
        warn_mock.assert_called_once_with("bcrypt_executor_shutdown_timed_out", timeout=0.05)
    finally:
        release.set()
        password_mod._bcrypt_executor = orig


@pytest.mark.asyncio
async def test_teardown_security_listeners_and_observability_bound_slow_shutdowns() -> None:
    async def _slow_l1() -> int:
        await asyncio.sleep(10)
        return 0

    def _slow_otel() -> None:
        import time

        time.sleep(0.3)

    real_wait_for = asyncio.wait_for

    async def _fast_wait_for(coro, timeout=None):  # type: ignore[no-untyped-def]
        return await real_wait_for(coro, timeout=0.05)

    with (
        patch("src.app.core.security.password.shutdown_bcrypt_executor_bounded", new=AsyncMock(return_value=True)),
        patch("src.app.core.cache.l1.stop_all_l1_listeners", new=_slow_l1),
        patch("src.app.lifecycle.asyncio.wait_for", new=_fast_wait_for),
        patch.object(lifecycle.logger, "warning") as warn_mock,
    ):
        await lifecycle._teardown_security_listeners()
    warn_mock.assert_any_call("l1_listeners_shutdown_timed_out", timeout=3.0)

    with (
        patch("src.app.core.observability.shutdown_opentelemetry", new=_slow_otel),
        patch("src.app.lifecycle.asyncio.wait_for", new=_fast_wait_for),
        patch.object(lifecycle.logger, "warning") as warn_mock,
    ):
        await lifecycle._stop_observability()
    warn_mock.assert_any_call("observability_shutdown_timed_out", timeout=3.0)


@pytest.mark.asyncio
async def test_mount_docs_routes_respects_environment() -> None:
    from httpx import ASGITransport, AsyncClient

    local_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    mount_docs_routes(local_app, EnvironmentOption.LOCAL)
    async with AsyncClient(transport=ASGITransport(app=local_app), base_url="http://test") as client:
        assert (await client.get("/docs")).status_code == 200
        assert (await client.get("/redoc")).status_code == 200
        assert (await client.get("/openapi.json")).status_code == 200

    from src.app.core.errors import setup_exception_handlers

    staging_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    setup_exception_handlers(staging_app)
    mount_docs_routes(staging_app, EnvironmentOption.STAGING)
    async with AsyncClient(transport=ASGITransport(app=staging_app), base_url="http://test") as client:
        # Superuser-gated in staging (unauthenticated request rejected with 401, not 200 or 404).
        assert (await client.get("/docs")).status_code == 401
        assert (await client.get("/redoc")).status_code == 401
        assert (await client.get("/openapi.json")).status_code == 401

    prod_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    mount_docs_routes(prod_app, EnvironmentOption.PRODUCTION)
    async with AsyncClient(transport=ASGITransport(app=prod_app), base_url="http://test") as client:
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/redoc")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 404


@pytest.mark.asyncio
async def test_mount_docs_routes_uses_custom_openapi_and_embeds_staging_spec() -> None:
    from httpx import ASGITransport, AsyncClient

    from src.app.api.deps.auth import get_current_superuser
    from src.app.api.openapi import setup_custom_openapi

    staging_app = FastAPI(title="StagingAPI", docs_url=None, redoc_url=None, openapi_url=None)
    setup_custom_openapi(staging_app)
    mount_docs_routes(staging_app, EnvironmentOption.STAGING)
    staging_app.dependency_overrides[get_current_superuser] = lambda: MagicMock(is_superuser=True)

    async with AsyncClient(transport=ASGITransport(app=staging_app), base_url="http://test") as client:
        schema_resp = await client.get("/openapi.json")
        assert schema_resp.status_code == 200
        schema_json = schema_resp.json()
        assert "bearerAuth" in schema_json["components"]["securitySchemes"]
        assert "ApiKeyAuth" in schema_json["components"]["securitySchemes"]

        swagger_resp = await client.get("/docs")
        assert swagger_resp.status_code == 200
        assert "StagingAPI - Swagger UI" in swagger_resp.text
        assert '"spec":' in swagger_resp.text
        assert "bearerAuth" in swagger_resp.text

        redoc_resp = await client.get("/redoc")
        assert redoc_resp.status_code == 200
        assert "StagingAPI - ReDoc" in redoc_resp.text
        assert "Redoc.init(" in redoc_resp.text
        assert "bearerAuth" in redoc_resp.text


@pytest.mark.asyncio
async def test_create_application_does_not_register_duplicate_docs_routes_in_local() -> None:
    from typing import Any

    from fastapi import APIRouter
    from httpx import ASGITransport, AsyncClient

    def _collect_paths(routes: list[Any]) -> list[str]:
        paths: list[str] = []
        for route in routes:
            if hasattr(route, "path"):
                paths.append(route.path)
            elif hasattr(route, "include_context"):
                paths.extend(_collect_paths(route.include_context.included_router.routes))
        return paths

    local_app = composition.create_application(APIRouter(), settings, create_tables_on_start=False)
    docs_paths = _collect_paths(list(local_app.routes))
    assert docs_paths.count("/docs") == 1
    assert docs_paths.count("/redoc") == 1
    assert docs_paths.count("/openapi.json") == 1

    async with AsyncClient(transport=ASGITransport(app=local_app), base_url="http://test") as client:
        docs_resp = await client.get("/docs")
        assert docs_resp.status_code == 200
        assert f"{settings.app.APP_NAME} - Swagger UI" in docs_resp.text


@pytest.mark.asyncio
async def test_bcrypt_executor_bounded_reaps_rebuilt_pool_during_await() -> None:
    orig = password_mod._bcrypt_executor
    rebuilt_shutdown = MagicMock()
    rebuilt_pool = MagicMock(shutdown=rebuilt_shutdown)

    class _RebuildingExecutor:
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            # Simulate a concurrent background task calling _get_bcrypt_executor() mid-shutdown.
            password_mod._bcrypt_executor = rebuilt_pool

    password_mod._bcrypt_executor = _RebuildingExecutor()  # type: ignore[assignment]
    try:
        assert await password_mod.shutdown_bcrypt_executor_bounded(timeout=1.0) is True
        assert password_mod._bcrypt_executor is None
        rebuilt_shutdown.assert_called_once_with(wait=False, cancel_futures=True)
    finally:
        password_mod._bcrypt_executor = orig


@pytest.mark.asyncio
async def test_stop_all_l1_listeners_stops_healthy_channels_when_one_hangs() -> None:
    from src.app.core.cache import l1

    stopped_healthy = False

    class _HangingChannel:
        async def stop(self) -> None:
            await asyncio.sleep(10)

    class _FastChannel:
        async def stop(self) -> None:
            nonlocal stopped_healthy
            stopped_healthy = True

    with patch.dict(
        l1._CHANNELS,
        {"hanging": _HangingChannel(), "healthy": _FastChannel()},
        clear=True,
    ):
        count = await l1.stop_all_l1_listeners(per_channel_timeout=0.05)

    assert stopped_healthy is True
    assert count == 1
