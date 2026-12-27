"""OpenAPI schema generation and security scheme configuration.

Extracted per PR-09 (Finding #5) from main.py.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter, Depends, FastAPI
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.params import Security
from fastapi.responses import HTMLResponse

from src.app.api.deps.auth import (
    get_current_superuser,
    get_current_user,
    get_optional_auth_context,
    get_optional_user,
    get_user_by_api_key,
)
from src.app.api.deps.request_context import get_request_context
from src.app.core.config import EnvironmentOption, settings
from src.app.core.principal import get_auth_context


def _iter_dependant(dependant: Any, optional_auth_ids: set[int]) -> Iterator[tuple[Any, bool]]:
    """Walk FastAPI's dependant graph, stopping before descending into optional-auth subtrees."""
    seen: set[int] = set()
    stack = [dependant]
    while stack:
        node = stack.pop()
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        if id(getattr(node, "call", None)) in optional_auth_ids:
            yield node, True
            continue
        yield node, False
        stack.extend(getattr(node, "dependencies", None) or [])


def _classify_route_auth(
    route: Any,
    *,
    superuser_id: int,
    optional_auth_ids: set[int],
    auth_callables: set[int],
) -> tuple[bool, bool, bool]:
    """Return ``(is_protected, is_superuser, has_optional_auth)`` for one FastAPI route."""
    dep_candidates: list[Any] = list(getattr(route, "dependencies", []) or [])
    has_optional_auth = False
    for node, is_optional in _iter_dependant(getattr(route, "dependant", None), optional_auth_ids):
        if is_optional:
            has_optional_auth = True
            continue
        call = getattr(node, "call", None)
        if call is not None:
            dep_candidates.append(call)

    is_protected = False
    is_superuser = False
    for dep in dep_candidates:
        fn = dep.dependency if (hasattr(dep, "dependency") and callable(dep.dependency)) else dep
        if not callable(fn):
            continue
        if id(fn) in optional_auth_ids:
            has_optional_auth = True
        elif id(fn) == superuser_id:
            is_protected = True
            is_superuser = True
        elif isinstance(dep, Security) or id(fn) in auth_callables:
            is_protected = True
        else:
            qualname = f"{getattr(fn, '__module__', '')}.{getattr(fn, '__qualname__', '')}"
            if qualname.startswith("src.app.core.rbac.dependencies.requires_permission"):
                is_protected = True
    return is_protected, is_superuser, has_optional_auth


def build_custom_openapi(app: FastAPI) -> dict[str, Any]:
    """Generate custom OpenAPI schema with security schemes and detected protected paths."""
    if app.openapi_schema:
        return app.openapi_schema

    project_name = settings.app.APP_NAME
    version = settings.app.APP_VERSION or "1.0.0"
    description = settings.app.APP_DESCRIPTION

    openapi_schema = get_openapi(
        title=project_name,
        version=version,
        description=description,
        routes=app.routes,
    )

    components = openapi_schema.setdefault("components", {})
    security_schemes = components.setdefault("securitySchemes", {})
    security_schemes.update(
        {
            "bearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT",
                "description": "Enter JWT token obtained from /api/v1/account/login",
            },
            "ApiKeyAuth": {
                "type": "apiKey",
                "in": "header",
                "name": "X-API-Key",
                "description": "Enter API Key",
            },
        }
    )

    # Identify (path, method) pairs that explicitly depend on authentication.
    # HARDENED: compare against CANONICAL callables imported from their owning modules.
    # P1-E (39.3): Exclude get_optional_user (optional auth is not mandatory), include
    # get_auth_context (used by tenants/rbac routes), and track superuser-only routes
    # so they advertise bearerAuth only (API keys are explicitly rejected on superuser routes).
    protected: set[tuple[str, str]] = set()
    superuser_only: set[tuple[str, str]] = set()
    optional_only: set[tuple[str, str]] = set()
    superuser_id = id(get_current_superuser)
    optional_auth_ids = {id(get_optional_user), id(get_optional_auth_context)}
    auth_callables = {
        id(fn)
        for fn in (
            get_current_user,
            get_current_superuser,
            get_auth_context,
            get_user_by_api_key,
            get_request_context,
        )
    }

    for route in app.routes:
        if not hasattr(route, "dependencies") or not hasattr(route, "path"):
            continue

        # S-47 FIX: Walk route.dependant alongside route.dependencies so
        # signature-level Depends(...) count too (P1-22).
        route_is_protected, route_is_superuser, route_has_optional_auth = _classify_route_auth(
            route,
            superuser_id=superuser_id,
            optional_auth_ids=optional_auth_ids,
            auth_callables=auth_callables,
        )
        for http_method in getattr(route, "methods", set()) or set():
            key = (route.path, http_method.upper())
            if route_is_protected:
                protected.add(key)
                if route_is_superuser:
                    superuser_only.add(key)
            elif route_has_optional_auth:
                optional_only.add(key)

    # Apply security only to protected routes (keyed by path AND method, so a
    # public GET on a path with a protected POST is not marked secured).
    for path_str, path_item in openapi_schema["paths"].items():
        if not isinstance(path_item, dict):
            continue
        for method_name, method in path_item.items():
            if not isinstance(method, dict):
                continue
            key = (path_str, method_name.upper())
            if key in superuser_only:
                method["security"] = [{"bearerAuth": []}]
            elif key in protected:
                method["security"] = [{"bearerAuth": []}, {"ApiKeyAuth": []}]
            elif key in optional_only:
                # Strip FastAPI's auto-injected APIKeyHeader security from optional-auth subtrees.
                method.pop("security", None)

    app.openapi_schema = openapi_schema
    return app.openapi_schema


def mount_docs_routes(application: FastAPI, environment: EnvironmentOption) -> None:
    """Mount Swagger/ReDoc/OpenAPI routes outside production (superuser-gated in staging)."""
    if environment == EnvironmentOption.PRODUCTION:
        return
    docs_router = (
        APIRouter()
        if environment == EnvironmentOption.LOCAL
        else APIRouter(dependencies=[Depends(get_current_superuser)])
    )

    @docs_router.get("/docs", include_in_schema=False)
    async def get_swagger_documentation() -> HTMLResponse:
        return get_swagger_ui_html(openapi_url="/openapi.json", title="docs")

    @docs_router.get("/redoc", include_in_schema=False)
    async def get_redoc_documentation() -> HTMLResponse:
        return get_redoc_html(openapi_url="/openapi.json", title="docs")

    @docs_router.get("/openapi.json", include_in_schema=False)
    async def openapi() -> dict[str, Any]:
        out: dict[str, Any] = get_openapi(
            title=application.title, version=application.version, routes=application.routes
        )
        return out

    application.include_router(docs_router)


def setup_custom_openapi(app: FastAPI) -> None:
    """Attach custom OpenAPI schema builder to application."""

    def _openapi() -> dict[str, Any]:
        return build_custom_openapi(app)

    app.openapi = _openapi  # type: ignore[method-assign]


__all__ = ["build_custom_openapi", "mount_docs_routes", "setup_custom_openapi"]
