"""JWT token signing, key caching, and issuance primitives (P4.2.3)."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from typing import Any
from uuid import uuid4

import jwt
from redis.asyncio import Redis

from src.app.core.config import settings
from src.app.core.security.pending_token_store import PendingTokenStore


class TokenType(StrEnum):
    ACCESS = "access"
    REFRESH = "refresh"


def _jwt_svc_attr(name: str, default: Any) -> Any:
    mod = sys.modules.get("src.app.core.security.jwt_service")
    return getattr(mod, name, default) if mod is not None else default


@lru_cache(maxsize=1)
def _get_signing_key() -> Any:
    """Return signing key: parsed cryptography private key for asymmetric algs, secret str for HS256."""
    from src.app.core.security.jwt_utils import _is_symmetric_algorithm

    cfg = _jwt_svc_attr("settings", settings)
    if not _is_symmetric_algorithm():
        from cryptography.hazmat.primitives import serialization

        pem = cfg.crypt.JWT_PRIVATE_KEY.get_secret_value()  # type: ignore[union-attr]
        return serialization.load_pem_private_key(pem.encode(), password=None)
    return str(cfg.SECRET_KEY.get_secret_value())


def clear_signing_key_cache() -> None:
    """Clear cached signing key (call on key rotation)."""
    _get_signing_key.cache_clear()


async def _jwt_encode(payload: dict[str, Any], key: Any, algorithm: str) -> str:
    """Encode JWT inline for symmetric algorithms; offload asymmetric signing to a worker thread."""
    from src.app.core.security.jwt_utils import _is_symmetric_algorithm

    if _is_symmetric_algorithm():
        return jwt.encode(payload, key, algorithm=algorithm)
    return await asyncio.to_thread(jwt.encode, payload, key, algorithm)


async def create_access_token(data: dict[str, Any], expires_delta: timedelta | None = None) -> str:
    """Issue a signed access token carrying ``jti``, ``sid``, ``token_version``, ``aud``, and ``iss``."""
    cfg = _jwt_svc_attr("settings", settings)
    key_fn = _jwt_svc_attr("_get_signing_key", _get_signing_key)
    encode_fn = _jwt_svc_attr("_jwt_encode", _jwt_encode)

    to_encode = data.copy()
    expire = (
        datetime.now(UTC) + expires_delta
        if expires_delta
        else datetime.now(UTC) + timedelta(minutes=cfg.crypt.ACCESS_TOKEN_EXPIRE_MINUTES)
    )

    token_version = to_encode.pop("token_version", 0)
    to_encode.update(
        {
            "exp": expire,
            "token_type": TokenType.ACCESS,
            "aud": cfg.crypt.JWT_AUDIENCE,
            "iss": cfg.crypt.JWT_ISSUER,
            "jti": str(uuid4()),
            "iat": datetime.now(UTC).timestamp(),
            "token_version": token_version,
        }
    )
    if "sid" not in to_encode:
        to_encode["sid"] = str(uuid4())

    encoded_jwt: str = await encode_fn(to_encode, key_fn(), cfg.crypt.ALGORITHM)
    return encoded_jwt


async def create_refresh_token(data: dict[str, Any], expires_delta: timedelta | None = None) -> str:
    """Issue a signed refresh token preserving ``sid``/``absolute_exp``/``iat`` across rotation."""
    cfg = _jwt_svc_attr("settings", settings)
    key_fn = _jwt_svc_attr("_get_signing_key", _get_signing_key)
    encode_fn = _jwt_svc_attr("_jwt_encode", _jwt_encode)

    to_encode = data.copy()
    expire = (
        datetime.now(UTC) + expires_delta
        if expires_delta
        else datetime.now(UTC) + timedelta(days=cfg.crypt.REFRESH_TOKEN_EXPIRE_DAYS)
    )

    token_version = to_encode.pop("token_version", 0)
    if "sid" not in to_encode:
        to_encode["sid"] = str(uuid4())
    if "absolute_exp" not in to_encode:
        absolute_exp_dt = datetime.now(UTC) + timedelta(days=cfg.crypt.MAX_SESSION_DURATION_DAYS)
        to_encode["absolute_exp"] = absolute_exp_dt.timestamp()
    if "iat" not in to_encode:
        to_encode["iat"] = datetime.now(UTC).timestamp()
    to_encode.update(
        {
            "exp": expire,
            "token_type": TokenType.REFRESH,
            "aud": cfg.crypt.JWT_AUDIENCE,
            "iss": cfg.crypt.JWT_ISSUER,
            "jti": str(uuid4()),
            "token_version": token_version,
        }
    )

    encoded_jwt: str = await encode_fn(to_encode, key_fn(), cfg.crypt.ALGORITHM)
    return encoded_jwt


def get_mfa_pending_token_manager(redis: Redis) -> PendingTokenStore:
    """Return a ``PendingTokenStore`` configured for MFA pending tokens."""
    cfg = _jwt_svc_attr("settings", settings)
    return PendingTokenStore(
        redis=redis,
        prefix="mfa_pending",
        ttl_seconds=cfg.auth.MFA_PENDING_EXPIRY_SECONDS,
        use_hash=True,
    )


__all__ = [
    "TokenType",
    "_get_signing_key",
    "_jwt_encode",
    "clear_signing_key_cache",
    "create_access_token",
    "create_refresh_token",
    "get_mfa_pending_token_manager",
]
