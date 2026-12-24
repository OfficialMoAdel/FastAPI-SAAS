"""Auth service layer - encapsulates all authentication business logic."""

import json
import secrets
from typing import Any, ClassVar, cast
from uuid import UUID

import bcrypt
from jwt import ExpiredSignatureError
from jwt.exceptions import PyJWTError as JWTError
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.app.core.config import settings
from src.app.core.security import (
    TokenType,
    blacklist_tokens,
    check_refresh_preflight,
    get_password_hash,
    needs_rehash,
    verify_password,
    verify_refresh_token_preflighted,
    verify_token,
)
from src.app.core.utils.ip_utils import get_client_ip
from src.app.core.utils.user_utils import get_user_attr
from src.app.modules.audit_logs import AuditGuarantee, audit
from src.app.modules.auth.services.lockout import LoginLockoutPolicy
from src.app.modules.auth.services.tokens import TokenIssuer
from src.app.modules.users import UserDirectory, UserService
from src.app.shared.exceptions import ServiceUnavailableError, UnauthorizedError

logger = get_logger(__name__)
__all__ = ["AuthService", "get_auth_service"]


def get_auth_service() -> "AuthService":
    """Factory function to get AuthService instance.

    Returns
    -------
    AuthService
        New AuthService instance.
    """
    return AuthService()


class AuthService:
    """Service class for authentication-related business logic."""

    # Dummy bcrypt hash for constant-time authentication on non-existent users.
    # §8.2 FIX: A hardcoded cost-12 literal reopened user enumeration when `BCRYPT_ROUNDS`
    # was raised, making real accounts pay 2x–4x more CPU than the dummy. Resolved at call time
    # via `_dummy_bcrypt_hash`, memoized per legal cost (max 7 times per process).
    _DUMMY_BCRYPT_HASH = "$2b$12$DOUePotH1f1kDX4WZ21DzuRgFk7C8xFhasEURTDHCx1KnvQstFIvi"  # noqa: S105

    #: cost -> a bcrypt hash of an UNGUESSABLE secret at that cost. Bounded by
    #: the setting's own domain (ge=8, le=14), so at most seven entries.
    _DUMMY_BCRYPT_HASHES: ClassVar[dict[int, str]] = {}

    #: Plaintext for dummy hashes: 32 random bytes minted once per process.
    #: Unlike fixed values (e.g., `b"\x00" * 32`), which could allow a zero-byte
    #: bypass if the `db_user` guard is ever dropped, a random secret ensures
    #: the dummy validates for NO input at all.
    _DUMMY_BCRYPT_SECRET: ClassVar[bytes] = secrets.token_bytes(32)

    @classmethod
    def _dummy_bcrypt_hash(cls) -> str:
        """A dummy hash whose cost matches ``BCRYPT_ROUNDS``.

        `bcrypt.checkpw` returns False for any password against a hash of an
        unguessable secret, so this is behaviourally identical to the fixed
        literal -- only the wall-clock of the unknown-account branch changes,
        and it changes TOWARD the real-account branch, which is the point.

        Memoized per cost: generating one is ~100 ms, and there are at most
        seven legal values, so the cost is paid once per process per value.
        """
        rounds = int(settings.crypt.BCRYPT_ROUNDS)
        cached = cls._DUMMY_BCRYPT_HASHES.get(rounds)
        if cached is None:
            cached = bcrypt.hashpw(cls._DUMMY_BCRYPT_SECRET, bcrypt.gensalt(rounds=rounds)).decode()
            cls._DUMMY_BCRYPT_HASHES[rounds] = cached
        return cached

    @classmethod
    async def warm_dummy_bcrypt_hash(cls) -> str:
        """Compute and cache the dummy bcrypt hash off the event loop (P3 25.2-low)."""
        rounds = int(settings.crypt.BCRYPT_ROUNDS)
        cached = cls._DUMMY_BCRYPT_HASHES.get(rounds)
        if cached is not None:
            return cached
        import asyncio

        return await asyncio.to_thread(cls._dummy_bcrypt_hash)

    def __init__(
        self,
        lockout_policy: LoginLockoutPolicy | None = None,
    ) -> None:
        self.lockout = lockout_policy or LoginLockoutPolicy()

    async def _resolve_user_auth_info(
        self,
        username_or_email: str,
        db: AsyncSession,
    ) -> dict[str, Any] | None:
        """Resolve user auth info by email or username with caching (PR-06 deduplication)."""
        directory = UserDirectory(db)
        if "@" in username_or_email:
            found = await directory.auth_info(email=username_or_email)
        else:
            found = await directory.auth_info(username=username_or_email)
        return found.model_dump() if found else None

    async def _revoke_session(
        self,
        access_token: str | None,
        user_data: Any,
        db: AsyncSession,
        refresh_token: str | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Invalidate the specific Redis session on logout.

        Returns (db_user, session_revoked) so callers can audit the
        revocation outcome without masking unexpected failures.

        P1-2: the SPA holds the access token in memory and the refresh token
        in an HttpOnly cookie the frontend cannot read, so a browser logout
        presents no access token. Falling back to the refresh token recovers
        the same ``sid`` claim, so the session entry is actually invalidated
        instead of silently surviving logout.
        """
        from redis.exceptions import RedisError
        from sqlalchemy.exc import SQLAlchemyError

        if not user_data:
            logger.info("logout_session_revoked_skipped", reason="no_resolved_identity", revoked=False)
            return None, False
        session_token = access_token or refresh_token
        if not session_token:
            logger.info("logout_session_revoked_skipped", reason="no_token", revoked=False)
            return None, False
        # Which leg carried the sid — header logout vs cookie-only logout.
        token_source = "access_token" if access_token else "refresh_token"
        db_user: dict[str, Any] | None = None
        try:
            db_user = await self._resolve_user_auth_info(user_data.username_or_email, db)
            if db_user:
                from src.app.core.security.jwt_utils import (
                    extract_claim_unverified,
                    extract_jti_unverified,
                )
                from src.app.core.security.session_manager import session_manager as global_session_manager

                session_id = (
                    extract_claim_unverified(session_token, "sid")
                    or extract_jti_unverified(session_token)
                    or session_token[:32]
                )
                # Report what actually happened: invalidate_session returns
                # False when the registry held no such entry, so claiming True
                # unconditionally would tell the client a session was revoked
                # when nothing was. P1-2 added session_revoked so the client
                # can trust it.
                revoked = bool(await global_session_manager.invalidate_session(db_user["id"], session_id))
                # sid is a correlation id, not a credential; token values are
                # never logged.
                logger.info(
                    "logout_session_revocation",
                    token_source=token_source,
                    user_id=db_user["id"],
                    sid=session_id,
                    entry_found=revoked,
                )
                return db_user, revoked
            return db_user, False
        except (SQLAlchemyError, RedisError, JWTError, AttributeError, KeyError) as e:
            logger.warning(
                "failed_to_invalidate_session_on_logout",
                error=str(e),
                token_source=token_source,
            )
            return db_user, False

    async def authenticate_user(
        self,
        username_or_email: str,
        password: str,
        db: AsyncSession,
        auth_info: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Authenticate user by checking database and password.

        Uses constant-time authentication to prevent timing attacks.
        Always performs bcrypt verification regardless of whether user exists.

        Parameters
        ----------
        username_or_email : str
            Username or email to authenticate.
        password : str
            Presented password.
        db : AsyncSession
            Database session.
        auth_info : dict[str, Any] | None
            The auth payload for this identifier, when the caller ALREADY
            resolved it. ``login`` resolves it before the lockout check (the
            lockout key is the user id), so passing it keeps the password
            check on the same snapshot instead of reading the identifier
            twice per login. Callers that do not have one omit it and it is
            resolved here — same payload, same cache/DB path.

        Returns
        -------
        dict[str, Any] | None
            User data dict if authentication successful, None otherwise.
        """
        # Use eager loading to get tier info for JWT claims (enables Zero-DB rate limiting)
        # Use UserService to benefit from auth info caching
        db_user = auth_info if auth_info is not None else await self._resolve_user_auth_info(username_or_email, db)

        # SECURITY: Use dummy hash if user not found to prevent timing attacks.
        # This ensures bcrypt verification always takes ~100ms, preventing
        # attackers from enumerating valid usernames via response time analysis.
        hash_to_verify = db_user["hashed_password"] if db_user else await self.warm_dummy_bcrypt_hash()
        # SSO-only accounts store a non-bcrypt sentinel ("!SSO_ONLY_ACCOUNT_NO_PASSWORD")
        # in place of a real password. Passing it to verify_password raises UnknownHashError
        # (500). Treat the sentinel as an invalid password so the login fails cleanly with 401.
        # Empty/missing hashes (e.g. partially migrated rows) are handled the same way.
        if not hash_to_verify or hash_to_verify.startswith("!SSO_ONLY"):
            # Still perform dummy bcrypt to prevent timing-based account enumeration
            await verify_password(password, await self.warm_dummy_bcrypt_hash())
            return None
        password_valid = await verify_password(password, hash_to_verify)

        # Only return user data if both user exists AND password is valid
        if not db_user or not password_valid:
            return None

        # A7 FIX: transparently upgrade legacy-cost hashes on successful login.
        # If BCRYPT_ROUNDS was raised since the hash was created, re-hash now
        # so the stored cost converges to the configured value over time.
        if needs_rehash(hash_to_verify):
            try:
                await UserService(db).update_password_hash(db_user["id"], await get_password_hash(password))
            except Exception as e:  # noqa: BLE001 - rehash is best-effort; never block login
                logger.warning("rehash_on_login_failed", user_id=db_user.get("id"), error=str(e))

        return cast(dict[str, Any], db_user)

    async def _publish_login_audit(
        self,
        request: Any = None,
        username: str = "",
        success: bool = False,
        tenant_id: UUID | None = None,
        user_id: int | None = None,
        reason: str | None = None,
        *,
        action: str = "auth.login",
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        """Publish audit log for login attempt."""
        resolved_ip = ip_address or (get_client_ip(request) if request else None)
        resolved_ua = user_agent or (request.headers.get("user-agent") if hasattr(request, "headers") else None)
        try:
            await audit(
                action=action,
                entity_type="user",
                entity_id=user_id,
                tenant_id=tenant_id,
                user_id=user_id,
                details={"username": username, "success": success, "reason": reason},
                ip_address=resolved_ip,
                user_agent=resolved_ua,
            )
        except Exception as exc:
            # audit owns REQUIRED/BEST_EFFORT; propagated failures must retain
            # the login endpoint's service-unavailable contract.
            raise ServiceUnavailableError("Authentication audit service unavailable") from exc

    async def login(
        self,
        username: str,
        password: str,
        response: Any = None,
        request: Any = None,
        db: AsyncSession | None = None,
        redis: Redis | None = None,
        *,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        """Authenticate user and generate tokens.

        Parameters
        ----------
        username : str
            Username or email
        password : str
            User password
        response : Response
            FastAPI response object for setting cookies
        request : Request
            FastAPI request object for audit logging
        db : AsyncSession
            Database session
        redis : Redis
            Redis client for account lockout

        Returns
        -------
        dict[str, str]
            Access token and token type

        Raises
        ------
        UnauthorizedError
            If credentials are invalid or account is locked
        """
        if db is None:
            raise ServiceUnavailableError("Database session is required")
        if redis is None:
            raise ServiceUnavailableError("Redis client is required")
        # SECURITY FIX: Normalize username for consistent lockout tracking
        # Prevents bypass via case variations (e.g., User@example.com vs user@example.com)
        normalized_username = username.lower().strip()

        lockout = self.lockout
        # SEC-08: Resolve account before lockout check to key on user ID (preventing DOS and split counters).
        # This is a cached directory read, not bcrypt, so CPU cost stays low.
        # NOT wrapped in try/except: failing loud prevents reintroducing SEC-08 on DB hiccups.
        auth_info = await self._resolve_user_auth_info(normalized_username, db)
        # A3 pattern: the directory seam may hand back a model or a dict.
        resolved_user_id = get_user_attr(auth_info, "id") if auth_info is not None else None
        if await lockout.is_locked(redis, normalized_username, user_id=resolved_user_id):
            await self._publish_login_audit(
                request, username, False, reason="account_locked", ip_address=ip_address, user_agent=user_agent
            )
            logger.info(
                "login_locked",
                submitted=normalized_username,
                resolved_user_id=resolved_user_id,
                charged_key=lockout.resolve_key(redis, resolved_user_id, normalized_username),
            )
            raise UnauthorizedError("Wrong username, email or password.")

        # Authenticate (this takes time due to bcrypt)
        # SECURITY FIX: Use normalized_username (already computed for lockout key)
        # to ensure the credential lookup and lockout tracking operate on the same form.
        # The snapshot resolved above (for the lockout key) is handed over, so the
        # password check reads the SAME row version the lockout decision saw.
        user = await self.authenticate_user(
            username_or_email=normalized_username,
            password=password,
            db=db,
            auth_info=auth_info,
        )

        if not user:
            # Charge `resolved_user_id` on wrong passwords for real accounts, even though auth fails.
            # If the account doesn't exist, `resolve_key` charges the identifier to prevent
            # brute-force guessing from getting cheaper.
            charged_user_id = resolved_user_id
            key = lockout.resolve_key(redis, charged_user_id, normalized_username)
            attempts = await lockout.record_failed_attempt_for_key(redis, key)
            await self._publish_login_audit(
                request, username, False, reason="invalid_credentials", ip_address=ip_address, user_agent=user_agent
            )
            logger.info(
                "login_failed_attempt",
                submitted=normalized_username,
                resolved_user_id=resolved_user_id,
                charged_key=key,
                attempts=attempts,
            )
            raise UnauthorizedError("Wrong username, email or password.")
        if not user.get("is_active", False):
            await self._publish_login_audit(
                request, username, False, reason="account_inactive", ip_address=ip_address, user_agent=user_agent
            )
            raise UnauthorizedError("User account is no longer active.")

        # G-2: Clear failed attempts on success in a single roundtrip.
        # A Redis blip must never 500 a valid login—clearing is hygiene, not auth.
        # Stale counters self-heal via TTL and fail closed on the next pre-auth check.
        try:
            await lockout.clear(redis, normalized_username, user_id=resolved_user_id)
        except Exception as e:
            logger.warning("lockout_clear_failed", username=normalized_username, error=str(e))

        # Check if MFA is enabled for this user
        from src.app.modules.auth.services.mfa import get_mfa_service

        mfa_service = get_mfa_service()
        mfa_response = await mfa_service.challenge_if_required(
            user, db, redis=redis, ip_address=ip_address or (get_client_ip(request) if request else None)
        )

        if mfa_response is not None:
            # P1-A (25.2): Emit a distinct MFA-challenge audit action rather than
            # auth.login(success=True) so incomplete/abandoned MFA challenges are
            # never counted as completed logins (TokenIssuer emits auth.login once
            # MFA verification succeeds).
            await self._publish_login_audit(
                request,
                username,
                True,
                tenant_id=user["tenant_id"],
                user_id=user["id"],
                reason="mfa_required",
                action="auth.mfa_challenge_issued",
                ip_address=ip_address,
                user_agent=user_agent,
            )

            return mfa_response.model_dump()

        return await self._generate_auth_tokens(
            user, response, request, username, ip_address=ip_address, user_agent=user_agent
        )

    async def _generate_auth_tokens(
        self,
        user: dict[str, Any],
        response: Any = None,
        request: Any = None,
        username: str = "",
        *,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        """Generate access and refresh tokens, set cookies, register session.

        Args:
            user: Authenticated user data dict.
            response: FastAPI response object for setting cookies.
            request: FastAPI request object for session tracking.
            username: Original username for audit logging.

        Returns:
            dict with access_token and token_type.
        """
        issued = await TokenIssuer.issue_session(
            user,
            channel="password",
            request=request,
            response=response,
            subject=user["username"],
        )

        # P2-#8: success-path login audit now lives at the TokenIssuer seam
        # (auth.login_issued event); failure-path audits below remain here
        # because they occur before issuance.

        return issued.access_response()

    async def _consume_rotated_refresh_marker(
        self,
        old_jti: str,
        raw: Any,
        *,
        db: AsyncSession | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        """Revoke a rotated token family when its marker is replayed."""
        try:
            marker = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
            user_id = marker["user_id"]
            session_id = marker["sid"]
            new_jti = marker["new_jti"]
            new_exp = float(marker["new_exp"])
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            logger.warning("malformed refresh rotation marker", jti=old_jti, error=str(e))
            return

        # Reuse confirmed — revoke the family best-effort, then reject.
        try:
            from datetime import UTC
            from datetime import datetime as dt

            from src.app.core.security.session_manager import session_manager as global_session_manager
            from src.app.core.security.token_blacklist_cache import add_token_to_blacklist

            if session_id:
                await global_session_manager.invalidate_session(user_id, session_id)
            await add_token_to_blacklist(f"jti:{new_jti}", dt.fromtimestamp(new_exp, tz=UTC))
        except Exception as e:
            logger.warning("refresh-reuse family revocation best-effort failed", error=str(e))

        # P0-B (25.1): Bump token_version across the entire user session family
        # so any descendant refresh tokens (T1 -> T2 -> T3) can never revive the session.
        if db is not None:
            try:
                from src.app.modules.users.session_invalidation import (
                    InvalidationReason,
                    invalidate_user_sessions,
                )

                await invalidate_user_sessions(
                    db,
                    [user_id],
                    reason=InvalidationReason.CREDENTIAL_CHANGE,
                    tenant_id=None,
                    commit=True,
                )
            except Exception as e:
                logger.warning("refresh-reuse token_version bump failed", user_id=user_id, error=str(e))

        await audit(
            action="auth.refresh_token_reuse_detected",
            entity_type="session",
            entity_id=str(session_id),
            tenant_id=None,
            user_id=user_id,
            details={"rotated_jti": old_jti, "revoked_jti": new_jti},
            ip_address=ip_address,
            user_agent=user_agent,
            guarantee=AuditGuarantee.BEST_EFFORT,
        )
        raise UnauthorizedError("Invalid refresh token.")

    async def _reject_reused_refresh_token(
        self,
        refresh_token: str,
        *,
        db: AsyncSession | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        """Kill the token family if a rotated refresh token is replayed.

        Every successful rotation stores ``refresh_rotated:{old_jti}``. A
        token whose jti carries that marker was already rotated once, so
        presenting it again means the old token was stolen: invalidate the
        session, blacklist the replacement token, bump token_version, audit,
        and reject with the same message as an invalid token (no oracle).
        """
        from src.app.core.cache.client import cache_client
        from src.app.core.security.jwt_utils import extract_jti_unverified

        old_jti = extract_jti_unverified(refresh_token)
        if not old_jti:
            return  # unverifiable here; verify_token below rejects it
        try:
            raw = await cache_client.get_strict(f"refresh_rotated:{old_jti}")
        except Exception as e:
            # P2-3: Redis loss previously logged at DEBUG, degrading theft detection
            # from full session termination to single-token rejection. The stolen token is
            # blocked by DB revocation, but attacker replacement tokens stay valid until expiry.
            # Since theft degradation is alertable, this logs at WARNING.
            logger.warning("refresh reuse-marker lookup failed", error=str(e))
            return
        if not raw:
            # The normal case: this jti was never rotated, so there is no
            # marker. Returning quietly is correct — and required, because
            # falling through would treat None as a corrupt marker and warn on
            # every ordinary refresh.
            return
        await self._consume_rotated_refresh_marker(
            old_jti, raw, db=db, ip_address=ip_address, user_agent=user_agent
        )

    async def refresh_access_token(
        self,
        refresh_token: str | None,
        response: Any = None,
        db: AsyncSession | None = None,
        request: Any = None,
        *,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        """Refresh access token using refresh token.

        Implements rotation: invalidates old refresh token and issues a new one.
        Includes absolute session lifetime check to prevent indefinite refresh.
        """
        if db is None:
            raise ServiceUnavailableError("Database session is required")
        if not refresh_token:
            raise UnauthorizedError("Refresh token missing.")

        # P2-1: refresh-reuse detection — a rotated token presented again
        # means theft; revoke the whole family before any other check. Decode
        # once so the Redis preflight can fuse the rotation marker, blacklist
        # and token-version reads into one round trip.
        from src.app.core.cache import build_tenant_key
        from src.app.core.security.jwt_utils import decode_verified_token

        decoded_payload = await decode_verified_token(refresh_token)
        preflight: tuple[bool, str | None, str | None] | None = None
        preflight_payload: dict[str, Any] | None = None
        if (
            isinstance(decoded_payload, dict)
            and decoded_payload.get("token_type") == TokenType.REFRESH.value
            and isinstance(decoded_payload.get("sub"), str)
            and isinstance(decoded_payload.get("jti"), str)
        ):
            old_jti = decoded_payload["jti"]
            normalized_subject = decoded_payload["sub"].lower().strip()
            version_key = build_tenant_key(
                f"user:{normalized_subject}:token_version", decoded_payload.get("tenant_id")
            )
            marker_key = f"refresh_rotated:{old_jti}"
            preflight_payload = decoded_payload
            try:
                preflight = await check_refresh_preflight(old_jti, version_key, marker_key)
            except Exception as e:
                logger.warning("refresh preflight failed", error=str(e))

        if preflight is not None and preflight_payload is not None:
            blacklisted, version_raw, marker_raw = preflight
            if marker_raw:
                await self._consume_rotated_refresh_marker(
                    preflight_payload["jti"], marker_raw, db=db, ip_address=ip_address, user_agent=user_agent
                )
            user_data = await verify_refresh_token_preflighted(
                refresh_token, db, payload=preflight_payload, prefetched=(blacklisted, version_raw)
            )
        else:
            await self._reject_reused_refresh_token(
                refresh_token, db=db, ip_address=ip_address, user_agent=user_agent
            )
            user_data = await verify_token(refresh_token, TokenType.REFRESH, db)
        if not user_data:
            raise UnauthorizedError("Invalid refresh token.")

        # SECURITY FIX: Check absolute session expiration to enforce maximum session lifetime
        # Use absolute_exp from already-verified token (avoid double JWT decode)
        absolute_exp = user_data.absolute_exp
        if absolute_exp:
            from datetime import UTC
            from datetime import datetime as dt

            if dt.fromtimestamp(absolute_exp, tz=UTC) < dt.now(UTC):
                raise UnauthorizedError(
                    "Session expired. Please log in again.",
                )

        # Fetch user with tier for Zero-DB rate limiting
        # Use UserService to benefit from auth info caching
        db_user = await self._resolve_user_auth_info(user_data.username_or_email, db)

        # A1 SECURITY FIX: Block token refresh for deleted, non-existent, or inactive users
        if not db_user or db_user.get("is_deleted", False) or not db_user.get("is_active", False):
            raise UnauthorizedError("User account is no longer active.")

        # A2/A3: recover the OLD refresh payload so rotation can carry forward
        # absolute_exp, original iat and the stable sid.
        #
        # §9 FIX: this used to call `decode_jwt_token(refresh_token)` — a SECOND
        # full signature verification of a token `verify_token` had just
        # verified (only failures are cached, so a valid token always paid it
        # twice). `TokenData.raw_payload` carries the verified dict, so the
        # second decode is gone. The fallback keeps the old behaviour for any
        # TokenData built without it (a test double, or a future construction
        # site), so this cannot silently produce an empty payload.
        old_refresh_payload = user_data.raw_payload
        if not isinstance(old_refresh_payload, dict):
            from src.app.core.security.jwt_utils import decode_jwt_token

            old_refresh_payload = await decode_jwt_token(refresh_token) or {}

        # P2-1: bind the refresh token to the user's tenant. Enforced only
        # when both sides carry a tenant (legacy tokens may lack the claim).
        payload_tenant = old_refresh_payload.get("tenant_id")
        user_tenant = db_user.get("tenant_id")
        if payload_tenant is not None and user_tenant is not None and str(payload_tenant) != str(user_tenant):
            raise UnauthorizedError("Invalid refresh token.")

        # P0-B (25.1): Verify the carried session has not been evicted or revoked
        # before rotating tokens; otherwise rotate_session would resurrect it.
        raw_sid = old_refresh_payload.get("sid")
        carried_sid = raw_sid if isinstance(raw_sid, str) and raw_sid else (
            user_data.sid if isinstance(user_data.sid, str) and user_data.sid else None
        )
        if carried_sid:
            from src.app.core.security.session_manager import session_manager as global_session_manager

            fail_mode = settings.auth.SESSION_REGISTRATION_FAIL_MODE
            if global_session_manager.redis_client is None:
                if fail_mode == "fail_closed":
                    raise UnauthorizedError("Session has been revoked.")
            else:
                raw_exp = old_refresh_payload.get("exp") or user_data.exp
                jwt_exp = float(raw_exp) if isinstance(raw_exp, int | float) else None
                # P1-12: Pass jwt_exp unconditionally; is_session_valid() already enforces
                # TOKEN_CACHE_FAILURE_MODE identically across access and refresh paths.
                session_ok = await global_session_manager.is_session_valid(
                    db_user["id"],
                    str(carried_sid),
                    jwt_exp=jwt_exp,
                )
                if not session_ok:
                    raise UnauthorizedError("Session has been revoked.")

        # token_version is already enforced by verify_token() above. We skip a redundant DB
        # re-check here; newer versions will be handled on the next refresh.
        # JWT claims include: tier (Zero-DB rate limiting), token_version (session invalidation),
        # and tenant_id (tenant isolation).
        token_data = TokenIssuer.build_token_data(subject=user_data.username_or_email, user=db_user or {})

        # The rotation tail (lock → pair → blacklist → marker → session → cookie → audit)
        # lives behind the TokenIssuer seam; only pre-checks stay here.
        # The seam handles the cookie via a threaded response, so the router no longer writes it.
        issued = await TokenIssuer.rotate_session(
            token_data=token_data,
            old_refresh_payload=old_refresh_payload,
            old_refresh_token=refresh_token,
            user=db_user,
            db=db,
            request=request,
            response=response,
            device_label=user_agent,
        )

        return issued.access_response()

    async def logout(
        self,
        access_token: str | None,
        refresh_token: str | None,
        response: Any = None,
        request: Any = None,
        db: AsyncSession | None = None,
        *,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        """Logout user by blacklisting tokens.

        Parameters
        ----------
        access_token : str | None
            Access token to blacklist
        refresh_token : Optional[str]
            Refresh token from cookie
        response : Response
            FastAPI response object for deleting cookies
        request : Request
            FastAPI request object for audit logging
        db : AsyncSession
            Database session

        Returns
        -------
        dict[str, Any]
            Success message plus ``session_revoked`` flag so callers can
            distinguish full vs partial (tokens blacklisted, session
            registry untouched) logout. The HTTP layer exposes only
            ``message`` via LogoutResponse; direct callers see both keys.

        Raises
        ------
        UnauthorizedError
            If neither access nor refresh token is provided, or a token is invalid
        """
        if db is None:
            raise ServiceUnavailableError("Database session is required")
        if not access_token and not refresh_token:
            raise UnauthorizedError("No token provided.")

        user_data = None
        if access_token:
            try:
                user_data = await verify_token(access_token, TokenType.ACCESS, db)
            except (UnauthorizedError, ExpiredSignatureError):
                pass  # Token expired or invalid, proceed with logout anyway

        # P1-2: a cookie-only logout presents no access token, so user_data
        # stayed None and the session-revocation leg was skipped entirely. The
        # refresh token carries the same sid claim, so resolve identity from it
        # to reach the session registry.
        if user_data is None and refresh_token:
            try:
                user_data = await verify_token(refresh_token, TokenType.REFRESH, db)
            except (UnauthorizedError, ExpiredSignatureError):
                pass  # Unusable refresh token: session revocation is skipped

        try:
            await blacklist_tokens(access_token=access_token, refresh_token=refresh_token, db=db)
        except JWTError as e:
            logger.error("logout_jwt_error", error=str(e))
            raise UnauthorizedError("Invalid token.") from e

        from src.app.core.security.login_helpers import clear_refresh_cookies

        if response is not None:
            clear_refresh_cookies(response)

        db_user, session_revoked = await self._revoke_session(access_token, user_data, db, refresh_token=refresh_token)

        # Audit log logout — reuse db_user from session invalidation (saves 1 DB query)
        username = user_data.username_or_email if user_data else "unknown"
        user_id_val = db_user["id"] if db_user else None
        tenant_id_val = db_user.get("tenant_id") if db_user else None
        # P0-C (42.1) / P1-12: Publish auth.logout webhook event via publish_strict so
        # ARQ/Redis enqueue failures surface into the warning log rather than being
        # silently discarded by publish().
        if tenant_id_val is not None:
            try:
                from redis.exceptions import RedisError

                from src.app.core.events import EventPriority, event_bus

                await event_bus.publish_strict(
                    "auth.logout",
                    {
                        "user_id": user_id_val,
                        "username": username,
                        "tenant_id": str(tenant_id_val),
                        "session_revoked": session_revoked,
                    },
                    priority=EventPriority.NORMAL,
                )
            except (RedisError, OSError, RuntimeError, TimeoutError) as event_err:
                logger.warning("auth_logout_event_publish_failed", user_id=user_id_val, error=str(event_err))
        await audit(
            action="auth.logout",
            entity_type="user",
            entity_id=user_id_val,
            tenant_id=tenant_id_val,
            user_id=user_id_val,
            # A10: Tracks two independent legs for the P1-2 contract:
            # - success (primary token blacklist): True here since failures raise earlier.
            # - session_revoked (secondary Redis session): False means a partial logout (dead tokens,
            #   stale session until TTL). The audit carries both to avoid hiding partial cases.
            details={
                "username": username,
                "success": True,
                "session_revoked": session_revoked,
            },
            ip_address=ip_address or (get_client_ip(request) if request else None),
            user_agent=user_agent or (request.headers.get("user-agent") if hasattr(request, "headers") else None),
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

        return {"message": "Logged out successfully", "session_revoked": session_revoked}
