"""Credential encryption utilities for sensitive data storage.

This module provides encryption for passkey credentials, OAuth tokens,
and other sensitive data that must be encrypted at rest.

Features:
- Fernet symmetric encryption (AES-128-CBC + HMAC-SHA256)
- Key versioning with v{N}: prefix for audit trails
- Key rotation support via MultiFernet
- Dependency injection support via get_encryption()
- Audit logging for security operations

Usage:
    # Via dependency injection (recommended)
    from src.app.core.security.encryption import get_encryption

    @router.post("/credential")
    async def store_credential(
        data: str,
        encryption: CredentialEncryption = Depends(get_encryption)
    ):
        encrypted = encryption.encrypt_column(data)
        ...

    # Direct instantiation (for testing)
    encryption = CredentialEncryption(key=custom_key)
"""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from src.app.core.config import settings
from src.app.core.logger import get_logger

logger = get_logger(__name__)

# Current encryption version
CURRENT_VERSION = 1
VERSION_PREFIX = b"v1:"


class EncryptionError(Exception):
    """Raised when encryption fails."""

    def __init__(self, message: str, original_error: Exception | None = None):
        self.message = message
        self.original_error = original_error
        super().__init__(self.message)


class DecryptionError(Exception):
    """Raised when decryption fails (tampered data, wrong key, etc.)."""

    def __init__(self, message: str, original_error: Exception | None = None):
        self.message = message
        self.original_error = original_error
        super().__init__(self.message)


def _get_key_from_settings() -> bytes:
    """Get or derive Fernet key from settings."""
    key_str = settings.crypt.ENCRYPTION_KEY.get_secret_value() if settings.crypt.ENCRYPTION_KEY else None

    if not key_str:
        # SECURITY FIX: Removed fallback to SECRET_KEY. Fail if missing.
        raise ValueError("ENCRYPTION_KEY must be set in the environment.")

    # Ensure it's bytes
    try:
        return key_str.encode() if isinstance(key_str, str) else key_str
    except Exception as err:
        raise ValueError("Invalid ENCRYPTION_KEY format.") from err


def _get_previous_key_from_settings() -> bytes | None:
    """Get previous key from settings for rotation support.

    Reads the NESTED path (``settings.crypt.``), not the flat one. The flat
    form resolves through ``Settings.__getattr__``, which no static analyser can
    see through and which ``tests/unit/core/config/test_flat_settings_access.py``
    ratchets against in ``src/app`` — so the old spelling both hid the read from
    mypy and quietly added a new flat-access site.
    """
    prev = settings.crypt.ENCRYPTION_KEY_OLD
    if prev is None:
        return None
    prev_key_value = prev.get_secret_value()
    if not prev_key_value:
        return None
    try:
        return prev_key_value.encode() if isinstance(prev_key_value, str) else prev_key_value
    except Exception as e:
        raise ValueError(f"Invalid ENCRYPTION_KEY_OLD format: {e}") from e


class CredentialEncryption:
    """Encryption service for sensitive credential data.

    Uses Fernet symmetric encryption with AES-128-CBC and HMAC-SHA256
    for authenticated encryption. Each encryption includes a unique IV
    to ensure identical plaintexts produce different ciphertexts.

    Features:
    - Key versioning: All encrypted data is prefixed with version (v1:)
    - Key rotation: Supports decrypting with previous key via MultiFernet
    - Audit logging: All operations are logged for security auditing

    Example:
        encryption = CredentialEncryption()
        encrypted = encryption.encrypt_credential(b"secret")
        decrypted = encryption.decrypt_credential(encrypted)
    """

    def __init__(
        self,
        key: bytes | None = None,
        previous_key: bytes | None = None,
    ):
        """Initialize encryption with Fernet key(s).

        Args:
            key: Optional Fernet key. If not provided, loads from settings.
            previous_key: Optional previous key for rotation support.
        """
        if key is None:
            key = _get_key_from_settings()
        if previous_key is None:
            previous_key = _get_previous_key_from_settings()

        self._key = key
        self._fernet = Fernet(key)

        # Setup MultiFernet for key rotation support (P1-1 24.3: fail fast on invalid old key)
        fernets = [self._fernet]
        if previous_key:
            try:
                fernets.append(Fernet(previous_key))
                logger.info("Key rotation active: using previous key as fallback for decryption")
            except Exception as e:
                logger.error("Invalid ENCRYPTION_KEY_OLD: failed to initialize previous key", error=e)
                raise ValueError(f"Invalid ENCRYPTION_KEY_OLD: {e}") from e

        self._multi_fernet = MultiFernet(fernets)
        # Instance key state for diagnostics. Stored here because the Rust
        # MultiFernet exposes no public/introspectable fernets list.
        self._has_previous_key = len(fernets) > 1

    def encrypt_credential(self, credential_data: bytes) -> bytes:
        """Encrypt credential data with version prefix.

        Args:
            credential_data: Raw credential bytes to encrypt.

        Returns:
            Encrypted credential data with version prefix (v1:...).

        Raises:
            EncryptionError: If encryption fails.
        """
        try:
            encrypted = self._fernet.encrypt(credential_data)
            versioned = VERSION_PREFIX + encrypted

            logger.debug(
                "Encrypted credential data",
                extra={
                    "operation": "encrypt",
                    "version": CURRENT_VERSION,
                    "data_size": len(credential_data),
                },
            )

            return versioned
        except Exception as e:
            logger.error("Encryption failed", error=e)
            raise EncryptionError("Failed to encrypt credential data", e) from e

    def decrypt_credential(self, encrypted_data: bytes) -> bytes:
        """Decrypt credential data.

        Handles both versioned (v1:...) and legacy (unversioned) data.

        Args:
            encrypted_data: Encrypted credential bytes.

        Returns:
            Decrypted credential data.

        Raises:
            DecryptionError: If the data is tampered or from a different key.
        """
        try:
            # Check for version prefix. Only treat "v<digits>:" as a version
            # prefix; legacy ciphertext that merely starts with b"v" and has an
            # early ":" (e.g. b"vabc:...") must fall through to the legacy path
            # instead of raising ValueError in int().
            _prefix_end = encrypted_data.index(b":") + 1 if b":" in encrypted_data[:5] else -1
            _version_segment = encrypted_data[1 : _prefix_end - 1] if _prefix_end > 0 else b""
            if (
                encrypted_data.startswith(b"v")
                and _prefix_end > 0
                and _version_segment.isdigit()
            ):
                # Parse version
                prefix_end = _prefix_end
                version = int(_version_segment)
                actual_encrypted = encrypted_data[prefix_end:]

                logger.debug(
                    "Decrypting versioned data",
                    extra={"operation": "decrypt", "version": version},
                )
            else:
                # Legacy unversioned data
                actual_encrypted = encrypted_data
                logger.debug(
                    "Decrypting legacy unversioned data",
                    extra={"operation": "decrypt", "version": 0},
                )

            # Use MultiFernet for rotation support
            decrypted = self._multi_fernet.decrypt(actual_encrypted)

            logger.debug(
                "Decrypted credential data",
                extra={"operation": "decrypt", "data_size": len(decrypted)},
            )

            return decrypted
        except InvalidToken as e:
            # The old message said "data may be tampered or encrypted with
            # different key", which sends an operator hunting an attacker when
            # the overwhelmingly likelier cause is a rotated ENCRYPTION_KEY.
            # The two are indistinguishable to Fernet (both are just a failed
            # HMAC), so the message must not pick one: it names BOTH causes, puts
            # the mundane one first, and points at the rotation check.
            logger.warning(
                "decryption_invalid_token",
                extra={"operation": "decrypt"},
                # Tell the operator which key state produced this verdict, without
                # leaking key material: whether a rotation key is configured at
                # all is the single most useful fact here.
                # Reflect this instance's actual key state (a previous key
                # loaded into the MultiFernet at construction), not a
                # re-read of settings.
                has_previous_key=self._has_previous_key,
            )
            raise DecryptionError(
                "Failed to decrypt: this row was encrypted with a different key. The usual cause is a "
                "rotated ENCRYPTION_KEY (ciphertext written before the rotation); if the key did NOT "
                "change, treat the data as tampered. To rotate safely, keep the old key in "
                "ENCRYPTION_KEY_OLD until every row has been re-encrypted.",
                e,
            ) from e
        except Exception as e:
            logger.error("Decryption failed", error=e)
            raise DecryptionError("Failed to decrypt credential data", e) from e

    def encrypt_column(self, value: str) -> str:
        """Encrypt a string value for database storage.

        Args:
            value: String value to encrypt.

        Returns:
            Base64-encoded encrypted value with version prefix.
        """
        encrypted_bytes = self.encrypt_credential(value.encode())
        return encrypted_bytes.decode()

    def decrypt_column(self, encrypted_value: str) -> str:
        """Decrypt a database column value.

        Args:
            encrypted_value: Encrypted string value.

        Returns:
            Decrypted string value.

        Raises:
            DecryptionError: If the data is tampered or from a different key.
        """
        decrypted_bytes = self.decrypt_credential(encrypted_value.encode())
        return decrypted_bytes.decode()

    def encrypt_dict(self, data: dict[str, Any]) -> dict[str, str]:
        """Encrypt dictionary values for storage.

        Args:
            data: Dictionary with string values to encrypt.

        Returns:
            Dictionary with encrypted string values.
        """
        return {k: self.encrypt_column(str(v)) for k, v in data.items()}

    def decrypt_dict(self, encrypted_data: dict[str, str]) -> dict[str, str]:
        """Decrypt dictionary values from storage.

        Args:
            encrypted_data: Dictionary with encrypted values.

        Returns:
            Dictionary with decrypted string values.
        """
        return {k: self.decrypt_column(v) for k, v in encrypted_data.items()}

    def rotate(self, encrypted_data: bytes) -> bytes:
        """Re-encrypt data with the current key.

        Use this to migrate data from old key to new key during rotation.

        Args:
            encrypted_data: Data encrypted with any valid key.

        Returns:
            Data re-encrypted with the current (primary) key and new version.
        """
        # Decrypt with any valid key, re-encrypt with current key
        decrypted = self.decrypt_credential(encrypted_data)
        return self.encrypt_credential(decrypted)


# Cached singleton for dependency injection
@lru_cache(maxsize=1)
def get_encryption() -> CredentialEncryption:
    """Get CredentialEncryption instance for dependency injection.

    Returns:
        Cached CredentialEncryption instance.

    Example:
        @router.post("/store")
        async def store_data(
            data: str,
            encryption: CredentialEncryption = Depends(get_encryption)
        ):
            encrypted = encryption.encrypt_column(data)
    """
    return CredentialEncryption()


_key_rotation_reset_hooks: list[Callable[[], None]] = []


def register_encryption_reset_hook(hook: Callable[[], None]) -> None:
    """Register a zero-arg cache-reset callback invoked by :func:`reset_encryption_caches` (P1-1 24.3)."""
    if hook not in _key_rotation_reset_hooks:
        _key_rotation_reset_hooks.append(hook)


def reset_encryption_caches() -> None:
    """Clear all process-local encryption/Fernet caches together during key rotation or tests (P1-1 24.3)."""
    get_encryption.cache_clear()
    for hook in tuple(_key_rotation_reset_hooks):
        hook()


def generate_fernet_key() -> bytes:
    """Generate a new Fernet encryption key.

    Returns:
        32-byte random key suitable for Fernet encryption.
    """
    return Fernet.generate_key()


# ============================================================================
# Backward-compatible functions (for existing code)
# ============================================================================


def _get_fernet() -> Fernet:
    """Get Fernet instance for the current encryption key.

    DEPRECATED: Use CredentialEncryption class instead.
    """
    return Fernet(_get_key_from_settings())


def _get_multi_fernet() -> MultiFernet:
    """Get MultiFernet supporting current and previous keys for rotation.

    DEPRECATED: Use CredentialEncryption class instead.
    """
    current_fernet = _get_fernet()
    fernets = [current_fernet]

    prev_key = _get_previous_key_from_settings()
    if prev_key:
        try:
            fernets.append(Fernet(prev_key))
            logger.info("Key rotation active: using previous key as fallback")
        except Exception as e:
            logger.error("Invalid ENCRYPTION_KEY_OLD format", error=e)
            raise ValueError(f"Invalid ENCRYPTION_KEY_OLD: {e}") from e

    return MultiFernet(fernets)


def encrypt_data(data: str) -> str:
    """Encrypt a string using the current key.

    DEPRECATED: Use CredentialEncryption.encrypt_column() instead.
    """
    encryption = get_encryption()
    return encryption.encrypt_column(data)


def decrypt_data(data: str) -> str:
    """Decrypt a string, trying current key first then previous key.

    DEPRECATED: Use CredentialEncryption.decrypt_column() instead.
    """
    encryption = get_encryption()
    return encryption.decrypt_column(data)


def rotate_encryption(encrypted_data: str) -> str:
    """Re-encrypt data with the current key.

    DEPRECATED: Use CredentialEncryption.rotate() instead.

    Args:
        encrypted_data: Data encrypted with any valid key.

    Returns:
        Data re-encrypted with the current (primary) key.
    """
    encryption = get_encryption()
    rotated_bytes = encryption.rotate(encrypted_data.encode())
    return rotated_bytes.decode()
