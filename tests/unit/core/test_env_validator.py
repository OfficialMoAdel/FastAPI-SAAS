import os
from unittest import mock

import pytest

from src.app.core.env_validator import (
    EnvironmentValidator,
    ValidationSeverity,
)


class TestEnvironmentValidator:
    @pytest.fixture
    def mock_env(self):
        """Mock environment variables."""
        with mock.patch.dict(os.environ, {}, clear=True):
            yield

    def test_validate_variable_min_length(self):
        """Test validation of minimum length."""
        rules = {"min_length": 5, "description": "Too short"}

        # Too short
        result = EnvironmentValidator._validate_variable("TEST_VAR", "1234", rules)
        assert result is not None
        assert result.severity == ValidationSeverity.ERROR
        assert "minimum 5 characters" in result.message

        # Valid length
        result = EnvironmentValidator._validate_variable("TEST_VAR", "12345", rules)
        assert result is None

    def test_validate_variable_pattern(self):
        """Test validation of regex pattern."""
        rules = {"pattern": r"^\d+$", "description": "Must be digits"}

        # Invalid pattern
        result = EnvironmentValidator._validate_variable("TEST_VAR", "abc", rules)
        assert result is not None
        assert result.severity == ValidationSeverity.ERROR
        assert "does not match required pattern" in result.message

        # Valid pattern
        result = EnvironmentValidator._validate_variable("TEST_VAR", "123", rules)
        assert result is None

    def test_check_insecure_defaults(self, mock_env):
        """Test detection of insecure default passwords."""
        # Test insecure password
        with mock.patch.dict(os.environ, {"ADMIN_PASSWORD": "admin"}):
            results = EnvironmentValidator._check_insecure_defaults()
            assert len(results) == 1
            assert results[0].key == "ADMIN_PASSWORD"
            assert "insecure default" in results[0].message
            assert results[0].severity == ValidationSeverity.ERROR

        # Test secure password
        with mock.patch.dict(os.environ, {"ADMIN_PASSWORD": "StrongPassword123!"}):
            results = EnvironmentValidator._check_insecure_defaults()
            assert len(results) == 0

    def test_check_production_settings(self, mock_env):
        """Test production settings validation."""
        # Test DEBUG enabled in production
        with mock.patch.dict(
            os.environ,
            {"ENVIRONMENT": "production", "DEBUG": "true", "FRONTEND_URL": "https://app.example.com"},
        ):
            results = EnvironmentValidator._check_production_settings()
            assert len(results) == 1
            assert results[0].key == "DEBUG"
            assert "DEBUG should not be enabled" in results[0].message
            assert results[0].severity == ValidationSeverity.ERROR

        # Test DEBUG disabled in production
        with mock.patch.dict(
            os.environ,
            {"ENVIRONMENT": "production", "DEBUG": "false", "FRONTEND_URL": "https://app.example.com"},
        ):
            results = EnvironmentValidator._check_production_settings()
            assert len(results) == 0

        # Test DEBUG enabled in local
        with mock.patch.dict(os.environ, {"ENVIRONMENT": "local", "DEBUG": "true"}):
            results = EnvironmentValidator._check_production_settings()
            assert len(results) == 0

    def test_validate_all(self, mock_env):
        """Test comprehensive validation."""
        env_vars = {
            "ADMIN_PASSWORD": "admin",  # Insecure default (Error)
            "POSTGRES_PASSWORD": "short",  # Too short (Error)
            "ENVIRONMENT": "production",
            "DEBUG": "true",  # Debug in prod (Error)
        }

        with mock.patch.dict(os.environ, env_vars):
            results = EnvironmentValidator.validate_all()

            # Should have 3 errors
            assert len(results) >= 3
            keys = [r.key for r in results]
            assert "ADMIN_PASSWORD" in keys
            assert "POSTGRES_PASSWORD" in keys
            assert "DEBUG" in keys

    def test_get_summary(self, mock_env):
        """Test summary generation."""
        env_vars = {
            "ADMIN_PASSWORD": "admin",  # Error
        }

        with mock.patch.dict(os.environ, env_vars):
            summary = EnvironmentValidator.get_summary()
            assert summary["errors"] >= 1
            assert isinstance(summary["warnings"], int)
            assert isinstance(summary["info"], int)

    @mock.patch("src.app.core.env_validator.logger")
    def test_validate_and_log_failure(self, mock_logger, mock_env):
        """Test logging and failure return."""
        env_vars = {"ADMIN_PASSWORD": "admin"}  # Error

        with mock.patch.dict(os.environ, env_vars):
            success = EnvironmentValidator.validate_and_log()

            assert success is False
            mock_logger.error.assert_called()

    @mock.patch("src.app.core.env_validator.logger")
    def test_validate_and_log_success(self, mock_logger, mock_env):
        """Test logging and success return."""
        env_vars = {
            "ADMIN_PASSWORD": "SuperS3cretP@ssw0rd!123",
            "POSTGRES_PASSWORD": "StrongDBPassword123!",
            "ENVIRONMENT": "production",
            "DEBUG": "false",
            "FRONTEND_URL": "https://app.example.com",
            "AI_ENABLED": "false",  # Disable AI to avoid Ollama connectivity check
        }

        with mock.patch.dict(os.environ, env_vars):
            success = EnvironmentValidator.validate_and_log()

            assert success is True
            # Should not log errors
            mock_logger.error.assert_not_called()

    def test_check_ai_providers_default_base_url_is_not_an_error(self):
        """S-37: the default OLLAMA_BASE_URL must NOT be reported missing.

        This is the regression the old os.getenv read caused: a deployment that
        never exported OLLAMA_BASE_URL was told it was required, even though the
        setting has always defaulted to http://localhost:11434.
        """
        with mock.patch("src.app.core.config.settings.ai") as ai:
            ai.AI_ENABLED = True
            ai.AI_ACTIVE_PROVIDER = "ollama"
            ai.OLLAMA_BASE_URL = "http://localhost:11434"

            with mock.patch("httpx.get"):
                results = EnvironmentValidator._check_ai_providers()

        # No "is required" ERROR. A connectivity WARNING is still legitimate —
        # this asserts the specific defect, which was an ERROR that blocked boot
        # for a setting that already had a default.
        errors = [
            r for r in results if r.key == "OLLAMA_BASE_URL" and r.severity == ValidationSeverity.ERROR
        ]
        assert not errors, errors

    def test_check_ai_providers_disabled(self, mock_env):
        """AI disabled -> no findings. (S-37: read from typed settings.)"""
        with mock.patch("src.app.core.config.settings.ai") as ai:
            ai.AI_ENABLED = False
            results = EnvironmentValidator._check_ai_providers()

        assert len(results) == 0

    def test_check_ai_providers_ollama_missing_url(self, mock_env):
        """An EMPTY OLLAMA_BASE_URL is still an error.

        S-37: the validator now reads the TYPED settings rather than os.getenv.
        `OLLAMA_BASE_URL` has a Pydantic default, so "unset in the environment"
        is NOT an error any more — that was the bug, since a valid deployment
        was blocked at boot for a setting that already had a default. This test
        covers the case that genuinely IS an error: the value being blank.
        """
        with mock.patch("src.app.core.config.settings.ai") as ai:
            ai.AI_ENABLED = True
            ai.AI_ACTIVE_PROVIDER = "ollama"
            ai.OLLAMA_BASE_URL = ""

            results = EnvironmentValidator._check_ai_providers()

        assert len(results) == 1
        assert results[0].key == "OLLAMA_BASE_URL"
        assert "required" in results[0].message.lower()
        assert results[0].severity == ValidationSeverity.ERROR

    @mock.patch("httpx.get")
    def test_check_ai_providers_ollama_unreachable(self, mock_get, mock_env):
        """Test Ollama validation when server is unreachable."""
        mock_response = mock.Mock()
        mock_response.status_code = 500
        mock_get.return_value = mock_response

        with mock.patch("src.app.core.config.settings.ai") as ai:
            ai.AI_ENABLED = True
            ai.AI_ACTIVE_PROVIDER = "ollama"
            ai.OLLAMA_BASE_URL = "http://localhost:11434"

            results = EnvironmentValidator._check_ai_providers()
            assert len(results) == 1
            assert results[0].key == "OLLAMA_BASE_URL"
            assert "not reachable" in results[0].message.lower()
            assert results[0].severity == ValidationSeverity.WARNING

    @mock.patch("httpx.get")
    def test_check_ai_providers_ollama_reachable(self, mock_get, mock_env):
        """Test Ollama validation when server is reachable."""
        mock_response = mock.Mock()
        mock_response.status_code = 200
        mock_get.return_value = mock_response

        with mock.patch("src.app.core.config.settings.ai") as ai:
            ai.AI_ENABLED = True
            ai.AI_ACTIVE_PROVIDER = "ollama"
            ai.OLLAMA_BASE_URL = "http://localhost:11434"

            results = EnvironmentValidator._check_ai_providers()
            assert len(results) == 0


# =============================================================================
# Provisioning Smoke Tests (consolidated from test_deployment_env_provisioning.py)
# =============================================================================

_PROVISIONING_REPO_ROOT = __import__("pathlib").Path(__file__).resolve().parents[3]
_PROVISIONED_ENV = """\
ENVIRONMENT=local
SECRET_KEY=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
ADMIN_PASSWORD=LocalDevAdminPass123!
POSTGRES_USER=postgres
POSTGRES_PASSWORD=localdevpassword123
POSTGRES_DB=test_db
POSTGRES_SERVER=localhost
POSTGRES_PORT=5432
REDIS_CACHE_HOST=localhost
REDIS_CACHE_PORT=6379
REDIS_QUEUE_HOST=localhost
REDIS_QUEUE_PORT=6379
"""
_PROVISIONING_STRIPPED_EXACT = {"ADMIN_PASSWORD", "ENVIRONMENT", "SECRET_KEY", "PYTHONPATH"}
_PROVISIONING_STRIPPED_PREFIXES = ("POSTGRES_", "REDIS_")


def _clean_provisioning_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in _PROVISIONING_STRIPPED_EXACT
        and not key.upper().startswith(_PROVISIONING_STRIPPED_PREFIXES)
    }
    env["PYTHONPATH"] = str(_PROVISIONING_REPO_ROOT)
    return env


def _import_app_in_dir(cwd):
    import subprocess
    import sys

    return subprocess.run(
        [sys.executable, "-c", "import src.app.main; print('BOOT_OK')"],
        cwd=cwd,
        env=_clean_provisioning_env(),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def test_import_fails_closed_without_provisioned_environment(tmp_path) -> None:
    result = _import_app_in_dir(tmp_path)
    output = result.stdout + result.stderr
    assert result.returncode != 0, "the app booted without its required database settings"
    assert "POSTGRES_USER" in output
    assert "POSTGRES_PASSWORD" in output


def test_import_succeeds_with_provisioned_env_in_working_directory(tmp_path) -> None:
    (tmp_path / ".env").write_text(_PROVISIONED_ENV, encoding="utf-8")
    result = _import_app_in_dir(tmp_path)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "BOOT_OK" in result.stdout
