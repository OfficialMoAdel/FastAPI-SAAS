"""Behavioral & architectural verification suite for Phase 3 (P3.1 - P3.4)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from src.app.admin.views import register_admin_views
from src.app.core import cache as core_cache
from src.app.core import db as core_db
from src.app.core import rate_limit as core_rate_limit
from src.app.core.config import Settings
from src.app.core.db import rls as rls_mod
from src.app.modules.audit_logs.models import AuditLog
from src.app.modules.billing.models import BillingRecord, Pricing, Product, SubscriptionPlan, UserSubscription
from src.app.modules.feature_flags.models import FeatureFlag
from src.app.modules.tenants.models import Tenant
from src.app.modules.users.schemas import UserTierResponse

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestP31CanonicalRateLimitPackage:
    def test_core_rate_limit_exports_unified_gcra_and_budget_surface(self) -> None:
        for name in (
            "GCRARateLimiter",
            "get_gcra_rate_limiter",
            "consume",
            "resolve_rate_limits",
            "Identity",
            "SecurityAction",
            "check",
            "probe",
            "RequestAdmissionService",
        ):
            assert hasattr(core_rate_limit, name), f"core.rate_limit missing {name}"
        assert core_rate_limit.uses_gcra() is True


class TestP32CanonicalCachePackage:
    def test_core_cache_owns_keys_and_client_surface(self) -> None:
        assert core_cache.build_tenant_key("users:1", "t-1") == "tenant:t-1:users:1"
        assert core_cache.tenant_cache_key("t-1", "user", 42) == "tenant:t-1:user:42"
        assert core_cache.tenant_cache_pattern("t-1", "user") == "tenant:t-1:user:*"
        assert hasattr(core_cache, "cache_client")
        assert hasattr(core_cache, "async_get_redis")
        assert hasattr(core_cache, "read_through")
        assert not (REPO_ROOT / "src" / "app" / "core" / "utils" / "cache" / "decorator.py").exists()
        assert "feature_flags" not in Tenant.__table__.c


class TestP33SchemaParityAndRlsHygiene:
    def test_billing_orm_matches_04_billing_migration_widths(self) -> None:
        assert Product.__table__.c.name.type.length == 255
        assert Pricing.__table__.c.interval.type.length == 20
        assert UserSubscription.__table__.c.billing_interval.type.length == 20
        assert UserSubscription.__table__.c.status.type.length == 50
        assert BillingRecord.__table__.c.status.type.length == 50
        assert BillingRecord.__table__.c.description.type.__class__.__name__ == "Text"

    def test_dead_rls_user_var_removed(self) -> None:
        assert not hasattr(rls_mod, "RLS_USER_VAR")
        assert not hasattr(core_db, "RLS_USER_VAR")

    def test_rls_completeness_gate_passes_static_check(self) -> None:
        import importlib.util

        script_path = REPO_ROOT / "scripts" / "checks" / "rls_completeness.py"
        spec = importlib.util.spec_from_file_location("rls_completeness_check", script_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.check_static_rls_completeness() == []


class TestP34DeadCodeAndAdminViews:
    def test_dead_db_config_and_user_tier_fields_removed(self) -> None:
        assert "sqlite" not in Settings.model_fields
        assert not hasattr(Settings, "EFFECTIVE_POOL_SIZE")
        assert set(UserTierResponse.model_fields) == {"tier_id", "tier_name"}

    def test_admin_registers_core_saas_models(self) -> None:
        fake_admin = MagicMock()
        register_admin_views(fake_admin)
        registered_models = {call.kwargs["model"] for call in fake_admin.add_view.call_args_list}
        for model in (Tenant, SubscriptionPlan, FeatureFlag, AuditLog):
            assert model in registered_models

        audit_calls = [c for c in fake_admin.add_view.call_args_list if c.kwargs["model"] is AuditLog]
        assert audit_calls[0].kwargs["allowed_actions"] == {"view"}

    def test_src_cache_artifacts_ignored_and_purged(self) -> None:
        # Static build/analysis outputs stay deleted; tool caches (.import_linter_cache)
        # are recreated on demand by lint-imports and must remain gitignored.
        for artifact in (".grimp_cache", "graphify-out", ".coverage"):
            assert not (REPO_ROOT / "src" / artifact).exists(), f"src/{artifact} should be deleted"
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for pattern in (".grimp_cache/", ".import_linter_cache/", "src/graphify-out/", "src/.coverage"):
            assert pattern in gitignore, f"{pattern} must be ignored in .gitignore"

    def test_boilerplate_and_compat_shims_removed_and_billing_crud_consolidated(self) -> None:
        from src.app.modules.billing.router import router as billing_router

        assert not (REPO_ROOT / "src" / "app" / "modules" / "posts").exists()
        assert not (REPO_ROOT / "src" / "app" / "modules" / "tasks").exists()
        assert not (REPO_ROOT / "src" / "app" / "modules" / "billing" / "routers").exists()

        routes = {(method, r.path) for r in billing_router.routes for method in getattr(r, "methods", set())}
        assert ("DELETE", "/billing/products/{product_id}") in routes
        assert ("GET", "/billing/prices") in routes
        assert ("GET", "/billing/prices/{price_id}") in routes
        assert ("PATCH", "/billing/prices/{price_id}") in routes
        assert ("DELETE", "/billing/prices/{price_id}") in routes
