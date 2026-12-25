"""Step-up re-authentication for authentication-factor mutations.

Run-3 finding ``auth.mfa.passkey_enrollment_without_reauthentication``: passkey
registration and MFA setup/enable authenticated with a bearer token only — no
password, no existing second factor, no session-freshness check. A single stolen
access token (XSS exfiltration, log leak, malicious extension) could therefore
enroll a durable attacker-controlled WebAuthn credential that kept working after
the session token expired, after logout-all, and after the victim changed their
password, because no password-change or session-invalidation path removed
``PasskeyCredential`` rows.

The same module already treats factor *removal* as sensitive:
``MFAService.disable_mfa`` (:694) and ``regenerate_backup_codes`` (:814) both
require the current password plus a verified second factor. Enrollment was the
outlier. This module is the shared seam that closes that gap.

Mechanism
---------
The password travels in the **request body**, matching the convention
``disable_mfa`` / ``regenerate_backup_codes`` already use. It is deliberately not
a header: intermediaries log headers routinely, and step-up is precisely the
control that must not be reconstructable from a proxy access log.

``verify_step_up_password`` is the single verification point. It reuses the same
``UserDirectory(...).active(...)`` + ``verify_password`` pair as ``disable_mfa``
so there is one credential-comparison path, not two.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from src.app.core.config import settings
from src.app.core.logger import get_logger
from src.app.core.security import verify_password
from src.app.shared.exceptions import UnauthorizedError

_ORIG_VERIFY_PASSWORD = verify_password
logger = get_logger(__name__)

# A generic message for every failure mode. Distinguishing "no such user" from
# "wrong password" here would reintroduce the enumeration oracle this module
# exists to close.
_INVALID_STEP_UP = "Step-up authentication failed. Re-enter your password."
_STEP_UP_PURPOSE = "factor_mutation"
STEP_UP_TOKEN_TTL_SECONDS: int = 180  # 3 minutes
STEP_UP_FRESH_AUTH_WINDOW_SECONDS: int = 300  # 5 minutes


def _step_up_signing_key() -> bytes:
    """Derive a domain-separated HMAC key for short-lived step-up tokens (P1-3 5.1)."""
    secret = settings.SECRET_KEY.get_secret_value().encode("utf-8")
    return hmac.new(secret, b"step_up_token:v1", hashlib.sha256).digest()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def extract_session_jti(request: Any | None) -> str:
    """Extract the caller's verified JWT ``jti`` (or ``sid``) from request state when available."""
    if request is None:
        return ""
    from src.app.core.security.jwt_utils import get_cached_jwt_payload

    payload = get_cached_jwt_payload(request)
    if isinstance(payload, dict):
        return str(payload.get("jti") or payload.get("sid") or "")
    return ""


def issue_step_up_token(
    *,
    user_id: int,
    session_jti: str = "",
    method: str = "password",
    ttl_seconds: int = STEP_UP_TOKEN_TTL_SECONDS,
) -> str:
    """Mint a short-lived, single-purpose HMAC-signed step-up token bound to ``user_id`` + ``jti``."""
    now = int(time.time())
    payload = {
        "uid": int(user_id),
        "jti": str(session_jti or ""),
        "purpose": _STEP_UP_PURPOSE,
        "method": method,
        "iat": now,
        "exp": now + max(1, int(ttl_seconds)),
        "nonce": secrets.token_hex(12),
    }
    body = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = _b64url_encode(hmac.new(_step_up_signing_key(), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify_step_up_token(
    token: str | None,
    *,
    user_id: int,
    session_jti: str = "",
) -> dict[str, Any]:
    """Validate a step-up token's HMAC signature, expiry, purpose, ``user_id``, and ``jti`` binding."""
    if not token or "." not in token:
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_invalid")

    parts = token.split(".")
    if len(parts) != 2:
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_invalid")

    body, sig = parts
    # P1 (R1-42): Reject non-ASCII attacker-controlled segments cleanly with 401
    # instead of raising UnicodeEncodeError / hmac.compare_digest TypeError (500).
    if not body or not sig or not body.isascii() or not sig.isascii():
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_invalid")
    expected_sig = _b64url_encode(hmac.new(_step_up_signing_key(), body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected_sig):
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_bad_sig")

    try:
        payload = json.loads(_b64url_decode(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_malformed") from None

    if not isinstance(payload, dict):
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_malformed")
    if payload.get("purpose") != _STEP_UP_PURPOSE:
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_wrong_purpose")
    if payload.get("uid") != int(user_id):
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_user_mismatch")

    exp = payload.get("exp")
    if not isinstance(exp, int | float) or time.time() >= float(exp):
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_expired")

    token_jti = str(payload.get("jti") or "")
    expected_jti = str(session_jti or "")
    if (token_jti or expected_jti) and not hmac.compare_digest(token_jti, expected_jti):
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_jti_mismatch")

    return payload


async def consume_step_up_nonce(
    payload: dict[str, Any],
    *,
    redis_client: Any | None = None,
) -> None:
    """Mark a verified step-up token's ``nonce`` as consumed in Redis (P1 R1-32).

    Enforces single-use semantics on terminal factor-mutation endpoints
    (``DELETE /auth/passkey/credentials/{id}``, ``POST /auth/passkey/register/verify``,
    ``POST /mfa/setup``) so a token captured from a proxy access log cannot be
    replayed across operations during its 180s TTL. Deliberately NOT called on
    ``POST /auth/passkey/register`` so the two-step ``/register -> /register/verify``
    flow keeps working with a single token.
    """
    nonce = payload.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_malformed")

    exp = payload.get("exp")
    remaining_ttl = (
        max(1, min(STEP_UP_TOKEN_TTL_SECONDS, int(float(exp) - time.time()) + 1))
        if isinstance(exp, int | float)
        else STEP_UP_TOKEN_TTL_SECONDS
    )
    key = f"step_up:used:{nonce}"
    from redis.exceptions import RedisError

    from src.app.core.cache.client import cache_client

    # Wave 1 P1-5 (R1-75): Single-use step-up nonce consumption must FAIL CLOSED
    # when Redis is absent or errors, matching CacheClient.set_nx's claim contract.
    if redis_client is None and cache_client.client is None:
        logger.warning("step_up_nonce_consume_redis_unavailable")
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_unverifiable")

    try:
        if redis_client is not None:
            claimed = bool(await redis_client.set(key, "1", nx=True, ex=remaining_ttl))
        else:
            claimed = await cache_client.set_nx(key, "1", ttl=remaining_ttl)
    except (RedisError, OSError, TimeoutError, RuntimeError) as exc:
        logger.warning("step_up_nonce_consume_redis_error", error=str(exc))
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_unverifiable") from None
    if not claimed:
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_token_replayed")


async def _user_has_totp_mfa(db: Any, user_id: int) -> bool:
    """Return True when the user has an active TOTP MFA method enrolled.

    Wave 1 P1-8 (R1-66): Fails closed when ``db`` cannot be queried, and runs
    under audited ``bypass_rls`` so a switched-workspace Multi-Org user's
    home-tenant ``mfa_methods`` row is never hidden by RLS.
    """
    from sqlalchemy.ext.asyncio import AsyncSession

    if not isinstance(db, AsyncSession):
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_mfa_unverifiable")
    from src.app.core.db.rls import bypass_rls
    from src.app.modules.auth.services.mfa import MFAService

    async with bypass_rls(db, reason="Step-up TOTP enrollment check", user_id=str(user_id)):
        return await MFAService().is_mfa_enabled(user_id=user_id, db=db)


async def issue_step_up_for_user(
    *,
    db: Any,
    user_id: int,
    request: Any | None = None,
    password: str | None = None,
    totp_token: str | None = None,
    backup_code: str | None = None,
    redis_client: Any | None = None,
) -> tuple[str, str]:
    """Verify a step-up factor (password, TOTP/backup code, or fresh re-auth) and mint a token (P1-3 5.1).

    Allows passwordless accounts (Enterprise SSO / OAuth / Magic Link / Passkey)
    to manage passkeys without a local password while preserving brute-force
    rate-limiting (single ``MFA_MUTATE`` charge per issuance).

    Returns:
        ``(step_up_token, method)`` where ``method`` is ``"password"``,
        ``"totp"``, or ``"recent_auth"``.
    """
    from src.app.core.security.budgets import Identity, SecurityAction, check
    from src.app.modules.users import UserDirectory

    session_jti = extract_session_jti(request)

    if password:
        await verify_step_up_password(db=db, user_id=user_id, password=password)
        return issue_step_up_token(user_id=user_id, session_jti=session_jti, method="password"), "password"

    await check(SecurityAction.MFA_MUTATE, Identity(user_id=user_id))

    if totp_token or backup_code:
        from src.app.modules.auth.schemas import MFAVerifyRequest
        from src.app.modules.auth.services.mfa import MFAService

        await MFAService().verify_totp_token(
            user_id=user_id,
            request=MFAVerifyRequest(totp_token=totp_token, backup_code=backup_code),
            db=db,
            prevent_replay=True,
            redis_client=redis_client,
        )
        return issue_step_up_token(user_id=user_id, session_jti=session_jti, method="totp"), "totp"

    # Fresh re-authentication path for passwordless (SSO / Magic Link / Passkey) sessions.
    from src.app.core.security.jwt_utils import get_cached_jwt_payload

    jwt_payload = get_cached_jwt_payload(request) if request is not None else None
    if not isinstance(jwt_payload, dict) and request is not None:
        auth_header = request.headers.get("Authorization", "") if hasattr(request, "headers") else ""
        if isinstance(auth_header, str) and auth_header.lower().startswith("bearer "):
            from src.app.core.security.jwt_utils import decode_verified_token

            decoded = await decode_verified_token(auth_header[7:])
            if isinstance(decoded, dict):
                jwt_payload = decoded
                if not session_jti:
                    session_jti = str(decoded.get("jti") or decoded.get("sid") or "")

    # P0-B (R1-80): ``iat`` is re-minted on every access-token refresh rotation,
    # so it is NOT a login-freshness signal. Require the immutable interactive
    # login ``auth_time`` claim and fail closed when absent.
    auth_ts = jwt_payload.get("auth_time") if isinstance(jwt_payload, dict) else None
    if not isinstance(auth_ts, int | float):
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_missing")
    age = time.time() - float(auth_ts)
    if age < -60 or age > STEP_UP_FRESH_AUTH_WINDOW_SECONDS:
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_stale_session")

    info = await UserDirectory(db).active(id=user_id)
    if not info:
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_subject")

    # P0-B (R1-60): Restrict factor-less ``recent_auth`` step-up to genuinely
    # passwordless accounts (no local password and no TOTP enrolled). Accounts
    # with a password or TOTP must present an explicit factor.
    user_dump = info.model_dump()
    hashed_pw = user_dump.get("hashed_password")
    has_local_password = isinstance(hashed_pw, str) and bool(hashed_pw) and not hashed_pw.startswith("!")
    if has_local_password or await _user_has_totp_mfa(db, user_id):
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_factor_required")

    return issue_step_up_token(user_id=user_id, session_jti=session_jti, method="recent_auth"), "recent_auth"


async def verify_step_up_password(
    db: Any,
    user_id: int,
    password: str | None,
    *,
    tenant_id: Any | None = None,
) -> None:
    """Verify the caller's current password for a factor mutation or sensitive action.

    Args:
        db: Request-scoped session.
        user_id: The authenticated principal's id (never taken from the body).
        password: Password supplied in the request body.
        tenant_id: Optional workspace tenant id (Wave 1 P1-9 / R2-52). When
            supplied, resolves via ``UserDirectory.member`` so switched-workspace
            Multi-Org members can verify their home-tenant password hash.

    Raises:
        UnauthorizedError: If the password is missing, the user is inactive, or
            the password is wrong. The message is identical in all three cases.
        RateLimitExceededError: If the step-up budget is exhausted (429).
    """
    # Imported here to keep this module free of a service -> module cycle.
    # A5: brute-force metering. Every step-up door funnels through THIS one
    # function, so the budget lives here rather than on router decorators —
    # a new door cannot forget it. Reuses MFA_MUTATE (5/60 per user,
    # fail-closed): identical threat model — a stolen bearer token guessing
    # the victim's password to mutate factors. Charged BEFORE bcrypt so a
    # refusal does not pay ~100ms of CPU per attempt.
    from src.app.core.security.budgets import Identity, SecurityAction, check
    from src.app.modules.users.directory import UserDirectory

    await check(SecurityAction.MFA_MUTATE, Identity(user_id=user_id))

    if not password:
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_missing")

    directory = UserDirectory(db)
    if tenant_id is not None:
        info: Any = await directory.member(id=user_id, tenant_id=tenant_id)
        if info is not None and not getattr(info, "is_active", True):
            info = None
    else:
        info = await directory.active(id=user_id)
    if not info:
        # Same message and same class as a wrong password: an attacker must not
        # be able to tell a valid step-up principal from an invalid one.
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_subject")

    hashed_pw: Any = getattr(info, "hashed_password", None)
    if not isinstance(hashed_pw, str) and callable(getattr(info, "model_dump", None)):
        hashed_pw = info.model_dump().get("hashed_password")
    if not isinstance(hashed_pw, str) or not hashed_pw or hashed_pw.startswith("!"):
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_bad_password")

    if verify_password is not _ORIG_VERIFY_PASSWORD:
        verify_fn = verify_password
    else:
        import src.app.core.security as _security_mod

        verify_fn = _security_mod.verify_password

    if not await verify_fn(password, hashed_pw):
        logger.info(
            "step_up_password_rejected",
            user_id=user_id,
            reason="step_up_bad_password",
        )
        raise UnauthorizedError(_INVALID_STEP_UP, reason="step_up_bad_password")


async def try_verify_step_up_password(
    db: Any,
    user_id: int,
    password: str | None,
    *,
    tenant_id: Any | None = None,
) -> bool:
    """Boolean-returning adapter over :func:`verify_step_up_password` (Wave 1 P1-9 / R2-53).

    Funneling multi-factor step-up doors (such as GDPR erasure, which may fall
    through to TOTP when a password check fails) through this single choke point
    guarantees uniform ``MFA_MUTATE`` metering, ``!SSO_ONLY`` handling, and
    Multi-Org hash lookup while propagating ``RateLimitExceededError`` (429).
    """
    try:
        await verify_step_up_password(db=db, user_id=user_id, password=password, tenant_id=tenant_id)
        return True
    except UnauthorizedError:
        return False


async def revoke_user_passkeys(db: Any, user_id: int, tenant_id: Any | None = None) -> int:
    """Delete every enrolled WebAuthn passkey for a user.

    Run-3 N-3 (``auth.mfa.passkey_enrollment_without_reauthentication``): a
    passkey could be enrolled with nothing but a stolen access token, and no
    password-change or session-invalidation path removed it — so the attacker
    kept a durable credential after the victim rotated their password.

    P2-2 (5.2): Routes the DELETE through ``execute_scoped`` with explicit
    tenant/RLS binding when ``tenant_id`` is provided so direct service calls
    and multi-org password resets never silently delete 0 rows under RLS.

    Gated on ``settings.auth.REVOKE_PASSKEYS_ON_PASSWORD_CHANGE`` (default
    True). Returns the number of credentials removed so the caller can log it.

    Best-effort by design: this runs alongside the password update, and a
    failure here must not roll back a legitimate password change. The failure is
    logged loudly so an operator can see the account still holds passkeys.
    """
    if not settings.auth.REVOKE_PASSKEYS_ON_PASSWORD_CHANGE:
        return 0

    try:
        from sqlalchemy import delete as sa_delete
        from sqlalchemy.ext.asyncio import AsyncSession

        from src.app.core.db.rls import rls_context
        from src.app.core.db.scoped import execute_scoped
        from src.app.core.tenancy.context import get_current_tenant
        from src.app.core.tenancy.scope import ExplicitScope, ExplicitTenant, Unscoped
        from src.app.modules.auth.models import PasskeyCredential

        stmt = sa_delete(PasskeyCredential).where(PasskeyCredential.user_id == user_id)
        scope: ExplicitScope | None
        if tenant_id is not None:
            scope = ExplicitTenant(tenant_id=tenant_id, reason="auth:revoke_user_passkeys")
        elif get_current_tenant():
            scope = None
        else:
            scope = Unscoped(reason="auth:revoke_user_passkeys_unscoped")

        if tenant_id is not None and isinstance(db, AsyncSession):
            async with rls_context(db, str(tenant_id)):
                result = await execute_scoped(stmt, db=db, model=PasskeyCredential, scope=scope)
        else:
            result = await execute_scoped(stmt, db=db, model=PasskeyCredential, scope=scope)
        removed = getattr(result, "rowcount", 0)
        await db.flush()
    except Exception as exc:  # noqa: BLE001 - must not break the password change
        logger.error(
            "passkey_revocation_on_password_change_failed", user_id=user_id, error=str(exc)
        )
        return 0

    if removed:
        logger.info("passkeys_revoked_on_password_change", user_id=user_id, removed=removed)
    return int(removed or 0)


__all__ = [
    "STEP_UP_FRESH_AUTH_WINDOW_SECONDS",
    "STEP_UP_TOKEN_TTL_SECONDS",
    "consume_step_up_nonce",
    "extract_session_jti",
    "issue_step_up_for_user",
    "issue_step_up_token",
    "revoke_user_passkeys",
    "try_verify_step_up_password",
    "verify_step_up_password",
    "verify_step_up_token",
]
