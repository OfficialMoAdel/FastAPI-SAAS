"""Typed application and worker dependency containers (P4.1).

Replaces implicit import-side-effect global registries with explicit, typed
containers constructed once during FastAPI ``lifespan`` (``AppContainer`` on
``app.state.container``) and ARQ worker startup (``WorkerContainer`` on
``ctx["container"]``).

Core infrastructure reads bindings from the active container via a
``ContextVar`` (``resolve_binding`` / ``scoped_container``) first, preserving
strict ``import-linter`` H-5 boundaries (core never imports ``modules``,
``api``, ``middleware``, or ``fastapi``) and allowing fully isolated test
containers without ``reset_*`` global mutations.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.app.core.rbac.models import PermissionGraph
    from src.app.core.security.policies import RatePolicyFetcher
    from src.app.core.worker.audit import BypassRecorder
    from src.app.core.worker.registry import FeatureCollaborators, FeatureTask


@dataclass(frozen=True, slots=True)
class CoreBindings:
    """Typed record of all DIP seams supplied by the application to core."""

    token_version_lookup: Callable[[str], Awaitable[int | None]] | None = None
    user_tenant_lookup: Callable[[str, Any], Awaitable[Any | None]] | None = None
    principal_provider: Any | None = None
    tenant_model: type[Any] | None = None
    permission_graph: PermissionGraph | None = None
    rate_policy_fetcher: RatePolicyFetcher | None = None
    bypass_recorder: BypassRecorder | None = None


@dataclass(slots=True)
class AppContainer:
    """Runtime dependency container for the FastAPI web process (stored on ``app.state.container``)."""

    settings: Any
    bindings: CoreBindings = field(default_factory=CoreBindings)
    db_engine: Any = None
    redis_client: Any = None
    arq_pool: Any = None
    admin: Any = None

    def validate_bindings(self) -> None:
        """Fail fast at boot if any required web DIP seam is missing."""
        required = (
            "token_version_lookup",
            "user_tenant_lookup",
            "principal_provider",
            "tenant_model",
            "permission_graph",
            "rate_policy_fetcher",
            "bypass_recorder",
        )
        missing = [name for name in required if getattr(self.bindings, name) is None]
        if missing:
            raise RuntimeError(f"AppContainer missing required bindings: {', '.join(missing)}")

    def bind_to_core(self) -> None:
        """Explicitly bind every populated seam into its owning core module."""
        b = self.bindings
        if b.token_version_lookup is not None or b.user_tenant_lookup is not None:
            from src.app.core.security.jwt_service import (
                register_token_version_lookup,
                register_user_tenant_lookup,
            )

            if b.token_version_lookup is not None:
                register_token_version_lookup(b.token_version_lookup)
            if b.user_tenant_lookup is not None:
                register_user_tenant_lookup(b.user_tenant_lookup)
        if b.principal_provider is not None:
            from src.app.core.principal import register_principal_provider

            register_principal_provider(b.principal_provider)
        if b.tenant_model is not None:
            from src.app.core.tenancy.models import register_tenant_model

            register_tenant_model(b.tenant_model)
        if b.permission_graph is not None:
            from src.app.core.rbac.models import register_permission_graph

            register_permission_graph(b.permission_graph)
        if b.rate_policy_fetcher is not None:
            from src.app.core.security.policies import register_rate_policy_fetcher

            register_rate_policy_fetcher(b.rate_policy_fetcher)
        if b.bypass_recorder is not None:
            from src.app.core.worker.audit import register_bypass_recorder

            register_bypass_recorder(b.bypass_recorder)


@dataclass(slots=True)
class WorkerContainer:
    """Runtime dependency container for the ARQ background worker process."""

    settings: Any
    bindings: CoreBindings = field(default_factory=CoreBindings)
    feature_tasks: tuple[FeatureTask, ...] = ()
    feature_collaborators: FeatureCollaborators | None = None
    db_engine: Any = None
    redis_client: Any = None
    arq_pool: Any = None

    def validate_bindings(self) -> None:
        """Fail fast at worker startup if any required worker seam is missing."""
        missing: list[str] = []
        for name in ("tenant_model", "permission_graph", "bypass_recorder"):
            if getattr(self.bindings, name) is None:
                missing.append(name)
        if not self.feature_tasks:
            missing.append("feature_tasks")
        if self.feature_collaborators is None:
            missing.append("feature_collaborators")
        if missing:
            raise RuntimeError(f"WorkerContainer missing required bindings: {', '.join(missing)}")


ContainerType = AppContainer | WorkerContainer

_active_container: ContextVar[ContainerType | None] = ContextVar("_active_container", default=None)


def get_active_container() -> ContainerType | None:
    """Return the active ``AppContainer`` or ``WorkerContainer`` for the current context, if any."""
    return _active_container.get()


def get_active_worker_container() -> WorkerContainer | None:
    """Return the active ``WorkerContainer`` if one is bound in the current context."""
    active = _active_container.get()
    return active if isinstance(active, WorkerContainer) else None


def set_active_container(container: ContainerType | None) -> Token[ContainerType | None]:
    """Bind ``container`` as active for the current async context."""
    return _active_container.set(container)


def reset_active_container(token: Token[ContainerType | None]) -> None:
    """Restore the previous container binding using the token returned by ``set_active_container``."""
    _active_container.reset(token)


@contextmanager
def scoped_container(container: ContainerType) -> Iterator[ContainerType]:
    """Context manager that binds ``container`` for the duration of the block.

    Tests can inject an isolated ``AppContainer`` or ``WorkerContainer`` with
    fakes without touching any module-level global registry or ``reset_*`` hack.
    """
    token = set_active_container(container)
    try:
        yield container
    finally:
        reset_active_container(token)


def resolve_binding(name: str) -> Any | None:
    """Read binding ``name`` from the active container, or ``None`` if unbound."""
    active = _active_container.get()
    if active is None:
        return None
    return getattr(active.bindings, name, None)


__all__ = [
    "AppContainer",
    "ContainerType",
    "CoreBindings",
    "WorkerContainer",
    "get_active_container",
    "get_active_worker_container",
    "reset_active_container",
    "resolve_binding",
    "scoped_container",
    "set_active_container",
]
