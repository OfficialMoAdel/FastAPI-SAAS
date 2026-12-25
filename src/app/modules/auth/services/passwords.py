"""Password lifecycle — change and reset flows plus session/cache invalidation.

Extracted from ``AuthService`` so the password change-axes (verification,
complexity enforcement, token-version invalidation, reset-token handling)
live in one unit. Behavior is identical to the original inline implementation.
"""

import asyncio
import random
import time
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.app.core.config import settings
from src.app.core.security import get_password_hash, verify_password
from src.app.core.security.tokens import hash_token
from src.app.modules.audit_logs import AuditGuarantee, audit
from src.app.modules.auth.models import (
    PASSWORD_RESET_TOKEN_VALID_MINUTES,
    PasswordResetToken,
    generate_reset_token,
)
from src.app.modules.users import UserDirectory, UserService
from src.app.modules.users.session_invalidation import InvalidationReason
from src.app.shared.exceptions import UnauthorizedError, ValidationError

logger = get_logger(__name__)


class PasswordLifecycleService:
    """Owns password change/reset workflows and their session invalidation side effects."""

    async def change_password(
        self,
        user_id: int,
        current_password: str,
        new_password: str,
        db: AsyncSession,
    ) -> dict[str, str]:
        """Change user password.

        SECURITY FIX: Invalidates all user sessions on password change.
        This ensures that if an account is compromised, changing the password
        immediately terminates all active sessions.
        """
        # SECURITY FIX: Only active users can change their password
        # Ensure we properly fallback to False when checking active status in cached payload manually
        user_service = UserService(db)
        directory = UserDirectory(db)
        found = await directory.active(id=user_id)
        if found is None:
            raise UnauthorizedError("User not found.")
        user = found.model_dump(mode="json")

        # Verify current password
        if not await verify_password(current_password, user["hashed_password"]):
            raise UnauthorizedError("Current password is incorrect.")

        # SECURITY FIX: Enforce password complexity
        try:
            from src.app.modules.users.schemas import UserCreate

            UserCreate.validate_password_complexity(new_password)
        except ValueError as e:
            raise ValidationError(str(e))

        # Hash and update new password
        new_hashed = await get_password_hash(new_password)
        await user_service.crud.update(db=db, id=user_id, object={"hashed_password": new_hashed}, commit=False)

        # Run-3 N-3: a passkey can be enrolled with only a session token, so a
        # credential-change must not leave it behind. Issued BEFORE the
        # session-invalidation seam commits, so the DELETE shares the transaction
        # with the password update: after that commit the password change is
        # durable, and a revocation flushed afterwards would be a separate
        # transaction that could fail on its own.
        tenant_id = user.get("tenant_id") if isinstance(user, dict) else getattr(user, "tenant_id", None)
        from src.app.modules.auth.services.step_up import revoke_user_passkeys

        revoked = await revoke_user_passkeys(db, user_id, tenant_id=tenant_id)

        # 1B: the seam owns the SQL bump + commit + cache in one place, so the
        # password change, the passkey revocation and the session invalidation
        # commit atomically and the SQL bump happens exactly once. Cache is
        # written post-commit inside the seam to prevent re-caching the old DB
        # value.
        await user_service.invalidate_sessions(
            user,
            InvalidationReason.CREDENTIAL_CHANGE,
            tenant_id=tenant_id,
            commit=True,
        )

        await self.delete_user_token_cache(user)

        # SECURITY FIX: Add audit log for password change (H-13)
        await audit(
            action="auth.password_changed",
            entity_type="user",
            entity_id=user_id,
            tenant_id=user.get("tenant_id") if isinstance(user, dict) else getattr(user, "tenant_id", None),
            user_id=user_id,
            details={"message": "User password was changed", "passkeys_revoked": revoked},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

        return {"message": "Password changed successfully. All other sessions have been logged out."}

    async def invalidate_all_user_sessions(self, user: dict[str, Any], db: AsyncSession) -> None:
        """Increment token_version in DB to invalidate all active sessions for a user.

        This implementation uses token_versioning for instant global invalidation.
        When token_version is incremented in the DB, all previously issued tokens
        (which contain the old version) will be rejected by verify_token().

        1B: the SQL bump is owned by the ``invalidate_user_sessions`` seam so
        it happens exactly once and stays tenant-scoped.

        NOTE: Cache invalidation happens inside the seam. Callers that need
        the cache written AFTER their own commit should call the seam (via
        ``UserService.invalidate_sessions``) with ``commit=True`` directly
        instead of this no-commit helper.
        """
        user_service = UserService(db)
        tenant_id = user.get("tenant_id") if isinstance(user, dict) else getattr(user, "tenant_id", None)
        await user_service.invalidate_sessions(
            user,
            InvalidationReason.CREDENTIAL_CHANGE,
            tenant_id=tenant_id,
            commit=False,
        )
        # Note: We do NOT commit here to allow callers to manage their own transactions (e.g. change_password)

        logger.info("invalidated_all_user_sessions_in_db", user_id=user.get("id"))

    async def delete_user_token_cache(self, user: dict[str, Any]) -> None:
        """Invalidate all Redis sessions for a user after a credential change.

        A7: this method used to ALSO write ``token_version`` keys with a
        guessed ``user["token_version"] + 1`` derived from the pre-bump
        payload. That violated the seam's own contract
        (users/cache.py:283-287: "Guessing old+1 from the possibly-stale
        user payload silently diverges Redis from the DB under concurrent
        bumps — route through the seam instead"). Both callers invoke
        invalidate_sessions(commit=True) BEFORE this method, so the seam has
        already performed the atomic SQL bump, committed, read the fresh
        version back via RETURNING, and written the authoritative value to
        Redis. This method's only remaining job is the GLOBAL session sweep
        (kill every device session for the user), which the per-user seam
        does not cover.
        """
        user_id = user.get("id")

        # Invalidate all active Redis sessions (all devices).
        try:
            from src.app.core.security.session_manager import session_manager as global_session_manager

            if user_id is not None:
                await global_session_manager.invalidate_all_sessions(str(user_id))
        except Exception as e:
            logger.error("failed_to_invalidate_redis_sessions", user_id=user_id, error=str(e))

    async def request_password_reset(
        self,
        email: str,
        db: AsyncSession,
    ) -> dict[str, str]:
        """Request password reset (sends email with reset token).

        Always returns success to prevent email enumeration.
        """
        started = time.monotonic()
        min_duration_s = 0.20

        # Wave 1 P1-3 (R2-37 / R2-56): Pre-validate FRONTEND_URL (and ENCRYPTION_KEY
        # outside local) BEFORE branching on `if user:` so misconfiguration raises a
        # uniform 503 for all callers instead of a 500 only for existing accounts
        # (which would create an account-enumeration oracle).
        from src.app.core.config import EnvironmentOption
        from src.app.shared.exceptions import ServiceUnavailableError

        if not (settings.app.FRONTEND_URL or "").strip():
            logger.error("password_reset_frontend_url_unconfigured")
            raise ServiceUnavailableError("Password reset is temporarily unavailable.")
        if settings.env.ENVIRONMENT != EnvironmentOption.LOCAL:
            from src.app.core.security.encryption import EncryptionError, get_encryption

            try:
                get_encryption()
            except (ValueError, EncryptionError) as exc:
                logger.error("password_reset_encryption_unconfigured", error=str(exc))
                raise ServiceUnavailableError("Password reset is temporarily unavailable.") from exc

        # BUG FIX: Also require is_active=True to prevent inactive accounts from
        # resetting their password without going through account reactivation.
        directory = UserDirectory(db)
        found = await directory.active(email=email)
        user = found.model_dump(mode="json") if found is not None else None

        # S5 FIX: Block password reset for SSO-only accounts
        if user:
            hashed_pw = user.get("hashed_password", "")
            if str(hashed_pw).startswith("!SSO_ONLY"):
                # Treat SSO-only accounts same as non-existent (timing equalized below)
                user = None

        # P1-3 (14.3): Tenant-less superusers must not trigger a NOT NULL 500
        # oracle on PasswordResetToken.tenant_id; fall through to uniform 200.
        if user and user.get("tenant_id") is None:
            logger.warning("password_reset_skipped_missing_tenant", user_id=user.get("id"))
            user = None

        # Always return success to prevent email enumeration
        if user:
            raw_token = generate_reset_token()
            hashed_token = hash_token(raw_token)
            valid_minutes = PASSWORD_RESET_TOKEN_VALID_MINUTES
            # Create password reset token (expires in 1 hour)
            reset_token = PasswordResetToken(user_id=user["id"], token=hashed_token, tenant_id=user["tenant_id"])
            db.add(reset_token)

            # P0-C (42.2): Stage password-reset email in the SAME transaction via
            # transactional outbox (db=db) before commit, pass valid_minutes for
            # password_reset.html.jinja2, and normalize/quote the reset link.
            from src.app.core.events.notifications import build_frontend_token_url, request_notification

            reset_link = build_frontend_token_url(settings.app.FRONTEND_URL, "/reset-password", raw_token)
            await request_notification(
                to_email=email,
                template_name="password_reset",
                context={
                    "reset_link": reset_link,
                    "username": user["username"],
                    "valid_minutes": valid_minutes,
                },
                tenant_id=str(user["tenant_id"]) if user.get("tenant_id") else None,
                user_id=user["id"],
                db=db,
            )
            await db.commit()
            await db.refresh(reset_token)

            logger.info("Password reset token created", user_id=user["id"], token_id=reset_token.id)
        else:
            # Equalize CPU cost for token generation without emitting fake emails.
            raw_token = generate_reset_token()
            hashed_token = hash_token(raw_token)

        # P1-3 (14.3): Shared monotonic minimum response-time floor across ALL
        # branches (including success) prevents the inverted timing oracle.
        remaining = (started + min_duration_s) - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(remaining)

        return {"message": "If an account exists with that email, a reset link has been sent."}

    async def reset_password(
        self,
        token: str,
        new_password: str,
        db: AsyncSession,
    ) -> dict[str, str]:
        """Reset password using reset token.

        SECURITY FIX: Explicitly checks if user account is deleted or inactive
        before allowing password reset. Prevents reactivation of deleted accounts.
        """
        # SECURITY FIX: Use SELECT FOR UPDATE to prevent concurrent token reuse.
        # Without this lock, two concurrent requests with the same token could both
        # pass the is_valid check before either marks the token as used.
        # I2 bridge: the stored digest changed from bare SHA-256 to peppered
        # HMAC, so reset tokens issued before that change are invisible to a
        # single-digest lookup. Lock-matching rows under BOTH digests, then
        # re-hash a legacy hit so the row migrates forward on first use.
        from src.app.core.security.tokens import token_digest_candidates

        current_digest, legacy_digest = token_digest_candidates(token)
        stmt = (
            select(PasswordResetToken)
            .where(PasswordResetToken.token.in_((current_digest, legacy_digest)))
            .with_for_update()
        )
        result = await db.execute(stmt)
        reset_token = result.scalar_one_or_none()

        if reset_token is not None and reset_token.token == legacy_digest:
            # Run-3 finding auth.token_digest_bridge.legacy_rehash_releases_single_use_lock:
            # this used to commit HERE, inside the SELECT ... FOR UPDATE region and
            # while the token was still unused. That released the row lock before
            # the single-use marker was written (below, in a later transaction), so
            # a second concurrent request re-acquired the lock, re-read used=False
            # and succeeded - defeating the documented single-use guarantee.
            #
            # The re-hash is now flushed in the SAME transaction that marks the
            # token used, so the lock is held until the invariant is recorded.
            reset_token.token = current_digest
            await db.flush()

        if not reset_token:
            raise UnauthorizedError("Invalid password reset token.")

        if not reset_token.is_valid:
            if reset_token.used:
                raise UnauthorizedError("This password reset token has already been used.")
            if reset_token.is_expired:
                raise UnauthorizedError("This password reset token has expired.")
            raise UnauthorizedError("Invalid password reset token.")

        # SANCTIONED BYPASS: account-status check must see deleted rows —
        # UserDirectory reads are non-deleted by design. The crud.update write
        # below also stays: UserService.update requires ownership + schema.
        # SECURITY FIX: Get user WITHOUT is_deleted filter to check account status
        user_service = UserService(db)
        user = await user_service.crud.get(db=db, id=reset_token.user_id)
        if not user:
            raise UnauthorizedError("Invalid password reset token.")

        # S5 FIX: Prevent SSO-only accounts from setting a local password
        hashed_pw = user.get("hashed_password", "") if isinstance(user, dict) else getattr(user, "hashed_password", "")
        if str(hashed_pw).startswith("!SSO_ONLY"):
            raise UnauthorizedError("This account uses SSO authentication. Password reset is not available.")

        # SECURITY FIX: Use generic message for deleted/inactive accounts
        # Prevents account enumeration attacks - attackers cannot determine account status
        is_deleted = user.get("is_deleted", False) if isinstance(user, dict) else getattr(user, "is_deleted", False)
        is_active = user.get("is_active", False) if isinstance(user, dict) else getattr(user, "is_active", False)
        if is_deleted or not is_active:
            await asyncio.sleep(0.15 + random.uniform(-0.05, 0.05))
            raise UnauthorizedError("This account is not accessible. Please contact support for assistance.")

        # SECURITY FIX: Enforce password complexity BEFORE marking token as used
        try:
            from src.app.modules.users.schemas import UserCreate

            UserCreate.validate_password_complexity(new_password)
        except ValueError as e:
            raise ValidationError(str(e))

        # Mark token as used AFTER successful validation, and revoke all open sibling
        # reset tokens for this user within the same transaction (P1-3 14.3 + P1 R1-26).
        # Lock sibling rows in deterministic PK order before updating so two
        # concurrent resets with distinct valid tokens cannot deadlock in Postgres.
        reset_token.used = True
        sibling_ids = list(
            (
                await db.execute(
                    select(PasswordResetToken.id)
                    .where(
                        PasswordResetToken.user_id == reset_token.user_id,
                        PasswordResetToken.used.is_(False),
                        PasswordResetToken.id != reset_token.id,
                    )
                    .order_by(PasswordResetToken.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if sibling_ids:
            await db.execute(
                update(PasswordResetToken)
                .where(PasswordResetToken.id.in_(sibling_ids))
                .values(used=True)
            )
        await db.flush()  # Ensure tokens are marked as used before proceeding

        # Update password
        new_hashed = await get_password_hash(new_password)
        await user_service.crud.update(
            db=db, id=reset_token.user_id, object={"hashed_password": new_hashed}, commit=False
        )

        # 1B: the seam owns the SQL bump + commit + cache, so the token-use
        # marking, password update, and session invalidation commit atomically
        # and the SQL bump happens exactly once. Password reset is a
        # CREDENTIAL_CHANGE; the bump forces re-auth of every active session
        # and prevents the lost-password attacker from reusing a captured JWT.
        tenant_id = user.get("tenant_id")

        # Run-3 N-3: a password RESET is the strongest signal that the current
        # credential set is compromised, so enrolled passkeys are revoked here
        # too. Flushed before the session-invalidation seam, so the delete and
        # the password update share one transaction.
        from src.app.modules.auth.services.step_up import revoke_user_passkeys

        revoked = await revoke_user_passkeys(db, reset_token.user_id, tenant_id=tenant_id)

        await user_service.invalidate_sessions(
            user,
            InvalidationReason.CREDENTIAL_CHANGE,
            tenant_id=tenant_id,
            commit=True,
        )
        await self.delete_user_token_cache(user)

        logger.info(
            "Password reset successful",
            user_id=reset_token.user_id,
            token_id=reset_token.id,
            passkeys_revoked=revoked,
        )

        return {"message": "Password reset successfully. Please log in with your new password."}
