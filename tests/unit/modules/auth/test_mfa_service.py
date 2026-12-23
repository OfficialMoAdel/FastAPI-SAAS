"""Unit tests for MFA Service.

Tests the MFAService class with mocked dependencies.
"""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.modules.auth.services.mfa import (
    BACKUP_CODE_COUNT,
    BACKUP_CODE_PREFIX,
    MFAService,
)


def _dumpable(user: dict | None):
    """Wrap a raw user dict the way UserDirectory seam methods return it.

    Seam methods return validated models; callers immediately ``.model_dump()``.
    Mocking at the seam therefore means returning an object whose
    ``model_dump()`` yields the fixture dict (``None`` stays ``None``).
    """
    if user is None:
        return None
    m = MagicMock()
    m.model_dump.return_value = user
    return m

@pytest.fixture
def mfa_service():
    """Create MFAService instance for testing."""
    return MFAService()


@pytest.fixture
def mock_db():
    """Mock database session."""
    db = AsyncMock(spec=AsyncSession)
    # H1: MFA ownership guards read .user_id off db.get() rows — default
    # the mock row to the suite's canonical user so success-path tests
    # model an owned row (mismatch is pinned by isolation tests).
    db.get.return_value.user_id = 12345
    return db


@pytest.fixture
def mock_user_id():
    """Test user ID."""
    return 12345


class TestGenerateTotpSecret:
    """Test TOTP secret generation."""

    @pytest.mark.asyncio
    async def test_generate_totp_secret_success(self, mfa_service):
        """Test successful TOTP secret generation."""
        with patch("src.app.modules.auth.services.mfa.pyotp.random_base32", return_value="JBSWY3DPEHPK3PXP"):
            with patch("src.app.modules.auth.services.mfa.pyotp.TOTP") as mock_totp:
                mock_totp_instance = Mock()
                mock_totp_instance.provisioning_uri.return_value = "otpauth://totp/..."
                mock_totp.return_value = mock_totp_instance

                with patch("src.app.core.utils.cache.client") as mock_redis:
                    mock_redis.setex = AsyncMock()
                    result = await mfa_service.generate_totp_secret(
                        user_id=12345,
                        db=AsyncMock(),
                    )

        assert "setup_token" in result
        assert "otpauth_url" in result
        assert "qr_code_base64" in result
        assert result["otpauth_url"] == "otpauth://totp/..."

    @pytest.mark.asyncio
    async def test_generate_totp_secret_unique_each_call(self, mfa_service):
        """Test that each call generates a unique secret."""

        results = []
        with patch("src.app.core.utils.cache.client") as mock_redis:
            mock_redis.setex = AsyncMock()
            for _ in range(5):
                result = await mfa_service.generate_totp_secret(
                    user_id=12345,
                    db=AsyncMock(),
                )
                results.append(result["setup_token"])

        # All secrets should be unique
        assert len(set(results)) == len(results)


class TestEnableMFA:
    """Test MFA enablement."""

    @pytest.mark.asyncio
    async def test_enable_mfa_already_enabled_raises_error(self, mfa_service, mock_db, mock_user_id):
        """Test that enabling MFA when already enabled raises error."""
        from src.app.modules.auth.crud import crud_mfa_methods
        from src.app.shared.exceptions import ValidationError

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value={"id": "test-id"}):
            with pytest.raises(ValidationError, match="already enabled"):
                # MFAEnableRequest takes setup_token and totp_token
                await mfa_service.enable_mfa(
                    user_id=mock_user_id,
                    request=MagicMock(setup_token="some-setup-token", totp_token="123456"),
                    db=mock_db,
                )

    @pytest.mark.asyncio
    async def test_enable_mfa_invalid_token_raises_error(self, mfa_service, mock_db, mock_user_id):
        """Test that enabling with invalid TOTP token raises error."""
        from src.app.modules.auth.crud import crud_mfa_methods
        from src.app.modules.auth.schemas import MFAEnableRequest
        from src.app.shared.exceptions import ValidationError

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=None):
            with patch("src.app.modules.auth.services.mfa.pyotp.TOTP") as mock_totp:
                mock_totp_instance = Mock()
                mock_totp_instance.verify.return_value = False
                mock_totp.return_value = mock_totp_instance

                request = MFAEnableRequest(
                    setup_token="some-setup-token",
                    totp_token="000000",
                    # Run-3: step-up field is enforced at the ROUTER layer; the
                    # service call under test is reached only after it passes.
                    password="correct-horse",
                )
                # P1: enable now enforces the service-level lockout; mock it
                # here (lockout itself is covered by dedicated tests).
                with (
                    patch.object(mfa_service, "_check_mfa_lockout", new_callable=AsyncMock),
                    patch("src.app.core.utils.cache.client") as mock_redis,
                ):
                    mock_redis.get = AsyncMock(
                        return_value=f"{mock_user_id}:JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP".encode()
                    )
                    with pytest.raises(ValidationError, match="Invalid TOTP"):
                        await mfa_service.enable_mfa(
                            user_id=mock_user_id,
                            request=request,
                            db=mock_db,
                        )

    @pytest.mark.asyncio
    async def test_enable_mfa_success(self, mfa_service, mock_db, mock_user_id):
        """Test successful MFA enablement."""
        from src.app.modules.auth.crud import crud_mfa_methods
        from src.app.modules.auth.schemas import MFAEnableRequest

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=None):
            with patch("src.app.modules.auth.services.mfa.pyotp.TOTP") as mock_totp:
                mock_totp_instance = Mock()
                mock_totp_instance.verify.return_value = True
                mock_totp.return_value = mock_totp_instance

                # Mock MFAMethod to avoid SQLAlchemy mapper initialization
                with patch("src.app.modules.auth.services.mfa.MFAMethod") as mock_mfa_model:
                    mock_mfa_model.return_value = MagicMock()

                    # Use 32-char secret to satisfy schema validation
                    request = MFAEnableRequest(
                        setup_token="some-setup-token",
                        totp_token="123456",
                        password="correct-horse",
                    )
                    # P1: enable now enforces the service-level lockout; mock
                    # it here (lockout itself is covered by dedicated tests).
                    # H1: enable stamps the owner's tenant — mock the directory.
                    with (
                        patch.object(mfa_service, "_check_mfa_lockout", new_callable=AsyncMock),
                        patch("src.app.core.utils.cache.client") as mock_redis,
                        patch("src.app.modules.users.UserDirectory") as mock_directory,
                    ):
                        mock_directory.return_value.member = AsyncMock(
                            return_value=MagicMock(tenant_id="12345678-1234-4234-8234-123456789abc")
                        )
                        mock_redis.get = AsyncMock(
                        return_value=f"{mock_user_id}:JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP".encode()
                    )
                        mock_redis.delete = AsyncMock()
                        result = await mfa_service.enable_mfa(
                            user_id=mock_user_id,
                            request=request,
                            db=mock_db,
                        )

        assert result["message"] == "MFA enabled successfully"
        assert "backup_codes" in result
        assert len(result["backup_codes"]) == BACKUP_CODE_COUNT
        assert mock_db.add.called
        assert mock_db.commit.called


class TestVerifyTotpToken:
    """Test TOTP token verification."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["fresh", "reused", "missing", "error"])
    async def test_replay_marker_is_required(self, mfa_service, mock_db, mode: str) -> None:
        import pyotp

        from src.app.modules.auth.schemas import MFAVerifyRequest
        from src.app.modules.auth.services import mfa
        from src.app.shared.exceptions import ServiceUnavailableError, ValidationError

        secret = pyotp.random_base32()
        code = pyotp.TOTP(secret).now()
        redis = AsyncMock()
        redis.set.return_value = mode == "fresh"
        if mode == "error":
            redis.set.side_effect = ConnectionError("Redis unavailable")
        with (
            patch.object(mfa.crud_mfa_methods, "get", return_value={"id": "method", "secret": "encrypted"}),
            patch.object(mfa_service, "_decrypt_secret", return_value=secret),
            patch.object(mfa_service, "_check_mfa_lockout", new_callable=AsyncMock),
            patch.object(mfa_service, "_reset_mfa_lockout", new_callable=AsyncMock),
            patch.object(mfa, "get_redis", return_value=None) as acquire,
            patch("src.app.modules.users.crud.crud_users.get_user_with_tier_eager", return_value=None),
            patch.object(mfa, "audit", new_callable=AsyncMock),
        ):
            kwargs = {"redis_client": redis} if mode != "missing" else {}
            if mode == "fresh":
                result = await mfa_service.verify_totp_token(
                    12345, MFAVerifyRequest(totp_token=code), mock_db, prevent_replay=True, **kwargs
                )
                assert result["valid"] is True
            else:
                error = {"reused": ValidationError, "missing": ServiceUnavailableError, "error": ConnectionError}[mode]
                with pytest.raises(error):
                    await mfa_service.verify_totp_token(
                        12345, MFAVerifyRequest(totp_token=code), mock_db, prevent_replay=True, **kwargs
                    )
                mock_db.commit.assert_not_awaited()
            if mode != "missing":
                acquire.assert_not_called()
                redis.set.assert_awaited_once_with(
                    f"mfa_used:12345:{code}", "1", nx=True, ex=mfa.TOTP_REPLAY_MARKER_TTL
                )

    @pytest.mark.asyncio
    async def test_verify_totp_token_not_enabled_raises_error(self, mfa_service, mock_db, mock_user_id):
        """Test verifying TOTP when MFA not enabled raises error."""
        from src.app.modules.auth.crud import crud_mfa_methods
        from src.app.modules.auth.schemas import MFAVerifyRequest
        from src.app.shared.exceptions import UnauthorizedError

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=None):
            request = MFAVerifyRequest(totp_token="123456", backup_code=None)
            with pytest.raises(UnauthorizedError, match="not enabled"):
                await mfa_service.verify_totp_token(
                    user_id=mock_user_id,
                    request=request,
                    db=mock_db,
                )

    @pytest.mark.asyncio
    async def test_verify_totp_token_valid(self, mfa_service, mock_db, mock_user_id):
        """Test successful TOTP verification."""
        from src.app.modules.auth.crud import crud_mfa_methods
        from src.app.modules.auth.schemas import MFAVerifyRequest

        mfa_method = {
            "id": "test-id",
            "user_id": mock_user_id,
            "secret": "encrypted_secret",
            "backup_codes": [],
        }

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method):
            with patch.object(mfa_service, "_decrypt_secret", new_callable=AsyncMock, return_value="JBSWY3DPEHPK3PXP"):
                with patch("src.app.modules.auth.services.mfa.pyotp.TOTP") as mock_totp:
                    mock_totp_instance = Mock()
                    mock_totp_instance.verify.return_value = True
                    mock_totp.return_value = mock_totp_instance

                    request = MFAVerifyRequest(totp_token="123456", backup_code=None)
                    result = await mfa_service.verify_totp_token(
                        user_id=mock_user_id,
                        request=request,
                        db=mock_db,
                    )

        assert result["valid"] is True
        assert result["message"] == "Verification successful"

    @pytest.mark.asyncio
    async def test_verify_totp_token_invalid(self, mfa_service, mock_db, mock_user_id):
        """Test invalid TOTP verification fails."""
        from src.app.modules.auth.crud import crud_mfa_methods
        from src.app.modules.auth.schemas import MFAVerifyRequest
        from src.app.shared.exceptions import UnauthorizedError

        mfa_method = {
            "id": "test-id",
            "user_id": mock_user_id,
            "secret": "encrypted_secret",
            "backup_codes": [],
        }

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method):
            with patch.object(mfa_service, "_decrypt_secret", new_callable=AsyncMock, return_value="JBSWY3DPEHPK3PXP"):
                with patch("src.app.modules.auth.services.mfa.pyotp.TOTP") as mock_totp:
                    mock_totp_instance = Mock()
                    mock_totp_instance.verify.return_value = False
                    mock_totp.return_value = mock_totp_instance

                    # Mock backup code verification to also fail
                    with patch.object(
                        mfa_service, "_verify_backup_code", new_callable=AsyncMock, return_value={"verified": False}
                    ):
                        request = MFAVerifyRequest(totp_token="000000", backup_code=None)
                        with pytest.raises(UnauthorizedError, match="Invalid MFA token"):
                            await mfa_service.verify_totp_token(
                                user_id=mock_user_id,
                                request=request,
                                db=mock_db,
                            )


class TestGenerateBackupCodes:
    """Test backup code generation."""

    @pytest.mark.asyncio
    async def test_generate_backup_codes_count(self, mfa_service):
        """Test correct number of backup codes generated."""
        codes = await mfa_service._generate_backup_codes()
        assert len(codes) == BACKUP_CODE_COUNT

    @pytest.mark.asyncio
    async def test_generate_backup_codes_format(self, mfa_service):
        """Test backup code format."""
        codes = await mfa_service._generate_backup_codes()
        for code in codes:
            assert code.startswith(BACKUP_CODE_PREFIX)
            # S3/SEC-10: 80-bit codes -> BC- + four 5-char hex groups.
            assert len(code) == 26  # 3 + (5 + 1) * 4 - 1
            assert code.count("-") == 4

    @pytest.mark.asyncio
    async def test_generate_backup_codes_unique(self, mfa_service):
        """Test that all backup codes are unique."""
        codes = await mfa_service._generate_backup_codes()
        assert len(set(codes)) == len(codes)


class TestVerifyBackupCode:
    """Test backup code verification."""

    @pytest.mark.asyncio
    async def test_verify_backup_code_valid(self, mfa_service, mock_db, mock_user_id):
        """Test valid backup code verification."""
        from src.app.modules.auth.crud import crud_mfa_methods

        # Create a test backup code and its hash
        test_code = "BC-ABCDE-FGHIJ"
        code_hash = await mfa_service._hash_backup_code(test_code, mock_user_id)

        mfa_method = {
            "id": "test-id",
            "user_id": mock_user_id,
            "backup_codes": [code_hash],
        }

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method):
            # Mock the model instance for db.execute().scalar_one_or_none()
            mock_model = MagicMock()
            mock_model.backup_codes = [code_hash]

            mock_result = MagicMock()
            mock_result.scalar_one_or_none.return_value = mock_model
            mock_db.execute = AsyncMock(return_value=mock_result)

            # Patch verify_password in the core.security module where it's imported from
            with patch("src.app.core.security.verify_password", new_callable=AsyncMock, return_value=True):
                result = await mfa_service._verify_backup_code(
                    user_id=mock_user_id,
                    code=test_code,
                    db=mock_db,
                )

        assert result["valid"] is True
        assert result["message"] == "Verification successful"

    @pytest.mark.asyncio
    async def test_verify_backup_code_invalid(self, mfa_service, mock_db, mock_user_id):
        """Test invalid backup code verification fails."""
        from src.app.modules.auth.crud import crud_mfa_methods

        # Store the hash of one code
        stored_code = "BC-ABCDE-FGHIJ"
        code_hash = await mfa_service._hash_backup_code(stored_code, mock_user_id)

        mfa_method_dict = {
            "id": "test-id",
            "user_id": mock_user_id,
            "backup_codes": [code_hash],
        }

        mock_model = MagicMock()
        mock_model.backup_codes = [code_hash]

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method_dict):
            mock_result = MagicMock()
            mock_result.scalar_one_or_none.return_value = mock_model
            mock_db.execute = AsyncMock(return_value=mock_result)

            # Verify with a DIFFERENT code that doesn't match the stored hash
            wrong_code = "BC-ZZZZZ-ZZZZZ"
            result = await mfa_service._verify_backup_code(
                user_id=mock_user_id,
                code=wrong_code,
                db=mock_db,
            )

        assert result["valid"] is False
        assert result["message"] == "Invalid code"

    @pytest.mark.asyncio
    async def test_verify_backup_code_code_removed_after_use(self, mfa_service, mock_db, mock_user_id):
        """Test that backup code is removed after successful verification."""
        from src.app.modules.auth.crud import crud_mfa_methods

        test_code = "BC-ABCDE-FGHIJ"
        code_hash = await mfa_service._hash_backup_code(test_code, mock_user_id)

        mfa_method_dict = {
            "id": "test-id",
            "user_id": mock_user_id,
            "backup_codes": [code_hash],
        }

        mock_model = MagicMock()
        mock_model.backup_codes = [code_hash]

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method_dict):
            mock_result = MagicMock()
            mock_result.scalar_one_or_none.return_value = mock_model
            mock_db.execute = AsyncMock(return_value=mock_result)

            # Patch verify_password in the core.security module where it's imported from
            with patch("src.app.core.security.verify_password", new_callable=AsyncMock, return_value=True):
                await mfa_service._verify_backup_code(
                    user_id=mock_user_id,
                    code=test_code,
                    db=mock_db,
                )

        assert code_hash not in mock_model.backup_codes
        assert mock_db.commit.called


class TestDisableMFA:
    """Test MFA disablement."""

    @pytest.mark.asyncio
    async def test_disable_mfa_not_enabled_raises_error(self, mfa_service, mock_db, mock_user_id):
        """Test disabling MFA when not enabled raises error."""
        from src.app.modules.auth.crud import crud_mfa_methods
        from src.app.shared.exceptions import ValidationError

        mock_user = {"id": mock_user_id, "hashed_password": "hashed", "tenant_id": 1}

        with patch("src.app.modules.users.UserDirectory") as mock_user_service_cls:
            mock_user_service_cls.return_value.active = AsyncMock(return_value=_dumpable(mock_user))
            with patch("src.app.core.security.verify_password", new_callable=AsyncMock, return_value=True):
                with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=None):
                    with pytest.raises(ValidationError, match="not enabled"):
                        await mfa_service.disable_mfa(
                            user_id=mock_user_id,
                            password="valid_password",
                            totp_token="123456",
                            backup_code=None,
                            db=mock_db,
                        )

    @pytest.mark.asyncio
    async def test_disable_mfa_invalid_token_raises_error(self, mfa_service, mock_db, mock_user_id):
        """Test disabling MFA with invalid token raises error."""
        from src.app.modules.auth.crud import crud_mfa_methods
        from src.app.shared.exceptions import UnauthorizedError

        mfa_method = {
            "id": "test-id",
            "user_id": mock_user_id,
            "secret": "encrypted_secret",
        }
        mock_user = {"id": mock_user_id, "hashed_password": "hashed", "tenant_id": 1}

        with patch("src.app.modules.users.UserDirectory") as mock_user_service_cls:
            mock_user_service_cls.return_value.active = AsyncMock(return_value=_dumpable(mock_user))
            with patch("src.app.core.security.verify_password", new_callable=AsyncMock, return_value=True):
                with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method):
                    with patch.object(
                        mfa_service, "_decrypt_secret", new_callable=AsyncMock, return_value="JBSWY3DPEHPK3PXP"
                    ):  # noqa: E501
                        with patch("src.app.modules.auth.services.mfa.pyotp.TOTP") as mock_totp:
                            mock_totp_instance = Mock()
                            mock_totp_instance.verify.return_value = False
                            mock_totp.return_value = mock_totp_instance

                            with pytest.raises(UnauthorizedError, match="Invalid MFA token"):
                                await mfa_service.disable_mfa(
                                    user_id=mock_user_id,
                                    password="valid_password",
                                    totp_token="000000",
                                    backup_code=None,
                                    db=mock_db,
                                )

    @pytest.mark.asyncio
    async def test_disable_mfa_success(self, mfa_service, mock_db, mock_user_id):
        """Test successful MFA disablement."""
        from src.app.modules.auth.crud import crud_mfa_methods

        mfa_method = {
            "id": "test-id",
            "user_id": mock_user_id,
            "secret": "encrypted_secret",
        }
        mock_user = {"id": mock_user_id, "hashed_password": "hashed", "tenant_id": 1}

        with patch("src.app.modules.users.UserDirectory") as mock_user_service_cls:
            mock_user_service_cls.return_value.active = AsyncMock(return_value=_dumpable(mock_user))
            with patch("src.app.core.security.verify_password", new_callable=AsyncMock, return_value=True):
                with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method):
                    with patch.object(crud_mfa_methods, "delete", new_callable=AsyncMock):
                        with patch.object(
                            mfa_service, "_decrypt_secret", new_callable=AsyncMock, return_value="JBSWY3DPEHPK3PXP"
                        ):  # noqa: E501
                            with patch("src.app.modules.auth.services.mfa.pyotp.TOTP") as mock_totp:
                                mock_totp_instance = Mock()
                                mock_totp_instance.verify.return_value = True
                                mock_totp.return_value = mock_totp_instance

                                result = await mfa_service.disable_mfa(
                                    user_id=mock_user_id,
                                    password="valid_password",
                                    totp_token="123456",
                                    backup_code=None,
                                    db=mock_db,
                                )

        assert result["message"] == "MFA disabled successfully"


class TestIsMFAEnabled:
    """Test MFA enabled status check."""

    @pytest.mark.asyncio
    async def test_is_mfa_enabled_true(self, mfa_service, mock_db, mock_user_id):
        """Test that is_mfa_enabled returns True when MFA is enabled."""
        from src.app.modules.auth.crud import crud_mfa_methods

        with patch.object(crud_mfa_methods, "exists", new_callable=AsyncMock, return_value=True):
            result = await mfa_service.is_mfa_enabled(mock_user_id, mock_db)

        assert result is True

    @pytest.mark.asyncio
    async def test_is_mfa_enabled_false(self, mfa_service, mock_db, mock_user_id):
        """Test that is_mfa_enabled returns False when MFA is not enabled."""
        from src.app.modules.auth.crud import crud_mfa_methods

        with patch.object(crud_mfa_methods, "exists", new_callable=AsyncMock, return_value=False):
            result = await mfa_service.is_mfa_enabled(mock_user_id, mock_db)

        assert result is False


class TestGetMFAStatus:
    """Test getting MFA status."""

    @pytest.mark.asyncio
    async def test_get_mfa_status_not_enabled(self, mfa_service, mock_db, mock_user_id):
        """Test MFA status when not enabled."""
        from src.app.modules.auth.crud import crud_mfa_methods

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=None):
            result = await mfa_service.get_mfa_status(mock_user_id, mock_db)

        assert result["is_enabled"] is False
        assert result["backup_codes_remaining"] is None
        assert result["last_used"] is None

    @pytest.mark.asyncio
    async def test_get_mfa_status_enabled(self, mfa_service, mock_db, mock_user_id):
        """Test MFA status when enabled."""
        from src.app.modules.auth.crud import crud_mfa_methods

        mfa_method = {
            "id": "test-id",
            "user_id": mock_user_id,
            "method_type": "totp",
            "backup_codes": ["hash1", "hash2", "hash3"],
            "last_used_at": datetime.now(),
        }

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method):
            result = await mfa_service.get_mfa_status(mock_user_id, mock_db)

        assert result["is_enabled"] is True
        assert result["backup_codes_remaining"] == 3
        assert result["last_used"] is not None


class TestEncryptDecryptSecret:
    """Test secret encryption and decryption."""

    @pytest.mark.asyncio
    async def test_encrypt_decrypt_roundtrip(self, mfa_service):
        """Test that encryption followed by decryption returns original secret."""
        original_secret = "JBSWY3DPEHPK3PXP"

        encrypted = await mfa_service._encrypt_secret(original_secret)
        decrypted = await mfa_service._decrypt_secret(encrypted)

        assert decrypted == original_secret

    @pytest.mark.asyncio
    async def test_encrypted_value_different_from_plaintext(self, mfa_service):
        """Test that encrypted value is different from plaintext."""
        original_secret = "JBSWY3DPEHPK3PXP"

        encrypted = await mfa_service._encrypt_secret(original_secret)

        assert encrypted != original_secret
        assert isinstance(encrypted, str)


class TestHashBackupCode:
    """Test backup code hashing."""

    @pytest.mark.asyncio
    async def test_hash_backup_code_produces_sha256_hash(self, mfa_service, mock_user_id):
        """Test that hashing produces a SHA256 hex digest."""
        code = "BC-ABCDE-FGHIJ"

        hash1 = await mfa_service._hash_backup_code(code, mock_user_id)

        # SHA256 hex digests are 64 characters long and contain only hex digits
        assert len(hash1) == 64
        int(hash1, 16)  # Will raise ValueError if not valid hex

    @pytest.mark.asyncio
    async def test_hash_backup_code_same_calls_same_hashes(self, mfa_service, mock_user_id):
        """Test that SHA256 produces identical hashes for same input (deterministic)."""
        code = "BC-ABCDE-FGHIJ"

        hash1 = await mfa_service._hash_backup_code(code, mock_user_id)
        hash2 = await mfa_service._hash_backup_code(code, mock_user_id)

        # SHA256 is deterministic, so hashes should match
        assert hash1 == hash2

    @pytest.mark.asyncio
    async def test_hash_backup_code_different_codes_different_hashes(self, mfa_service, mock_user_id):
        """Test that different codes produce different hashes."""
        code1 = "BC-ABCDE-FGHIJ"
        code2 = "BC-ABCDE-FGHIK"

        hash1 = await mfa_service._hash_backup_code(code1, mock_user_id)
        hash2 = await mfa_service._hash_backup_code(code2, mock_user_id)

        assert hash1 != hash2


class TestMFALockout:
    """Test MFA lockout mechanism after failed attempts."""

    @pytest.mark.asyncio
    async def test_verify_totp_token_multiple_failures_raise_unauthorized(self, mfa_service, mock_db, mock_user_id):
        """Test that multiple failed TOTP attempts raise UnauthorizedException.

        Note: Rate limiting is enforced at the router layer, not in the service.
        This test verifies the service correctly rejects invalid tokens.
        """
        from src.app.modules.auth.crud import crud_mfa_methods
        from src.app.modules.auth.schemas import MFAVerifyRequest
        from src.app.shared.exceptions import UnauthorizedError

        mfa_method = {
            "id": "test-id",
            "user_id": mock_user_id,
            "secret": "encrypted_secret",
            "backup_codes": [],
        }

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method):
            with patch.object(mfa_service, "_decrypt_secret", new_callable=AsyncMock, return_value="JBSWY3DPEHPK3PXP"):
                with patch("src.app.modules.auth.services.mfa.pyotp.TOTP") as mock_totp:
                    mock_totp_instance = Mock()
                    mock_totp_instance.verify.return_value = False
                    mock_totp.return_value = mock_totp_instance

                    # Each failed attempt should raise UnauthorizedException
                    for _ in range(5):
                        request = MFAVerifyRequest(totp_token="000000", backup_code=None)
                        with pytest.raises(UnauthorizedError, match="Invalid MFA token"):
                            await mfa_service.verify_totp_token(
                                user_id=mock_user_id,
                                request=request,
                                db=mock_db,
                            )


class TestBackupCodeUsage:
    """Test backup code consumption and remaining count."""

    @pytest.mark.asyncio
    async def test_backup_code_consumes_one_credit(self, mfa_service, mock_db, mock_user_id):
        """Test that using a backup code reduces remaining count by 1."""
        from src.app.modules.auth.crud import crud_mfa_methods

        # Create 3 backup codes
        test_codes = ["BC-ABCDE-FGHIJ", "BC-KLMNO-PQRST", "BC-UVWXY-Z1234"]
        code_hashes = [await mfa_service._hash_backup_code(code, mock_user_id) for code in test_codes]

        mfa_method_dict = {
            "id": "test-id",
            "user_id": mock_user_id,
            "backup_codes": code_hashes,
        }

        mock_model = MagicMock()
        mock_model.backup_codes = code_hashes.copy()

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method_dict):
            mock_result = MagicMock()
            mock_result.scalar_one_or_none.return_value = mock_model
            mock_db.execute = AsyncMock(return_value=mock_result)

            # Use first backup code
            result = await mfa_service._verify_backup_code(
                user_id=mock_user_id,
                code=test_codes[0],
                db=mock_db,
            )

        assert result["valid"] is True
        assert result["backup_codes_remaining"] == 2  # 10 - 1 = 9, but we only have 3 in test
        assert len(mock_model.backup_codes) == 2
        assert code_hashes[0] not in mock_model.backup_codes

    @pytest.mark.asyncio
    async def test_backup_code_cannot_be_reused(self, mfa_service, mock_db, mock_user_id):
        """Test that a used backup code cannot be used again."""
        from src.app.modules.auth.crud import crud_mfa_methods

        test_code = "BC-ABCDE-FGHIJ"
        code_hash = await mfa_service._hash_backup_code(test_code, mock_user_id)

        mfa_method_dict = {
            "id": "test-id",
            "user_id": mock_user_id,
            "backup_codes": [code_hash],
        }

        mock_model = MagicMock()
        mock_model.backup_codes = [code_hash]

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method_dict):
            mock_result = MagicMock()
            mock_result.scalar_one_or_none.return_value = mock_model
            mock_db.execute = AsyncMock(return_value=mock_result)

            # Use backup code first time
            result1 = await mfa_service._verify_backup_code(
                user_id=mock_user_id,
                code=test_code,
                db=mock_db,
            )

            assert result1["valid"] is True
            assert result1["backup_codes_remaining"] == 0

            # Try to use same code again
            result2 = await mfa_service._verify_backup_code(
                user_id=mock_user_id,
                code=test_code,
                db=mock_db,
            )

            assert result2["valid"] is False
            assert result2["backup_codes_remaining"] is None

    @pytest.mark.asyncio
    async def test_backup_code_usage_updates_last_used_at(self, mfa_service, mock_db, mock_user_id):
        """Test that using a backup code updates last_used_at timestamp."""
        from datetime import datetime

        from src.app.modules.auth.crud import crud_mfa_methods

        test_code = "BC-ABCDE-FGHIJ"
        code_hash = await mfa_service._hash_backup_code(test_code, mock_user_id)

        mfa_method_dict = {
            "id": "test-id",
            "user_id": mock_user_id,
            "backup_codes": [code_hash],
        }

        mock_model = MagicMock()
        mock_model.backup_codes = [code_hash]
        mock_model.last_used_at = None

        with patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method_dict):
            mock_result = MagicMock()
            mock_result.scalar_one_or_none.return_value = mock_model
            mock_db.execute = AsyncMock(return_value=mock_result)

            await mfa_service._verify_backup_code(
                user_id=mock_user_id,
                code=test_code,
                db=mock_db,
            )

        assert mock_model.last_used_at is not None
        assert isinstance(mock_model.last_used_at, datetime)


class TestTotpReplayProtection:
    """P1-6: used-code markers must outlive the code's validity window."""

    @pytest.mark.asyncio
    async def test_replay_marker_ttl_covers_validity_window(self, mfa_service, mock_db, mock_user_id):
        """Marker TTL must cover (2*SKEW+1) intervals + margin (was 30s: ~60s replay)."""
        from src.app.modules.auth.crud import crud_mfa_methods
        from src.app.modules.auth.schemas import MFAVerifyRequest
        from src.app.modules.auth.services.mfa import TOTP_INTERVAL, TOTP_REPLAY_MARKER_TTL, TOTP_SKEW

        assert TOTP_REPLAY_MARKER_TTL >= (2 * TOTP_SKEW + 1) * TOTP_INTERVAL

        mfa_method = {
            "id": "test-id",
            "user_id": mock_user_id,
            "secret": "encrypted_secret",
            "backup_codes": [],
        }
        mock_client = AsyncMock()
        mock_client.set.return_value = True

        with (
            patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method),
            patch.object(mfa_service, "_decrypt_secret", new_callable=AsyncMock, return_value="JBSWY3DPEHPK3PXP"),
            patch("src.app.modules.auth.services.mfa.pyotp.TOTP") as mock_totp,
            patch.object(mfa_service, "_check_mfa_lockout", new_callable=AsyncMock),
            patch.object(mfa_service, "_reset_mfa_lockout", new_callable=AsyncMock),
            patch("src.app.modules.auth.services.mfa.get_redis", return_value=mock_client),
        ):
            mock_totp_instance = Mock()
            mock_totp_instance.verify.return_value = True
            mock_totp.return_value = mock_totp_instance

            request = MFAVerifyRequest(totp_token="123456", backup_code=None)
            result = await mfa_service.verify_totp_token(
                user_id=mock_user_id,
                request=request,
                db=mock_db,
                prevent_replay=True,
            )

        assert result["valid"] is True
        mock_client.set.assert_awaited_once_with(
            f"mfa_used:{mock_user_id}:123456", "1", nx=True, ex=TOTP_REPLAY_MARKER_TTL
        )

    @pytest.mark.asyncio
    async def test_replayed_code_rejected(self, mfa_service, mock_db, mock_user_id):
        """Second use of the same code raises even though TOTP still verifies."""
        from src.app.modules.auth.crud import crud_mfa_methods
        from src.app.modules.auth.schemas import MFAVerifyRequest
        from src.app.shared.exceptions import ValidationError

        mfa_method = {
            "id": "test-id",
            "user_id": mock_user_id,
            "secret": "encrypted_secret",
            "backup_codes": [],
        }
        mock_client = AsyncMock()
        mock_client.set.return_value = None  # NX lost: code already used

        with (
            patch.object(crud_mfa_methods, "get", new_callable=AsyncMock, return_value=mfa_method),
            patch.object(mfa_service, "_decrypt_secret", new_callable=AsyncMock, return_value="JBSWY3DPEHPK3PXP"),
            patch("src.app.modules.auth.services.mfa.pyotp.TOTP") as mock_totp,
            patch.object(mfa_service, "_check_mfa_lockout", new_callable=AsyncMock),
            patch("src.app.modules.auth.services.mfa.get_redis", return_value=mock_client),
        ):
            mock_totp_instance = Mock()
            mock_totp_instance.verify.return_value = True
            mock_totp.return_value = mock_totp_instance

            request = MFAVerifyRequest(totp_token="123456", backup_code=None)
            with pytest.raises(ValidationError, match="already been used"):
                await mfa_service.verify_totp_token(
                    user_id=mock_user_id,
                    request=request,
                    db=mock_db,
                    prevent_replay=True,
                )
