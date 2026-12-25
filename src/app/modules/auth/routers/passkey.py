from typing import Annotated

from fastapi import APIRouter, Body, Depends, Header, Request, Response
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.api.deps import RequestContextDep
from src.app.core.cache import async_get_redis
from src.app.core.db.database import async_get_db
from src.app.core.pagination import PaginationParams, build_paginated_response, get_pagination_params
from src.app.core.security.budgets import Identity, SecurityAction, check
from src.app.core.utils.ip_utils import get_client_ip
from src.app.modules.auth.schemas import (
    LoginMFAResponse,
    LoginTokenResponse,
    PasskeyAuthenticationOptionsResponse,
    PasskeyCredentialList,
    PasskeyCredentialResponse,
    PasskeyLoginVerifyRequest,
    PasskeyRegistrationOptionsResponse,
    PasskeyRegistrationRequest,
    PasskeyRegistrationVerifyRequest,
    StepUpIssueRequest,
    StepUpRequest,
    StepUpTokenResponse,
)
from src.app.modules.auth.services.passkey import passkey_service
from src.app.modules.auth.services.step_up import (
    STEP_UP_TOKEN_TTL_SECONDS,
    consume_step_up_nonce,
    extract_session_jti,
    issue_step_up_for_user,
    issue_step_up_token,
    verify_step_up_password,
    verify_step_up_token,
)
from src.app.shared.exceptions import UnauthorizedError

router = APIRouter(prefix="/auth/passkey", tags=["passkey"])


# ============================================================================
# Rate Limiting for Passkey Login (T082)
# ============================================================================

# Rate limit: the passkey_login budget in settings.rate_limit.SECURITY_BUDGETS
# (default 10/min per IP). The engine owns keys, algorithm, and fail-open policy.


async def passkey_login_rate_limit(request: Request) -> None:
    """IP-based rate limiting for passkey login endpoints.

    Budget: ``passkey_login`` in ``settings.rate_limit.SECURITY_BUDGETS``
    (default 10 requests per minute per IP address).
    """
    client_ip = get_client_ip(request)
    await check(SecurityAction.PASSKEY_LOGIN, Identity(ip=client_ip))


# ============================================================================
# Registration Endpoints
# ============================================================================


@router.post("/step-up", response_model=StepUpTokenResponse)
async def issue_step_up(
    fastapi_request: Request,
    ctx: RequestContextDep,
    body: StepUpIssueRequest | None = Body(default=None),
    redis: Redis = Depends(async_get_redis),
) -> StepUpTokenResponse:
    """Issue a short-lived step-up token for passkey enrollment or deletion (P1-3 5.1)."""
    req_body = body or StepUpIssueRequest()
    token, method = await issue_step_up_for_user(
        db=ctx.db,
        user_id=ctx.user_id,
        request=fastapi_request,
        password=req_body.password,
        totp_token=req_body.totp_token,
        backup_code=req_body.backup_code,
        redis_client=redis,
    )
    return StepUpTokenResponse(
        step_up_token=token,
        expires_in=STEP_UP_TOKEN_TTL_SECONDS,
        method=method,
    )


@router.post("/register", response_model=PasskeyRegistrationOptionsResponse)
async def register_begin(
    request: PasskeyRegistrationRequest,
    fastapi_request: Request,
    ctx: RequestContextDep,
    redis: Redis = Depends(async_get_redis),
):
    """Start passkey registration process (generate challenge)."""
    session_jti = extract_session_jti(fastapi_request)
    if request.step_up_token:
        verify_step_up_token(request.step_up_token, user_id=ctx.user_id, session_jti=session_jti)
        step_up_token = request.step_up_token
    else:
        await verify_step_up_password(db=ctx.db, user_id=ctx.user_id, password=request.password)
        # P1-3 (5.1): Mint a short-lived token so /register/verify does not resend
        # the plaintext password or charge MFA_MUTATE a second time.
        step_up_token = issue_step_up_token(
            user_id=ctx.user_id,
            session_jti=session_jti,
            method="password",
        )
    options, registration_id = await passkey_service.generate_registration_challenge(
        db=ctx.db,
        user=ctx.user,
        device_type=request.device_type,
        redis=redis,
    )
    return PasskeyRegistrationOptionsResponse(
        publicKey=options,
        registration_id=registration_id,
        step_up_token=step_up_token,
    )


@router.post("/register/verify", response_model=PasskeyCredentialResponse)
async def register_complete(
    request: PasskeyRegistrationVerifyRequest,
    fastapi_request: Request,
    ctx: RequestContextDep,
    redis: Redis = Depends(async_get_redis),
):
    """Complete passkey registration (verify attestation)."""
    if request.step_up_token:
        step_up_payload = verify_step_up_token(
            request.step_up_token,
            user_id=ctx.user_id,
            session_jti=extract_session_jti(fastapi_request),
        )
        await consume_step_up_nonce(step_up_payload, redis_client=redis)
    else:
        await verify_step_up_password(db=ctx.db, user_id=ctx.user_id, password=request.password)
    credential = await passkey_service.verify_registration(
        db=ctx.db,
        user=ctx.user,
        credential=request.credential,
        registration_id=request.registration_id,
        redis=redis,
    )
    return credential


@router.get("/credentials", response_model=PasskeyCredentialList)
async def list_credentials(
    ctx: RequestContextDep,
    pagination: Annotated[PaginationParams, Depends(get_pagination_params)],
):
    """List user's passkey credentials (paginated)."""
    page = await passkey_service.list_credentials_page(
        db=ctx.db,
        user_id=ctx.user_id,
        offset=pagination.offset,
        limit=pagination.limit,
    )
    return build_paginated_response(
        items=page["data"],
        total=int(page["total_count"]),
        page=pagination.page,
        per_page=pagination.per_page,
    )


@router.delete("/credentials/{credential_id}", status_code=204)
async def delete_credential(
    credential_id: int,
    fastapi_request: Request,
    ctx: RequestContextDep,
    step_up: StepUpRequest | None = Body(default=None),
    x_step_up_token: str | None = Header(default=None, alias="X-Step-Up-Token"),
    redis: Redis | None = Depends(async_get_redis),
):
    """Delete a passkey credential.

    Run-3 + P1-3 (5.1): Accepts a short-lived ``X-Step-Up-Token`` header (safe
    through proxies that strip DELETE bodies, and usable by passwordless users)
    or a JSON ``StepUpRequest`` body (``step_up_token`` or ``password``).
    """
    token = x_step_up_token or (step_up.step_up_token if step_up is not None else None)
    if token:
        step_up_payload = verify_step_up_token(
            token,
            user_id=ctx.user_id,
            session_jti=extract_session_jti(fastapi_request),
        )
        effective_redis = redis if (redis is not None and hasattr(redis, "set")) else None
        await consume_step_up_nonce(step_up_payload, redis_client=effective_redis)
    elif step_up is not None and step_up.password:
        await verify_step_up_password(db=ctx.db, user_id=ctx.user_id, password=step_up.password)
    else:
        raise UnauthorizedError("Step-up authentication failed. Re-enter your password.", reason="step_up_missing")
    await passkey_service.delete_credential(db=ctx.db, user_id=ctx.user_id, credential_id=credential_id)


# ============================================================================
# Authentication Endpoints (T081 - Passkey Login)
# ============================================================================


@router.post(
    "/login",
    response_model=PasskeyAuthenticationOptionsResponse,
    dependencies=[Depends(passkey_login_rate_limit)],
)
async def login_begin(
    redis: Redis = Depends(async_get_redis),
):
    """Start passkey authentication process (generate challenge).

    P2-A: Usernameless flow — no email hint is accepted, so the response is
    identical for every caller and cannot be used to enumerate accounts with
    registered passkeys. The authenticator offers its discoverable
    credentials; the user is resolved from the asserted credential at verify
    time.
    Rate limited: 10 requests per minute per IP.
    """
    options, challenge_id = await passkey_service.generate_authentication_challenge(
        redis=redis,
    )
    return PasskeyAuthenticationOptionsResponse(publicKey=options, challenge_id=challenge_id)


@router.post(
    "/login/verify",
    response_model=LoginTokenResponse | LoginMFAResponse,
    dependencies=[Depends(passkey_login_rate_limit)],
)
async def login_complete(
    request: PasskeyLoginVerifyRequest,
    response: Response,
    fastapi_request: Request,
    db: AsyncSession = Depends(async_get_db),
    redis: Redis = Depends(async_get_redis),
):
    """Complete passkey authentication (verify assertion).

    Returns JWT tokens upon successful authentication.
    Rate limited: 10 requests per minute per IP.
    """
    result = await passkey_service.verify_authentication(
        db=db,
        redis=redis,
        credential=request.credential,
        challenge_id=request.challenge_id,
        request=fastapi_request,
        response=response,
    )

    if result.get("mfa_required"):
        return LoginMFAResponse(**result)

    return LoginTokenResponse(**result)
