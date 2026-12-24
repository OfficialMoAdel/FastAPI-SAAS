"""SSO router - HTTP handlers for OAuth2 authentication endpoints."""

import hmac
from typing import Annotated, Any
from uuid import UUID

import httpx
import orjson
from fastapi import APIRouter, Depends, Form, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.api.deps import RequestContextDep
from src.app.core.config import settings
from src.app.core.db.database import async_get_db
from src.app.core.json_utils import json_loads
from src.app.core.rbac.dependencies import requires_permission
from src.app.core.rbac.permissions import Permission
from src.app.modules.auth.crud import crud_user_sso_connections
from src.app.modules.auth.enterprise_sso_schemas import (
    EnterpriseSSODiscoveryResponse,
    EnterpriseSSOProviderCreate,
    EnterpriseSSOProviderList,
    EnterpriseSSOProviderRead,
    EnterpriseSSOProviderUpdate,
)
from src.app.modules.auth.errors import SSOGatewayError
from src.app.modules.auth.providers.base import SSOProviderResponseError
from src.app.modules.auth.rate_limit import check_auth_rate_limit
from src.app.modules.auth.schemas import AuthTokenResponse, SSOProvider, SSOProviderRead, SSOProvidersResponse
from src.app.modules.auth.services.enterprise_sso import EnterpriseSSOService, get_enterprise_sso_service
from src.app.modules.auth.services.sso import SSOService, get_sso_service
from src.app.schemas.responses import MessageResponse
from src.app.shared.exceptions import AppException as _DomainAppException
from src.app.shared.exceptions import (
    DuplicateError as _DomainDuplicateError,
)
from src.app.shared.exceptions import (
    ValidationError as _DomainValidationError,
)

router = APIRouter(prefix="/account/sso", tags=["sso"])


def _states_match(presented: str | None, cookie_state: str | None) -> bool:
    """Constant-time login-CSRF state check that is TOTAL on hostile input.

    ``hmac.compare_digest`` raises ``TypeError`` when a ``str`` argument holds
    non-ASCII characters, and BOTH sides here are attacker-chosen: ``state``
    arrives in the query string or form body (percent-decoded UTF-8) and the
    cookie is latin-1-decoded straight off the Cookie header. One non-ASCII
    byte (``?state=%C3%A9`` plus any ``sso_state`` cookie) therefore turned
    "state mismatch" into an unhandled 500 on an UNAUTHENTICATED endpoint -
    the same defect ``modules/webhooks/signer.py::_digests_match`` fixes for
    the signature header.

    Comparing the UTF-8 BYTES keeps the comparison constant-time, cannot
    raise, and is the same predicate: equal strings encode to equal bytes, and
    unequal ones never compare equal.
    """
    if not cookie_state:
        return False
    return hmac.compare_digest((presented or "").encode("utf-8"), cookie_state.encode("utf-8"))


def _with_cleared_cookie(exc: _DomainAppException) -> _DomainAppException:
    """Attach ``sso_state``-clearing cookie hygiene to a domain error.

    Item 7: the central table merges ``exc.headers`` into the envelope
    response, so routers raise domain errors (with transport headers) and
    never convert to HTTPException. Status/code mapping stays in
    core/errors.py.
    """
    exc.headers = {"Set-Cookie": _get_clear_cookie_str()}
    return exc


def _gateway_error(detail: str, status_code: int) -> SSOGatewayError:
    """Build a provider-transport domain error with cookie hygiene."""
    exc = SSOGatewayError(detail=detail, status_code=status_code)
    exc.headers = {"Set-Cookie": _get_clear_cookie_str()}
    return exc


def _get_state_cookie_kwargs(provider: str | None = None) -> dict:
    """Cookie kwargs for the sso_state login-CSRF cookie.

    M1: Apple uses response_mode=form_post — the browser POSTs cross-site back
    to us. SameSite=Lax cookies are not sent on cross-site POSTs (Firefox/Safari
    enforce this strictly), so the Apple flow must use SameSite=None; Secure.
    Other providers use GET redirects and keep the stricter Lax default.
    """
    if provider == SSOProvider.APPLE.value:
        return {
            "httponly": True,
            "secure": True,
            "samesite": "none",
        }
    return {
        "httponly": True,
        "secure": settings.admin.SESSION_SECURE_COOKIES,
        "samesite": "lax",
    }


def _get_clear_cookie_str(provider: str | None = None) -> str:
    kwargs = _get_state_cookie_kwargs(provider)
    secure_flag = "Secure; " if kwargs["secure"] else ""
    samesite = "None" if kwargs["samesite"] == "none" else "Lax"
    return f'sso_state=""; Max-Age=0; Path=/; HttpOnly; {secure_flag}SameSite={samesite}'


def _access_only_response(
    tokens: AuthTokenResponse | dict[str, Any],
    issuance_response: Response,
    provider: str | None = None,
) -> Response:
    """Build the access-only JSON response and transport Issuance cookies."""
    if isinstance(tokens, AuthTokenResponse):
        body: dict[str, Any] = {
            "access_token": tokens.access_token,
            "token_type": tokens.token_type,
            "expires_in": tokens.expires_in,
        }
    else:
        body = {key: value for key, value in tokens.items() if key != "refresh_token"}
    json_response = JSONResponse(content=body)

    # TokenIssuer owns the refresh-cookie write. This adapter only transports
    # Set-Cookie headers onto the raw response required by the SSO callback.
    for name, value in issuance_response.raw_headers:
        if name.lower() == b"set-cookie":
            json_response.raw_headers.append((name, value))

    # Clear the login-CSRF state cookie using the same Secure/SameSite flags
    # it was issued with (P1.3.5: Apple uses SameSite=None; Secure).
    cookie_kwargs = _get_state_cookie_kwargs(provider)
    json_response.delete_cookie(
        "sso_state",
        path="/",
        httponly=True,
        secure=cookie_kwargs["secure"],
        samesite=cookie_kwargs["samesite"],
    )
    return json_response


def _validate_redirect_uri(uri: str | None) -> None:
    """Pin redirect targets to the configured frontend origin (I3).

    The previous ``startswith(FRONTEND_URL + "/")`` check was a prefix match,
    which let ``https://<FRONTEND>.evil.com/...`` through — classic open
    redirect via hostname suffix confusion. This version parses both sides
    and requires an exact ``(scheme, netloc)`` equality against the allowed
    origin, plus rejects backslashes, double-leading-slash relative refs, and
    non-http(s) schemes.
    """
    from urllib.parse import urlsplit

    if not uri:
        return
    # Backslash trick: WHATWG parsers treat '\\' as '/' inside authority,
    # so '/\\evil.com' becomes a protocol-relative redirect. Reject outright.
    if "\\" in uri:
        raise _DomainValidationError("Invalid redirect URI.")

    allowed = urlsplit(settings.app.FRONTEND_URL)
    if not allowed.scheme or not allowed.netloc:
        # Misconfigured deployment — fail closed rather than fall back to
        # permissive prefix matching.
        raise _DomainValidationError("Frontend URL misconfigured for redirect validation.")

    target = urlsplit(uri)
    if target.scheme:
        # Absolute URL: must be https/http and share the exact origin.
        if target.scheme not in ("http", "https"):
            raise _DomainValidationError("Redirect URI must use http(s).")
        if (target.scheme, target.netloc) != (allowed.scheme, allowed.netloc):
            raise _DomainValidationError(
                "Redirect URI must match the permitted frontend origin."
            )
        return

    # Relative path: single leading slash, no protocol-relative ('//…'),
    # no userinfo/authority smuggling.
    if not target.path.startswith("/") or target.path.startswith("//"):
        raise _DomainValidationError("Relative redirect URI must start with a single '/'.")
    if target.netloc:
        raise _DomainValidationError("Relative redirect URI must not carry an authority component.")


def _resolve_redirect_uri(uri: str | None) -> str | None:
    """Validate and resolve relative redirect URIs to absolute URLs for OAuth IdPs (P1.3.5)."""
    _validate_redirect_uri(uri)
    if not uri:
        return None
    if uri.startswith("/"):
        return f"{SSOService._configured_public_origin()}{uri}"
    return uri


def get_enterprise_sso_service_dep(db: AsyncSession = Depends(async_get_db)) -> EnterpriseSSOService:
    """Router-scoped DI factory for ``EnterpriseSSOService`` (keeps service Depends-free)."""
    return get_enterprise_sso_service(db)


@router.get("/providers", response_model=SSOProvidersResponse)
async def list_providers(
    request: Request,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    sso_service: Annotated[SSOService, Depends(get_sso_service)],
) -> SSOProvidersResponse:
    """List enabled SSO providers."""
    providers = await sso_service.get_enabled_providers(db)
    provider_reads = [SSOProviderRead(**p) for p in providers]
    return SSOProvidersResponse(providers=provider_reads)


# Registered BEFORE /{provider} so Starlette does not capture /discover as a provider enum.
@router.get("/discover", response_model=EnterpriseSSODiscoveryResponse)
async def discover_enterprise_sso(
    request: Request,
    email: str = Query(..., min_length=3, max_length=255, description="User email for domain-based SSO discovery"),
    service: EnterpriseSSOService = Depends(get_enterprise_sso_service_dep),
    _rate_limit: None = Depends(check_auth_rate_limit),
) -> dict[str, Any]:
    """Discover whether an email domain has an active per-tenant enterprise SSO provider."""
    return await service.discover_by_email(email)


@router.get("/{provider}/authorize", dependencies=[Depends(check_auth_rate_limit)])
async def initiate_sso(
    request: Request,
    provider: SSOProvider,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    sso_service: Annotated[SSOService, Depends(get_sso_service)],
    redirect_uri: Annotated[str | None, Query] = None,
) -> RedirectResponse:
    """Initiate SSO OAuth flow and redirect to provider."""
    # Validate & resolve relative redirect URI to absolute origin for OAuth IdPs (H-11 / P1.3.5)
    resolved_redirect_uri = _resolve_redirect_uri(redirect_uri)

    # tenant context available via get_current_tenant() if needed

    auth_url, state = await sso_service.get_authorization_url(
        provider=provider,
        redirect_uri=resolved_redirect_uri,
        request=request,
        db=db,
    )

    response = RedirectResponse(url=auth_url)
    response.set_cookie(
        "sso_state",
        state,
        max_age=600,  # 10 minutes to match Redis TTL
        **_get_state_cookie_kwargs(provider.value),  # M1: SameSite=None for Apple form_post
    )
    return response


# Alias for backward compatibility with old frontend
@router.get("/{provider}", dependencies=[Depends(check_auth_rate_limit)])
async def initiate_sso_alias(
    request: Request,
    provider: SSOProvider,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    sso_service: Annotated[SSOService, Depends(get_sso_service)],
    redirect_uri: Annotated[str | None, Query] = None,
) -> RedirectResponse:
    """Initiate SSO OAuth flow (alias for /{provider}/authorize for backward compatibility)."""
    _validate_redirect_uri(redirect_uri)
    return await initiate_sso(request, provider, db, sso_service, redirect_uri)


@router.get("/{provider}/callback", dependencies=[Depends(check_auth_rate_limit)])
async def handle_callback(
    request: Request,
    response: Response,
    provider: SSOProvider,
    code: Annotated[str, Query],
    state: Annotated[str, Query],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    sso_service: Annotated[SSOService, Depends(get_sso_service)],
) -> Response:
    """Handle OAuth callback and return authentication tokens.

    M4: returns a JSON Response containing only the access token; the refresh
    token is delivered via HttpOnly cookie (set inside _access_only_response).
    """
    # Login CSRF Protection Constraint
    if not _states_match(state, request.cookies.get("sso_state")):
        raise _with_cleared_cookie(
            _DomainValidationError("State mismatch or missing session cookie (Login CSRF detection)")
        )
    try:
        tokens = await sso_service.process_callback(
            provider=provider,
            code=code,
            state=state,
            request=request,
            db=db,
            response=response,
        )
        return _access_only_response(tokens, response, provider=provider.value)
    except _DomainAppException as e:
        raise _with_cleared_cookie(e)
    except httpx.TimeoutException:
        # Item 7: provider-transport 504 as a domain error with cookie
        # hygiene (was a sanctioned HTTPException); the table maps it.
        raise _gateway_error("Provider timeout.", 504)
    except httpx.HTTPStatusError:
        # Item 7: provider-transport 502 as a domain error with cookie
        # hygiene (was a sanctioned HTTPException); the table maps it.
        raise _gateway_error("Provider returned an error response.", 502)
    except SSOProviderResponseError:
        raise _gateway_error("Provider returned a malformed response.", 502)
    except httpx.RequestError:
        # Connection-layer failures (DNS, refused, reset, pool exhaustion)
        # are transport failures too — 502 with cookie hygiene, not the
        # 500 catch-all. (The old finally: response.delete_cookie was a
        # no-op: it mutated the injected Response, not the returned one;
        # hygiene rides exc.headers / _access_only_response instead.)
        raise _gateway_error("Provider connection failed.", 502)


@router.post("/{provider}/callback", dependencies=[Depends(check_auth_rate_limit)])
async def handle_post_callback(
    request: Request,
    response: Response,
    provider: SSOProvider,
    code: Annotated[str, Form()],
    state: Annotated[str, Form()],
    db: Annotated[AsyncSession, Depends(async_get_db)],
    sso_service: Annotated[SSOService, Depends(get_sso_service)],
    user: Annotated[str | None, Form()] = None,
) -> Response:
    """Handle OAuth POST callback (for Apple Sign-In which uses response_mode=form_post).

    M4: returns a JSON Response containing only the access token; the refresh
    token is delivered via HttpOnly cookie (set inside _access_only_response).

    Apple sends the callback as a POST request with form data instead of GET query params.
    The `user` field contains JSON with name info on first authorization only.
    """
    # Login CSRF Protection Constraint
    if not _states_match(state, request.cookies.get("sso_state")):
        raise _with_cleared_cookie(
            _DomainValidationError("State mismatch or missing session cookie (Login CSRF detection)")
        )

    try:
        # Parse user data if provided (Apple sends this on first auth)
        user_data = None
        if user:
            try:
                user_data = json_loads(user)
            except orjson.JSONDecodeError:
                pass

        tokens = await sso_service.process_callback(
            provider=provider,
            code=code,
            state=state,
            request=request,
            db=db,
            user_data=user_data,
            response=response,
        )
        return _access_only_response(tokens, response, provider=provider.value)
    except _DomainAppException as e:
        raise _with_cleared_cookie(e)
    except httpx.TimeoutException:
        # Item 7: provider-transport 504 as a domain error with cookie
        # hygiene (was a sanctioned HTTPException); the table maps it.
        raise _gateway_error("Provider timeout.", 504)
    except httpx.HTTPStatusError:
        # Item 7: provider-transport 502 as a domain error with cookie
        # hygiene (was a sanctioned HTTPException); the table maps it.
        raise _gateway_error("Provider returned an error response.", 502)
    except SSOProviderResponseError:
        raise _gateway_error("Provider returned a malformed response.", 502)
    except httpx.RequestError:
        # Connection-layer failures (DNS, refused, reset, pool exhaustion)
        # are transport failures too — 502 with cookie hygiene, not the
        # 500 catch-all. (The old finally: response.delete_cookie was a
        # no-op: it mutated the injected Response, not the returned one;
        # hygiene rides exc.headers / _access_only_response instead.)
        raise _gateway_error("Provider connection failed.", 502)


@router.post("/{provider}/connect", dependencies=[Depends(check_auth_rate_limit)])
async def connect_provider(
    request: Request,
    provider: SSOProvider,
    ctx: RequestContextDep,
    sso_service: Annotated[SSOService, Depends(get_sso_service)],
    redirect_uri: Annotated[str | None, Query] = None,
) -> RedirectResponse:
    """Connect SSO provider to existing authenticated account."""
    resolved_redirect_uri = _resolve_redirect_uri(redirect_uri)

    tenant_id = ctx.tenant_id
    if not ctx.has_tenant:
        raise _DomainValidationError("Tenant context not set")

    existing_connection = await crud_user_sso_connections.exists_for_user(
        db=ctx.db,
        user_id=ctx.user_id,
        provider=provider.value,
        tenant_id=tenant_id,
    )
    if existing_connection:
        raise _DomainDuplicateError(
            "provider",
            provider.value,
            message=f"Provider {provider.value} already connected to this account",
        )

    auth_url, state = await sso_service.get_authorization_url(
        provider=provider,
        redirect_uri=resolved_redirect_uri,
        request=request,
        db=ctx.db,
        connect_mode=True,
        user_id=ctx.user_id,
    )

    response = RedirectResponse(url=auth_url)
    response.set_cookie(
        "sso_state",
        state,
        max_age=600,  # 10 minutes to match Redis TTL
        **_get_state_cookie_kwargs(provider.value),
    )
    return response


@router.delete("/{provider}", response_model=MessageResponse)
async def disconnect_provider(
    request: Request,
    provider: SSOProvider,
    ctx: RequestContextDep,
    sso_service: Annotated[SSOService, Depends(get_sso_service)],
) -> MessageResponse:
    """Disconnect SSO provider from account."""
    tenant_id = ctx.tenant_id
    if not ctx.has_tenant:
        raise _DomainValidationError("Tenant context not set")

    await sso_service.disconnect_provider(
        db=ctx.db,
        user_id=ctx.user_id,
        provider=provider.value,
        tenant_id=tenant_id,
    )
    return MessageResponse(message=f"Provider {provider.value} disconnected successfully")


# =============================================================================
# PER-TENANT ENTERPRISE SSO (P4.4.1: OIDC + SAML 2.0 + email-domain discovery)
# =============================================================================


def _resolve_enterprise_tenant_id(ctx: RequestContextDep) -> UUID:
    """Resolve authenticated tenant_id without calling fail-closed tenant accessors on an exempt prefix."""
    tenant_id = ctx.tenant_id
    if not ctx.has_tenant or tenant_id is None:
        raise _DomainValidationError("Tenant context not set")
    return tenant_id


@router.post(
    "/enterprise/providers",
    response_model=EnterpriseSSOProviderRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(requires_permission(Permission.TENANT_UPDATE))],
)
async def create_enterprise_sso_provider(
    data: EnterpriseSSOProviderCreate,
    ctx: RequestContextDep,
    service: EnterpriseSSOService = Depends(get_enterprise_sso_service_dep),
) -> dict[str, Any]:
    """Register a tenant-scoped OIDC or SAML 2.0 identity provider."""
    tenant_id = _resolve_enterprise_tenant_id(ctx)
    return await service.create_provider(tenant_id=tenant_id, data=data, actor_user_id=ctx.user_id)


@router.get(
    "/enterprise/providers",
    response_model=EnterpriseSSOProviderList,
    dependencies=[Depends(requires_permission(Permission.TENANT_UPDATE))],
)
async def list_enterprise_sso_providers(
    ctx: RequestContextDep,
    service: EnterpriseSSOService = Depends(get_enterprise_sso_service_dep),
) -> dict[str, Any]:
    """List enterprise SSO providers configured for the current tenant."""
    tenant_id = _resolve_enterprise_tenant_id(ctx)
    return await service.list_providers(tenant_id=tenant_id)


@router.get(
    "/enterprise/providers/{provider_id}",
    response_model=EnterpriseSSOProviderRead,
    dependencies=[Depends(requires_permission(Permission.TENANT_UPDATE))],
)
async def get_enterprise_sso_provider(
    provider_id: UUID,
    ctx: RequestContextDep,
    service: EnterpriseSSOService = Depends(get_enterprise_sso_service_dep),
) -> dict[str, Any]:
    """Get a single tenant-scoped enterprise SSO provider (secrets omitted)."""
    tenant_id = _resolve_enterprise_tenant_id(ctx)
    return await service.get_provider(tenant_id=tenant_id, provider_id=provider_id)


@router.patch(
    "/enterprise/providers/{provider_id}",
    response_model=EnterpriseSSOProviderRead,
    dependencies=[Depends(requires_permission(Permission.TENANT_UPDATE))],
)
async def update_enterprise_sso_provider(
    provider_id: UUID,
    data: EnterpriseSSOProviderUpdate,
    ctx: RequestContextDep,
    service: EnterpriseSSOService = Depends(get_enterprise_sso_service_dep),
) -> dict[str, Any]:
    """Update a tenant-scoped enterprise SSO provider or rotate encrypted credentials."""
    tenant_id = _resolve_enterprise_tenant_id(ctx)
    return await service.update_provider(
        tenant_id=tenant_id,
        provider_id=provider_id,
        data=data,
        actor_user_id=ctx.user_id,
    )


@router.delete(
    "/enterprise/providers/{provider_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(requires_permission(Permission.TENANT_UPDATE))],
)
async def delete_enterprise_sso_provider(
    provider_id: UUID,
    ctx: RequestContextDep,
    service: EnterpriseSSOService = Depends(get_enterprise_sso_service_dep),
) -> None:
    """Delete a tenant-scoped enterprise SSO provider."""
    tenant_id = _resolve_enterprise_tenant_id(ctx)
    await service.delete_provider(tenant_id=tenant_id, provider_id=provider_id, actor_user_id=ctx.user_id)
    return None
