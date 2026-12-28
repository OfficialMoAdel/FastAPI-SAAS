"""Password hashing and verification utilities.

Uses dedicated thread pools to prevent blocking the event loop during
computationally intensive bcrypt operations.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor

import bcrypt

from src.app.core.config import settings
from src.app.core.logger import get_logger

_jwt_logger = get_logger(__name__)

_bcrypt_executor: ThreadPoolExecutor | None = None

# bcrypt silently truncates secrets beyond 72 bytes (A7 FIX)
_BCRYPT_MAX_SECRET_BYTES = 72
_PREHASH_DOMAIN = b"bcrypt-prehash-v1:"
_PREHASH_PREFIX = b"v1:"


def _get_bcrypt_executor() -> ThreadPoolExecutor:
    global _bcrypt_executor
    if _bcrypt_executor is None:
        _bcrypt_executor = ThreadPoolExecutor(
            max_workers=settings.crypt.BCRYPT_THREAD_POOL_SIZE, thread_name_prefix="bcrypt_auth"
        )
    return _bcrypt_executor


def shutdown_bcrypt_executor(*, wait: bool = True) -> bool:
    """Shut down the module-level bcrypt thread pool directly (P2-B 33.4).

    Returns True when a live executor was shut down, False if none had been created.
    """
    global _bcrypt_executor
    executor = _bcrypt_executor
    _bcrypt_executor = None
    if executor is None:
        return False
    executor.shutdown(wait=wait)
    return True


async def shutdown_bcrypt_executor_bounded(timeout: float = 3.0) -> bool:
    """Shut down the module-level bcrypt thread pool within ``timeout`` seconds.

    Pops the global reference once and retains the local handle so a timeout
    cancels queued futures directly on the captured executor rather than
    becoming a no-op. Note that ``asyncio.wait_for(asyncio.to_thread(...))``
    bounds lifespan progression rather than forcibly killing an in-progress C
    bcrypt call (~50-100ms).
    """
    global _bcrypt_executor
    executor = _bcrypt_executor
    _bcrypt_executor = None
    if executor is None:
        return False
    try:
        await asyncio.wait_for(asyncio.to_thread(executor.shutdown, wait=True), timeout=timeout)
    except TimeoutError:
        _jwt_logger.warning("bcrypt_executor_shutdown_timed_out", timeout=timeout)
        executor.shutdown(wait=False, cancel_futures=True)
    finally:
        # _get_bcrypt_executor() can lazily rebuild the pool while we awaited; reap it too.
        leftover = _bcrypt_executor
        _bcrypt_executor = None
        if leftover is not None and leftover is not executor:
            leftover.shutdown(wait=False, cancel_futures=True)
    return True


def _legacy_normalize_secret(password: str) -> bytes:
    """Legacy >72-byte pre-hash (unprefixed SHA-256 base64) for backward-compatible verification."""
    encoded = password.encode("utf-8")
    return base64.b64encode(hashlib.sha256(encoded).digest())


def _normalize_secret(password: str) -> bytes:
    """Return the bcrypt secret bytes for a password (A7 FIX / P2-B 33.4).

    Rejects NUL bytes (which C bcrypt truncates on <=72-byte inputs) and
    domain-separates >72-byte pre-hashes with a versioned prefix so they
    cannot collide with a literal 44-byte base64 password.
    """
    if "\x00" in password:
        raise ValueError("Password must not contain NUL bytes")
    encoded = password.encode("utf-8")
    if len(encoded) <= _BCRYPT_MAX_SECRET_BYTES:
        return encoded
    return _PREHASH_PREFIX + base64.b64encode(hashlib.sha256(_PREHASH_DOMAIN + encoded).digest())


def needs_rehash(hashed_password: str) -> bool:
    """Check whether a stored hash uses the configured bcrypt cost (A7 FIX).

    Parses the cost factor from a modular-crypt-format bcrypt hash
    (``$2b$<rounds>$...``) and compares it against ``settings.crypt.BCRYPT_ROUNDS``.
    Callers can use this to transparently rehash on successful login when the
    configured cost has been raised.

    Returns False for malformed hashes (nothing to upgrade from safely).
    """
    try:
        rounds = int(hashed_password.split("$")[2])
    except (IndexError, ValueError):
        return False
    return rounds != int(settings.crypt.BCRYPT_ROUNDS)


async def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify password asynchronously using dedicated thread pool.

    Uses the bcrypt thread pool to prevent blocking the event loop
    during password verification. This is critical under high concurrency
    as bcrypt operations take ~50-100ms.

    SECURITY FIX: Added exception handling for malformed hashes to prevent crashes.
    A7 FIX: >72-byte passwords are SHA-256 pre-hashed instead of silently truncated.
    A14 FIX: a non-str hashed_password (None from a present-but-null column,
    bytes, int) is rejected before ``.encode()``, so it returns False (401)
    instead of raising AttributeError past the (ValueError, TypeError) catch
    and becoming a 500.
    """
    if not isinstance(hashed_password, str) or not hashed_password or not isinstance(plain_password, str):
        return False

    try:
        secret = _normalize_secret(plain_password)
        hashed_bytes = hashed_password.encode()
        loop = asyncio.get_running_loop()
        result: bool = await loop.run_in_executor(_get_bcrypt_executor(), bcrypt.checkpw, secret, hashed_bytes)
        if not result and len(plain_password.encode("utf-8")) > _BCRYPT_MAX_SECRET_BYTES:
            # P2-B (33.4): Backward-compatible fallback for hashes created before
            # domain-separated >72-byte pre-hashing.
            legacy_secret = _legacy_normalize_secret(plain_password)
            result = await loop.run_in_executor(_get_bcrypt_executor(), bcrypt.checkpw, legacy_secret, hashed_bytes)
        return result
    except (ValueError, TypeError) as e:
        # Only catch specific bcrypt / NUL-byte errors, not all exceptions
        _jwt_logger.error("Password verification failed", error=e)
        return False


async def get_password_hash(password: str) -> str:
    """Hash password asynchronously using dedicated thread pool.

    Uses the bcrypt thread pool to prevent blocking the event loop
    during password hashing. The configured BCRYPT_ROUNDS determines
    the computational cost (default: 12 rounds).

    A7 FIX: >72-byte passwords are SHA-256 pre-hashed instead of silently truncated.
    """
    loop = asyncio.get_running_loop()
    hashed: bytes = await loop.run_in_executor(
        _get_bcrypt_executor(),
        bcrypt.hashpw,
        _normalize_secret(password),
        bcrypt.gensalt(rounds=settings.crypt.BCRYPT_ROUNDS),
    )
    return hashed.decode()
