"""Environment variable validation with severity levels.

P2-13: sanctioned raw-environment reader. This validator deliberately
inspects the raw process environment (not Pydantic settings) because its
contract is pre-Pydantic operator-input validation: insecure defaults,
pattern checks, production guards, and provider reachability. Tests pin
this contract via os.environ patching.
"""

import math
import os
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any
from urllib.parse import urlparse

from src.app.core.logger import get_logger

logger = get_logger(__name__)


class ValidationSeverity(Enum):
    ERROR = "error"  # Blocks startup
    WARNING = "warning"  # Logs warning, continues
    INFO = "info"  # Informational


@dataclass
class ValidationResult:
    key: str
    severity: ValidationSeverity
    message: str


class EnvironmentValidator:
    """
    Environment variable validator with severity levels.

    Complements Pydantic validation with:
    - Insecure default detection
    - Pattern-based validation
    - Production-specific checks
    """

    INSECURE_DEFAULTS = ["password", "123456", "admin", "root", "secret", "changeme"]

    VALIDATION_RULES: dict[str, dict[str, Any]] = {
        "ADMIN_PASSWORD": {
            "min_length": 16,
            "description": "Admin password should be very strong",
        },
        "POSTGRES_PASSWORD": {
            "min_length": 8,
            "description": "Database password should be strong",
        },
    }

    @classmethod
    def validate_all(cls) -> list[ValidationResult]:
        """Run all validations and return results."""
        results: list[ValidationResult] = []

        # Check validation rules
        for var, rules in cls.VALIDATION_RULES.items():
            value = os.getenv(var)
            if value is None:
                continue

            result = cls._validate_variable(var, value, rules)
            if result:
                results.append(result)

        # Check insecure defaults
        results.extend(cls._check_insecure_defaults())

        # Check production settings
        results.extend(cls._check_production_settings())

        # Check AI provider configuration
        results.extend(cls._check_ai_providers())

        # Check graceful shutdown budget alignment
        results.extend(cls._check_shutdown_budgets())

        return results

    @classmethod
    def _validate_variable(cls, var: str, value: str, rules: dict[str, Any]) -> ValidationResult | None:
        """Validate a single variable."""
        if "min_length" in rules and len(value) < rules["min_length"]:
            return ValidationResult(
                key=var,
                severity=ValidationSeverity.ERROR,
                message=f"{rules['description']} (minimum {rules['min_length']} characters)",
            )

        if "pattern" in rules and not re.match(rules["pattern"], value):
            return ValidationResult(
                key=var,
                severity=ValidationSeverity.ERROR,
                message=f"{var} does not match required pattern",
            )

        return None

    @classmethod
    def _check_insecure_defaults(cls) -> list[ValidationResult]:
        """Check for insecure default passwords."""
        results = []

        for var in ["ADMIN_PASSWORD", "POSTGRES_PASSWORD"]:
            value = os.getenv(var)
            if value and value.lower() in cls.INSECURE_DEFAULTS:
                results.append(
                    ValidationResult(
                        key=var,
                        severity=ValidationSeverity.ERROR,
                        message=f"{var} uses an insecure default password",
                    )
                )

        return results

    @classmethod
    def _check_production_settings(cls) -> list[ValidationResult]:
        """Check production-specific settings."""
        results = []

        # P2-C (31.4): Read typed settings.env.ENVIRONMENT (which respects .env)
        # alongside os.getenv so .env-configured production/staging is never missed.
        from src.app.core.config import EnvironmentOption
        from src.app.core.config import settings as _settings

        raw_env = os.getenv("ENVIRONMENT")
        env_name = raw_env.lower() if raw_env is not None else _settings.env.ENVIRONMENT.value
        if env_name == EnvironmentOption.PRODUCTION.value:
            if os.getenv("DEBUG", "").lower() in ["true", "1"]:
                results.append(
                    ValidationResult(
                        key="DEBUG",
                        severity=ValidationSeverity.ERROR,
                        message="DEBUG should not be enabled in production",
                    )
                )

        # P0-B (35.2) / P0-2: Multi-worker production/staging deployments with
        # CRUDAdmin enabled must use Redis session storage rather than memory.
        # Honor live os.getenv overrides when set, falling back to typed
        # settings defaults (CRUD_ADMIN_ENABLED=False, CRUD_ADMIN_REDIS_ENABLED=True).
        if env_name in (EnvironmentOption.PRODUCTION.value, EnvironmentOption.STAGING.value):
            raw_workers = (
                os.getenv("DB_WORKERS") or os.getenv("WEB_CONCURRENCY") or str(_settings.postgres.DB_WORKERS)
            ).strip()
            try:
                workers = int(raw_workers)
            except ValueError:
                workers = 1
            _true_tokens = ("true", "1", "yes", "on", "t", "y")
            _false_tokens = ("false", "0", "no", "off", "f", "n", "")
            raw_admin_enabled = os.getenv("CRUD_ADMIN_ENABLED")
            admin_enabled = (
                raw_admin_enabled.strip().lower() not in _false_tokens
                if raw_admin_enabled is not None
                else bool(_settings.admin.CRUD_ADMIN_ENABLED)
            )
            raw_admin_redis = os.getenv("CRUD_ADMIN_REDIS_ENABLED")
            admin_redis_enabled = (
                raw_admin_redis.strip().lower() in _true_tokens
                if raw_admin_redis is not None
                else bool(_settings.admin.CRUD_ADMIN_REDIS_ENABLED)
            )
            if workers > 1 and admin_enabled and not admin_redis_enabled:
                results.append(
                    ValidationResult(
                        key="CRUD_ADMIN_REDIS_ENABLED",
                        severity=ValidationSeverity.ERROR,
                        message=(
                            "CRUD_ADMIN_REDIS_ENABLED must be true in multi-worker "
                            f"{env_name} deployments (workers={workers}) to prevent broken admin sessions"
                        ),
                    )
                )

            # Wave 1 P1-3 (R2-37) + P1-2: Validate FRONTEND_URL at boot in staging/production
            # so token-link flows (password reset, magic link, verification, invites)
            # fail fast at startup instead of turning into localhost links or request-time 500s.
            from src.app.core.config import is_local_or_unspecified_host

            raw_frontend_url = os.getenv("FRONTEND_URL")
            frontend_url = (
                raw_frontend_url.strip()
                if raw_frontend_url is not None
                else (_settings.app.FRONTEND_URL or "").strip()
            )
            default_frontend = (
                str(type(_settings.app).model_fields["FRONTEND_URL"].default or "").strip().rstrip("/")
            )
            is_builtin_default = raw_frontend_url is None and frontend_url.rstrip("/") == default_frontend
            try:
                parsed_frontend = urlparse(frontend_url) if frontend_url else None
            except ValueError:
                parsed_frontend = None
            frontend_host = (parsed_frontend.hostname or "").strip().lower() if parsed_frontend is not None else ""
            is_local_host = is_local_or_unspecified_host(frontend_host)
            has_disallowed_url_parts = parsed_frontend is not None and bool(
                any(ch in frontend_url for ch in ("\\", "\r", "\n", "\t"))
                or ";" in parsed_frontend.netloc
                or ";" in parsed_frontend.path
                or parsed_frontend.params
                or parsed_frontend.query
                or parsed_frontend.fragment
                or parsed_frontend.username
                or parsed_frontend.password
            )
            if (
                not frontend_url
                or is_builtin_default
                or parsed_frontend is None
                or parsed_frontend.scheme not in ("http", "https")
                or not parsed_frontend.netloc
                or not frontend_host
                or is_local_host
                or has_disallowed_url_parts
            ):
                results.append(
                    ValidationResult(
                        key="FRONTEND_URL",
                        severity=ValidationSeverity.ERROR,
                        message=(
                            "FRONTEND_URL must be configured as a non-local http(s) origin URL without "
                            f"query, fragment, or embedded credentials in {env_name} deployments for "
                            "auth, SSO, and notification token links"
                        ),
                    )
                )

        return results

    @classmethod
    def _check_ai_providers(cls) -> list[ValidationResult]:
        """Check AI provider configuration."""
        results: list[ValidationResult] = []

        # S-37 FIX: read the TYPED settings, not os.getenv. Three problems with
        # the old reads:
        #   * AI_ENABLED / AI_ACTIVE_PROVIDER were declared nowhere, so
        #     os.getenv was the only source and the flat-config delegation had
        #     nothing to resolve;
        #   * OLLAMA_BASE_URL HAS a Pydantic default ("http://localhost:11434"),
        #     which os.getenv can never see — so a perfectly valid production
        #     deployment that never exported it was reported as an ERROR and
        #     blocked at boot for a setting that was fine;
        #   * the two sources could disagree (env says one thing, settings say
        #     another) and the validator would act on the wrong one.
        from src.app.core.config import settings as _settings

        ai_settings = _settings.ai
        if not ai_settings.AI_ENABLED:
            return results

        active_provider = ai_settings.AI_ACTIVE_PROVIDER.lower()

        if active_provider == "ollama":
            ollama_base_url = ai_settings.OLLAMA_BASE_URL
            if not ollama_base_url:
                results.append(
                    ValidationResult(
                        key="OLLAMA_BASE_URL",
                        severity=ValidationSeverity.ERROR,
                        message="OLLAMA_BASE_URL is required when AI_ACTIVE_PROVIDER is 'ollama'",
                    )
                )
            else:
                try:
                    import httpx
                except ImportError:
                    results.append(
                        ValidationResult(
                            key="OLLAMA_BASE_URL",
                            severity=ValidationSeverity.INFO,
                            message=(
                                f"OLLAMA_BASE_URL is set to {ollama_base_url} "
                                "(connectivity check skipped - httpx not available)"
                            ),
                        )
                    )
                else:
                    # P2-8: run the blocking sync httpx.get off the event loop
                    # (validate_and_log is invoked from inside FastAPI's
                    # async lifespan, where this would otherwise stall the
                    # loop up to 5s). asyncio.to_thread would require a
                    # running loop; ThreadPoolExecutor works from any sync
                    # caller.
                    from concurrent.futures import ThreadPoolExecutor

                    # P2-C (31.4): Avoid `with ThreadPoolExecutor()` which calls
                    # shutdown(wait=True) and blocks past the 2.5s timeout if DNS hangs.
                    _pool = ThreadPoolExecutor(max_workers=1)
                    try:
                        response = _pool.submit(
                            lambda: httpx.get(f"{ollama_base_url}/api/tags", timeout=2.0)
                        ).result(timeout=2.5)
                    except (httpx.HTTPError, httpx.InvalidURL, OSError, TimeoutError, RuntimeError):
                        response = None
                        is_reachable = False
                    else:
                        is_reachable = response is not None and response.status_code == 200
                    finally:
                        _pool.shutdown(wait=False, cancel_futures=True)
                    if response is not None and not is_reachable:
                        results.append(
                            ValidationResult(
                                key="OLLAMA_BASE_URL",
                                severity=ValidationSeverity.WARNING,
                                message=f"Ollama at {ollama_base_url} is not reachable",
                            )
                        )
                    elif response is None:
                        results.append(
                            ValidationResult(
                                key="OLLAMA_BASE_URL",
                                severity=ValidationSeverity.WARNING,
                                message=f"Could not verify Ollama connectivity at {ollama_base_url}",
                            )
                        )
        return results

    @classmethod
    def _check_shutdown_budgets(cls) -> list[ValidationResult]:
        """Warn if configured drain + background-task budgets exceed container grace headroom."""
        from src.app.core.config import settings as _settings
        from src.app.core.shutdown import (
            DEFAULT_CONTAINER_STOP_GRACE_SECONDS,
            DEFAULT_SHUTDOWN_HEADROOM_SECONDS,
            DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS,
        )

        results: list[ValidationResult] = []

        def _parse_budget(var_name: str, default_value: float) -> float:
            raw = os.getenv(var_name)
            if raw is None:
                return float(default_value)
            stripped = raw.strip()
            try:
                parsed = float(stripped)
            except ValueError:
                results.append(
                    ValidationResult(
                        key=var_name,
                        severity=ValidationSeverity.WARNING,
                        message=(
                            f"{var_name} has invalid numeric value {raw!r}; "
                            f"falling back to {default_value}s for shutdown budget validation."
                        ),
                    )
                )
                return float(default_value)
            if not math.isfinite(parsed) or parsed < 0:
                results.append(
                    ValidationResult(
                        key=var_name,
                        severity=ValidationSeverity.WARNING,
                        message=(
                            f"{var_name} must be a non-negative finite number (got {raw!r}); "
                            f"falling back to {default_value}s for shutdown budget validation."
                        ),
                    )
                )
                return float(default_value)
            return parsed

        drain_s = _parse_budget(
            "SHUTDOWN_DRAIN_DELAY_SECONDS",
            float(_settings.app.SHUTDOWN_DRAIN_DELAY_SECONDS),
        )
        bg_s = _parse_budget(
            "SHUTDOWN_BG_TASK_TIMEOUT_SECONDS",
            float(_settings.app.SHUTDOWN_BG_TASK_TIMEOUT_SECONDS),
        )

        # Default web Docker budget: stop_grace_period - uvicorn graceful timeout = headroom
        # for drain delay + background task drain + pool/OTel teardown.
        if drain_s + bg_s > DEFAULT_SHUTDOWN_HEADROOM_SECONDS:
            results.append(
                ValidationResult(
                    key="SHUTDOWN_DRAIN_DELAY_SECONDS",
                    severity=ValidationSeverity.WARNING,
                    message=(
                        f"SHUTDOWN_DRAIN_DELAY_SECONDS ({drain_s}s) + SHUTDOWN_BG_TASK_TIMEOUT_SECONDS ({bg_s}s) "
                        f"exceeds {DEFAULT_SHUTDOWN_HEADROOM_SECONDS:g}s "
                        f"({DEFAULT_CONTAINER_STOP_GRACE_SECONDS:g}s stop_grace_period - "
                        f"{DEFAULT_UVICORN_GRACEFUL_TIMEOUT_SECONDS}s uvicorn graceful timeout); "
                        "ensure container stop_grace_period / K8s terminationGracePeriodSeconds "
                        "covers drain + graceful-shutdown timeout + lifespan teardown to avoid premature SIGKILL."
                    ),
                )
            )
        return results

    @classmethod
    def get_summary(cls) -> dict[str, int]:
        """Get validation summary."""
        results = cls.validate_all()
        return {
            "errors": len([r for r in results if r.severity == ValidationSeverity.ERROR]),
            "warnings": len([r for r in results if r.severity == ValidationSeverity.WARNING]),
            "info": len([r for r in results if r.severity == ValidationSeverity.INFO]),
        }

    @classmethod
    def validate_and_log(cls) -> bool:
        """Validate and log results. Returns False if any ERROR found."""
        results = cls.validate_all()

        has_errors = False
        for result in results:
            if result.severity == ValidationSeverity.ERROR:
                logger.error("[ENV VALIDATION ERROR]", key=result.key, message=result.message)
                has_errors = True
            elif result.severity == ValidationSeverity.WARNING:
                logger.warning("[ENV VALIDATION WARNING]", key=result.key, message=result.message)
            else:
                logger.info("[ENV VALIDATION INFO]", key=result.key, message=result.message)

        return not has_errors
