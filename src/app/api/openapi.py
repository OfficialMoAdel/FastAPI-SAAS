"""OpenAPI schema generation and security scheme configuration.

Extracted per PR-09 (Finding #5) from main.py.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.params import Security

from src.app.api.deps.auth import (
    get_current_superuser,
    get_current_user,
    get_optional_user,
    get_user_by_api_key,
)
from src.app.api.deps.request_context import get_request_context
from src.app.core.config import settings
from src.app.core.principal import get_auth_context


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
    superuser_id = id(get_current_superuser)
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
        if not hasattr(route, "dependencies"):
            continue

        # S-47 FIX: `APIRoute.dependencies` is the ROUTER-level list only. The
        # signature-level `Depends(...)` that almost every protected route uses
        # (`ctx: RequestContextDep` in the handler signature) lives on
        # `route.dependant` - a graph of `Dependant.call`s - and was never read
        # here. So almost every secured route was published in the OpenAPI
        # schema with no security marker, and generated clients inherited a
        # false picture of what is authenticated.
        #
        # Walk the dependant graph so signature-level dependencies count too.
        optional_auth_id = id(get_optional_user)

        def _iter_dependant(dependant: Any) -> Any:
            seen: set[int] = set()
            stack = [dependant]
            while stack:
                node = stack.pop()
                if node is None or id(node) in seen:
                    continue
                seen.add(id(node))
                # Do not descend into optional-auth subtrees (they catch auth errors).
                if id(getattr(node, "call", None)) == optional_auth_id:
                    continue
                yield node
                stack.extend(getattr(node, "dependencies", None) or [])

        # Collect BOTH shapes: `route.dependencies` holds `params.Depends`
        # objects, while a dependant node's `.call` is the already-RESOLVED
        # callable (a plain function for `Depends(get_request_context)`).
        dep_candidates: list[Any] = list(getattr(route, "dependencies", []) or [])
        for node in _iter_dependant(getattr(route, "dependant", None)):
            call = getattr(node, "call", None)
            if call is not None:
                dep_candidates.append(call)

        route_is_protected = False
        route_is_superuser = False
        for dep in dep_candidates:
            fn = dep.dependency if (hasattr(dep, "dependency") and callable(dep.dependency)) else dep
            if not callable(fn):
                continue

            if id(fn) == superuser_id:
                route_is_protected = True
                route_is_superuser = True
            elif isinstance(dep, Security) or id(fn) in auth_callables:
                route_is_protected = True
            else:
                qualname = f"{getattr(fn, '__module__', '')}.{getattr(fn, '__qualname__', '')}"
                if qualname.startswith("src.app.core.rbac.dependencies.requires_permission"):
                    route_is_protected = True

        if route_is_protected and hasattr(route, "path"):
            for http_method in getattr(route, "methods", set()) or set():
                key = (route.path, http_method.upper())
                protected.add(key)
                if route_is_superuser:
                    superuser_only.add(key)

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

    app.openapi_schema = openapi_schema
    return app.openapi_schema


def setup_custom_openapi(app: FastAPI) -> None:
    """Attach custom OpenAPI schema builder to application."""

    def _openapi() -> dict[str, Any]:
        return build_custom_openapi(app)

    app.openapi = _openapi  # type: ignore[method-assign]


__all__ = ["build_custom_openapi", "setup_custom_openapi"]
