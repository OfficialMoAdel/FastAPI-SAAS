"""Concrete web runtime lifecycle callbacks (extracted from composition.py in P4.1).

``src/app/composition.py`` owns declarative ``AppContainer`` and phase-list
assembly; this module holds the phase implementations (pool startup/teardown,
boot gates, cache warming, admin mount, and resource shutdown).
"""

from __future__ import annotations

import asyncio
import secrets
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from src.app.core import setup as runtime_setup
from src.app.core.config import EnvironmentOption, settings
from src.app.core.logger import get_logger
from src.app.core.utils import cache
from src.app.shared.exceptions import ServiceUnavailableError

if TYPE_CHECKING:
    from crudadmin import CRUDAdmin

logger = get_logger(__name__)


async def _start_redis_cache_pool(enabled: bool) -> None:
    if enabled:
        await runtime_setup.create_redis_cache_pool()


async def _stop_redis_cache_pool(enabled: bool) -> None:
    if enabled:
        await runtime_setup.close_redis_cache_pool()


async def _start_redis_queue_pool(enabled: bool) -> None:
    if enabled:
        await runtime_setup.create_redis_queue_pool()


async def _stop_redis_queue_pool(enabled: bool) -> None:
    if enabled:
        await runtime_setup.close_redis_queue_pool()


async def _start_create_tables(enabled: bool) -> None:
    if enabled:
        await runtime_setup.create_tables()


async def _start_users_security_lookups() -> None:
    from src.app.modules.users import register_users_security_lookups

    register_users_security_lookups()


async def _start_jwt_lookup_gate() -> None:
    try:
        from src.app.core.security.jwt_service import ensure_jwt_lookups_registered

        ensure_jwt_lookups_registered()
    except Exception as e:  # noqa: BLE001 — startup must stay loud, not crash on log path
        get_logger(__name__).error("jwt_lookups_startup_check_failed", error=str(e))
        raise


async def _start_tenant_model_gate() -> None:
    from src.app.core.tenancy.models import ensure_tenant_model_registered

    ensure_tenant_model_registered()


async def _start_bypass_recorder_gate() -> None:
    from src.app.core.worker.audit import ensure_bypass_recorder_registered

    ensure_bypass_recorder_registered()


async def _start_rate_policy_gate() -> None:
    from src.app.core.security.policies import ensure_rate_policy_fetcher_registered

    ensure_rate_policy_fetcher_registered()


async def _start_permission_graph_gate() -> None:
    from src.app.core.rbac.models import ensure_permission_graph_registered

    ensure_permission_graph_registered()


async def _start_email_templates_gate() -> None:
    """P0.7: verify every built-in email template exists and compiles at boot."""
    from src.app.modules.notifications import validate_required_email_templates

    await asyncio.to_thread(validate_required_email_templates)


async def _start_mfa_fernet_warm() -> None:
    """Derive the MFA Fernet key at boot off the event loop (§9)."""
    from src.app.modules.auth import MFAService

    await asyncio.to_thread(MFAService.warm)


async def _start_permission_catalog_reconcile() -> None:
    """Reconcile the permissions table against the Permission enum (S-13).

    P1-1 (24.2): Coordinates across multi-worker startup via a short-lived
    Redis distributed lock when Redis is available, preventing concurrent
    catalog-write races while still running directly when Redis is absent.
    """
    from src.app.core.cache.client import cache_client
    from src.app.core.db.database import local_session
    from src.app.modules.rbac.catalog import (
        migrate_successor_grants,
        reconcile_permission_catalog,
    )

    lock_key = "system:startup:permission_catalog_reconcile_lock"
    lock_token: str | None = None
    try:
        if cache.client:
            candidate_token = secrets.token_hex(16)
            try:
                acquired = await cache.client.set(lock_key, candidate_token, nx=True, ex=120)
            except (RedisError, OSError, TimeoutError, RuntimeError) as lock_err:
                # P1 (R1-53): A configured-but-unreachable Redis must not abort
                # permission catalog reconciliation; proceed directly without lock.
                logger.warning("permission_catalog_reconcile_lock_unavailable", error=str(lock_err))
            else:
                if not acquired:
                    logger.debug("permission_catalog_reconcile_skipped_lock_held")
                    return
                lock_token = candidate_token

        async with local_session() as db:
            report = await reconcile_permission_catalog(db)
            if report.stale:
                await migrate_successor_grants(db)
    except Exception as e:  # noqa: BLE001 - catalog sync must not block startup
        logger.error("permission_catalog_reconcile_failed", error=str(e), exc_info=True)
        return
    finally:
        if lock_token is not None:

            async def _safe_release_perm_lock() -> None:
                try:
                    await cache_client.release_lock_if_owned(lock_key, lock_token)
                except (RedisError, OSError, TimeoutError, RuntimeError) as rel_err:
                    logger.warning("permission_catalog_reconcile_lock_release_failed", error=str(rel_err))

            await asyncio.shield(_safe_release_perm_lock())

    if report.stale:
        logger.info(
            "permission_catalog_stale_slugs_retained",
            slugs=list(report.stale),
            reason="kept for backward compatibility; not grantable via the enum",
        )


async def _start_security_budget_gate() -> None:
    from src.app.core.security.budgets import validate_budget_definitions

    validate_budget_definitions()


async def _start_principal_provider_gate() -> None:
    try:
        from src.app.core.principal import ensure_principal_provider_registered

        ensure_principal_provider_registered()
    except Exception as e:  # noqa: BLE001 — startup must stay loud, not crash on log path
        get_logger(__name__).error("principal_provider_startup_check_failed", error=str(e))
        raise


async def _start_cache_warmer(done: asyncio.Event) -> None:
    """Start best-effort application cache warmup under a cross-worker Redis lock."""
    from src.app.core.cache.warmer import warm_caches

    async def _warm_caches_background() -> None:
        bg_logger = get_logger(__name__)
        try:
            if cache.client:
                lock_key = "system:startup:cache_warmup_lock"
                lock_token = secrets.token_hex(16)
                try:
                    acquired = await cache.client.set(lock_key, lock_token, nx=True, ex=300)
                except (RedisError, OSError, TimeoutError, RuntimeError) as lock_err:
                    # Wave 3 P3-1 (R1-02): Match _start_permission_catalog_reconcile —
                    # degrade gracefully to lock-less warmup when Redis is unreachable.
                    bg_logger.warning("cache_warmup_lock_unavailable", error=str(lock_err))
                    await warm_caches()
                    return
                if acquired:
                    from src.app.core.cache.client import cache_client

                    try:
                        bg_logger.info("Acquired startup cache warming lock, starting warmup...")
                        await warm_caches()
                        bg_logger.info("Startup cache warmup complete.")
                    finally:

                        async def _safe_release_warm_lock() -> None:
                            try:
                                await cache_client.release_lock_if_owned(lock_key, lock_token)
                            except (RedisError, OSError, TimeoutError, RuntimeError) as rel_err:
                                bg_logger.warning("cache_warmup_lock_release_failed", error=str(rel_err))

                        await asyncio.shield(_safe_release_warm_lock())
                else:
                    bg_logger.debug("Another worker is handling cache warmup, skipping.")
            else:
                await warm_caches()
        except Exception as e:  # noqa: BLE001 - P1-17: background warming is best-effort by design
            bg_logger.warning("cache_warming_failed", error=str(e))

    from src.app.core.utils.background_task import create_safe_task

    create_safe_task(_warm_caches_background(), name="cache_warming_startup")
    done.set()


async def _remove_init_event(app: FastAPI) -> None:
    if hasattr(app.state, "initialization_complete"):
        delattr(app.state, "initialization_complete")


async def _dispose_engine() -> None:
    """Dispose main and dedicated RLS audit engines to release connection pools.

    Delegates to :func:`src.app.core.db.database.dispose_engines` so web and
    ARQ worker teardown share one implementation.
    """
    from src.app.core.db.database import dispose_engines

    await dispose_engines()


async def _close_sso_http_client() -> None:
    from src.app.modules.auth.http_client import close_sso_http_client

    await close_sso_http_client()


async def _close_webhook_http_client() -> None:
    from src.app.modules.webhooks.http_client import close_webhook_http_client

    await close_webhook_http_client()


async def _shutdown_ai_providers() -> None:
    from src.app.modules.ai.factory import AIProviderFactory

    await AIProviderFactory.shutdown_all()


async def _start_pool_metrics() -> None:
    _init_pool_metrics()


async def _start_observability(app: FastAPI) -> None:
    """Bootstrap opt-in OpenTelemetry SDK & auto-instrumentors (P4.3.1)."""
    from src.app.core.db.database import get_async_engine
    from src.app.core.observability import setup_opentelemetry

    try:
        setup_opentelemetry(settings, app=app, sqlalchemy_engine=get_async_engine())
    except (ImportError, RuntimeError, OSError, ValueError, TypeError) as exc:
        logger.warning("observability_setup_failed", error=str(exc))


async def _noop_startup() -> None:
    """No-op startup callback for teardown-only lifespan phases."""
    return None


async def _mark_draining() -> None:
    """Transition process state to draining on lifespan shutdown."""
    from src.app.core.shutdown import mark_draining

    mark_draining()


async def _reset_draining() -> None:
    """Reset process draining state on lifespan startup."""
    from src.app.core.shutdown import reset_draining

    reset_draining()


async def _stop_observability() -> None:
    import threading

    from src.app.core.observability import shutdown_opentelemetry

    # Run OTel flush on a dedicated daemon thread rather than asyncio.to_thread()
    # (which uses the loop's default executor and gets joined at interpreter exit),
    # so a hung OTLP exporter genuinely cannot block process termination past 3s.
    loop = asyncio.get_running_loop()
    done = asyncio.Event()

    def _run_shutdown() -> None:
        try:
            shutdown_opentelemetry()
        except (RuntimeError, OSError, ValueError, TypeError, AttributeError, ImportError, LookupError) as exc:
            logger.warning("observability_shutdown_failed", error=str(exc))
        finally:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(done.set)
                except RuntimeError:
                    pass

    thread = threading.Thread(target=_run_shutdown, name="otel-shutdown", daemon=True)
    thread.start()
    try:
        await asyncio.wait_for(done.wait(), timeout=3.0)
    except TimeoutError:
        logger.warning("observability_shutdown_timed_out", timeout=3.0)


async def _start_event_bus_and_queue(redis_client: Any) -> None:
    _init_event_bus_and_queue(redis_client)


async def _close_storage_providers() -> None:
    """Drain the storage provider cache; teardown must not mask shutdown."""
    try:
        from src.app.modules.storage.admin import close_cached_providers

        await close_cached_providers()
    except Exception as e:  # noqa: BLE001 — teardown is best-effort
        get_logger(__name__).warning("Failed to close cached storage providers", error=str(e))


async def _teardown_logging() -> None:
    from src.app.core.logger import shutdown_logging

    shutdown_logging()


async def _warm_token_blacklist_cache() -> None:
    """Warm the token blacklist Redis cache from PostgreSQL under audited RLS bypass (S-10)."""
    from src.app.core.db.crud_token_blacklist import crud_token_blacklist
    from src.app.core.db.database import async_session_maker
    from src.app.core.db.rls import bypass_rls
    from src.app.core.security.token_blacklist_cache import warm_cache_from_db

    try:
        async with async_session_maker() as db:
            async with bypass_rls(db, reason="Token blacklist cache warmup (global revocation set)"):
                limit = settings.app.TOKEN_BLACKLIST_WARMUP_LIMIT
                if limit == 0:
                    logger.info("Token blacklist warmup disabled by TOKEN_BLACKLIST_WARMUP_LIMIT=0")
                else:
                    tokens = await crud_token_blacklist.get_active_tokens(db, limit=limit)
                    if tokens:
                        count = await warm_cache_from_db(tokens)
                        logger.info("Token blacklist cache warmed", count=count)
                    else:
                        logger.warning(
                            "Token blacklist warmup found no active tokens; "
                            "the revocation cache starts empty for this process.",
                            limit=limit,
                        )
    except (RedisError, SQLAlchemyError, ServiceUnavailableError) as e:
        logger.error("Failed to warm token blacklist cache", error=str(e))
        if settings.env.ENVIRONMENT == EnvironmentOption.PRODUCTION:
            raise
        logger.warning("Continuing with cold blacklist cache (non-production)")


def _init_pool_metrics() -> None:
    """Initialize database pool metrics collection."""
    from src.app.core.db.database import get_async_engine
    from src.app.core.utils.pool_metrics import setup_pool_metrics

    try:
        async_engine = get_async_engine()
        setup_pool_metrics(async_engine)
    except Exception as e:  # noqa: BLE001 - P1-17: observability only; metrics must not block boot
        logger.warning("Pool metrics setup failed", error=str(e))


def _init_event_bus_and_queue(redis_client: Any) -> None:
    """Initialize event bus, background queue, and pre-register handlers."""
    from src.app.core.events import event_bus

    if redis_client:
        event_bus.set_redis_client(redis_client)
        if settings.arq.ARQ_ENABLED:
            try:
                from src.app.core.utils.queue import pool as arq_queue

                if arq_queue:
                    event_bus.set_arq_queue(arq_queue)
                    logger.info("ARQ queue initialized for async event dispatch (reusing shared pool)")
                else:
                    logger.warning("Shared ARQ queue pool not initialized, events will run synchronously")
            except Exception as e:  # noqa: BLE001 - P1-17: sync dispatch is the designed degraded mode
                logger.warning("ARQ queue initialization failed, events will run synchronously", error=str(e))
        else:
            logger.info("ARQ background tasks are disabled, events will run synchronously")

    event_bus.register_all_handlers()


async def _init_rate_limiting_and_security(redis_client: Any) -> None:
    """Initialize session manager, GCRA rate limiter, Lua scripts, and L1 pub/sub listeners."""
    if not redis_client:
        return

    from src.app.core.security.session_manager import session_manager

    session_manager.set_redis_client(redis_client)

    from src.app.core.utils.gcra_rate_limit import init_gcra_rate_limiter
    from src.app.core.utils.lua_manager import get_lua_manager

    init_gcra_rate_limiter(redis_client)
    logger.info("GCRA rate limiter initialized")
    try:
        loaded_scripts = await get_lua_manager().preload_scripts(redis_client)
        logger.info("Lua scripts preloaded", count=len(loaded_scripts))
    except RedisError as e:
        logger.error("Failed to preload Lua scripts", error=str(e))
        if settings.env.ENVIRONMENT == EnvironmentOption.PRODUCTION:
            raise

    from src.app.core.security.auto_ban import backfill_ban_index
    from src.app.core.utils.background_task import create_safe_task

    # Run legacy ban-index backfill asynchronously as a tracked background task so
    # large Redis keyspaces never block application startup readiness; cross-worker
    # leader locking and completion markers live inside backfill_ban_index().
    create_safe_task(
        backfill_ban_index(redis_client),
        name="auto_ban_index_backfill",
        log_context={"component": "auto_ban"},
    )

    from src.app.core.cache.l1 import start_all_l1_listeners

    import_l1_owner_modules()
    start_all_l1_listeners()


def import_l1_owner_modules() -> None:
    """Explicit enumeration of every L1 invalidation-channel owner module (I11)."""
    from src.app.core.cache.l1 import import_l1_core_owner_modules

    import_l1_core_owner_modules()
    from src.app.clients.billing import stripe as _stripe_client
    from src.app.modules.rbac import RoleService as _RoleService
    from src.app.modules.storage import admin as _storage_admin
    from src.app.modules.users import cache as _users_cache

    _ = (_stripe_client, _RoleService, _storage_admin, _users_cache)


async def _load_security_runtime_config() -> None:
    from src.app.core.security.runtime_config import load_runtime_config

    await load_runtime_config()


async def _warm_startup_caches() -> None:
    """Warm the auth-critical token blacklist cache and dummy bcrypt hash on startup (15s bounded)."""
    logger.info("Starting application cache warming...")
    try:
        from src.app.modules.auth import AuthService

        await asyncio.wait_for(AuthService.warm_dummy_bcrypt_hash(), timeout=5.0)
    except (RuntimeError, OSError, TimeoutError, ValueError) as exc:
        logger.warning("Dummy bcrypt hash warmup skipped", error=str(exc))
    try:
        await asyncio.wait_for(_warm_token_blacklist_cache(), timeout=15.0)
    except TimeoutError:
        logger.warning("Cache warming exceeded 15s timeout; continuing boot with partial state")


async def _init_admin(application: FastAPI) -> None:
    """Initialize and mount the optional CRUDAdmin panel onto ``application``."""
    admin: CRUDAdmin | None = getattr(application.state, "admin", None)
    if admin is None:
        from src.app.admin.initialize import create_admin_interface

        admin = create_admin_interface()
        application.state.admin = admin
    if admin:
        try:
            await admin.initialize()
            mount_path = admin.get_url_prefix() or settings.admin.CRUD_ADMIN_MOUNT_PATH.rstrip("/")
            if not mount_path or mount_path == "/":
                logger.error(
                    "admin_mount_refused_root_path",
                    detail="Refusing to mount the admin panel at '/'; it would waive tenant isolation.",
                )
                return

            application.mount(mount_path, admin.app)
            container = getattr(application.state, "container", None)
            if container is not None:
                container.admin = admin
            logger.info(
                "admin_panel_mounted",
                mount_path=mount_path,
                detail="CRUDAdmin self.app mounted at get_url_prefix()",
            )
        except Exception as e:  # noqa: BLE001 - P1-17: admin is optional; API must boot without it
            logger.error("Failed to initialize admin interface", error=str(e))


async def _drain_background_tasks() -> None:
    """Drain tracked fire-and-forget background tasks before tearing down pools (P2-B 29.4)."""
    from src.app.core.utils.background_task import drain_background_tasks

    await drain_background_tasks(timeout=settings.app.SHUTDOWN_BG_TASK_TIMEOUT_SECONDS)


async def _teardown_security_listeners() -> None:
    """Shutdown bcrypt thread pool and cancel L1 pubsub invalidation listeners."""
    try:
        from src.app.core.security.password import shutdown_bcrypt_executor_bounded

        if await shutdown_bcrypt_executor_bounded(timeout=3.0):
            logger.info("Bcrypt thread pool shutdown successfully")
    except (RuntimeError, OSError, ValueError, TypeError, TimeoutError) as e:
        logger.error("Failed to shutdown bcrypt thread pool", error=str(e))

    from src.app.core.cache.l1 import stop_all_l1_listeners

    try:
        await asyncio.wait_for(stop_all_l1_listeners(), timeout=3.0)
    except TimeoutError:
        logger.warning("l1_listeners_shutdown_timed_out", timeout=3.0)


__all__ = [
    "_close_sso_http_client",
    "_close_storage_providers",
    "_close_webhook_http_client",
    "_dispose_engine",
    "_drain_background_tasks",
    "_init_admin",
    "_init_event_bus_and_queue",
    "_init_pool_metrics",
    "_init_rate_limiting_and_security",
    "_load_security_runtime_config",
    "_mark_draining",
    "_noop_startup",
    "_remove_init_event",
    "_reset_draining",
    "_shutdown_ai_providers",
    "_start_bypass_recorder_gate",
    "_start_cache_warmer",
    "_start_create_tables",
    "_start_email_templates_gate",
    "_start_event_bus_and_queue",
    "_start_jwt_lookup_gate",
    "_start_mfa_fernet_warm",
    "_start_observability",
    "_start_permission_catalog_reconcile",
    "_start_permission_graph_gate",
    "_start_pool_metrics",
    "_start_principal_provider_gate",
    "_start_rate_policy_gate",
    "_start_redis_cache_pool",
    "_start_redis_queue_pool",
    "_start_security_budget_gate",
    "_start_tenant_model_gate",
    "_start_users_security_lookups",
    "_stop_observability",
    "_stop_redis_cache_pool",
    "_stop_redis_queue_pool",
    "_teardown_logging",
    "_teardown_security_listeners",
    "_warm_startup_caches",
    "_warm_token_blacklist_cache",
    "import_l1_owner_modules",
]
