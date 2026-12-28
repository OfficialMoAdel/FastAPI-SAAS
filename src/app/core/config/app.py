"""R2-03: settings split from core/config.py — app domain."""

from pathlib import Path
from typing import Any, Final, Self

from pydantic import Field, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

# P2-13: default log directory (repo-root/logs); overridable via LOG_DIR.
_DEFAULT_LOG_DIR = Path(__file__).resolve().parents[4] / "logs"
_DEFAULT_PAGINATION_PER_PAGE: Final[int] = 20


class AppSettings(BaseSettings):
    APP_NAME: str = "FastAPI app"
    APP_DESCRIPTION: str | None = None
    APP_VERSION: str | None = None
    LICENSE_NAME: str | None = None
    CONTACT_NAME: str | None = None
    CONTACT_EMAIL: str | None = None
    FRONTEND_URL: str = "http://localhost:3000"  # Frontend URL for magic links, etc.
    # Cache warming
    CACHE_WARMING_ENABLED: bool = True
    # P2-13: logging surface (LOG_LEVEL/LOG_DIR). Operators configure logging
    # through Pydantic; core/logger.py reads these instead of raw os.getenv.
    # LOG_DIR defaults to the repo-root logs/ directory.
    LOG_LEVEL: str = Field(default="INFO", description="Root log level (DEBUG/INFO/WARNING/ERROR/CRITICAL)")
    LOG_DIR: str = Field(default=str(_DEFAULT_LOG_DIR), description="Directory for rotating file logs (LOG_DIR)")
    LOG_FILE_ENABLED: bool | None = Field(
        default=None,
        description="Enable per-PID rotating file logs (defaults to False in production/staging, True in local)",
    )
    # P-M9: token blacklist boot-time warmup loads every active blacklisted
    # token — O(total sessions). Cap the warmup set to the most-recent N rows;
    # tokens beyond the cap fall back to the on-demand DB check on first use.
    # 0 disables warmup entirely (cold start; every revoked-token lookup pays
    # one DB round-trip until it is cached).
    TOKEN_BLACKLIST_WARMUP_LIMIT: int = Field(default=1000, ge=0, le=1_000_000)

    # DATABASE: Control table creation (set to False in production)
    CREATE_TABLES_ON_STARTUP: bool = False

    # ISSUE 18: Configurable max body size (bytes) - default 10MB
    MAX_BODY_SIZE: int = Field(default=10 * 1024 * 1024, ge=1024 * 1024, le=100 * 1024 * 1024)

    # P0.2: Explicit multipart parser limits (enforced via FastAPI form_limits)
    MULTIPART_MAX_PART_SIZE: int = Field(
        default=1024 * 1024,
        ge=1024,
        le=10 * 1024 * 1024,
    )
    MULTIPART_MAX_FILES: int = Field(default=10, ge=1, le=100)
    MULTIPART_MAX_FIELDS: int = Field(default=50, ge=1, le=1000)

    # ISSUE 6: System-reserved usernames to prevent phishing/confusion
    RESERVED_USERNAMES: frozenset[str] = frozenset(
        {
            "admin",
            "administrator",
            "root",
            "api",
            "www",
            "mail",
            "email",
            "support",
            "help",
            "info",
            "contact",
            "sales",
            "billing",
            "security",
            "secure",
            "auth",
            "login",
            "logout",
            "signup",
            "register",
            "user",
            "users",
            "account",
            "accounts",
            "system",
            "service",
            "services",
            "host",
            "master",
            "webmaster",
            "postmaster",
            "hostmaster",
            "abuse",
            "noc",
            "team",
            "staff",
            "null",
            "undefined",
            "test",
            "testing",
            "demo",
            "example",
        }
    )

    # L2: Centralized pagination defaults for API consistency
    PAGINATION_DEFAULT_PER_PAGE: int = Field(
        default=_DEFAULT_PAGINATION_PER_PAGE,
        ge=1,
        le=100,
        description="Default items per page",
    )
    PAGINATION_MAX_PER_PAGE: int = Field(default=100, ge=1, le=1000, description="Maximum items per page")

    # R1-07: BCRYPT_THREAD_POOL_SIZE lives on CryptSettings (flat access
    # routes there via the Settings property). The duplicate field that was
    # here was dead — shadowed by that property — and has been removed.

    WEBHOOK_ALLOW_INTERNAL_URLS: bool = Field(
        default=False, description="Allow webhooks to target internal IPs (RFC1918 etc)"
    )

    # Graceful shutdown & connection draining budgets
    # Invariant: keep container stop_grace_period / K8s terminationGracePeriodSeconds
    # >= SHUTDOWN_DRAIN_DELAY_SECONDS + uvicorn --timeout-graceful-shutdown + lifespan teardown
    # (including SHUTDOWN_BG_TASK_TIMEOUT_SECONDS).
    SHUTDOWN_DRAIN_DELAY_SECONDS: float = Field(
        default=0.0,
        ge=0.0,
        le=60.0,
        description=(
            "Delay (seconds) after SIGTERM before GracefulUvicornServer stops accepting connections. "
            "Keep 0.0 in local dev or when Kubernetes preStop handles LB propagation; "
            "set to 5.0 in Docker/ALB/Nginx deployments running `python -m src.app.server` without preStop. "
            "Ensure container stop_grace_period >= drain delay + graceful shutdown timeout + lifespan teardown."
        ),
    )
    SHUTDOWN_BG_TASK_TIMEOUT_SECONDS: float = Field(
        default=5.0,
        ge=0.5,
        le=60.0,
        description=(
            "Max seconds to wait for tracked fire-and-forget background tasks during web/worker shutdown. "
            "Must fit within the container stop_grace_period alongside drain delay and HTTP/worker teardown."
        ),
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Clamp implicit PAGINATION_DEFAULT_PER_PAGE when only PAGINATION_MAX_PER_PAGE is lowered."""

        class _ClampImplicitPaginationDefault(PydanticBaseSettingsSource):
            def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
                return None, field_name, False

            def __call__(self) -> dict[str, Any]:
                explicit: dict[str, Any] = {}
                for source in (file_secret_settings, dotenv_settings, env_settings, init_settings):
                    for key, value in source().items():
                        if value is not None:
                            explicit[str(key).upper()] = value
                if (
                    "PAGINATION_DEFAULT_PER_PAGE" not in explicit
                    and "PAGINATION_MAX_PER_PAGE" in explicit
                ):
                    try:
                        max_per_page = int(explicit["PAGINATION_MAX_PER_PAGE"])
                    except (TypeError, ValueError):
                        return {}
                    if 1 <= max_per_page < _DEFAULT_PAGINATION_PER_PAGE:
                        return {"PAGINATION_DEFAULT_PER_PAGE": max_per_page}
                return {}

        return (
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
            _ClampImplicitPaginationDefault(settings_cls),
        )

    @model_validator(mode="after")
    def _validate_pagination_bounds(self) -> Self:
        if self.PAGINATION_DEFAULT_PER_PAGE > self.PAGINATION_MAX_PER_PAGE:
            raise ValueError(
                f"PAGINATION_DEFAULT_PER_PAGE ({self.PAGINATION_DEFAULT_PER_PAGE}) "
                f"must be <= PAGINATION_MAX_PER_PAGE ({self.PAGINATION_MAX_PER_PAGE})"
            )
        return self
