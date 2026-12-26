"""JWT token verification policy, singleflight DB fallbacks, and subject log hashing (P4.2.3)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from cachetools import TTLCache
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.config import settings
from src.app.core.db.crud_token_blacklist import crud_token_blacklist
from src.app.core.logger import get_logger
from src.app.core.schemas import TokenData
from src.app.core.security.encoding import TokenType, _jwt_svc_attr
from src.app.core.security.token_blacklist_cache import (
    check_blacklist_and_token_version,
    is_token_blacklisted,
)

# Positive-only in-memory DB fallback cache (negative stays uncached for tenant-scoped tokens).
_db_fallback_cache: TTLCache[str, bool] = TTLCache(maxsize=10000, ttl=300)
# P2 (R0-16): Short-TTL (5s) negative memoization ONLY for tenant-less tokens
# (e.g. superuser tokens without tenant_id) during Redis outages so bursts do
# not insert an rls_audit_log row on every single request.
_db_fallback_tenantless_clean_cache: TTLCache[str, bool] = TTLCache(maxsize=4096, ttl=5.0)
_tenantless_clean_epoch: int = 0
_in_flight_db_checks: dict[str, asyncio.Task[bool]] = {}
_db_fallback_lock = asyncio.Lock()


def get_tenantless_clean_epoch() -> int:
    """Return the process-local invalidation epoch for tenant-less DB fallback memoization."""
    return _tenantless_clean_epoch


def bump_tenantless_clean_epoch() -> int:
    """Advance the tenant-less clean-cache epoch so in-flight DB reads skip stale negative memoization."""
    global _tenantless_clean_epoch
    _tenantless_clean_epoch += 1
    return _tenantless_clean_epoch


# Singleflight deduplication for token_version DB lookups on Redis miss.
_in_flight_token_version: dict[str, asyncio.Task[int | None]] = {}
_token_version_lock = asyncio.Lock()

_jwt_logger = get_logger("src.app.core.security.jwt_service")

_LOG_SUBJECT_DOMAIN = "saas-log-subject-v1"


@lru_cache(maxsize=1)
def _log_subject_pepper() -> bytes:
    """HMAC pepper bound to the log-subject domain (never reused for stored token digests)."""
    cfg = _jwt_svc_attr("settings", settings)
    return f"{_LOG_SUBJECT_DOMAIN}:{cfg.SECRET_KEY.get_secret_value()}".encode()


def subject_log_ref(subject: str | None) -> str:
    """Stable, non-reversible 16-hex log reference for a user subject (PII-safe)."""
    if not subject:
        return "anonymous"
    return hmac.new(_log_subject_pepper(), subject.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def _resolve_blacklist_tenant_id(token: str, explicit_tenant_id: str | None) -> str | None:
    """Resolve a valid UUID tenant_id string for RLS-scoped blacklist DB lookup."""
    from uuid import UUID

    candidate: Any = explicit_tenant_id
    if candidate is None and token:
        from src.app.core.security.jwt_utils import extract_claim_unverified

        candidate = extract_claim_unverified(token, "tenant_id")
    if candidate is None:
        return None
    try:
        return str(UUID(str(candidate)))
    except (ValueError, TypeError):
        return None


async def _check_db_fallback(
    jti: str | None,
    token: str,
    tenant_id: str | None = None,
) -> bool | None:
    """Singleflight DB blacklist lookup during Redis outage (runs on its own short-lived session).

    P0-B (16.4): ``token_blacklist`` is protected by PostgreSQL FORCE ROW LEVEL
    SECURITY. On tenant-exempt routes (``NO_TENANT``), a raw ``local_session()``
    checkout sets ``app.current_tenant_id = ''``, hiding all rows and returning
    ``False`` for revoked tokens. Bind ``rls_context`` from the token's
    ``tenant_id`` claim when present, or use an audited ``bypass_rls`` when
    absent (e.g. tenant-less superuser tokens).
    """
    fallback_cache = _jwt_svc_attr("_db_fallback_cache", _db_fallback_cache)
    tenantless_clean_cache = _jwt_svc_attr(
        "_db_fallback_tenantless_clean_cache", _db_fallback_tenantless_clean_cache
    )
    in_flight = _jwt_svc_attr("_in_flight_db_checks", _in_flight_db_checks)
    lock = _jwt_svc_attr("_db_fallback_lock", _db_fallback_lock)
    crud = _jwt_svc_attr("crud_token_blacklist", crud_token_blacklist)
    log = _jwt_svc_attr("_jwt_logger", _jwt_logger)

    try:
        cache_key = jti if jti else token
        if cache_key in fallback_cache:
            return bool(fallback_cache[cache_key])

        resolved_tenant_id = _resolve_blacklist_tenant_id(token, tenant_id)
        if resolved_tenant_id is None and cache_key in tenantless_clean_cache:
            return False

        async with lock:
            if cache_key in fallback_cache:
                return bool(fallback_cache[cache_key])
            if cache_key in in_flight:
                task = in_flight[cache_key]
            else:

                async def _check_db() -> bool:
                    from src.app.core.db.database import local_session
                    from src.app.core.db.rls import bypass_rls, rls_context

                    # Snapshot the invalidation epoch BEFORE reading DB so any
                    # revocation that lands while this singleflight query is in
                    # flight prevents stale negative memoization for all waiters.
                    epoch_before = _tenantless_clean_epoch
                    async with local_session() as session:
                        scope_cm = (
                            rls_context(session, resolved_tenant_id)
                            if resolved_tenant_id is not None
                            else bypass_rls(session, reason="Token blacklist DB fallback lookup")
                        )
                        async with scope_cm:
                            _is_bl = False
                            if jti:
                                _is_bl = await crud.exists(session, token=f"jti:{jti}")
                            if not _is_bl:
                                _is_bl = await crud.exists(session, token=token)
                    if not _is_bl and resolved_tenant_id is None and _tenantless_clean_epoch == epoch_before:
                        tenantless_clean_cache[cache_key] = True
                    return _is_bl

                task = asyncio.create_task(_check_db())
                in_flight[cache_key] = task

                def _cleanup_in_flight(done_task: asyncio.Task[bool], _key: str = cache_key) -> None:
                    # P1 (R0-25): Remove from singleflight map only when the shared
                    # task actually completes, and retrieve any unhandled exception
                    # so a detached shielded task never leaks "Task exception was never retrieved".
                    if in_flight.get(_key) is done_task:
                        del in_flight[_key]
                    if not done_task.cancelled():
                        task_exc = done_task.exception()
                        if task_exc is not None:
                            log.error(
                                "DB fallback background task failed during token verification.",
                                error=str(task_exc),
                            )

                task.add_done_callback(_cleanup_in_flight)

        try:
            is_blacklisted = bool(await asyncio.shield(task))
            if is_blacklisted:
                fallback_cache[cache_key] = True
                tenantless_clean_cache.pop(cache_key, None)
            return is_blacklisted
        finally:
            async with lock:
                if task.done() and in_flight.get(cache_key) is task:
                    del in_flight[cache_key]
    except Exception as e:
        log.error("DB fallback failed during token verification. Failing closed.", error=str(e))
        return None


async def _load_token_version(cache_key: str, username_or_email: str) -> int | None:
    """Singleflight DB lookup for a user's ``token_version`` with Redis NX backfill."""
    log = _jwt_svc_attr("_jwt_logger", _jwt_logger)
    resolve_lookup = _jwt_svc_attr("_resolve_token_version_lookup", None)
    lookup = resolve_lookup() if resolve_lookup is not None else None
    if lookup is None:
        from src.app.shared.exceptions import ServiceUnavailableError

        log.error("token_version_lookup_unwired", user_ref=subject_log_ref(username_or_email))
        raise ServiceUnavailableError("Token version service unavailable")
    version: int | None = await lookup(username_or_email)
    if version is None:
        return None
    try:
        from src.app.core.cache.client import cache_client

        await cache_client.set_nx(cache_key, str(version), ttl=300)
    except Exception as e:
        log.warning(
            "token_version_cache_write_error", error=str(e), user_ref=subject_log_ref(username_or_email)
        )
    return version


async def is_token_revoked(token: str, jti: str | None, db: AsyncSession) -> bool:
    """Single fail-closed revocation oracle (Redis -> singleflight DB fallback -> fail-closed)."""
    check_cache = _jwt_svc_attr("is_token_blacklisted", is_token_blacklisted)
    db_fallback = _jwt_svc_attr("_check_db_fallback", _check_db_fallback)
    log = _jwt_svc_attr("_jwt_logger", _jwt_logger)

    cache_result = await check_cache(token, jti=jti)
    if cache_result is True:
        return True
    if cache_result is False:
        return False
    log.warning(
        "Redis unavailable for token blacklist check, falling back to DB. Restore Redis ASAP for optimal security."
    )
    db_result = await db_fallback(jti, token)
    return db_result is None or db_result is True


async def verify_token(token: str, expected_token_type: TokenType, db: AsyncSession) -> TokenData | None:
    """Decode signature locally first, then enforce revocation, token_version, and absolute_exp."""
    from src.app.core.security.jwt_utils import decode_verified_token

    payload = await decode_verified_token(token)
    if payload is None:
        return None
    return await _verify_decoded_token(payload, token, expected_token_type, db)


async def verify_refresh_token_preflighted(
    token: str,
    db: AsyncSession,
    *,
    payload: dict[str, Any],
    prefetched: tuple[bool, str | None] | None,
) -> TokenData | None:
    """Verify an already-decoded refresh token using prefetched Redis blacklist/version results."""
    return await _verify_decoded_token(payload, token, TokenType.REFRESH, db, prefetched=prefetched)


def _parse_prefetched_cached_version(
    prefetched: tuple[bool, str | None], username_or_email: str
) -> tuple[bool, int | None]:
    log = _jwt_svc_attr("_jwt_logger", _jwt_logger)
    blacklisted, cached_value = prefetched
    if blacklisted or cached_value is None:
        return blacklisted, None
    try:
        return False, int(cached_value)
    except Exception as e:
        log.warning(
            "token_version_cache_read_error", error=str(e), user_ref=subject_log_ref(username_or_email)
        )
        return False, None


async def _verify_decoded_token(
    payload: dict[str, Any],
    token: str,
    expected_token_type: TokenType,
    db: AsyncSession,
    *,
    prefetched: tuple[bool, str | None] | None = None,
) -> TokenData | None:
    fused_check = _jwt_svc_attr("check_blacklist_and_token_version", check_blacklist_and_token_version)
    revoked_fn = _jwt_svc_attr("is_token_revoked", is_token_revoked)
    load_ver_fn = _jwt_svc_attr("_load_token_version", _load_token_version)
    in_flight_ver = _jwt_svc_attr("_in_flight_token_version", _in_flight_token_version)
    ver_lock = _jwt_svc_attr("_token_version_lock", _token_version_lock)
    log = _jwt_svc_attr("_jwt_logger", _jwt_logger)

    username_or_email: str | None = payload.get("sub")
    token_type: str | None = payload.get("token_type")
    tier_id: int | None = payload.get("tier_id")
    jti: str | None = payload.get("jti")

    if username_or_email is None or token_type != expected_token_type:
        return None

    token_version: int | None = payload.get("token_version")
    cached_version: int | None = None
    if token_version is None and prefetched is not None:
        if prefetched[0]:
            return None
    elif token_version is None and await revoked_fn(token, jti, db):
        return None
    if token_version is not None:
        tenant_id = payload.get("tenant_id")
        from src.app.core.cache import build_tenant_key
        from src.app.core.cache.client import cache_client

        # Normalize subject to match session_invalidation's lowercased cache key.
        normalized_subject = username_or_email.lower().strip()
        cache_key = build_tenant_key(f"user:{normalized_subject}:token_version", tenant_id)

        if prefetched is not None:
            blacklisted, cached_version = _parse_prefetched_cached_version(prefetched, username_or_email)
            if blacklisted:
                return None
        else:
            try:
                fused_result = await fused_check(token, jti, cache_key)
            except Exception as e:
                log.warning(
                    "token_version_fused_read_error", error=str(e), user_ref=subject_log_ref(username_or_email)
                )
                fused_result = None
            if fused_result is not None:
                blacklisted, cached_value = fused_result
                if blacklisted:
                    return None
                if cached_value is not None:
                    try:
                        cached_version = int(cached_value)
                    except Exception as e:
                        log.warning(
                            "token_version_cache_read_error",
                            error=str(e),
                            user_ref=subject_log_ref(username_or_email),
                        )
            else:
                if await revoked_fn(token, jti, db):
                    return None
                try:
                    cached_value = await cache_client.get_strict(cache_key)
                    if cached_value is not None:
                        cached_version = int(cached_value)
                except Exception as e:
                    log.warning(
                        "token_version_cache_read_error",
                        error=str(e),
                        user_ref=subject_log_ref(username_or_email),
                    )

        if cached_version is not None:
            if cached_version != token_version:
                return None
        else:
            async with ver_lock:
                task = in_flight_ver.get(cache_key)
                if task is None:
                    task = asyncio.create_task(load_ver_fn(cache_key, username_or_email))
                    in_flight_ver[cache_key] = task
            try:
                db_version = await task
            except Exception as e:
                log.error(
                    "token_version lookup failed, rejecting",
                    error=str(e),
                    user_ref=subject_log_ref(username_or_email),
                )
                return None
            finally:
                async with ver_lock:
                    if in_flight_ver.get(cache_key) is task:
                        del in_flight_ver[cache_key]
            if db_version != token_version:
                return None

    absolute_exp: float | None = payload.get("absolute_exp")
    if absolute_exp is not None and absolute_exp < datetime.now(UTC).timestamp():
        log.info("Token absolute expiration reached")
        return None

    return TokenData(
        username_or_email=username_or_email,
        jti=jti,
        tier_id=tier_id,
        absolute_exp=absolute_exp,
        exp=payload.get("exp"),
        token_version=token_version or 0,
        sid=payload.get("sid") or jti,
        iat=payload.get("iat"),
        raw_payload=payload,
    )


__all__ = [
    "_check_db_fallback",
    "_db_fallback_cache",
    "_db_fallback_lock",
    "_db_fallback_tenantless_clean_cache",
    "_in_flight_db_checks",
    "_in_flight_token_version",
    "_load_token_version",
    "_log_subject_pepper",
    "_parse_prefetched_cached_version",
    "_token_version_lock",
    "_verify_decoded_token",
    "bump_tenantless_clean_epoch",
    "get_tenantless_clean_epoch",
    "is_token_revoked",
    "subject_log_ref",
    "verify_refresh_token_preflighted",
    "verify_token",
]
