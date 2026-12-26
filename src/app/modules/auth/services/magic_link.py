"""Magic Link authentication service.

Business logic for magic link passwordless authentication.
Handles token generation, email queueing, and token verification.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import Request
from redis.asyncio import Redis
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from src.app.core.security.pending_token_store import PendingTokenStore

from src.app.core.config import settings
from src.app.core.logger import get_logger
from src.app.core.security.tokens import get_magic_link_manager
from src.app.modules.auth.errors import (
    InvalidMagicLinkError,
    MagicLinkAlreadyUsedError,
    MagicLinkUserInactiveError,
)
from src.app.modules.auth.schemas import LoginMFAResponse, LoginTokenResponse, MagicLinkSendResponse
from src.app.modules.auth.services.tokens import TokenIssuer
from src.app.shared.exceptions import ServiceUnavailableError

logger = get_logger(__name__)

# R2-21: the magic-link email is dispatched through the notification/outbox seam
# (``request_notification`` -> ``event_bus.publish``), never sent inline. The
# response field was hardcoded ``False`` on every path, which told the client the
# mail was already on the wire.
#
# It must be the SAME value on ALL paths, including the anti-enumeration padding
# returns: a ``True`` on the success path and ``False`` on the "no such user"
# path would BE the enumeration oracle the 0.15s constant-time pad exists to
# prevent.
_MAY_BE_DELAYED = True

#: DB failures worth telling the client to retry (R2-22). A retryable outage is
#: not a bad token: mapping it to ``InvalidMagicLinkError`` (400) tells the client
#: to stop retrying and masks the 503 the pool-timeout handler already produces.
_TRANSIENT_DB_ERRORS = (SQLAlchemyTimeoutError, OperationalError, InterfaceError)


class MagicLinkService:
    """Service for magic link passwordless authentication.

    Handles the complete magic link flow:
    1. Generating and storing tokens (Redis for speed, DB for audit)
    2. Queueing magic link emails for delivery
    3. Validating tokens and returning auth tokens

    Security features:
    - One-time use tokens (consumed on first use)
    - 15-minute token expiration
    - No email enumeration (returns success even for non-existent users)
    - IP and user-agent logging for audit
    """

    def __init__(self, db: AsyncSession, redis: Redis) -> None:
        """Initialize the magic link service.

        Args:
            db: Async database session.
            redis: Async Redis client.
        """
        self.db = db
        self.redis = redis

    async def send_magic_link(
        self,
        email: str,
        ip_address: str,
        user_agent: str,
    ) -> MagicLinkSendResponse:
        """Send a magic link to the specified email.

        Security: Always returns success response to prevent email enumeration.

        Args:
            email: Target email address.
            ip_address: Request IP for audit logging.
            user_agent: Request user agent for audit logging.

        Returns:
            MagicLinkSendResponse with status message.
        """
        started = time.monotonic()
        min_duration_s = 0.20

        async def _finish_uniform() -> MagicLinkSendResponse:
            remaining = (started + min_duration_s) - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(remaining)
            return MagicLinkSendResponse(
                message="If an account exists, a magic link has been sent",
                may_be_delayed=_MAY_BE_DELAYED,
            )

        # Look up user by email
        user = await self._get_user_by_email(email)

        if user is None:
            logger.debug(
                "Magic link requested for non-existent email",
                extra={"operation": "send_magic_link", "email_found": False},
            )
            return await _finish_uniform()

        # Check if user is active (check both deleted AND active status)
        # BUG FIX: Previously only checked `is_deleted`. This inconsistency with
        # verify_magic_link (which checks both) caused tokens to be created and emails
        # sent for inactive users, which would then be rejected on verification.
        if user.get("is_deleted", False) or not user.get("is_active", False):
            logger.debug(
                "Magic link requested for deleted/inactive user",
                extra={"operation": "send_magic_link", "user_id": user["id"]},
            )
            return await _finish_uniform()

        # R2-23 + P1-3 (5.3): Resolve tenant BEFORE minting the token so no orphan
        # token is created, and return the uniform 200 response instead of 503 so
        # tenant-less superuser emails cannot be enumerated.
        send_tenant = user.get("tenant_id")
        if send_tenant is None:
            logger.warning(
                "magic_link_skipped_missing_tenant",
                user_id=user.get("id"),
            )
            return await _finish_uniform()

        user_id_val = user["id"] if isinstance(user, dict) else user.id

        # Generate and store token in Redis
        manager = self._get_magic_link_manager()
        from src.app.core.security.tokens import TokenGenerator

        token = TokenGenerator.generate_magic_link_token()
        try:
            await manager.create(
                token=token,
                data={
                    "email": email,
                    "action": "login",
                    "extra_data": {
                        "user_id": user_id_val,
                        "ip_address": ip_address,
                        "user_agent": user_agent,
                    },
                },
            )

            # Store in database for audit trail with hashed token (H-14).
            # P0-C (42.2): Defer commit so the magic-link row and its transactional
            # outbox notification commit atomically in one transaction.
            from src.app.modules.auth.crud import create_magic_link

            await create_magic_link(
                db=self.db,
                user_id=user_id_val,
                tenant_id=send_tenant,
                token=token,
                action="login",
                ip_address=ip_address,
                user_agent=user_agent,
                commit=False,
            )

            # Stage email notification via transactional outbox, then commit atomically
            await self._queue_magic_link_email(
                email=email,
                token=token,
                user_id=user_id_val,
                tenant_id=str(send_tenant),
            )
            await self.db.commit()
        except Exception as e:
            logger.error("Failed to set up magic link", exc_info=True)
            # P1-12: Roll back pending MagicLink/OutboxEvent writes before discarding the Redis token.
            await self._rollback_quietly()
            # R2-23: the token must not outlive the failure that orphaned it —
            # it is a live 15-minute credential the user will never receive.
            await self._discard_magic_link_token(manager, token)
            raise ServiceUnavailableError("Magic link setup is currently unavailable.") from e

        logger.info(
            "Magic link created and email queued",
            extra={
                "operation": "send_magic_link",
                "user_id": user["id"],
            },
        )

        return await _finish_uniform()

    async def verify_magic_link(
        self,
        token: str,
        ip_address: str,
        response: Any = None,
        request: Request | None = None,
    ) -> LoginTokenResponse | LoginMFAResponse:
        """Verify a magic link token and return auth tokens.

        Args:
            token: The magic link token from the email.
            response: Optional FastAPI Response object to set cookies.

        Returns:
            LoginTokenResponse with access token, or
            LoginMFAResponse if MFA is required.

        Raises:
            InvalidMagicLinkError: If token is invalid or expired.
            MagicLinkAlreadyUsedError: If token was already used.
            MagicLinkUserInactiveError: If user account is inactive.
        """
        manager = self._get_magic_link_manager()
        # Step 1: Read token data WITHOUT consuming (peek)
        token_data = await manager.peek(token)

        if token_data is None:
            # Token not found - check if it was already used
            from src.app.modules.auth.crud import get_magic_link_by_token

            db_link = await get_magic_link_by_token(db=self.db, token=token)
            if db_link and db_link.used_at is not None:
                raise MagicLinkAlreadyUsedError("Token already used")

            logger.warning(
                "Magic link validation failed",
                extra={"operation": "verify_magic_link", "reason": "token_not_found"},
            )
            raise InvalidMagicLinkError("Token expired or invalid")

        # Step 2: Claim the row in the DB BEFORE consuming the Redis token.
        #
        # ATOMICITY: the lookup takes SELECT ... FOR UPDATE, mirroring
        # passwords.reset_password and email_verification.verify_email. Both
        # of those flows hold the row lock from the ``used`` check until the
        # single-use marker is written in the SAME transaction, so two
        # concurrent requests cannot both pass the check. Here the lock
        # covers the ``used_at``/``expires_at`` guards through the
        # conditional UPDATE in mark_magic_link_used, whose COMMIT releases
        # it only once the invariant is durable.
        #
        # The conditional UPDATE + rowcount guard below is what actually
        # decides the race (a stale reader still matches zero rows); the
        # lock is what makes the check-and-claim a single transaction
        # instead of two statements separated by a scheduling window.
        #
        # for_update=True also downgrades the I2 legacy re-hash in
        # get_magic_link_by_token from COMMIT to FLUSH. Committing there
        # would release the lock while the link was still unused — the exact
        # bug already fixed in those two flows (see passwords.py:278-289).
        from src.app.modules.auth.crud import get_magic_link_by_token, mark_magic_link_used

        try:
            db_link = await get_magic_link_by_token(db=self.db, token=token, for_update=True)
            if db_link:
                # Check DB expiry and used_at guard (A2-12). Protected by the
                # row lock taken above, so a concurrent redeemer cannot change
                # used_at between this read and the conditional UPDATE.
                used_at_val = getattr(db_link, "used_at", None)
                if used_at_val is not None:
                    raise MagicLinkAlreadyUsedError("Token already used")
                expires_at_val = getattr(db_link, "expires_at", None)
                if isinstance(expires_at_val, datetime):
                    exp_tz = expires_at_val if expires_at_val.tzinfo else expires_at_val.replace(tzinfo=UTC)
                    if exp_tz < datetime.now(UTC):
                        raise InvalidMagicLinkError("Token expired")
                # Raises MagicLinkAlreadyUsedError if a concurrent verify won
                # the claim (rowcount == 0), so the loser never reaches Redis.
                await mark_magic_link_used(db=self.db, magic_link=db_link)
        except (MagicLinkAlreadyUsedError, InvalidMagicLinkError):
            # Roll back explicitly: the FOR UPDATE lock is held by the open
            # transaction, and an exception must not leave it held while the
            # error propagates. async_get_db also rolls back on the way out,
            # but the lock must be released before the next step runs.
            await self._rollback_quietly()
            raise
        except _TRANSIENT_DB_ERRORS as exc:
            # R2-22: a retryable outage is not a bad token. This used to fall
            # into the broad clause below and become InvalidMagicLinkError
            # (400) — telling the client to stop retrying and masking the 503
            # the SQLAlchemyTimeoutError handler already maps to.
            logger.error("Transient DB failure while marking magic link used", exc_info=True)
            await self._rollback_quietly()
            raise ServiceUnavailableError(
                "Magic link verification is temporarily unavailable. Please try again."
            ) from exc
        except Exception:
            # Not a token problem and not a known-retryable outage: a genuine
            # defect. Surface it as one instead of reporting a bad token.
            logger.error("Failed to mark magic link used in DB", exc_info=True)
            await self._rollback_quietly()
            raise
        # Step 3: NOW consume the Redis token (safe — DB is marked)
        consumed_data = await manager.consume(token)
        if consumed_data is None:
            raise MagicLinkAlreadyUsedError("Token already used or expired")

        email = consumed_data.get("email")
        if not email:
            raise InvalidMagicLinkError("Invalid token data")

        # M8: prefer the user_id bound at link creation; email-only lookup is
        # only a fallback for legacy unbound links. Prevents an email change
        # between send and verify from resolving a different account.
        extra_data = consumed_data.get("extra_data") or {}
        bound_user_id = extra_data.get("user_id")
        if bound_user_id is not None:
            try:
                user_id = int(bound_user_id)
            except (TypeError, ValueError) as exc:
                raise InvalidMagicLinkError("Invalid token data") from exc
            from src.app.modules.users import UserDirectory

            bound = await UserDirectory(self.db).member(id=user_id, exclude_revoked_membership=True)
            user = bound.model_dump(mode="json") if bound else None
            if user is None:
                raise InvalidMagicLinkError("User not found")
            # Tenant isolation: get_user_with_tier_eager already filters by the
            # request's tenant context; an empty result above means cross-tenant.
            if str(user.get("email", "")).lower() != str(email).lower():
                logger.warning(
                    "Magic link email mismatch for bound user",
                    extra={"operation": "verify_magic_link", "user_id": bound_user_id},
                )
                raise InvalidMagicLinkError("User not found")
        else:
            # Legacy unbound link: resolve by email only
            user = await self._get_user_by_email(email)
            if user is None:
                raise InvalidMagicLinkError("User not found")

        # H1: the DB row is bound to the user it was issued for — a
        # resolved user that is not the row's owner means the link is
        # being replayed against a different account (e.g. email
        # reassignment). Fail as not-found, never cross the binding.
        if db_link is not None and db_link.user_id != user["id"]:
            logger.warning(
                "Magic link user binding mismatch",
                extra={"operation": "verify_magic_link"},
            )
            raise InvalidMagicLinkError("User not found")

        # Check if user is active
        if user.get("is_deleted", False) or not user.get("is_active", False):
            raise MagicLinkUserInactiveError("User account is inactive")

        # Check MFA
        from src.app.modules.auth.services.mfa import MFAService

        mfa_service = MFAService()
        mfa_response = await mfa_service.challenge_if_required(
            user, self.db, redis=self.redis, ip_address=ip_address
        )

        if mfa_response is not None:

            logger.info(
                "Magic link verified, MFA required",
                extra={
                    "operation": "verify_magic_link",
                    "user_id": user["id"],
                },
            )

            return mfa_response

        # Create auth tokens (request threads client IP/UA into the login audit)
        tokens = await self._create_auth_tokens(user, request=request, response=response)

        logger.info(
            "Magic link verified successfully",
            extra={
                "operation": "verify_magic_link",
                "user_id": user["id"],
            },
        )

        return LoginTokenResponse(**tokens)

    async def _rollback_quietly(self) -> None:
        """Release the row lock held by an aborted redemption transaction.

        ``verify_magic_link`` opens a transaction with SELECT ... FOR UPDATE.
        Every exit path that raises must close it, otherwise the loser of a
        concurrent redemption holds the lock until the connection is
        recycled, turning a two-request race into a stalled one. Swallowing
        the rollback error mirrors async_get_db: the original exception is
        the one worth surfacing.
        """
        try:
            await self.db.rollback()
        except Exception:
            logger.warning("Magic link redemption rollback failed", exc_info=True)

    def _get_magic_link_manager(self) -> PendingTokenStore:
        """Get PendingTokenStore instance.

        Returns:
            PendingTokenStore with Redis client.
        """
        return get_magic_link_manager(redis=self.redis)

    async def _get_user_by_email(self, email: str) -> dict[str, Any] | None:
        """Get user by email address with tier eager-loaded.

        Args:
            email: User email address.

        Returns:
            User dict with tier if found, None otherwise.
        """
        from src.app.modules.users import UserDirectory

        member = await UserDirectory(self.db).member(email=email, exclude_revoked_membership=True)
        return member.model_dump(mode="json") if member else None

    async def _queue_magic_link_email(
        self,
        email: str,
        token: str,
        user_id: int,
        tenant_id: str | None = None,
    ) -> None:
        """Queue magic link email for delivery.

        Uses ARQ task queue for async email delivery with retry.

        Args:
            email: Target email address.
            token: Magic link token.
            user_id: User ID for logging.
        """
        from src.app.core.events.notifications import build_frontend_token_url, request_notification

        # P0-C (42.2): Normalize trailing slash and URL-encode token; stage into
        # transactional outbox (`db=self.db`) when a session is bound so
        # magic-link emails survive Redis outages.
        magic_link_url = build_frontend_token_url(settings.app.FRONTEND_URL, "/auth/magic-link", token)

        await request_notification(
            to_email=email,
            template_name="magic_link",
            context={"magic_link_url": magic_link_url},
            tenant_id=tenant_id,
            user_id=user_id,
            db=self.db,
        )

    async def _discard_magic_link_token(self, manager: PendingTokenStore, token: str) -> None:
        """Remove a token whose setup failed after it was minted (R2-23).

        A stray token is unreachable — the user never receives the email — but it
        is still a live 15-minute credential, so a failed setup must not leave
        one behind. A cleanup failure is logged, never raised: the caller is
        already failing with the real cause.
        """
        try:
            await manager.delete(token)
        except Exception as e:  # noqa: BLE001 - cleanup is best-effort by contract
            logger.warning("Failed to discard orphaned magic link token", error=str(e))

    async def _create_auth_tokens(
        self,
        user: dict,
        request: Any = None,
        response: Any = None,
    ) -> dict:
        """Create access and refresh tokens and register the session.
        Delegates to the shared TokenIssuer seam ("Magic Link Login"
        device label). The optional request supplies client IP/User-Agent
        for the login audit row; without it those fields stay null.

        Args:
            user: User dict with tier eager-loaded.
            request: Optional FastAPI request for audit attribution.

        Returns:
            Dict with access-token response data; the refresh token is delivered by the Issuance cookie seam.
        """
        issued = await TokenIssuer.issue_session(
            user,
            channel="magic_link",
            request=request,
            response=response,
        )
        return issued.access_response()
