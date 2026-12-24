"""Regression tests for Round 2 Priority 2-C (Config, Routers, Operational Modules, Docker) & P3 (25.2-low).

Covers all 4 verified P2-C items + 1 P3 item from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 31.4: env_validator shuts down Ollama probe executor non-blockingly on timeout and respects
        settings.env.ENVIRONMENT; PostgresSettings.POSTGRES_URI honors POSTGRES_URL when set
- 38.4: PortalSessionRequest accepts relative return_url ("/billing"); users/router compares username
        case-insensitively; POST /users/{user_id}/anonymize enforces flexible multi-factor step-up
- 41.4: Dockerfile drops libpq-dev and splits runtime/perf targets; .dockerignore fixes .hypothesis;
        docker-compose.yml pins redis:7-alpine with healthchecks; docker-compose.e2e.yml uses noeviction
- 42.4: auth/http_client recreates closed client & rejects non-dict / OAuth 200 error payloads;
        worker/main calls setup_logging() before binding logger & uses uvloop.install();
        user_preferences wraps queries in db_circuit_guard and keeps GET read-only with in-memory defaults
- 25.2-low: AuthService.warm_dummy_bcrypt_hash computes dummy bcrypt hash via asyncio.to_thread
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr
from pydantic import ValidationError as PydanticValidationError

from src.app.core.config import EnvironmentOption, PostgresSettings, settings
from src.app.core.env_validator import EnvironmentValidator, ValidationSeverity
from src.app.modules.auth import http_client as sso_http
from src.app.modules.auth.service import AuthService
from src.app.modules.billing.router import PortalSessionRequest
from src.app.modules.tenants.gdpr_schemas import GDPRAnonymizeRequest
from src.app.modules.user_preferences.service import PreferencesService
from src.app.modules.users.router import _verify_gdpr_step_up, read_user_tier
from src.app.shared.exceptions import ForbiddenError

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 31.4: env_validator non-blocking pool shutdown & typed env + POSTGRES_URL
# ---------------------------------------------------------------------------


def test_31_4_env_validator_uses_typed_environment_and_nonblocking_pool_shutdown() -> None:
    # Respects settings.env.ENVIRONMENT when ENVIRONMENT env var is unset
    with (
        patch.dict("os.environ", {"DEBUG": "true"}, clear=False),
        patch(
            "os.getenv",
            side_effect=lambda k, d=None: "true" if k == "DEBUG" else (None if k == "ENVIRONMENT" else d),
        ),
        patch.object(settings.env, "ENVIRONMENT", EnvironmentOption.PRODUCTION),
    ):
        results = EnvironmentValidator._check_production_settings()
    assert any(r.key == "DEBUG" and r.severity == ValidationSeverity.ERROR for r in results)

    # Ollama connectivity probe calls shutdown(wait=False, cancel_futures=True)
    fake_future = MagicMock()
    fake_future.result.side_effect = TimeoutError("dns hang")
    fake_pool = MagicMock()
    fake_pool.submit.return_value = fake_future

    with (
        patch.object(settings.ai, "AI_ENABLED", True),
        patch.object(settings.ai, "AI_ACTIVE_PROVIDER", "ollama"),
        patch.object(settings.ai, "OLLAMA_BASE_URL", "http://ollama:11434"),
        patch("concurrent.futures.ThreadPoolExecutor", return_value=fake_pool),
    ):
        results = EnvironmentValidator._check_ai_providers()

    fake_pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
    assert any(r.key == "OLLAMA_BASE_URL" and r.severity == ValidationSeverity.WARNING for r in results)


def test_31_4_postgres_uri_honors_postgres_url_when_set() -> None:
    pg = PostgresSettings(
        POSTGRES_USER="u",
        POSTGRES_PASSWORD=SecretStr("p"),
        POSTGRES_URL="postgresql+asyncpg://custom_user:custom_pw@db.internal:5433/mydb",
    )
    assert pg.POSTGRES_URI == "custom_user:custom_pw@db.internal:5433/mydb"


# ---------------------------------------------------------------------------
# 38.4: Relative PortalSessionRequest.return_url, case-insensitive username, flexible GDPR step-up
# ---------------------------------------------------------------------------


def test_38_4_portal_session_request_accepts_relative_and_rejects_external() -> None:
    front = "https://" + "app.invalid"
    with patch.object(settings.app, "FRONTEND_URL", front):
        rel = PortalSessionRequest(return_url="/billing")
        assert rel.return_url == front + "/billing"

        with pytest.raises(PydanticValidationError):
            PortalSessionRequest(return_url="https://" + "evil.invalid/steal")


@pytest.mark.asyncio
async def test_38_4_read_user_tier_matches_username_case_insensitively() -> None:
    ctx = SimpleNamespace(
        user_id=7,
        user=SimpleNamespace(username="alice"),
        require_ownership=MagicMock(side_effect=ForbiddenError("nope")),
    )
    svc = MagicMock()
    svc.get_with_tier = AsyncMock(return_value={"tier_id": 2, "tier_name": "pro"})

    resp = await read_user_tier("Alice", ctx, svc)  # type: ignore[arg-type]
    assert resp is not None
    assert resp.tier_name == "pro"
    ctx.require_ownership.assert_not_called()


@pytest.mark.asyncio
async def test_38_4_gdpr_step_up_accepts_recent_auth_or_password_and_rejects_stale() -> None:
    # 1. Fresh auth_time (e.g. SSO-only or Passkey-only user) succeeds without password
    fresh_ctx = SimpleNamespace(
        is_superuser=False,
        user_id=10,
        user=SimpleNamespace(hashed_password="!SSO_ONLY_ACCOUNT_NO_PASSWORD"),
        request=SimpleNamespace(state=SimpleNamespace(jwt_payload={"auth_time": time.time() - 60})),
        db=AsyncMock(),
    )
    await _verify_gdpr_step_up(fresh_ctx, None)  # type: ignore[arg-type]

    # 2. Stale session without password/TOTP fails closed with ForbiddenError(step_up_required)
    stale_ctx = SimpleNamespace(
        is_superuser=False,
        user_id=10,
        user=SimpleNamespace(hashed_password="!SSO_ONLY_ACCOUNT_NO_PASSWORD"),
        request=SimpleNamespace(state=SimpleNamespace(jwt_payload={"iat": time.time() - 3600})),
        db=AsyncMock(),
    )
    with pytest.raises(ForbiddenError, match="Step-up verification required"):
        await _verify_gdpr_step_up(stale_ctx, GDPRAnonymizeRequest(reason="erasure"))  # type: ignore[arg-type]

    # 3. Stale session with valid password succeeds
    pw_ctx = SimpleNamespace(
        is_superuser=False,
        user_id=10,
        user=SimpleNamespace(hashed_password="$2b$04$fakehash"),
        request=SimpleNamespace(state=SimpleNamespace(jwt_payload={"iat": time.time() - 3600})),
        db=AsyncMock(),
    )
    with (
        patch("src.app.core.security.budgets.check", AsyncMock()) as mock_budget,
        patch(
            "src.app.modules.users.directory.UserDirectory.active",
            AsyncMock(return_value=SimpleNamespace(hashed_password="$2b$12$fakehash")),
        ),
        patch("src.app.core.security.verify_password", AsyncMock(return_value=True)),
    ):
        await _verify_gdpr_step_up(pw_ctx, GDPRAnonymizeRequest(password="MyPass123!"))  # type: ignore[arg-type]
    mock_budget.assert_awaited_once()


# ---------------------------------------------------------------------------
# 41.4: Docker image hygiene, compose healthchecks & E2E Redis noeviction
# ---------------------------------------------------------------------------


def test_41_4_docker_hygiene_and_e2e_redis_noeviction() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    non_comment_dockerfile = "\n".join(
        line for line in dockerfile.splitlines() if not line.lstrip().startswith("#")
    )
    assert "libpq-dev" not in non_comment_dockerfile
    assert "AS runtime" in dockerfile
    assert "FROM runtime AS perf" in dockerfile
    # scripts/ only copied in the perf stage, not runtime
    runtime_part, perf_part = dockerfile.split("FROM runtime AS perf", 1)
    assert "/app/scripts" not in runtime_part
    assert "/app/scripts" in perf_part

    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert ".hypothesiss" not in dockerignore
    assert ".hypothesis" in dockerignore

    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "redis:7-alpine" in compose
    assert "condition: service_healthy" in compose
    assert "pg_isready" in compose
    assert "redis-cli" in compose

    e2e_compose = (REPO_ROOT / "docker-compose.e2e.yml").read_text(encoding="utf-8")
    assert "allkeys-lru" not in e2e_compose
    assert "--maxmemory-policy noeviction" in e2e_compose


# ---------------------------------------------------------------------------
# 42.4: SSO HTTP client, worker/main logging & uvloop, read-only user_preferences GET
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_42_4_sso_http_client_recreates_closed_and_validates_oauth_errors() -> None:
    c1 = await sso_http.get_sso_http_client()
    await c1.aclose()
    assert c1.is_closed
    c2 = await sso_http.get_sso_http_client()
    assert c2 is not c1
    assert not c2.is_closed
    await sso_http.close_sso_http_client()

    # Non-dict JSON payload raises ValueError
    mock_resp_list = MagicMock()
    mock_resp_list.raise_for_status = MagicMock()
    mock_resp_list.json.return_value = ["not", "a", "dict"]
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=mock_resp_list)

    with (
        patch.object(sso_http, "get_sso_http_client", AsyncMock(return_value=mock_client)),
        pytest.raises(ValueError, match="Expected JSON object"),
    ):
        await sso_http.sso_http_get("https://" + "provider.invalid/user")

    # OAuth 200-status {"error": "..."} payload raises ValueError
    mock_resp_err = MagicMock()
    mock_resp_err.raise_for_status = MagicMock()
    mock_resp_err.json.return_value = {"error": "bad_verification_code", "error_description": "Code expired"}
    mock_client.post = AsyncMock(return_value=mock_resp_err)

    with (
        patch.object(sso_http, "get_sso_http_client", AsyncMock(return_value=mock_client)),
        pytest.raises(ValueError, match="Code expired"),
    ):
        await sso_http.sso_http_post("https://" + "provider.invalid/token", data={"code": "x"})


def test_42_4_worker_main_configures_logging_before_binding_logger() -> None:
    worker_main_src = (REPO_ROOT / "src/app/core/worker/main.py").read_text(encoding="utf-8")
    assert "setup_logging()" in worker_main_src
    assert "asyncio.set_event_loop_policy" not in worker_main_src
    assert "uvloop.install()" in worker_main_src
    assert worker_main_src.index("setup_logging()") < worker_main_src.index("logger = get_logger")


@pytest.mark.asyncio
async def test_42_4_user_preferences_get_is_read_only_without_db_commit() -> None:
    db = AsyncMock()
    svc = PreferencesService()

    with (
        patch(
            "src.app.modules.user_preferences.service.crud_user_preferences.get_by_user",
            AsyncMock(return_value=None),
        ) as mock_get,
        patch(
            "src.app.modules.user_preferences.service.crud_user_preferences.get_or_create",
            AsyncMock(side_effect=AssertionError("GET must not write to DB")),
        ),
    ):
        res = await svc.get_preferences(db=db, user_id=42)

    mock_get.assert_awaited_once()
    db.commit.assert_not_awaited()
    assert "email_notifications" in res


# ---------------------------------------------------------------------------
# P3 [25.2-low]: warm_dummy_bcrypt_hash runs off the event loop via asyncio.to_thread
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_25_2_low_warm_dummy_bcrypt_hash_uses_to_thread() -> None:
    AuthService._DUMMY_BCRYPT_HASHES.clear()
    with (
        patch.object(settings.crypt, "BCRYPT_ROUNDS", 4),
        patch("asyncio.to_thread", wraps=__import__("asyncio").to_thread) as mock_to_thread,
    ):
        h1 = await AuthService.warm_dummy_bcrypt_hash()
        h2 = await AuthService.warm_dummy_bcrypt_hash()

    assert h1 == h2
    assert h1.startswith("$2b$04$")
    mock_to_thread.assert_awaited_once()
