"""OpenAPI schema generation and security scheme configuration.

Extracted per PR-09 (Finding #5) from main.py.
"""

from __future__ import annotations

import html
import inspect
import json
from collections.abc import Iterator
from typing import Any, Final

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.params import Security
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from src.app.api.deps.auth import (
    _resolve_bearer_token,
    get_current_superuser,
    get_current_user,
    get_optional_auth_context,
    get_optional_user,
    get_user_by_api_key,
)
from src.app.api.deps.request_context import get_request_context
from src.app.core.config import EnvironmentOption, settings
from src.app.core.principal import DenialReason, denial, get_auth_context

DOCS_SESSION_COOKIE_NAME: Final[str] = "__Host-docs_access_token"
DOCS_SESSION_TTL_SECONDS: Final[int] = 900


class DocsSessionResponse(BaseModel):
    """Response payload for staging docs cookie-session endpoints."""

    authenticated: bool
    expires_in: int = 0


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


def _render_inline_redoc_html(
    *,
    spec: dict[str, Any],
    title: str,
    redoc_js_url: str = "https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js",
    redoc_favicon_url: str = "https://fastapi.tiangolo.com/img/favicon.png",
) -> HTMLResponse:
    """Render ReDoc with an embedded OpenAPI spec so superuser-gated staging docs work in browsers."""
    safe_title = html.escape(title, quote=True)
    safe_favicon_url = html.escape(redoc_favicon_url, quote=True)
    safe_js_url = html.escape(redoc_js_url, quote=True)
    safe_spec = (
        json.dumps(spec)
        .replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    body = f"""<!DOCTYPE html>
<html>
<head>
<title>{safe_title}</title>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link href="https://fonts.googleapis.com/css?family=Montserrat:300,400,700|Roboto:300,400,700" rel="stylesheet">
<link rel="shortcut icon" href="{safe_favicon_url}">
<style>body {{ margin: 0; padding: 0; }}</style>
</head>
<body>
<noscript>ReDoc requires Javascript to function. Please enable it to browse the documentation.</noscript>
<div id="redoc-container"></div>
<script src="{safe_js_url}"></script>
<script>Redoc.init({safe_spec}, {{}}, document.getElementById('redoc-container'));</script>
</body>
</html>"""
    return HTMLResponse(body)


async def _require_staging_docs_superuser(request: Request) -> Any:
    """Require an active superuser via Bearer JWT header or short-lived staging docs cookie.

    Honors ``app.dependency_overrides[get_current_superuser]`` so existing tests and
    callers overriding ``get_current_superuser`` work seamlessly. Accepts either
    ``Authorization: Bearer <jwt>`` (API/proxy clients) or the ``__Host-docs_access_token``
    HttpOnly cookie minted by ``POST /docs/auth`` (browser navigation).
    """
    override = request.app.dependency_overrides.get(get_current_superuser)
    if override is not None:
        result = override()
        if inspect.isawaitable(result):
            return await result
        return result

    auth_header = request.headers.get("Authorization")
    if auth_header:
        token = await _resolve_bearer_token(request, "")
    else:
        token = request.cookies.get(DOCS_SESSION_COOKIE_NAME) or ""

    if not token:
        raise denial(DenialReason.NO_CREDENTIAL)

    auth_context = await get_auth_context(request, token=token)
    return await get_current_superuser(current_user=auth_context.user, auth_context=auth_context)


def mount_docs_routes(application: FastAPI, environment: EnvironmentOption) -> None:
    """Mount Swagger/ReDoc/OpenAPI routes outside production (superuser-gated in staging)."""
    if environment == EnvironmentOption.PRODUCTION:
        return
    is_local = environment == EnvironmentOption.LOCAL
    docs_router = APIRouter() if is_local else APIRouter(dependencies=[Depends(_require_staging_docs_superuser)])

    @docs_router.get("/docs", include_in_schema=False)
    async def get_swagger_documentation() -> HTMLResponse:
        swagger_title = html.escape(f"{application.title} - Swagger UI", quote=True)
        if is_local:
            return get_swagger_ui_html(openapi_url="/openapi.json", title=swagger_title)
        # Staging docs are superuser-gated (Bearer JWT or __Host-docs_access_token cookie);
        # embed the cached schema inline so Swagger UI renders without requiring a second XHR header.
        return get_swagger_ui_html(
            openapi_url="/openapi.json",
            title=swagger_title,
            swagger_ui_parameters={"spec": application.openapi()},
        )

    @docs_router.get("/redoc", include_in_schema=False)
    async def get_redoc_documentation() -> HTMLResponse:
        raw_redoc_title = f"{application.title} - ReDoc"
        if is_local:
            return get_redoc_html(
                openapi_url="/openapi.json",
                title=html.escape(raw_redoc_title, quote=True),
            )
        return _render_inline_redoc_html(spec=application.openapi(), title=raw_redoc_title)

    @docs_router.get("/openapi.json", include_in_schema=False)
    async def openapi() -> dict[str, Any]:
        return application.openapi()

    if not is_local:
        session_router = APIRouter()

        @session_router.post(
            "/docs/auth",
            response_model=DocsSessionResponse,
            dependencies=[Depends(get_current_superuser)],
            include_in_schema=False,
        )
        async def create_staging_docs_session(request: Request, response: Response) -> DocsSessionResponse:
            """Exchange a superuser Bearer JWT for a short-lived HttpOnly staging docs cookie."""
            token = await _resolve_bearer_token(request, "")
            if not token:
                raise denial(DenialReason.NO_CREDENTIAL)
            response.set_cookie(
                key=DOCS_SESSION_COOKIE_NAME,
                value=token,
                httponly=True,
                secure=True,
                samesite="strict",
                path="/",
                max_age=DOCS_SESSION_TTL_SECONDS,
            )
            return DocsSessionResponse(authenticated=True, expires_in=DOCS_SESSION_TTL_SECONDS)

        @session_router.post(
            "/docs/logout",
            response_model=DocsSessionResponse,
            include_in_schema=False,
        )
        async def clear_staging_docs_session(response: Response) -> DocsSessionResponse:
            """Clear the staging docs HttpOnly session cookie."""
            response.set_cookie(
                key=DOCS_SESSION_COOKIE_NAME,
                value="",
                httponly=True,
                secure=True,
                samesite="strict",
                path="/",
                max_age=0,
                expires=0,
            )
            return DocsSessionResponse(authenticated=False, expires_in=0)

        application.include_router(session_router)

    application.include_router(docs_router)


def setup_custom_openapi(app: FastAPI) -> None:
    """Attach custom OpenAPI schema builder to application."""

    def _openapi() -> dict[str, Any]:
        return build_custom_openapi(app)

    app.openapi = _openapi  # type: ignore[method-assign]


__all__ = [
    "DOCS_SESSION_COOKIE_NAME",
    "DOCS_SESSION_TTL_SECONDS",
    "DocsSessionResponse",
    "build_custom_openapi",
    "mount_docs_routes",
    "setup_custom_openapi",
]
