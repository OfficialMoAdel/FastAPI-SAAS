"""Regression tests for Round 2 Priority 0-D (Operational Scripts, Docker & Nginx).

Covers all 3 verified P0-D items from PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_2.md:
- 36.2: create_first_superuser uses rls_context; recover_webhooks uses
        get_arq_pool_kwargs, WorkerContainer, and non-zero exit codes
- 41.1: Standardized src.app.* entrypoints & ./src:/code/src mounts, Dockerfile HEALTHCHECK, production_with_nginx stack
- 41.2: Hardened default.conf (server_tokens off, 55m uploads, SSE proxy_buffering off, TLS template, no X-Real-IP)
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import SecretStr

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 36.2: create_first_superuser RLS context + recover_webhooks orjson/WorkerContainer/exit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_36_2_create_first_user_wraps_users_operations_in_rls_context() -> None:
    from src.scripts import create_first_superuser as script

    tid = uuid4()
    fake_session = AsyncMock()
    fake_session.add = MagicMock()
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = None
    fake_session.execute = AsyncMock(return_value=existing_result)

    rls_entered: list[str] = []

    class _FakeRLS:
        def __init__(self, _sess: object, tenant_id: str) -> None:
            self._tid = tenant_id

        async def __aenter__(self) -> None:
            rls_entered.append(self._tid)

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    fake_first_user = MagicMock()
    fake_first_user.ADMIN_NAME = "Admin"
    fake_first_user.ADMIN_EMAIL = "admin@example.test"
    fake_first_user.ADMIN_USERNAME = "admin"
    fake_first_user.ADMIN_PASSWORD = SecretStr("StrongPass1!")

    with (
        patch.object(script.settings, "first_user", fake_first_user),
        patch.object(script, "_resolve_tenant_id", new=AsyncMock(return_value=tid)),
        patch.object(script, "get_password_hash", new=AsyncMock(return_value="$2b$12$hashed")),
        patch.object(script, "rls_context", _FakeRLS),
    ):
        await script.create_first_user(fake_session)

    assert rls_entered == [str(tid)]
    fake_session.add.assert_called_once()
    fake_session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_36_2_recover_webhooks_passes_orjson_kwargs_bootstraps_worker_and_exits_nonzero_on_error() -> None:
    from src.scripts import recover_webhooks as script

    fake_redis = MagicMock()
    fake_redis.close = AsyncMock()

    with (
        patch.object(script, "create_pool", new=AsyncMock(return_value=fake_redis)) as mock_create_pool,
        patch.object(script, "worker_startup", new=AsyncMock()) as mock_startup,
        patch.object(script, "worker_shutdown", new=AsyncMock()) as mock_shutdown,
        patch.object(script, "recover_stuck_deliveries", new=AsyncMock(return_value=3)) as mock_recover,
    ):
        rc = await script.main()

    assert rc == 0
    kwargs = mock_create_pool.await_args.kwargs
    assert "job_serializer" in kwargs and "job_deserializer" in kwargs
    mock_startup.assert_awaited_once()
    mock_recover.assert_awaited_once()
    mock_shutdown.assert_awaited_once()
    fake_redis.close.assert_awaited_once()

    # Non-zero exit code on failure
    fake_redis.close.reset_mock()
    with (
        patch.object(script, "create_pool", new=AsyncMock(return_value=fake_redis)),
        patch.object(script, "worker_startup", new=AsyncMock()),
        patch.object(script, "worker_shutdown", new=AsyncMock()),
        patch.object(script, "recover_stuck_deliveries", new=AsyncMock(side_effect=RuntimeError("db down"))),
    ):
        rc_fail = await script.main()

    assert rc_fail == 1
    fake_redis.close.assert_awaited_once()


# ---------------------------------------------------------------------------
# 41.1: Docker & Compose package-path standardization + HEALTHCHECK
# ---------------------------------------------------------------------------


def test_41_1_dockerfile_and_compose_standardize_src_app_and_healthcheck() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    prod_df = (REPO_ROOT / "scripts/production_with_nginx/Dockerfile").read_text(encoding="utf-8")
    prod_compose = (REPO_ROOT / "scripts/production_with_nginx/docker-compose.yml").read_text(encoding="utf-8")

    assert "HEALTHCHECK" in dockerfile
    assert "/api/v1/health" in dockerfile
    assert "gunicorn\", \"app.main:app\"" not in dockerfile
    assert "src.app.main:app" in dockerfile

    assert "uvicorn src.app.main:app" in compose
    assert "arq src.app.core.worker.settings.WorkerSettings" in compose
    assert "arq src.app.core.worker.settings.LowPriorityWorkerSettings" in compose
    assert "./src/app:/code/app" not in compose
    assert "./src:/code/src" in compose

    assert "poetry" not in prod_df.lower()
    assert "USER app" in prod_df
    assert "--reload" not in prod_df
    assert "src.app.main:app" in prod_df

    assert "postgres:13" not in prod_compose
    assert "postgres:16" in prod_compose
    assert "src.app.main:app" in prod_compose
    assert "TRUSTED_PROXY_NETWORKS" in prod_compose


# ---------------------------------------------------------------------------
# 41.2: Hardened Nginx default.conf (uploads, SSE, TLS, no X-Real-IP)
# ---------------------------------------------------------------------------


def test_41_2_nginx_default_conf_hardening() -> None:
    conf = (REPO_ROOT / "default.conf").read_text(encoding="utf-8")

    assert "server_tokens off;" in conf
    assert "client_max_body_size 55m;" in conf
    assert "proxy_http_version 1.1;" in conf
    assert "proxy_buffering off;" in conf
    assert "proxy_read_timeout 300s;" in conf
    assert 'proxy_set_header Connection "";' in conf
    assert "proxy_set_header X-Real-IP" not in conf
    assert "TLSv1.2 TLSv1.3" in conf
    assert "TRUSTED_PROXY_NETWORKS" in conf
