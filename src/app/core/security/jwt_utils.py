"""JWT claim extraction utilities for request-scoped caching.

Decodes a JWT once per request and caches the payload in ``request.state``, so
RateLimitMiddleware and the auth dependency share one decode.

Authority contract (P2-#9, deletion test): this module is the DECODE and
key-management authority. ``decode_verified_token`` is the ONE decode path —
``jwt_service.verify_token``, blacklist decoding, and middleware/session
registration all route through it, sharing one security posture (signature,
expiration, audience, issuer). It owns no issuance and no policy: blacklist,
token-type, and token-version stay in ``jwt_service``, and the fold direction
is ``jwt_service`` absorbing these duties without touching callers. Encoding
lives in ``jwt_service``; issuance in
``auth.services.tokens.TokenIssuer.issue_session``.

Usage:
    payload = await extract_jwt_claims_to_state(request)
    if payload:
        user_id = payload.get("sub")

    cached = get_cached_jwt_payload(request)   # later in the same request

See Also:
    - src/app/core/security/__init__.py: Main JWT verification with DB checks
    - src/app/middleware/rate_limit_middleware.py: Uses cached payload
    - src/app/modules/auth/dependencies.py: Uses cached payload
"""

from __future__ import annotations

import asyncio
import base64
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Union

import jwt
from cachetools import TTLCache
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.ed448 import Ed448PublicKey
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from jwt.exceptions import DecodeError, ExpiredSignatureError, InvalidSignatureError, PyJWTError

from src.app.core.config import settings
from src.app.core.json_utils import json_loads
from src.app.core.logger import get_logger
from src.app.core.security.tokens import hash_token

# Type alias for PyJWT-compatible public key types
JWTPublicKey = Union[RSAPublicKey, EllipticCurvePublicKey, Ed25519PublicKey, Ed448PublicKey]

if TYPE_CHECKING:
    from fastapi import Request

logger = get_logger(__name__)

# JWT_AUDIENCE must be explicitly configured in production.
# Falling back to a generic default in production is a misconfiguration risk.
_raw_audience = settings.crypt.JWT_AUDIENCE
if not _raw_audience:
    _env = settings.env.ENVIRONMENT.value
    if str(_env).lower() in ("production", "staging"):
        raise RuntimeError(
            "JWT_AUDIENCE is not configured. "
            "Set the JWT_AUDIENCE environment variable before deploying to production/staging. "
            "Leaving this unset allows tokens issued by any service to be accepted."
        )
    # Non-production: use a harmless default and warn loudly
    logger.warning(
        "JWT_AUDIENCE is not set. Defaulting to 'fastapi-saas-api'. "
        "Set JWT_AUDIENCE explicitly before deploying to production."
    )
    _raw_audience = "fastapi-saas-api"
JWT_AUDIENCE: str = _raw_audience
REQUEST_STATE_KEY: str = "jwt_payload"

# Decode-failure sentinel (P2 micro): repeated presentations of the same
# permanently-invalid token skip the crypto decode entirely. Keyed by
# sha256 so raw bearer material is never retained in-process.
#
# Only failures that can NEVER flip to success for the same token string
# are cached: InvalidSignatureError / DecodeError (permanent for a given
# token+key) and ExpiredSignatureError (time only moves forward).
# Deliberately NOT cached: ImmatureSignatureError / InvalidIssuedAtError
# (a future iat/nbf becomes valid with time) and InvalidIssuerError /
# InvalidAudienceError (a config change could flip them). TTL 60s bounds
# key-rotation lag; process restart — the documented rotation path
# (see clear_jwt_key_cache) — drops the cache entirely.
_DECODE_FAILURE_TTL_S = 60
_DECODE_FAILURE_MAXSIZE = 4096
_decode_failure_cache: TTLCache[tuple[str, bool], None] = TTLCache(
    maxsize=_DECODE_FAILURE_MAXSIZE, ttl=_DECODE_FAILURE_TTL_S
)


def _decode_failure_key(token: str, verify_issuer: bool) -> tuple[str, bool]:
    """Cache key for a decode failure: token hash + issuer-check flag.

    The flag is part of the key because a token failing WITH issuer
    validation (e.g. legacy unstamped token) may succeed WITHOUT it.
    """
    return (hash_token(token), verify_issuer)


def clear_decode_failure_cache() -> None:
    """Drop memoized decode failures.

    Test isolation (wired into tests/conftest.py alongside
    clear_jwt_key_cache); no production callers.
    """
    _decode_failure_cache.clear()


def _get_algorithm() -> str:
    """Get the JWT algorithm.

    Single source of truth for algorithm selection: ``settings.crypt.ALGORITHM``
    (validated at startup by CryptSettings). The key-presence heuristic this
    function once used disagreed with jwt_service's settings-driven check,
    giving the two decode engines different security postures.
    """
    return settings.crypt.ALGORITHM


def _is_symmetric_algorithm() -> bool:
    """Check if the configured JWT algorithm is symmetric (HS256/HS384/HS512)."""
    return _get_algorithm().startswith("HS")




@lru_cache(maxsize=1)
def _get_parsed_verification_key() -> JWTPublicKey | str:
    """Verification key, parsed once per process.

    RS256: pre-parse the PEM public key so PyJWT skips parsing on every
    decode. HS256: return the secret string as-is.
    Only the public key is ever cached here, never the private one.
    """
    if _get_algorithm().startswith("RS"):
        key_pem = settings.crypt.JWT_PUBLIC_KEY or ""
        if key_pem:
            parsed_key = load_pem_public_key(key_pem.encode())
            if isinstance(parsed_key, RSAPublicKey | EllipticCurvePublicKey | Ed25519PublicKey | Ed448PublicKey):
                return parsed_key
            return key_pem
        return ""
    return str(settings.SECRET_KEY.get_secret_value())


def clear_jwt_key_cache() -> None:
    """Clear the cached JWT verification key.

    Useful for testing or when keys are rotated at runtime.
    In production, key rotation typically requires process restart.
    """
    _get_parsed_verification_key.cache_clear()


def extract_jti_unverified(token: str) -> str | None:
    """Fast base64 payload extraction for JTI without signature verification."""
    try:
        parts = token.split(".")
        if len(parts) == 3:
            payload_b64 = parts[1]
            payload_b64 += "=" * (-len(payload_b64) % 4)
            payload = json_loads(base64.urlsafe_b64decode(payload_b64))
            jti = payload.get("jti")
            return str(jti) if jti else None
    except (ValueError, TypeError) as e:
        logger.debug("jwt_jti_extract_failed", error=str(e))
    except Exception as e:
        logger.warning("jwt_jti_extract_unexpected_error", error=str(e))
    return None


def extract_claim_unverified(token: str, claim: str) -> str | None:
    """Fast base64 payload extraction of a single claim, unverified.

    A3: used to read the stable ``sid`` session claim for session registration
    without a full signature verification round-trip.
    """
    try:
        parts = token.split(".")
        if len(parts) == 3:
            payload_b64 = parts[1]
            payload_b64 += "=" * (-len(payload_b64) % 4)
            payload = json_loads(base64.urlsafe_b64decode(payload_b64))
            value = payload.get(claim)
            return str(value) if value is not None else None
    except (ValueError, TypeError) as e:
        logger.debug("jwt_claim_extract_failed", claim=claim, error=str(e))
    except Exception as e:
        logger.warning("jwt_claim_extract_unexpected_error", claim=claim, error=str(e))
    return None


def extract_token_from_header(authorization: str | None) -> str | None:
    """Bearer token from the Authorization header, or None."""
    if not authorization:
        return None

    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None

    return parts[1]


def validate_jwt_length(token: str, max_length: int = 4096) -> bool:
    """Validate that the JWT token string is within reasonable length limits.

    Prevents DoS attacks where extremely large tokens are sent to be decoded
    without signature verification (e.g., extracting JTI for blacklist check).
    """
    if not token:
        return False
    return len(token) <= max_length


async def decode_verified_token(
    token: str,
    *,
    verify_issuer: bool = True,
) -> dict[str, Any] | None:
    """Decode and cryptographically verify a JWT token — the ONE decode path.

    Every verification in the app routes through here, so all callers share
    one posture: signature (pre-parsed key), expiration, audience, and issuer
    unless ``verify_issuer=False`` — which is only for tokens known to predate
    issuer stamping.

    It does NOT check blacklist, user existence, or token type; those are
    policy concerns owned by callers.
    """
    # P1-A (33.3): Reject oversized tokens before computing HMAC cache keys or
    # invoking jwt.decode so unauthenticated callers cannot trigger CPU DoS.
    if not validate_jwt_length(token):
        return None

    kwargs: dict[str, Any] = {"audience": JWT_AUDIENCE}
    if verify_issuer:
        kwargs["issuer"] = settings.crypt.JWT_ISSUER

    # The failure key is a peppered HMAC, too costly to compute on every
    # decode. Skip it while the sentinel cache is empty: an empty cache
    # cannot hit, so this cannot change the outcome.
    failure_key: tuple[str, bool] | None = None
    if _decode_failure_cache:
        failure_key = _decode_failure_key(token, verify_issuer)
        if failure_key in _decode_failure_cache:
            # No log here: emitting one would repay the cost this path avoids.
            return None

    try:
        alg = _get_algorithm()
        if alg.startswith("HS"):
            payload = jwt.decode(
                token,
                _get_parsed_verification_key(),
                algorithms=[alg],
                **kwargs,
            )
        else:
            payload = await asyncio.to_thread(
                jwt.decode,
                token,
                _get_parsed_verification_key(),
                algorithms=[alg],
                **kwargs,
            )
        return payload  # type: ignore[no-any-return]
    except (InvalidSignatureError, DecodeError, ExpiredSignatureError):
        # Permanent for this (token, flag); memoize so the next presentation
        # skips the crypto. Build the key here if the fast path skipped it.
        if failure_key is None:
            failure_key = _decode_failure_key(token, verify_issuer)
        _decode_failure_cache[failure_key] = None
        return None
    except PyJWTError as e:
        logger.debug("jwt_decode_failed", error=str(e))
        return None


async def decode_jwt_token(token: str) -> dict[str, Any] | None:
    """Decode and verify a JWT token without database checks.

    Thin wrapper over :func:`decode_verified_token` (full audience + issuer
    validation). Kept as the named entry point for request-scoped claim
    extraction in middleware and session registration.
    """
    return await decode_verified_token(token)


async def extract_jwt_claims_to_state(request: Request) -> dict[str, Any] | None:
    """Verified payload for this request, cached in request.state.

    Returns the cached payload if present; otherwise decodes the Bearer
    token, caches it, and returns it. None when there is no usable token.
    """
    cached: dict[str, Any] | None = getattr(request.state, REQUEST_STATE_KEY, None)
    if cached is not None:
        return cached

    authorization = request.headers.get("Authorization")
    token = extract_token_from_header(authorization)

    if not token or not validate_jwt_length(token):
        return None

    payload = await decode_jwt_token(token)

    if payload:
        request.state.jwt_payload = payload
        logger.debug(
            "jwt_claims_cached",
            sub=payload.get("sub"),
            tenant_id=payload.get("tenant_id"),
        )

    return payload


def get_cached_jwt_payload(request: Request) -> dict[str, Any] | None:
    """Payload already decoded for this request, or None."""
    return getattr(request.state, REQUEST_STATE_KEY, None)


def has_cached_jwt_payload(request: Request) -> bool:
    """True once a payload has been decoded for this request."""
    return getattr(request.state, REQUEST_STATE_KEY, None) is not None
