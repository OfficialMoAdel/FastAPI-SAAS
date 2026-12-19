"""Behavioral & structural verification suite for Phase 4.1 (AppContainer & WorkerContainer)."""

from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app import composition, worker
from src.app.core.config import settings
from src.app.core.container import (
    AppContainer,
    CoreBindings,
    WorkerContainer,
    get_active_container,
    scoped_container,
)
from src.app.core.principal import ensure_principal_provider_registered, get_auth_context
from src.app.core.rbac.models import PermissionGraph, require_permission_graph
from src.app.core.security.jwt_service import ensure_jwt_lookups_registered
from src.app.core.security.policies import require_rate_policy_fetcher
from src.app.core.tenancy.models import require_tenant_model
from src.app.core.worker.audit import require_bypass_recorder
from src.app.core.worker.registry import (
    FeatureCollaborators,
    FeatureTask,
    registered_feature_tasks,
    require_feature_collaborators,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestP41TypedContainers:
    def test_build_app_container_populates_and_validates_all_seven_bindings(self) -> None:
        container = composition.build_app_container(settings)
        assert isinstance(container, AppContainer)
        assert container.settings is settings
        assert callable(container.bindings.token_version_lookup)
        assert callable(container.bindings.user_tenant_lookup)
        assert callable(container.bindings.principal_provider)
        assert container.bindings.tenant_model is not None
        assert isinstance(container.bindings.permission_graph, PermissionGraph)
        assert callable(container.bindings.rate_policy_fetcher)
        assert callable(container.bindings.bypass_recorder)

    def test_app_container_validate_bindings_raises_on_missing_seams(self) -> None:
        empty = AppContainer(settings=settings, bindings=CoreBindings())
        with pytest.raises(RuntimeError, match="AppContainer missing required bindings"):
            empty.validate_bindings()

    def test_build_worker_container_populates_and_validates_worker_seams(self) -> None:
        wc = worker.build_worker_container(settings)
        assert isinstance(wc, WorkerContainer)
        assert wc.bindings.tenant_model is not None
        assert wc.bindings.permission_graph is not None
        assert callable(wc.bindings.bypass_recorder)
        assert len(wc.feature_tasks) >= 3
        assert wc.feature_collaborators is not None

    def test_worker_container_validate_bindings_raises_when_incomplete(self) -> None:
        empty = WorkerContainer(settings=settings, bindings=CoreBindings())
        with pytest.raises(RuntimeError, match="WorkerContainer missing required bindings"):
            empty.validate_bindings()


class TestP41ScopedContainerIsolation:
    @pytest.mark.asyncio
    async def test_scoped_app_container_overrides_all_core_seams_without_mutating_globals(self) -> None:
        sentinel_tenant_model = type("FakeTenant", (), {})
        sentinel_graph = PermissionGraph(
            user_role=type("UR", (), {}),
            role=type("R", (), {}),
            role_permission=type("RP", (), {}),
            permission=type("P", (), {}),
        )
        sentinel_fetcher = AsyncMock(return_value=[])
        sentinel_recorder = AsyncMock()
        sentinel_ctx = SimpleNamespace(user=SimpleNamespace(id=99))
        sentinel_principal = AsyncMock(return_value=sentinel_ctx)
        sentinel_version = AsyncMock(return_value=7)
        sentinel_user_tenant = AsyncMock(return_value="tenant-abc")

        isolated = AppContainer(
            settings=settings,
            bindings=CoreBindings(
                token_version_lookup=sentinel_version,
                user_tenant_lookup=sentinel_user_tenant,
                principal_provider=sentinel_principal,
                tenant_model=sentinel_tenant_model,
                permission_graph=sentinel_graph,
                rate_policy_fetcher=sentinel_fetcher,
                bypass_recorder=sentinel_recorder,
            ),
        )

        # Capture existing global values to confirm zero global mutation
        orig_tenant = require_tenant_model()
        orig_graph = require_permission_graph()

        assert get_active_container() is None
        with scoped_container(isolated):
            assert get_active_container() is isolated
            assert require_tenant_model() is sentinel_tenant_model
            assert require_permission_graph() is sentinel_graph
            assert require_rate_policy_fetcher() is sentinel_fetcher
            assert require_bypass_recorder() is sentinel_recorder
            ensure_jwt_lookups_registered()
            ensure_principal_provider_registered()

            resolved = await get_auth_context(request=MagicMock(), token="fake")
            assert resolved is sentinel_ctx
            sentinel_principal.assert_awaited_once()

        # Context cleanly restored without any reset_* call
        assert get_active_container() is None
        assert require_tenant_model() is orig_tenant
        assert require_permission_graph() is orig_graph

    def test_scoped_worker_container_overrides_feature_tasks_and_collaborators(self) -> None:
        async def _dummy_task(ctx):
            return "ok"

        fake_tasks = (FeatureTask(_dummy_task),)
        fake_collabs = FeatureCollaborators(
            deliver=AsyncMock(),
            flush_audit_log_buffer=AsyncMock(),
            audit_log_max_flush_per_run=42,
            release_webhook_event_lock=AsyncMock(),
        )
        wc = WorkerContainer(
            settings=settings,
            bindings=CoreBindings(),
            feature_tasks=fake_tasks,
            feature_collaborators=fake_collabs,
        )

        orig_tasks = registered_feature_tasks()
        orig_collabs = require_feature_collaborators()
        with scoped_container(wc):
            assert registered_feature_tasks() == fake_tasks
            assert require_feature_collaborators() is fake_collabs

        assert registered_feature_tasks() == orig_tasks
        assert require_feature_collaborators() is orig_collabs


class TestP41CompositionTrimmedAndLifespanAttachesContainer:
    def test_composition_py_is_under_250_lines(self) -> None:
        comp_path = REPO_ROOT / "src" / "app" / "composition.py"
        line_count = len(comp_path.read_text(encoding="utf-8").splitlines())
        assert line_count < 250, f"src/app/composition.py has {line_count} lines (expected < 250)"

    @pytest.mark.asyncio
    async def test_lifespan_attaches_and_scopes_app_container_on_app_state(self) -> None:
        @contextlib.asynccontextmanager
        async def _noop_phases(phases, tail=(), teardown_on_startup_failure=False):
            yield

        fake_app = SimpleNamespace(state=SimpleNamespace())
        with (
            patch("src.app.composition.compose_phases", _noop_phases),
            patch("src.app.core.db.database.get_async_engine", return_value="fake-engine"),
            patch("src.app.core.redis_provider.get_redis", return_value="fake-redis"),
            patch("src.app.core.redis_provider.get_arq", return_value="fake-arq"),
        ):
            lifespan = composition.lifespan_factory(settings, create_tables_on_start=False)
            async with lifespan(fake_app):  # type: ignore[arg-type]
                container = fake_app.state.container
                assert isinstance(container, AppContainer)
                assert get_active_container() is container
                assert container.db_engine == "fake-engine"
                assert container.redis_client == "fake-redis"
                assert container.arq_pool == "fake-arq"

        assert get_active_container() is None
