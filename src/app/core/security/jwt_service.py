"""JWT token lifecycle facade — DIP seams, FastAPI schemes, and re-exports (P4.2.3).

Focused implementations live in sibling modules:
- :mod:`src.app.core.security.encoding` — signing keys, ``create_access_token``, ``create_refresh_token``
- :mod:`src.app.core.security.verification` — verification policy, singleflight DB fallbacks, ``is_token_revoked``
- :mod:`src.app.core.security.revocation` — DB + Redis blacklisting (``blacklist_token``, ``blacklist_tokens``)
- :mod:`src.app.core.security.jwt_utils` — cryptographic decode and key-verification cache
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from fastapi.security import APIKeyHeader, OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.config import EnvironmentOption, settings
from src.app.core.db.crud_token_blacklist import crud_token_blacklist  # noqa: F401
from src.app.core.db.token_blacklist import TokenBlacklist  # noqa: F401
from src.app.core.logger import get_logger
from src.app.core.security.encoding import (  # noqa: F401
    TokenType,
    _get_signing_key,
    _jwt_encode,
    clear_signing_key_cache,
    create_access_token,
    create_refresh_token,
    get_mfa_pending_token_manager,
)
from src.app.core.security.revocation import (  # noqa: F401
    _UNIQUE_VIOLATION_SQLSTATE,
    _UNIQUE_VIOLATION_WITHOUT_SQLSTATE,
    _is_duplicate_blacklist_violation,
    _resolve_tenant_id_for_token,
    blacklist_token,
    blacklist_tokens,
)
from src.app.core.security.token_blacklist_cache import (  # noqa: F401
    add_token_to_blacklist,
    add_tokens_to_blacklist,
    check_blacklist_and_token_version,
    is_token_blacklisted,
)
from src.app.core.security.verification import (  # noqa: F401
    _check_db_fallback,
    _db_fallback_cache,
    _db_fallback_lock,
    _db_fallback_tenantless_clean_cache,
    _in_flight_db_checks,
    _in_flight_token_version,
    _load_token_version,
    _log_subject_pepper,
    _parse_prefetched_cached_version,
    _token_version_lock,
    _verify_decoded_token,
    bump_tenantless_clean_epoch,
    get_tenantless_clean_epoch,
    is_token_revoked,
    subject_log_ref,
    verify_refresh_token_preflighted,
    verify_token,
)

_jwt_logger = get_logger(__name__)

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/account/login", auto_error=False)
api_key_scheme = APIKeyHeader(name="X-API-Key", auto_error=False)

ACCESS_TOKEN_EXPIRE_MINUTES = settings.crypt.ACCESS_TOKEN_EXPIRE_MINUTES
MFA_PENDING_EXPIRY_SECONDS = settings.auth.MFA_PENDING_EXPIRY_SECONDS


class TokenVersionLookup(Protocol):
    """Protocol for resolving user ``token_version`` without core importing modules (DIP)."""

    async def __call__(self, username_or_email: str) -> int | None: ...


class UserTenantLookup(Protocol):
    """Protocol for resolving user ``tenant_id`` without core importing modules (DIP)."""

    async def __call__(self, username_or_email: str, db: AsyncSession) -> Any | None: ...


_token_version_lookup: Callable[[str], Awaitable[int | None]] | None = None
_user_tenant_lookup: Callable[[str, AsyncSession], Awaitable[Any | None]] | None = None


def register_token_version_lookup(lookup: Callable[[str], Awaitable[int | None]]) -> None:
    """Register the persistence provider for user ``token_version`` lookups."""
    global _token_version_lookup
    _token_version_lookup = lookup


def register_user_tenant_lookup(lookup: Callable[[str, AsyncSession], Awaitable[Any | None]]) -> None:
    """Register the persistence provider for user ``tenant_id`` lookups."""
    global _user_tenant_lookup
    _user_tenant_lookup = lookup


def reset_jwt_security_lookups() -> None:
    """Reset registered security lookups (test-only; blocked in production)."""
    if settings.env.ENVIRONMENT == EnvironmentOption.PRODUCTION:
        raise RuntimeError("reset_jwt_security_lookups is test-only and blocked in production")
    global _token_version_lookup, _user_tenant_lookup
    _token_version_lookup = None
    _user_tenant_lookup = None


def _resolve_token_version_lookup() -> Callable[[str], Awaitable[int | None]] | None:
    from src.app.core.container import resolve_binding

    bound: Callable[[str], Awaitable[int | None]] | None = resolve_binding("token_version_lookup")
    return bound if bound is not None else _token_version_lookup


def _resolve_user_tenant_lookup() -> Callable[[str, AsyncSession], Awaitable[Any | None]] | None:
    from src.app.core.container import resolve_binding

    bound: Callable[[str, AsyncSession], Awaitable[Any | None]] | None = resolve_binding("user_tenant_lookup")
    return bound if bound is not None else _user_tenant_lookup


def ensure_jwt_lookups_registered() -> None:
    """Boot gate asserting JWT DIP lookup seams are wired (container or module binding)."""
    version_lookup = _resolve_token_version_lookup()
    tenant_lookup = _resolve_user_tenant_lookup()
    if version_lookup is None or tenant_lookup is None:
        from src.app.shared.exceptions import ServiceUnavailableError

        missing = []
        if version_lookup is None:
            missing.append("token_version")
        if tenant_lookup is None:
            missing.append("user_tenant")
        _jwt_logger.error("jwt_security_lookups_unwired", missing=missing)
        raise ServiceUnavailableError(f"JWT security lookups unwired: {', '.join(missing)}")
