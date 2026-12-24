"""User API router - HTTP handlers delegating to service layer.

RequestContext pattern (ADR-0001): every endpoint takes ``ctx:
RequestContextDep`` — one argument bundling the authenticated user, tenant
context, and request-scoped DB session. Ownership/IDOR checks go through
``ctx.require_ownership()`` (the single ownership seam) instead of inline
username/tenant comparisons.
"""

from typing import Any

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.api.deps import RequestContextDep, get_current_superuser
from src.app.core.db.database import async_get_db
from src.app.core.pagination import PaginationParams, get_pagination_params
from src.app.core.rbac.dependencies import requires_permission
from src.app.core.rbac.permissions import Permission
from src.app.core.utils.user_utils import get_user_attr
from src.app.modules.tenants import (
    GDPRAnonymizeRequest,
    GDPRAnonymizeResponse,
    GDPRService,
    GDPRUserExportResponse,
    get_gdpr_service,
)
from src.app.modules.users import UserService
from src.app.modules.users.directory import UserDirectory
from src.app.modules.users.schemas import (
    UserCreate,
    UserDeleteResponse,
    UserList,
    UserRead,
    UserReadPublic,
    UserStatusUpdate,
    UserTierResponse,
    UserTierUpdate,
    UserUpdate,
    UserUpdateResponse,
)
from src.app.shared.exceptions import ModelNotFoundError, UnauthorizedError

router = APIRouter(prefix="/users", tags=["users"])


def get_user_directory(db: AsyncSession = Depends(async_get_db)) -> UserDirectory:
    """Dependency injection factory for UserDirectory.

    Q-M4: factories live in router.py — the directory stays Depends-free. The
    read Interface is injected here so the profile route has the same
    overridable seam the service had, and a test can substitute a reader
    without patching module internals.
    """
    return UserDirectory(db)


def get_user_service(db: AsyncSession = Depends(async_get_db)) -> UserService:
    """Dependency injection factory for UserService.

    Q-M4: factories live in router.py — service files stay Depends-free.
    (Absorbs the old pointless `_get_user_service` wrapper, M-4.)
    """
    return UserService(db)


def get_gdpr_service_dep(db: AsyncSession = Depends(async_get_db)) -> GDPRService:
    """Dependency injection factory for GDPRService (keeps service Depends-free)."""
    return get_gdpr_service(db)


@router.post(
    "",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(requires_permission(Permission.USERS_MANAGE))],
)
async def write_user(
    user: UserCreate,
    service: UserService = Depends(get_user_service),
    db: AsyncSession = Depends(async_get_db),
) -> Any:
    """Create a new user."""
    from src.app.modules.auth.services.email_verification import make_email_verifier

    return await service.create(user, email_verifier=make_email_verifier(db))


@router.get(
    "",
    response_model=UserList,
    dependencies=[Depends(requires_permission(Permission.USERS_READ))],
)
async def read_users(
    pagination: PaginationParams = Depends(get_pagination_params),
    service: UserService = Depends(get_user_service),
) -> Any:
    """Get paginated list of users for the current tenant (superuser only)."""
    return await service.list_users(
        page=pagination.page,
        per_page=pagination.per_page,
    )


@router.get("/me", response_model=UserReadPublic)
async def read_users_me(
    ctx: RequestContextDep,
    service: UserService = Depends(get_user_service),
) -> Any:
    """Get current authenticated user profile.

    `ctx.user` returns auth-oriented payload; the service resolves the full
    user profile to satisfy the `UserRead` response contract.
    """
    user = await service.resolve_current_profile(ctx.user)
    if user is None:
        raise UnauthorizedError("Invalid user context")
    return user


@router.get("/me/export", response_model=GDPRUserExportResponse)
async def export_my_gdpr_data(
    ctx: RequestContextDep,
    gdpr: GDPRService = Depends(get_gdpr_service_dep),
) -> dict[str, Any]:
    """Export the authenticated user's portable GDPR data bundle (Art. 15 / Art. 20)."""
    tenant_id = ctx.require_tenant().tenant_id
    return await gdpr.export_user_data(user_id=ctx.user_id, tenant_id=tenant_id, actor_user_id=ctx.user_id)


_GDPR_STEP_UP_MAX_AGE_SECONDS = 900  # 15 minutes


async def _verify_gdpr_step_up(
    ctx: RequestContextDep,
    body: GDPRAnonymizeRequest | None,
    *,
    request: Request | None = None,
) -> None:
    """Flexible multi-factor step-up for irreversible GDPR Art. 17 erasure (P2-C 38.4).

    Never password-only so SSO-only and Passkey-only users retain full Art. 17 erasure:
    accepts superuser override, a fresh interactive authentication (immutable ``auth_time``
    within 15 minutes — never access-token ``iat`` which refreshes on rotation), a
    verified account password, or a verified TOTP code.
    """
    import time

    from src.app.core.security import verify_password
    from src.app.shared.exceptions import ForbiddenError

    if ctx.is_superuser:
        return

    # 1. Recent authentication (covers Passkey, SSO, Magic Link, and recent Password logins).
    # P0-B (EX-2): Require immutable ``auth_time``; never fall back to ``iat``.
    req_obj = request if request is not None else getattr(ctx, "request", None)
    jwt_payload = getattr(req_obj.state, "jwt_payload", None) if req_obj is not None else None
    if isinstance(jwt_payload, dict):
        auth_ts = jwt_payload.get("auth_time")
        if isinstance(auth_ts, int | float):
            age = time.time() - float(auth_ts)
            if -60 <= age <= _GDPR_STEP_UP_MAX_AGE_SECONDS:
                return

    # 2. Password step-up (when user has a real password hash and supplied one).
    # P0-1: Charge the shared MFA_MUTATE brute-force budget BEFORE bcrypt (429
    # propagates untouched) and load the authoritative hash from UserDirectory
    # because AuthenticatedUser omits hashed_password (extra="ignore").
    if body is not None and body.password:
        from src.app.core.security.budgets import Identity, SecurityAction, check
        from src.app.modules.users.directory import UserDirectory

        await check(SecurityAction.MFA_MUTATE, Identity(user_id=ctx.user_id))
        info = await UserDirectory(ctx.db).active(id=ctx.user_id)
        hashed_pw = info.hashed_password if info is not None else None
        if isinstance(hashed_pw, str) and hashed_pw and not hashed_pw.startswith("!SSO_ONLY"):
            if await verify_password(body.password, hashed_pw):
                return

    # 3. TOTP step-up (when user has MFA enabled and supplied a TOTP code)
    if body is not None and body.totp_code:
        from src.app.modules.auth.schemas import MFAVerifyRequest
        from src.app.modules.auth.services.mfa import get_mfa_service
        from src.app.shared.exceptions import AppException

        mfa_svc = get_mfa_service()
        try:
            verify_res = await mfa_svc.verify_totp_token(
                ctx.user_id,
                MFAVerifyRequest(totp_token=body.totp_code),
                ctx.db,
                prevent_replay=True,
            )
            if verify_res and verify_res.get("verified", True):
                return
        except AppException:
            pass

    raise ForbiddenError(
        "Step-up verification required for GDPR erasure: re-authenticate recently or supply a valid password or TOTP.",
        reason="step_up_required",
    )


@router.post("/{user_id}/anonymize", response_model=GDPRAnonymizeResponse)
async def anonymize_user_gdpr(
    user_id: int,
    request: Request,
    ctx: RequestContextDep,
    body: GDPRAnonymizeRequest | None = None,
    gdpr: GDPRService = Depends(get_gdpr_service_dep),
) -> dict[str, Any]:
    """GDPR Art. 17 anonymization: scrub PII & credentials while preserving financial/audit ledgers."""
    tenant_id = ctx.require_tenant().tenant_id
    ctx.require_ownership(user_id)
    await _verify_gdpr_step_up(ctx, body, request=request)
    reason = body.reason if body is not None else "gdpr_erasure"
    return await gdpr.anonymize_user(
        user_id=user_id,
        tenant_id=tenant_id,
        actor_user_id=ctx.user_id,
        reason=reason,
    )


@router.get("/{user_id}", response_model=UserReadPublic)
async def read_user(
    user_id: str,
    ctx: RequestContextDep,
    directory: UserDirectory = Depends(get_user_directory),
) -> Any:
    """Get user by ID or username (authenticated users only).

    Supports both integer user IDs and username strings for backward compatibility.
    Tenant isolation is enforced in the service (cross-tenant reads 404);
    ownership via the single ownership seam (superuser bypass included).

    Run-3 finding users.read_user.same_tenant_existence_oracle: a non-owner was
    denied with 403 while a nonexistent or cross-tenant target produced 404, so
    the status code disclosed whether an identifier was a member of the caller's
    own tenant. Both denials now produce the same 404, so the endpoint cannot be
    used to enumerate co-tenants.
    """
    # SECURITY: tenant isolation — a cross-tenant user is indistinguishable
    # from a nonexistent one (404, not 403). ctx.require_tenant() enforces
    # that this is a tenant-bound path.
    ctx.require_tenant()
    user = await directory.profile(user_id, tenant_id=ctx.tenant_id)

    # SECURITY: IDOR + existence-oracle. Ownership is still the single seam
    # (superuser bypass included), but a failed check is reported exactly like a
    # nonexistent user rather than with a distinct 403.
    if not ctx.is_superuser and not ctx.owns(get_user_attr(user, "id")):
        raise ModelNotFoundError("User", user_id)

    return user


@router.patch("/{user_id}", response_model=UserUpdateResponse)
async def patch_user(
    values: UserUpdate,
    user_id: str,
    ctx: RequestContextDep,
    service: UserService = Depends(get_user_service),
) -> Any:
    """Update a user (partial update).

    Supports both integer user IDs and username strings for backward compatibility.
    """
    result = await service.update(user_id, values, ctx.user)
    return UserUpdateResponse(message=result.get("message", "User updated successfully"))


@router.put("/{user_id}", response_model=UserUpdateResponse)
async def put_user(
    values: UserUpdate,
    user_id: str,
    ctx: RequestContextDep,
    service: UserService = Depends(get_user_service),
) -> Any:
    """Update a user (full update, alias for PATCH).

    Supports both integer user IDs and username strings for backward compatibility.
    """
    result = await service.update(user_id, values, ctx.user)
    return UserUpdateResponse(message=result.get("message", "User updated successfully"))


@router.delete("/{user_id}", response_model=UserDeleteResponse)
async def erase_user(
    user_id: str,
    ctx: RequestContextDep,
    service: UserService = Depends(get_user_service),
) -> Any:
    """Soft delete a user.

    Supports both integer user IDs and username strings for backward compatibility.

    S-06: the ``token: str = Depends(oauth2_scheme)`` parameter is gone. It was
    the CALLER's own bearer token, threaded down to ``blacklist_token`` — so a
    superuser deleting another user revoked their own session on every call. The
    deleted user's tokens are invalidated by the service's DELETION session
    seam, which bumps that user's ``token_version``.
    """
    result = await service.delete(user_id, ctx.user)
    return UserDeleteResponse(message=result.get("message", "User deleted successfully"))


@router.delete("/db/{user_id}", response_model=UserDeleteResponse, dependencies=[Depends(get_current_superuser)])
async def erase_db_user(
    user_id: str,
    service: UserService = Depends(get_user_service),
) -> UserDeleteResponse:
    """Permanently delete a user from database (superuser only).

    Supports both integer user IDs and username strings for backward compatibility.

    S-06: see ``erase_user`` — the caller's bearer-token dependency is removed.
    """
    # R1-15: typed DTO instead of dict[str, str] so the response contract is
    # explicit in the OpenAPI schema.
    return UserDeleteResponse(**await service.hard_delete(user_id))


@router.get("/{user_id}/rate-limits", response_model=dict[str, Any], dependencies=[Depends(get_current_superuser)])
async def read_user_rate_limits(user_id: str, service: UserService = Depends(get_user_service)) -> dict[str, Any]:
    """Get user's rate limits based on their tier.

    Supports both integer user IDs and username strings for backward compatibility.
    """
    return await service.get_with_rate_limits(user_id)


@router.get("/{user_id}/tier", response_model=UserTierResponse | None)
async def read_user_tier(
    user_id: str,
    ctx: RequestContextDep,
    service: UserService = Depends(get_user_service),
) -> Any:
    """Get user's tier information (authenticated users only).

    Supports both integer user IDs and username strings for backward compatibility.
    """
    # SECURITY: IDOR via the single ownership seam — the path may carry an
    # int id or a username; check both against the principal.
    principal_id = str(ctx.user_id)
    principal_username = str(ctx.user.username).lower()
    if str(user_id) != principal_id and str(user_id).lower() != principal_username:
        ctx.require_ownership(user_id)

    result = await service.get_with_tier(user_id)
    if result is None:
        return None
    return UserTierResponse(
        tier_id=result.get("tier_id"),
        tier_name=result.get("tier_name"),
    )


@router.patch("/{user_id}/tier", response_model=UserUpdateResponse, dependencies=[Depends(get_current_superuser)])
async def patch_user_tier(
    user_id: str, values: UserTierUpdate, service: UserService = Depends(get_user_service)
) -> UserUpdateResponse:
    """Update user's tier (superuser only).

    Supports both integer user IDs and username strings for backward compatibility.
    """
    # R1-15: typed DTO instead of dict[str, str].
    return UserUpdateResponse(**await service.update_tier(user_id, values))


@router.patch("/{user_id}/status", response_model=UserUpdateResponse, dependencies=[Depends(get_current_superuser)])
async def patch_user_status(
    user_id: str,
    values: UserStatusUpdate,
    service: UserService = Depends(get_user_service),
) -> UserUpdateResponse:
    """Activate or deactivate a user (superuser only).

    B2: deactivation bumps token_version and invalidates cached auth info so
    existing JWTs stop authorizing immediately instead of after cache TTL.
    """
    return UserUpdateResponse(**await service.set_user_status(user_id, values.is_active))
