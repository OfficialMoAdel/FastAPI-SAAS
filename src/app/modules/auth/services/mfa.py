"""MFA service layer - handles TOTP and backup code authentication.

Provides business logic for multi-factor authentication including:
- TOTP secret generation and verification
- Backup code generation and verification
- MFA enable/disable workflows
"""

import asyncio
import base64
import secrets
from datetime import UTC, datetime
from typing import Any

import pyotp
from cryptography.fernet import Fernet, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from fastapi import Request, Response
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.app.core.config import settings
from src.app.core.redis_provider import get_redis
from src.app.core.security import get_mfa_pending_token_manager
from src.app.core.security.budgets import Identity, SecurityAction, check
from src.app.core.security.encryption import register_encryption_reset_hook as _register_enc_reset
from src.app.core.utils.ip_utils import get_client_ip
from src.app.modules.audit_logs import AuditGuarantee, audit
from src.app.modules.auth.crud import crud_mfa_methods
from src.app.modules.auth.models import MFAMethod
from src.app.modules.auth.schemas import (
    LoginMFAResponse,
    MFACompleteLoginRequest,
    MFAEnableRequest,
    MFAVerifyRequest,
)
from src.app.modules.auth.services.tokens import IssuedSession, TokenIssuer
from src.app.shared.exceptions import (
    ModelNotFoundError,
    ServiceUnavailableError,
    UnauthorizedError,
    ValidationError,
)

logger = get_logger(__name__)

# Constants for MFA configuration - MUST be defined before class usage
# FIXED: Use settings with defaults for MFA lockout configuration
MFA_MAX_ATTEMPTS: int = 5  # phantom knob: no Settings field; hardcoded by design
MFA_LOCKOUT_DURATION_SECONDS: int = 300  # phantom knob: no Settings field
TOTP_INTERVAL = 30  # 30 seconds
TOTP_DIGITS = 6
TOTP_SKEW = 1  # Allow 1 interval before/after
# P1-6: used-code markers must outlive a code's full validity window
# ((2*SKEW+1) intervals) plus one interval of clock-drift margin — otherwise
# a code verified early can be replayed after the marker expires (ex=30 left
# a ~60s replay window on /complete-login).
TOTP_REPLAY_MARKER_TTL = (2 * TOTP_SKEW + 2) * TOTP_INTERVAL  # 120 seconds
BACKUP_CODE_COUNT = 10
BACKUP_CODE_LENGTH = 10  # Characters after 'BC-' prefix
BACKUP_CODE_PREFIX = "BC-"
# P1 (mchw): lifetime of the pending-token verification claim. Bounds how
# long a crashed/aborted holder can block the other attempts on the same
# challenge. Deliberately shorter than the challenge itself: if a holder dies
# mid-verify the claim lapses and the user's own retry works again.
MFA_VERIFY_CLAIM_TTL_SECONDS = 30

# Audit log action names
MFA_ACTION_SETUP = "mfa.setup"
MFA_ACTION_ENABLE = "mfa.enable"
MFA_ACTION_DISABLE = "mfa.disable"
MFA_ACTION_VERIFY_SUCCESS = "mfa.verify.success"
MFA_ACTION_VERIFY_FAILED = "mfa.verify.failed"
MFA_ACTION_BACKUP_CODE_USED = "mfa.backup_code.used"
MFA_ACTION_BACKUP_CODES_REGENERATED = "mfa.backup_codes.regenerated"


def _render_totp_qr_data_uri_sync(provisioning_uri: str) -> str:
    """Blocking half of the TOTP QR render — CPU-bound, must not run inline.

    `qrcode.make` + PIL PNG encoding is pure CPU work with no I/O; on the
    event loop it stalls every other request for the duration of the
    encode. Callers reach this only through ``_totp_qr_data_uri``.
    """
    import io

    try:
        import qrcode
    except ImportError:
        from src.app.core.logger import get_logger

        get_logger(__name__).error("qrcode package missing; returning empty QR placeholder")
        return ""

    img = qrcode.make(provisioning_uri)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


async def _totp_qr_data_uri(provisioning_uri: str) -> str:
    """Render a TOTP provisioning URI as a base64 PNG data URI (S-M5).

    The QR PNG lets authenticator apps onboard by scanning; callers that
    prefer the raw ``otpauth://`` URI (manual entry) use ``otpauth_url``.
    Falls back to "" (the pre-S-M5 placeholder contract) if qrcode isn't
    installed — MFA setup must never 500 on a missing image library.

    PNG rasterisation is synchronous CPU work, so it is dispatched to a
    worker thread via ``asyncio.to_thread`` and the event loop stays
    responsive while the image is encoded.

    The rendered image is deliberately NOT cached: the payload embeds the
    freshly minted TOTP secret, and an in-process cache keyed by URI would
    keep that secret alive in memory beyond the request that created it.
    Render once per setup call and let the response body own the bytes.
    """
    return await asyncio.to_thread(_render_totp_qr_data_uri_sync, provisioning_uri)


class MFAService:
    """Service for multi-factor authentication operations."""

    async def challenge_if_required(
        self,
        user: dict[str, Any],
        db: AsyncSession,
        *,
        redis: Redis | None,
        ip_address: str | None = None,
    ) -> LoginMFAResponse | None:
        if not await self.is_mfa_enabled(user["id"], db):
            return None
        challenge = await TokenIssuer.issue_mfa_pending(user, redis=redis, ip_address=ip_address)
        return LoginMFAResponse(**challenge)

    async def complete_login(
        self,
        request: MFACompleteLoginRequest,
        db: AsyncSession,
        *,
        fastapi_request: Request,
        response: Response,
    ) -> IssuedSession:
        await check(SecurityAction.MFA_VERIFY_PENDING, Identity(token=request.mfa_token))

        client = get_redis()
        if not client:
            raise UnauthorizedError("Authentication service unavailable")
        client_ip = get_client_ip(fastapi_request)
        token_store = get_mfa_pending_token_manager(client)
        token_data = await token_store.peek(request.mfa_token)
        if not token_data or token_data.get("scope") != "mfa_pending":
            raise UnauthorizedError("Invalid or expired MFA pending token")

        remaining_ttl = await token_store.remaining_ttl(request.mfa_token)
        # P3: Redis TTL reports -2 (key missing) / -1 (no expiry). Both mean
        # the pending token has no trustworthy age — fail closed before any
        # IP/TOTP work instead of deriving a bogus token_age below.
        if remaining_ttl < 0:
            raise UnauthorizedError("Invalid or expired MFA pending token")
        stored_ip = token_data.get("ip_address")
        if stored_ip and stored_ip != client_ip:
            logger.warning(
                "MFA IP mismatch", stored_ip=stored_ip, client_ip=client_ip, user_id=token_data.get("user_id")
            )
            if settings.auth.MFA_ENFORCE_IP_BINDING:
                grace = settings.auth.MFA_IP_BINDING_GRACE_SECONDS
                token_age = settings.auth.MFA_PENDING_EXPIRY_SECONDS - remaining_ttl
                within_grace = grace > 0 and 0 <= token_age <= grace
                if not within_grace:
                    raise UnauthorizedError(
                        "MFA verification rejected: IP address changed since login. Please try again."
                    )

        user_id = token_data.get("user_id")
        username = token_data.get("username")
        if not user_id or not username:
            raise UnauthorizedError("Invalid MFA pending token")

        # Charge the per-account backstop: 15/min, deliberately 3x the
        # 5-attempt mfa_attempts lockout so the durable lockout stays the
        # first observable control and this meter only backstops distributed
        # spraying across rotating pending tokens. The budget name comes from
        # the seam's leg, so there is no longer a settings sniff deciding which
        # meter to charge.
        await check(SecurityAction.MFA_VERIFY_ACCOUNT, Identity(user_id=user_id))

        # P1 (mchw): arbitration must happen BEFORE the factor verify, because
        # a backup-code verify mutates and commits. Claiming here means a losing
        # racer is refused without having touched the victim's codes. The claim
        # is released again on a failed verify, so one typo costs the user their
        # code attempt and not their whole pending challenge.
        claim_nonce = secrets.token_hex(16)
        claimed = await token_store.claim(request.mfa_token, MFA_VERIFY_CLAIM_TTL_SECONDS, claim_nonce)
        if not claimed:
            raise UnauthorizedError("Invalid MFA code")

        try:
            verify_result = await self.verify_totp_token(
                user_id=user_id,
                request=MFAVerifyRequest(totp_token=request.totp_token, backup_code=request.backup_code),
                db=db,
                prevent_replay=True,
                redis_client=client,
            )
        except BaseException:  # noqa: BLE001 - a cancelled verify must release the claim before propagating
            # verify_totp_token signals a rejected factor by RAISING (and by
            # returning {"valid": False} on the rarer path), so the release has
            # to cover both or a single typo would hold the claim until its TTL
            # and lock the user out of their own retry for 30s.
            await token_store.release_claim(request.mfa_token, claim_nonce)
            raise
        if not verify_result.get("valid"):
            # Wrong code: hand the challenge back so the user can retry. The
            # release is compare-and-delete, so it can never free a claim that
            # has since lapsed and been re-taken by a different request.
            await token_store.release_claim(request.mfa_token, claim_nonce)
            raise UnauthorizedError("Invalid MFA code")

        consumed = await token_store.consume(request.mfa_token)
        if consumed is None:
            raise UnauthorizedError("Invalid or expired MFA pending token")

        # P1: authoritative lookup by the immutable user_id stored at
        # challenge time — never by the mutable username, which can be
        # changed/renamed between challenge and completion. The stored
        # username is then asserted to match as a tamper check.
        from src.app.modules.users import UserDirectory

        member = await UserDirectory(db).member(id=user_id)
        user = member.model_dump() if member else None
        if not user or user.get("is_deleted") or not user.get("is_active", False):
            raise UnauthorizedError("User account is no longer active")
        if str(user.get("username") or "") != str(username):
            logger.warning("mfa_pending_username_mismatch", user_id=user_id)
            raise UnauthorizedError("Invalid MFA pending token")

        # verify=False: skips re-parsing/re-verifying the just-minted access
        # token inside register_login_session (TokenIssuer already threads the
        # pre-minted sid straight into session registration, so no token parse
        # happens either way). Safe here because the token was minted seconds
        # ago by this issuance and the user row above was freshly loaded with
        # its current token_version. Prefer verify=True if issuance ever stops
        # threading a known sid or the token crosses a trust boundary.
        return await TokenIssuer.issue_session(
            user,
            channel="mfa",
            request=fastapi_request,
            response=response,
            subject=user["username"],
            verify=False,
        )

    async def generate_totp_secret(self, user_id: int, db: AsyncSession) -> dict[str, str]:
        """Generate a new TOTP secret for user setup.

        Args:
            user_id: The user's ID.
            db: Database session.

        Returns:
            Dict with setup_token and otpauth_url (for QR code).
        """
        import uuid

        # Generate secure random secret
        secret = pyotp.random_base32()

        # Create provisioning URI for QR code
        totp = pyotp.TOTP(secret, interval=TOTP_INTERVAL, digits=TOTP_DIGITS)
        provisioning_uri = totp.provisioning_uri(
            name=f"user_{user_id}@{settings.app.APP_NAME}",
            issuer_name=settings.app.APP_NAME,
        )

        logger.info("mfa_setup_initiated", user_id=user_id)

        # Audit log: MFA setup initiated
        try:
            from src.app.modules.users import UserDirectory

            member = await UserDirectory(db).member(id=user_id)
            tenant_id = member.tenant_id if member else None
        except Exception as exc:
            logger.warning("mfa_audit_attribution_lookup_failed", error_type=type(exc).__name__)
        else:
            await audit(
                action=MFA_ACTION_SETUP,
                entity_type="mfa",
                entity_id=None,
                tenant_id=tenant_id,
                user_id=user_id,
                details={"method": "totp", "status": "initiated"},
                guarantee=AuditGuarantee.BEST_EFFORT,
            )
        # Store secret temporarily in redis (Expires in 10 minutes)
        setup_token = str(uuid.uuid4())
        client = get_redis()
        if client is not None:
            try:
                await client.setex(f"mfa_setup:{setup_token}", 600, f"{user_id}:{secret}")
            except Exception as e:
                logger.error("mfa_setup_redis_failed", error=str(e))
                raise ServiceUnavailableError("MFA setup is currently unavailable.")
        else:
            raise ServiceUnavailableError("MFA setup is currently unavailable.")

        # S-M5: render the provisioning URI as a real scannable QR PNG
        # (qrcode[pil] is a first-class dependency — pyproject line 56).
        # Returned as a data URI so any client can inline it; consumers
        # that only need the raw otpauth:// URI keep using otpauth_url.
        # Rendering is CPU-bound PNG encoding, so it is awaited from a
        # worker thread rather than executed inline on the event loop.
        return {
            "setup_token": setup_token,
            "otpauth_url": provisioning_uri,
            "qr_code_base64": await _totp_qr_data_uri(provisioning_uri),
        }

    async def enable_mfa(
        self,
        user_id: int,
        request: MFAEnableRequest,
        db: AsyncSession,
    ) -> dict[str, Any]:
        """Enable MFA for a user after verification.

        Args:
            user_id: The user's ID.
            request: Enable request with setup_token and totp_token.
            db: Database session.

        Returns:
            Dict with backup codes and status.

        Raises:
            ValidationError: If token is invalid or MFA already enabled.
        """
        # Check if MFA is already enabled
        existing = await crud_mfa_methods.get(db=db, user_id=user_id, type="totp")
        if existing:
            raise ValidationError("MFA is already enabled for this user")

        # Retrieve secret from Redis using setup_token
        mfa_setup_key = f"mfa_setup:{request.setup_token}"
        client = get_redis()
        totp_secret_bytes = await client.get(mfa_setup_key) if client else None

        if not totp_secret_bytes:
            raise ValidationError("Setup token expired or invalid. Please restart MFA setup.")

        raw_val = totp_secret_bytes.decode("utf-8") if isinstance(totp_secret_bytes, bytes) else str(totp_secret_bytes)
        # P2-2 (14.4): Require explicit "<user_id>:<secret>" binding — never fall
        # through without an ownership check on legacy/malformed setup tokens.
        if ":" not in raw_val:
            raise ValidationError("Setup token is invalid or missing user binding. Please restart MFA setup.")
        bound_uid_str, totp_secret = raw_val.split(":", 1)
        if bound_uid_str != str(user_id) or not totp_secret:
            raise ValidationError("Setup token does not belong to the current user")
        # P1 FIX (code-review): enable seam performs the same 6-digit TOTP
        # check as verify but had no lockout — brute-forceable over the
        # 10-min setup-token lifetime. Enforce the service-level lockout.
        await self._check_mfa_lockout(user_id)
        # Verify the provided TOTP token
        totp = pyotp.TOTP(totp_secret, interval=TOTP_INTERVAL, digits=TOTP_DIGITS)
        if not totp.verify(request.totp_token, valid_window=TOTP_SKEW):
            raise ValidationError("Invalid TOTP token. Please try again.")

        # P2-2 (14.4): Reset MFA lockout counter after successful TOTP verification.
        await self._reset_mfa_lockout(user_id)

        # Clean up the setup token
        if client is not None:
            await client.delete(mfa_setup_key)

        # Generate backup codes
        backup_codes = await self._generate_backup_codes()

        # Encrypt secret before storing
        encrypted_secret = await self._encrypt_secret(totp_secret)

        # Hash backup codes for storage concurrently
        backup_codes_hashed = await asyncio.gather(*[self._hash_backup_code(code, user_id) for code in backup_codes])

        # Create MFA method record, stamped with the owner's tenant so the
        # row stays visible to (and isolated under) the account's RLS
        # context. Resolve fail-closed: member is tenant-scoped, so a None
        # here means cross-tenant or unknown — never stamp blind.
        from src.app.modules.users import UserDirectory

        owner = await UserDirectory(db).member(id=user_id)
        owner_tenant = owner.tenant_id if owner else None
        if owner_tenant is None:
            raise ValidationError("Cannot enable MFA: account has no tenant assignment.")
        mfa_method = MFAMethod(
            user_id=user_id,
            tenant_id=owner_tenant,
            secret=encrypted_secret,
        )
        mfa_method.backup_codes = backup_codes_hashed

        # P0-C (42.1): Stage auth.mfa.enabled webhook event atomically via outbox
        # before adding mfa_method (same transaction, committed below).
        from src.app.core.events import EventPriority, enqueue_outbox_event

        await enqueue_outbox_event(
            db,
            event_name="auth.mfa.enabled",
            payload={
                "user_id": user_id,
                "tenant_id": str(owner_tenant),
                "method": "totp",
            },
            tenant_id=owner_tenant,
            priority=EventPriority.NORMAL,
        )
        db.add(mfa_method)
        try:
            await db.commit()
            await db.refresh(mfa_method)
        except IntegrityError as exc:
            await db.rollback()
            raise ValidationError("MFA is already enabled for this user") from exc
        logger.info("mfa_enabled", user_id=user_id, method="totp")

        # Audit log: MFA enabled
        try:
            from src.app.modules.users import UserDirectory

            member = await UserDirectory(db).member(id=user_id)
            tenant_id = member.tenant_id if member else None
        except Exception as exc:
            logger.warning("mfa_audit_attribution_lookup_failed", error_type=type(exc).__name__)
        else:
            await audit(
                action=MFA_ACTION_ENABLE,
                entity_type="mfa",
                entity_id=mfa_method.id,
                tenant_id=tenant_id,
                user_id=user_id,
                details={"method": "totp", "backup_codes_count": len(backup_codes)},
                guarantee=AuditGuarantee.BEST_EFFORT,
            )
        return {
            "message": "MFA enabled successfully",
            "backup_codes": backup_codes,
            "backup_codes_remaining": len(backup_codes),
        }

    async def _check_mfa_lockout(self, user_id: int) -> None:
        """Check and increment MFA lockout counter.

        Uses atomic Lua script to check if user is already locked out,
        and if not, increments the attempt counter.

        Raises:
            UnauthorizedError: If user is locked out.
        """
        client = get_redis()
        if client is None:
            # SECURITY FIX: Fail closed during infrastructure disruptions
            # P1-3 FIX: read MFA_LOCKOUT_FAIL_CLOSED (its intended knob) instead
            # of AUDIT_LOG_FAILURE_MODE — a logging-availability toggle must not
            # silently weaken TOTP brute-force protection.
            from src.app.core.config import settings

            if settings.auth.MFA_LOCKOUT_FAIL_CLOSED:
                logger.error("mfa_lockout_redis_unavailable_fail_closed", user_id=user_id)
                raise UnauthorizedError("Authentication temporarily unavailable. Please try again later.")
            logger.warning("mfa_lockout_redis_unavailable_fail_open", user_id=user_id)
            return

        mfa_attempts_key = f"mfa_attempts:{user_id}"
        try:
            from src.app.core.utils.lua_manager import get_lua_manager

            raw_result = await get_lua_manager().execute(
                client,
                "mfa_lockout_check",
                keys=[mfa_attempts_key],
                args=[str(MFA_MAX_ATTEMPTS), str(MFA_LOCKOUT_DURATION_SECONDS)],
            )
            # Handle potential bytes return from Redis
            result = int(raw_result) if raw_result is not None else 0
        except Exception as e:
            from src.app.core.config import settings

            # P1-3 FIX: read MFA_LOCKOUT_FAIL_CLOSED (its intended knob) instead
            # of AUDIT_LOG_FAILURE_MODE — see the Redis-unavailable branch above.
            if not settings.auth.MFA_LOCKOUT_FAIL_CLOSED:
                logger.error("MFA lockout check failed", user_id=user_id, error=str(e))
                return  # Fail open
            logger.error("MFA lockout check failed - failing closed", user_id=user_id, error=str(e))
            raise UnauthorizedError("Authentication temporarily unavailable.")

        if result == -1:
            logger.warning("mfa_lockout_enforced", user_id=user_id)
            raise UnauthorizedError("MFA locked. Too many failed attempts. Try again later.")

    async def _reset_mfa_lockout(self, user_id: int) -> None:
        """Reset MFA lockout counter after successful verification."""
        client = get_redis()
        if client is not None:
            try:
                await client.delete(f"mfa_attempts:{user_id}")
            except Exception as e:
                logger.debug("Failed to reset MFA lockout counter", user_id=user_id, error=str(e))

    async def verify_totp_token(
        self,
        user_id: int,
        request: MFAVerifyRequest,
        db: AsyncSession,
        *,
        # P1 NOTE (code-review): cross-endpoint TOTP reuse within the ~90s
        # validity window is a known residual risk (auth-review P1). Default
        # stays False to preserve the established UX/tests where one code
        # authorizes enable→backup-codes→disable in quick succession.
        # Login (complete-login) passes prevent_replay=True. Tightening the
        # sensitive mutations to always require a FRESH code needs a UX
        # decision + test updates — tracked as follow-up, not forced here.
        prevent_replay: bool = False,
        redis_client: Redis | None = None,
    ) -> dict[str, Any]:
        """Verify a TOTP token for a user.

        Args:
            user_id: The user's ID.
            request: Verify request with totp_token or backup_code.
            db: Database session.

        Returns:
            Dict with verification status.

        Raises:
            UnauthorizedError: If token is invalid or MFA not enabled.
        """
        # Get user's MFA method (FastCRUD returns dict)
        mfa_method_dict: dict[str, Any] | None = await crud_mfa_methods.get(db=db, user_id=user_id, type="totp")
        if not mfa_method_dict:
            raise UnauthorizedError("MFA is not enabled for this user")

        # SECURITY FIX: Check and increment MFA lockout AFTER confirming MFA is enabled
        # to prevent DoS against non-MFA users
        await self._check_mfa_lockout(user_id)

        # Check backup code first if provided
        if request.backup_code:
            backup_result = await self._verify_backup_code(user_id, request.backup_code, db)
            if backup_result["valid"]:
                # Lockout is reset inside _verify_backup_code on success
                return backup_result

        # Verify TOTP token if provided
        if request.totp_token:
            # Decrypt secret
            secret = await self._decrypt_secret(mfa_method_dict["secret"])

            # Verify TOTP token
            totp = pyotp.TOTP(secret, interval=TOTP_INTERVAL, digits=TOTP_DIGITS)
            if totp.verify(request.totp_token, valid_window=TOTP_SKEW):
                # Single-use replay protection for login authentication (A2-04)
                if prevent_replay:
                    client = redis_client if redis_client is not None else get_redis()
                    if client is None:
                        raise ServiceUnavailableError("MFA replay protection is currently unavailable.")
                    used_key = f"mfa_used:{user_id}:{request.totp_token}"
                    # P1-6: marker TTL covers the code's full validity window.
                    is_fresh = await client.set(used_key, "1", nx=True, ex=TOTP_REPLAY_MARKER_TTL)
                    if not is_fresh:
                        raise ValidationError("TOTP token has already been used. Please wait for a new code.")

                # Update last_used_at - fetch model instance. H1: the
                # unscoped PK read is ownership-guarded — a cross-user id
                # resolves to a soft-404, never a foreign row.
                mfa_method = await db.get(MFAMethod, mfa_method_dict["id"])
                if mfa_method and mfa_method.user_id != user_id:
                    raise ModelNotFoundError("MFAMethod", mfa_method_dict["id"])
                if mfa_method:
                    # BUG FIX: Use UTC-aware datetime
                    mfa_method.last_used_at = datetime.now(UTC)
                    await db.commit()

                # Clear lockout counter on successful verification
                await self._reset_mfa_lockout(user_id)

                # Audit log: MFA verification success
                try:
                    from src.app.modules.users import UserDirectory

                    member = await UserDirectory(db).member(id=user_id)
                    tenant_id = member.tenant_id if member else None
                except Exception as exc:
                    logger.warning("mfa_audit_attribution_lookup_failed", error_type=type(exc).__name__)
                else:
                    await audit(
                        action=MFA_ACTION_VERIFY_SUCCESS,
                        entity_type="mfa",
                        entity_id=mfa_method_dict["id"],
                        tenant_id=tenant_id,
                        user_id=user_id,
                        details={"method": "totp"},
                        guarantee=AuditGuarantee.BEST_EFFORT,
                    )
                return {
                    "valid": True,
                    "message": "Verification successful",
                    "backup_codes_remaining": None,
                }

        # Audit log: MFA verification failed
        try:
            from src.app.modules.users import UserDirectory

            member = await UserDirectory(db).member(id=user_id)
            tenant_id = member.tenant_id if member else None
        except Exception as exc:
            logger.warning("mfa_audit_attribution_lookup_failed", error_type=type(exc).__name__)
        else:
            await audit(
                action=MFA_ACTION_VERIFY_FAILED,
                entity_type="mfa",
                entity_id=mfa_method_dict["id"],
                tenant_id=tenant_id,
                user_id=user_id,
                details={"method": "totp" if request.totp_token else "backup_code"},
                guarantee=AuditGuarantee.BEST_EFFORT,
            )
        raise UnauthorizedError("Invalid MFA token")

    async def _verify_backup_code(
        self,
        user_id: int,
        code: str,
        db: AsyncSession,
    ) -> dict[str, Any]:
        """Internal method to verify backup code.

        Args:
            user_id: The user's ID.
            code: The backup code to verify.
            db: Database session.

        Returns:
            Dict with verification status.
        """
        from src.app.core.security import verify_password

        # Normalize code format
        normalized_code = code.upper().replace("-", "")

        # Strip the "BC" prefix if present. We check len > 10 to ensure we don't
        # falsely strip a generated 10-char hex code that legitimately starts with "BC".
        if normalized_code.startswith("BC") and len(normalized_code) > 10:
            normalized_code = normalized_code[2:]

        # SECURITY FIX: Use row-level locking to prevent race conditions (double spending)
        # Fetch MFA method with FOR UPDATE to lock the row during verification
        stmt = select(MFAMethod).where(MFAMethod.user_id == user_id, MFAMethod.type == "totp").with_for_update()
        result = await db.execute(stmt)
        mfa_method = result.scalar_one_or_none()

        if not mfa_method or not mfa_method.backup_codes:
            return {"valid": False, "message": "Invalid code", "backup_codes_remaining": None}

        # Reconstruct full code with prefix for verification. Two layouts:
        # 20-hex (80-bit, S3/SEC-10) as four 5-char groups, and the legacy
        # 10-hex (40-bit) 5-5 pair still stored on not-yet-regenerated
        # accounts (legacy fallbacks below keep those verifiable).
        if len(normalized_code) > 10:
            formatted_code = (
                f"{BACKUP_CODE_PREFIX}{normalized_code[:5]}-{normalized_code[5:10]}"
                f"-{normalized_code[10:15]}-{normalized_code[15:20]}"
            )
        else:
            formatted_code = f"{BACKUP_CODE_PREFIX}{normalized_code[:5]}-{normalized_code[5:]}"

        matched_hash = None

        # We now use fast SHA256 hashing to prevent bcrypt DoS when iterating 10 codes
        hashed_input = await self._hash_backup_code(formatted_code, user_id)

        # P0.4: Key-rotation fallback — also compute the HMAC under
        # ENCRYPTION_KEY_OLD when configured so existing backup codes keep
        # working across zero-downtime ENCRYPTION_KEY rotations.
        rotated_old_hashed_input: str | None = None
        old_enc_key = settings.crypt.ENCRYPTION_KEY_OLD
        if old_enc_key is not None:
            old_enc_val = old_enc_key.get_secret_value()
            if old_enc_val:
                rotated_old_hashed_input = self._hash_backup_code_with_key(
                    formatted_code, user_id, old_enc_val
                )

        # Pre-compute old SHA256 hash for legacy fallback
        import hashlib

        old_salt = settings.SECRET_KEY.get_secret_value().encode()
        old_hashed_input = hashlib.sha256(old_salt + formatted_code.encode()).hexdigest()

        import hmac as hmac_mod

        for stored_hash in mfa_method.backup_codes:
            # Fallback for old bcrypt hashes dynamically
            if stored_hash.startswith("$2b$"):
                if await verify_password(formatted_code, stored_hash):
                    matched_hash = stored_hash
                    break
            # Fast HMAC-SHA256 (current ENCRYPTION_KEY)
            elif hmac_mod.compare_digest(hashed_input, stored_hash):
                matched_hash = stored_hash
                break
            # Fast HMAC-SHA256 (rotated ENCRYPTION_KEY_OLD fallback)
            elif rotated_old_hashed_input is not None and hmac_mod.compare_digest(
                rotated_old_hashed_input, stored_hash
            ):
                matched_hash = stored_hash
                break
            # Legacy simple SHA256 fallback
            elif hmac_mod.compare_digest(old_hashed_input, stored_hash):
                matched_hash = stored_hash
                break

        if matched_hash:
            # Remove used backup code (we have the lock, so this is safe)
            # Create a new list to ensure SQLAlchemy detects the change (for JSON/ARRAY types)
            new_backup_codes = list(mfa_method.backup_codes)
            new_backup_codes.remove(matched_hash)
            mfa_method.backup_codes = new_backup_codes

            # BUG FIX: Use UTC-aware datetime (was naive)
            mfa_method.last_used_at = datetime.now(UTC)
            await db.commit()

            # Clear lockout counter on successful backup code use so the user isn't
            # locked out on their very next MFA verification attempt.
            client = get_redis()
            if client is not None:
                try:
                    await client.delete(f"mfa_attempts:{user_id}")
                except Exception:
                    pass  # Non-critical

            remaining = len(mfa_method.backup_codes)
            logger.info("mfa_backup_code_used", user_id=user_id, remaining=remaining)

            # Audit log: Backup code used
            try:
                from src.app.modules.users import UserDirectory

                member = await UserDirectory(db).member(id=user_id)
                tenant_id = member.tenant_id if member else None
            except Exception as exc:
                logger.warning("mfa_audit_attribution_lookup_failed", error_type=type(exc).__name__)
            else:
                await audit(
                    action=MFA_ACTION_BACKUP_CODE_USED,
                    entity_type="mfa",
                    entity_id=mfa_method.id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    details={"backup_codes_remaining": remaining},
                    guarantee=AuditGuarantee.BEST_EFFORT,
                )

            return {
                "valid": True,
                "message": "Verification successful",
                "backup_codes_remaining": remaining,
            }

        return {"valid": False, "message": "Invalid code", "backup_codes_remaining": None}

    async def disable_mfa(
        self,
        user_id: int,
        password: str,
        totp_token: str | None,
        backup_code: str | None,
        db: AsyncSession,
    ) -> dict[str, str]:
        """Disable MFA for a user.

        Args:
            user_id: The user's ID.
            password: User's password for verification.
            totp_token: Optional TOTP token for additional verification.
            db: Database session.

        Returns:
            Dict with success message.

        Raises:
            ValidationError: If MFA is not enabled.
            UnauthorizedError: If verification fails.
        """
        from src.app.core.security import verify_password
        from src.app.modules.users import UserDirectory

        # Verify user exists and password is correct (auth-gated read seam)
        info = await UserDirectory(db).active(id=user_id)
        if not info:
            raise UnauthorizedError("Invalid credentials")
        user = info.model_dump()

        if not await verify_password(password, user.get("hashed_password", "")):
            raise UnauthorizedError("Invalid credentials")

        # Get user's MFA method (FastCRUD returns dict)
        mfa_method_dict: dict[str, Any] | None = await crud_mfa_methods.get(db=db, user_id=user_id, type="totp")
        if not mfa_method_dict:
            raise ValidationError("MFA is not enabled for this user")

        # SECURITY FIX: Enforce cryptographic MFA verification before stripping MFA state.
        # This replaces the optional check to prevent an MFA bypass where someone with
        # just an active token could unbind MFA without the second factor.
        verify_req = MFAVerifyRequest(
            totp_token=totp_token,
            backup_code=backup_code,
        )
        # P1.3.2: Prevent TOTP replay across the 90s skew window when disabling MFA.
        await self.verify_totp_token(
            user_id=user_id,
            request=verify_req,
            db=db,
            prevent_replay=True,
            redis_client=get_redis(),
        )

        # Delete MFA method and stage auth.mfa.disabled webhook event (P0-C 42.1)
        await crud_mfa_methods.delete(db=db, id=mfa_method_dict["id"], commit=False)
        tenant_id = user.get("tenant_id")
        if tenant_id is not None:
            from src.app.core.events import EventPriority, enqueue_outbox_event

            await enqueue_outbox_event(
                db,
                event_name="auth.mfa.disabled",
                payload={
                    "user_id": user_id,
                    "tenant_id": str(tenant_id),
                    "method": "totp",
                },
                tenant_id=tenant_id,
                priority=EventPriority.NORMAL,
            )
        await db.commit()

        logger.info("mfa_disabled", user_id=user_id)

        # Audit log: MFA disabled
        await audit(
            action=MFA_ACTION_DISABLE,
            entity_type="mfa",
            entity_id=mfa_method_dict["id"],
            tenant_id=tenant_id,
            user_id=user_id,
            details={"method": "totp"},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

        return {"message": "MFA disabled successfully"}

    async def is_mfa_enabled(self, user_id: int, db: AsyncSession) -> bool:
        """Check if MFA is enabled for a user.

        Args:
            user_id: The user's ID.
            db: Database session.

        Returns:
            True if MFA is enabled, False otherwise.
        """
        # Existence-only check: the login hot path calls this for every user
        # (~95% have no MFA), so avoid materializing the full method row.
        return await crud_mfa_methods.exists(db=db, user_id=user_id, type="totp")

    async def get_mfa_status(
        self,
        user_id: int,
        db: AsyncSession,
    ) -> dict[str, Any]:
        """Get MFA status for a user.

        Args:
            user_id: The user's ID.
            db: Database session.

        Returns:
            Dict with MFA status information.
        """
        mfa_method_dict: dict[str, Any] | None = await crud_mfa_methods.get(db=db, user_id=user_id, type="totp")

        if not mfa_method_dict:
            return {
                "is_enabled": False,
                "backup_codes_remaining": None,
                "last_used": None,
            }

        last_used = None
        if mfa_method_dict.get("last_used_at"):
            last_used = mfa_method_dict["last_used_at"].isoformat()

        remaining = 0
        backup_codes = mfa_method_dict.get("backup_codes")
        if backup_codes:
            remaining = len(backup_codes)

        return {
            "is_enabled": True,
            "backup_codes_remaining": remaining,
            "last_used": last_used,
        }

    async def regenerate_backup_codes(
        self,
        user_id: int,
        password: str,
        totp_token: str | None,
        backup_code: str | None,
        db: AsyncSession,
    ) -> dict[str, Any]:
        """Generate new backup codes for a user.

        Args:
            user_id: The user's ID.
            password: User's password for verification.
            totp_token: Optional TOTP token for additional verification.
            db: Database session.

        Returns:
            Dict with new backup codes.

        Raises:
            ValidationError: If MFA is not enabled.
            UnauthorizedError: If verification fails.
        """
        from src.app.core.security import verify_password
        from src.app.modules.users import UserDirectory

        # Verify user exists and password is correct (auth-gated read seam)
        info = await UserDirectory(db).active(id=user_id)
        if not info:
            raise UnauthorizedError("Invalid credentials")
        user = info.model_dump()

        if not await verify_password(password, user.get("hashed_password", "")):
            raise UnauthorizedError("Invalid credentials")

        # Get user's MFA method (FastCRUD returns dict)
        mfa_method_dict: dict[str, Any] | None = await crud_mfa_methods.get(db=db, user_id=user_id, type="totp")
        if not mfa_method_dict:
            raise ValidationError("MFA is not enabled for this user")

        # SECURITY FIX: Enforce cryptographic MFA verification before changing state.
        # This inherently handles check_mfa_lockout + increments, checking TOTP ranges,
        # fallback backup code validation with DB locks, and structured logging.
        verify_req = MFAVerifyRequest(
            totp_token=totp_token,
            backup_code=backup_code,
        )
        # P1.3.2: Prevent TOTP replay across the 90s skew window when regenerating backup codes.
        await self.verify_totp_token(
            user_id=user_id,
            request=verify_req,
            db=db,
            prevent_replay=True,
            redis_client=get_redis(),
        )

        # Generate new backup codes and hash them concurrently
        backup_codes = await self._generate_backup_codes()
        backup_codes_hashed = list(
            await asyncio.gather(*[self._hash_backup_code(code, user_id) for code in backup_codes])
        )

        # Fetch model instance to update (H1: ownership-guarded — see above).
        mfa_method = await db.get(MFAMethod, mfa_method_dict["id"])
        if mfa_method and mfa_method.user_id != user_id:
            raise ModelNotFoundError("MFAMethod", mfa_method_dict["id"])
        if mfa_method:
            mfa_method.backup_codes = backup_codes_hashed
            await db.commit()

        logger.info("mfa_backup_codes_regenerated", user_id=user_id)

        # Audit log: Backup codes regenerated
        tenant_id = user.get("tenant_id")
        await audit(
            action=MFA_ACTION_BACKUP_CODES_REGENERATED,
            entity_type="mfa",
            entity_id=mfa_method_dict["id"],
            tenant_id=tenant_id,
            user_id=user_id,
            details={"backup_codes_count": len(backup_codes)},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

        return {
            "message": "New backup codes generated",
            "backup_codes": backup_codes,
        }

    async def _generate_backup_codes(self) -> list[str]:
        """Generate a list of backup codes.

        Returns:
            List of backup codes in format 'BC-XXXXX-XXXXX-XXXXX-XXXXX'.
        """
        codes = []
        for _ in range(BACKUP_CODE_COUNT):
            # S3/SEC-10: 20 hex chars = 80 bits of entropy (was 10 hex / 40
            # bits — safe only while the auth budget held, fragile in any
            # fail-open window). Formatted as four 5-char groups.
            code_part = secrets.token_hex(10).upper()  # 20 hex chars
            formatted_code = (
                f"{BACKUP_CODE_PREFIX}{code_part[:5]}-{code_part[5:10]}"
                f"-{code_part[10:15]}-{code_part[15:20]}"
            )
            codes.append(formatted_code)
        return codes

    @staticmethod
    def _hash_backup_code_with_key(code: str, user_id: int, base_key: str) -> str:
        """Compute HMAC-SHA256 backup code digest under a specific base key."""
        import hashlib
        import hmac

        salt = f"{base_key}_{user_id}".encode()
        return hmac.new(salt, code.encode(), hashlib.sha256).hexdigest()

    async def _hash_backup_code(self, code: str, user_id: int) -> str:
        """Hash a backup code for secure storage using HMAC-SHA256.

        Args:
            code: The backup code to hash.
            user_id: The ID of the user (used as salt).

        Returns:
            Hashed code string.
        """
        # SECURITY FIX (M-6): Fail fast when ENCRYPTION_KEY is not set, consistent with core encryption.
        if not settings.crypt.ENCRYPTION_KEY:
            raise ValueError(
                "ENCRYPTION_KEY must be set for MFA operations. "
                'Generate with: python -c "from cryptography.fernet import '
                'Fernet; print(Fernet.generate_key().decode())"'
            )
        base_key = settings.crypt.ENCRYPTION_KEY.get_secret_value()
        return self._hash_backup_code_with_key(code, user_id, base_key)

    _fernet_instance: Fernet | MultiFernet | None = None

    @staticmethod
    def _derive_fernet_for_key(base_key: str, salt: bytes) -> Fernet:
        """Derive a Fernet instance from ``base_key`` and ``salt`` via PBKDF2HMAC."""
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=480000,  # OWASP recommended minimum
        )
        key = base64.urlsafe_b64encode(kdf.derive(base_key.encode()))
        return Fernet(key)

    @classmethod
    def reset_fernet_cache(cls) -> None:
        """Clear the cached Fernet/MultiFernet instance (tests and key rotation)."""
        cls._fernet_instance = None

    def _get_fernet(self) -> Fernet | MultiFernet:
        """Get Fernet/MultiFernet instance for encryption/decryption.

        Derives a valid Fernet key from ENCRYPTION_KEY using PBKDF2HMAC.
        P0.4: When ``ENCRYPTION_KEY_OLD`` is configured, builds a
        ``MultiFernet([primary, old])`` so existing TOTP secrets continue to
        decrypt seamlessly during zero-downtime key rotation while new secrets
        encrypt with the active key.

        Returns:
            Fernet or MultiFernet instance.
        """
        if MFAService._fernet_instance is not None:
            return MFAService._fernet_instance

        # Use a consistent salt derived from ENCRYPTION_SALT or fallback
        salt_str = (
            settings.crypt.ENCRYPTION_SALT.get_secret_value()
            if settings.crypt.ENCRYPTION_SALT
            else settings.SECRET_KEY.get_secret_value()
        )
        salt = salt_str.encode()[:16]

        # SECURITY FIX (M-6): Fail fast when ENCRYPTION_KEY is not set.
        if not settings.crypt.ENCRYPTION_KEY:
            raise ValueError(
                "ENCRYPTION_KEY must be set for MFA encryption. "
                'Generate with: python -c "from cryptography.fernet import '
                'Fernet; print(Fernet.generate_key().decode())"'
            )
        base_key = settings.crypt.ENCRYPTION_KEY.get_secret_value()
        fernets: list[Fernet] = [self._derive_fernet_for_key(base_key, salt)]

        old_key_setting = settings.crypt.ENCRYPTION_KEY_OLD
        if old_key_setting is not None:
            old_base_key = old_key_setting.get_secret_value()
            if old_base_key and old_base_key != base_key:
                fernets.append(self._derive_fernet_for_key(old_base_key, salt))

        MFAService._fernet_instance = MultiFernet(fernets) if len(fernets) > 1 else fernets[0]
        return MFAService._fernet_instance

    @classmethod
    def warm(cls) -> None:
        """Derive the Fernet key eagerly, tolerating a missing key.

        The boot warm-up calls this so a bad ``ENCRYPTION_KEY`` is visible at
        startup. It is deliberately NOT a hard boot gate: the key is already
        validated at settings load for production/staging, and refusing to
        boot in local/dev over it would take the whole app down for a code
        path (MFA) that may never be exercised. A failure here is logged and
        the lazy derivation stays lazy, so the request path still raises the
        same clear ``ValueError`` it always did.
        """
        try:
            cls()._get_fernet()
        except ValueError as exc:
            logger.warning("mfa_fernet_warm_skipped", error=str(exc))

    async def _get_fernet_async(self) -> Fernet | MultiFernet:
        """Return cached Fernet or offload cold 480k-iter PBKDF2 derivation off the event loop (P2-2 14.4)."""
        if MFAService._fernet_instance is not None:
            return MFAService._fernet_instance
        return await asyncio.to_thread(self._get_fernet)

    async def _encrypt_secret(self, secret: str) -> str:
        """Encrypt TOTP secret for storage using Fernet.

        Args:
            secret: The TOTP secret to encrypt.

        Returns:
            Encrypted secret string (base64-encoded).
        """
        fernet = await self._get_fernet_async()
        encrypted = fernet.encrypt(secret.encode())
        return encrypted.decode()

    async def _decrypt_secret(self, encrypted: str) -> str:
        """Decrypt TOTP secret from storage using Fernet.

        Args:
            encrypted: The encrypted secret (base64-encoded).

        Returns:
            Decrypted secret string.
        """
        fernet = await self._get_fernet_async()
        decrypted = fernet.decrypt(encrypted.encode())
        return decrypted.decode()


# Dependency injection factory
def get_mfa_service() -> MFAService:
    """Factory function to get MFAService instance.

    Returns:
        MFAService instance.
    """
    return MFAService()


_register_enc_reset(MFAService.reset_fernet_cache)
