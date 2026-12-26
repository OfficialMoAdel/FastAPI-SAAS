"""JWT token blacklisting and revocation persistence (P4.2.3)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from jwt.exceptions import PyJWTError as JWTError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.db.token_blacklist import TokenBlacklist
from src.app.core.logger import get_logger
from src.app.core.security.encoding import _jwt_svc_attr
from src.app.core.security.token_blacklist_cache import (
    add_token_to_blacklist,
    add_tokens_to_blacklist,
)
from src.app.core.security.verification import (
    _db_fallback_tenantless_clean_cache,
    bump_tenantless_clean_epoch,
    subject_log_ref,
)

_jwt_logger = get_logger("src.app.core.security.jwt_service")


def _evict_tenantless_clean_cache(jti: str | None, token: str) -> None:
    """Bump epoch and drop negative DB-fallback memoization entries on revocation (Wave 2 P2-4 / P0-4)."""
    bump_tenantless_clean_epoch()
    clean_cache = _jwt_svc_attr(
        "_db_fallback_tenantless_clean_cache", _db_fallback_tenantless_clean_cache
    )
    if jti:
        clean_cache.pop(jti, None)
    clean_cache.pop(token, None)


# Postgres SQLSTATE (23505) and SQLite fallback marker for unique-index duplicate detection.
_UNIQUE_VIOLATION_SQLSTATE = "23505"
_UNIQUE_VIOLATION_WITHOUT_SQLSTATE = "UNIQUE constraint failed"


async def _resolve_tenant_id_for_token(payload: dict[str, Any], db: AsyncSession) -> Any | None:
    """Resolve ``tenant_id`` from JWT payload, active tenant context, or registered user lookup."""
    log = _jwt_svc_attr("_jwt_logger", _jwt_logger)
    resolve_lookup = _jwt_svc_attr("_resolve_user_tenant_lookup", None)

    tenant_id = payload.get("tenant_id")
    if tenant_id:
        return tenant_id

    from src.app.core.tenancy.context import get_current_tenant

    tenant = get_current_tenant()
    if tenant:
        return tenant.id

    sub = payload.get("sub")
    tenant_lookup = resolve_lookup() if resolve_lookup is not None else None
    if sub and tenant_lookup is not None:
        return await tenant_lookup(sub, db)

    if sub:
        log.warning("user_tenant_lookup_unwired", user_ref=subject_log_ref(sub))
    return None


def _is_duplicate_blacklist_violation(exc: IntegrityError) -> bool:
    """Return True only when ``IntegrityError`` represents a unique-index duplicate (not FK/NOT NULL)."""
    original = getattr(exc, "orig", None)
    if original is None:
        return False
    sqlstate: str | None = getattr(original, "sqlstate", None)
    if sqlstate is not None:
        return sqlstate == _UNIQUE_VIOLATION_SQLSTATE
    return _UNIQUE_VIOLATION_WITHOUT_SQLSTATE in str(original)


async def blacklist_tokens(
    access_token: str | None,
    refresh_token: str | None,
    db: AsyncSession,
    access_payload: dict[str, Any] | None = None,
    refresh_payload: dict[str, Any] | None = None,
) -> None:
    """Blacklist access and refresh tokens in DB and Redis (always writes Redis on exit)."""
    log = _jwt_svc_attr("_jwt_logger", _jwt_logger)
    add_many_fn = _jwt_svc_attr("add_tokens_to_blacklist", add_tokens_to_blacklist)
    resolve_tenant_fn = _jwt_svc_attr("_resolve_tenant_id_for_token", _resolve_tenant_id_for_token)
    blacklist_model = _jwt_svc_attr("TokenBlacklist", TokenBlacklist)

    tokens_for_cache: list[tuple[str, datetime]] = []
    staged_rows: list[Any] = []
    evict_targets: list[tuple[str | None, str]] = []
    tokens_and_payloads = [
        (access_token, access_payload),
        (refresh_token, refresh_payload),
    ]

    for token, payload in tokens_and_payloads:
        if not token:
            continue
        from src.app.core.security.jwt_utils import decode_verified_token

        try:
            if not payload:
                payload = await decode_verified_token(token)
            if payload is None:
                continue
            exp_timestamp = payload.get("exp")
            jti = payload.get("jti")
            tenant_id = payload.get("tenant_id")
            evict_targets.append((jti, token))
            _evict_tenantless_clean_cache(jti, token)

            if exp_timestamp is not None:
                expires_at = datetime.fromtimestamp(exp_timestamp, tz=UTC)
                try:
                    if not tenant_id:
                        try:
                            tenant_id = await resolve_tenant_fn(payload, db)
                        except Exception as e:
                            log.warning("tenant_resolution_failed_for_blacklist", error=str(e))
                            tenant_id = None
                        if not tenant_id:
                            log.warning("Could not determine tenant_id for token blacklisting")
                            cache_key = f"jti:{jti}" if jti else token
                            tokens_for_cache.append((cache_key, expires_at))
                            continue

                    if isinstance(tenant_id, str):
                        tenant_id = UUID(tenant_id)

                    staged_rows.append(blacklist_model(token=token, expires_at=expires_at, tenant_id=tenant_id))

                    if jti:
                        jti_key = f"jti:{jti}"
                        staged_rows.append(blacklist_model(token=jti_key, expires_at=expires_at, tenant_id=tenant_id))
                        cache_key = jti_key
                    else:
                        cache_key = token
                    tokens_for_cache.append((cache_key, expires_at))
                except Exception as e:
                    log.warning("Error preparing token for blacklist", error=str(e))
        except JWTError as e:
            log.warning("Skipping blacklist for invalid token", error=str(e))

    if staged_rows:
        try:
            # P1-3 (14.2): Flush each row inside its own savepoint so an
            # already-blacklisted access_token never rolls back refresh_token
            # or jti:refresh from PostgreSQL.
            for row in staged_rows:
                try:
                    async with db.begin_nested():
                        db.add(row)
                        await db.flush()
                except IntegrityError as exc:
                    if _is_duplicate_blacklist_violation(exc):
                        log.info("Token already blacklisted in DB (IntegrityError during flush)")
                    else:
                        await db.rollback()
                        log.error(
                            "DB blacklist flush hit a constraint that is not the duplicate-token index",
                            error=str(exc),
                        )
                        raise

            try:
                await db.commit()
            except Exception as e:
                await db.rollback()
                log.error(
                    "Failed to commit blacklisted tokens to DB; still blacklisting in cache",
                    error=str(e),
                )
        finally:
            try:
                if tokens_for_cache:
                    await add_many_fn(tokens_for_cache)
            finally:
                # Re-evict and bump epoch AFTER DB commit + Redis write (even if
                # Redis write raises during an outage) so any read that completed
                # between the pre-commit eviction and commit is purged.
                for target_jti, target_token in evict_targets:
                    _evict_tenantless_clean_cache(target_jti, target_token)
    elif tokens_for_cache:
        try:
            await add_many_fn(tokens_for_cache)
        finally:
            for target_jti, target_token in evict_targets:
                _evict_tenantless_clean_cache(target_jti, target_token)


async def blacklist_token(token: str, db: AsyncSession, payload: dict[str, Any] | None = None) -> None:
    """Blacklist a single verified token (1 DB row + unconditional hot-path Redis write)."""
    log = _jwt_svc_attr("_jwt_logger", _jwt_logger)
    add_one_fn = _jwt_svc_attr("add_token_to_blacklist", add_token_to_blacklist)
    resolve_tenant_fn = _jwt_svc_attr("_resolve_tenant_id_for_token", _resolve_tenant_id_for_token)
    blacklist_model = _jwt_svc_attr("TokenBlacklist", TokenBlacklist)

    try:
        if not payload:
            from src.app.core.security.jwt_utils import decode_verified_token

            payload = await decode_verified_token(token)
        if payload is None:
            return
        exp_timestamp = payload.get("exp")
        jti = payload.get("jti")
        tenant_id = payload.get("tenant_id")
        _evict_tenantless_clean_cache(jti, token)

        if exp_timestamp is not None:
            expires_at = datetime.fromtimestamp(exp_timestamp, tz=UTC)
            cache_key = f"jti:{jti}" if jti else token
            try:
                try:
                    if not tenant_id:
                        tenant_id = await resolve_tenant_fn(payload, db)
                    if tenant_id:
                        if isinstance(tenant_id, str):
                            tenant_id = UUID(tenant_id)
                        db.add(blacklist_model(token=cache_key, expires_at=expires_at, tenant_id=tenant_id))
                        await db.commit()
                    else:
                        log.warning("Could not determine tenant_id for token blacklisting, using Redis fallback")
                except IntegrityError as exc:
                    if _is_duplicate_blacklist_violation(exc):
                        await db.rollback()
                        log.info("Token already blacklisted in DB (IntegrityError)")
                    else:
                        await db.rollback()
                        log.error(
                            "DB blacklist insert hit a constraint that is not the duplicate-token index",
                            error=str(exc),
                        )
                        raise
                except Exception as e:
                    await db.rollback()
                    log.error(
                        "DB blacklist insert failed; still writing the Redis revocation",
                        error=str(e),
                    )
                await add_one_fn(cache_key, expires_at)
            finally:
                # Re-evict and bump epoch AFTER DB commit + Redis write so no
                # concurrent fallback read can leave a stale clean entry behind.
                _evict_tenantless_clean_cache(jti, token)
    except JWTError as e:
        log.warning("Skipping blacklist for invalid token", error=str(e))


__all__ = [
    "_UNIQUE_VIOLATION_SQLSTATE",
    "_UNIQUE_VIOLATION_WITHOUT_SQLSTATE",
    "_is_duplicate_blacklist_violation",
    "_resolve_tenant_id_for_token",
    "blacklist_token",
    "blacklist_tokens",
]
