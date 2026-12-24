"""Declarative application composition root (P4.1 — < 250 LOC).

Assembles ``AppContainer`` (stored on ``app.state.container``), wires DIP
bindings explicitly into core without relying on import side effects, composes
the FastAPI lifespan phases, and constructs the FastAPI application.
Concrete phase implementations live in :mod:`src.app.lifecycle`.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import _AsyncGeneratorContextManager, asynccontextmanager
from functools import partial
from typing import Any

import fastapi
from fastapi import APIRouter, Depends, FastAPI
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.openapi.utils import get_openapi

from src.app import lifecycle as _lc
from src.app.api.deps import get_current_superuser
from src.app.core import setup as runtime_setup
from src.app.core.config import EnvironmentOption, Settings, settings
from src.app.core.container import AppContainer, CoreBindings, scoped_container
from src.app.core.logger import get_logger
from src.app.core.observability.instrumentation import instrument_fastapi_app
from src.app.core.runtime import StartupPhase, compose_phases
from src.app.core.utils import cache  # noqa: F401 - re-exported for test seams
from src.app.lifecycle import (
    _close_sso_http_client,
    _close_storage_providers,
    _close_webhook_http_client,
    _dispose_engine,
    _drain_background_tasks,
    _remove_init_event,
    _shutdown_ai_providers,
)

logger = get_logger(__name__)


def __getattr__(name: str) -> Any:
    """Delegate lifecycle phase re-exports to :mod:`src.app.lifecycle`."""
    if name in _lc.__all__:
        return getattr(_lc, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def build_core_bindings() -> CoreBindings:
    """Explicitly assemble all DIP bindings for the web ``AppContainer`` (P4.1.2)."""
    from src.app.api.deps.auth import _principal_provider
    from src.app.core.rbac.models import PermissionGraph
    from src.app.modules.audit_logs import _record_rls_bypass
    from src.app.modules.rate_limits import _fetch_tier_policy_rows
    from src.app.modules.rbac import Permission, Role, RolePermission, UserRole
    from src.app.modules.tenants import Tenant
    from src.app.modules.users import _users_tenant_lookup, _users_token_version_lookup

    return CoreBindings(
        token_version_lookup=_users_token_version_lookup,
        user_tenant_lookup=_users_tenant_lookup,
        principal_provider=_principal_provider,
        tenant_model=Tenant,
        permission_graph=PermissionGraph(
            user_role=UserRole,
            role=Role,
            role_permission=RolePermission,
            permission=Permission,
        ),
        rate_policy_fetcher=_fetch_tier_policy_rows,
        bypass_recorder=_record_rls_bypass,
    )


def build_app_container(settings_obj: Settings | Any = settings) -> AppContainer:
    """Construct and validate the typed web ``AppContainer`` (P4.1.1)."""
    container = AppContainer(settings=settings_obj, bindings=build_core_bindings())
    container.validate_bindings()
    return container


def lifespan_factory(
    settings: Settings | Any,
    create_tables_on_start: bool = True,
) -> Callable[[FastAPI], _AsyncGeneratorContextManager[Any]]:
    """Create a FastAPI lifespan managing ``AppContainer`` and core startup phases."""
    create_tables_on_start = runtime_setup.resolve_create_tables_on_start(settings, create_tables_on_start)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        from asyncio import Event

        initialization_complete = Event()
        app.state.initialization_complete = initialization_complete

        container = getattr(app.state, "container", None)
        if not isinstance(container, AppContainer):
            container = build_app_container(settings)
            app.state.container = container
            container.bind_to_core()

        redis_cache_enabled = settings.redis_cache.REDIS_CACHE_ENABLED
        redis_queue_enabled = settings.redis_queue.REDIS_QUEUE_ENABLED

        phases = [
            StartupPhase("threadpool", runtime_setup.set_threadpool_tokens, None),
            StartupPhase(
                "redis_cache",
                partial(_lc._start_redis_cache_pool, redis_cache_enabled),
                partial(_lc._stop_redis_cache_pool, redis_cache_enabled),
            ),
            StartupPhase(
                "redis_queue",
                partial(_lc._start_redis_queue_pool, redis_queue_enabled),
                partial(_lc._stop_redis_queue_pool, redis_queue_enabled),
            ),
            StartupPhase("tables", partial(_lc._start_create_tables, create_tables_on_start), None),
            StartupPhase("users_lookups", _lc._start_users_security_lookups, None),
            StartupPhase("jwt_gate", _lc._start_jwt_lookup_gate, None),
            StartupPhase("principal_gate", _lc._start_principal_provider_gate, None),
            StartupPhase("security_budget_gate", _lc._start_security_budget_gate, None),
            StartupPhase("tenant_model_gate", _lc._start_tenant_model_gate, None),
            StartupPhase("permission_graph_gate", _lc._start_permission_graph_gate, None),
            StartupPhase("permission_catalog_reconcile", _lc._start_permission_catalog_reconcile, None),
            StartupPhase("email_templates_gate", _lc._start_email_templates_gate, None),
            StartupPhase("mfa_fernet_warm", _lc._start_mfa_fernet_warm, None),
            StartupPhase("rate_policy_gate", _lc._start_rate_policy_gate, None),
            StartupPhase("bypass_recorder_gate", _lc._start_bypass_recorder_gate, None),
            StartupPhase("warm_caches", partial(_lc._start_cache_warmer, initialization_complete), None),
        ]
        factory_tail: list[Callable[[], Awaitable[None]]] = [
            _drain_background_tasks,
            partial(_remove_init_event, app),
            _close_storage_providers,
            _dispose_engine,
            runtime_setup.close_redis_pool,
            _close_sso_http_client,
            _close_webhook_http_client,
            _shutdown_ai_providers,
        ]
        with scoped_container(container):
            async with compose_phases(phases, tail=factory_tail, teardown_on_startup_failure=True):
                from src.app.core.db.database import get_async_engine
                from src.app.core.redis_provider import get_arq, get_redis

                container.db_engine = get_async_engine()
                container.redis_client = get_redis()
                container.arq_pool = get_arq()
                yield

    return lifespan


def create_application(
    router: APIRouter,
    settings: Settings | Any,
    create_tables_on_start: bool = True,
    lifespan: Callable[[FastAPI], _AsyncGeneratorContextManager[Any]] | None = None,
    **kwargs: Any,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    kwargs.update(
        {
            "title": settings.app.APP_NAME,
            "description": settings.app.APP_DESCRIPTION,
            "contact": {"name": settings.app.CONTACT_NAME, "email": settings.app.CONTACT_EMAIL},
            "license_info": {"name": settings.app.LICENSE_NAME},
        }
    )
    environment = settings.env.ENVIRONMENT
    if environment != EnvironmentOption.LOCAL:
        kwargs.update({"docs_url": None, "redoc_url": None, "openapi_url": None})
    if lifespan is None:
        lifespan = lifespan_factory(settings, create_tables_on_start=create_tables_on_start)
    kwargs.setdefault(
        "form_limits",
        {
            "max_files": settings.app.MULTIPART_MAX_FILES,
            "max_fields": settings.app.MULTIPART_MAX_FIELDS,
            "max_part_size": settings.app.MULTIPART_MAX_PART_SIZE,
        },
    )
    application = FastAPI(lifespan=lifespan, **kwargs)
    application.include_router(router)
    instrument_fastapi_app(settings, application)

    if environment != EnvironmentOption.PRODUCTION:
        docs_router = (
            APIRouter()
            if environment == EnvironmentOption.LOCAL
            else APIRouter(dependencies=[Depends(get_current_superuser)])
        )

        @docs_router.get("/docs", include_in_schema=False)
        async def get_swagger_documentation() -> fastapi.responses.HTMLResponse:
            return get_swagger_ui_html(openapi_url="/openapi.json", title="docs")

        @docs_router.get("/redoc", include_in_schema=False)
        async def get_redoc_documentation() -> fastapi.responses.HTMLResponse:
            return get_redoc_html(openapi_url="/openapi.json", title="docs")

        @docs_router.get("/openapi.json", include_in_schema=False)
        async def openapi() -> dict[str, Any]:
            out: dict[str, Any] = get_openapi(
                title=application.title, version=application.version, routes=application.routes
            )
            return out

        application.include_router(docs_router)

    from src.app.core.errors import setup_exception_handlers

    setup_exception_handlers(application)
    return application


@asynccontextmanager
async def lifespan_with_admin(app: FastAPI) -> AsyncGenerator[None]:
    """Full web lifespan composing ``lifespan_factory`` with security/admin phases."""
    from src.app.core.env_validator import EnvironmentValidator
    from src.app.core.logger import setup_logging

    setup_logging()
    if not EnvironmentValidator.validate_and_log():
        if settings.env.ENVIRONMENT == EnvironmentOption.PRODUCTION:
            raise RuntimeError("Environment validation failed - refusing to start in production")

    default_lifespan = lifespan_factory(settings, create_tables_on_start=settings.app.CREATE_TABLES_ON_STARTUP)

    # P1-1: Keep logging active across BOTH inner (admin_phases) and outer
    # (factory_tail) teardowns, and drain background tasks BEFORE tearing down
    # bcrypt executors and L1 pubsub listeners so in-flight tasks never spawn a
    # leaked thread pool or drop shutdown logs.
    try:
        async with default_lifespan(app):
            from src.app.core.redis_provider import get_redis

            redis_client = get_redis()
            admin_phases = [
                StartupPhase("pool_metrics", _lc._start_pool_metrics, None),
                StartupPhase("observability", partial(_lc._start_observability, app), _lc._stop_observability),
                StartupPhase("event_bus_queue", partial(_lc._start_event_bus_and_queue, redis_client), None),
                StartupPhase(
                    "rate_limiting_security",
                    partial(_lc._init_rate_limiting_and_security, redis_client),
                    None,
                ),
                StartupPhase("runtime_config", _lc._load_security_runtime_config, None),
                StartupPhase("warm_token_blacklist", _lc._warm_startup_caches, None),
                StartupPhase("admin", partial(_lc._init_admin, app), None),
            ]
            async with compose_phases(
                admin_phases,
                tail=(_drain_background_tasks, _lc._teardown_security_listeners),
            ):
                yield
    finally:
        await _lc._teardown_logging()
