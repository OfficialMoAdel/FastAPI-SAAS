import hashlib
import hmac
from collections.abc import AsyncGenerator
from typing import Any

from crudadmin import CRUDAdmin
from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.admin.views import register_admin_views
from src.app.core.config import EnvironmentOption, settings
from src.app.core.db.database import get_db_context
from src.app.core.logger import get_logger

logger = get_logger(__name__)

_ADMIN_SECRET_DOMAIN = b"crudadmin:session-signing:v1"
_USER_SESSION_INVALIDATING_FIELDS: frozenset[str] = frozenset(
    {"is_active", "is_deleted", "hashed_password", "email", "tier_id", "is_superuser"}
)


def _derive_admin_secret_key(master_secret: str) -> str:
    """Derive a domain-separated signing key for CRUDAdmin sessions (P0-B 35.2)."""
    return hmac.new(master_secret.encode("utf-8"), _ADMIN_SECRET_DOMAIN, hashlib.sha256).hexdigest()


def _collect_admin_flush_targets(sync_session: Any, pending: list[tuple[str, dict[str, Any]]]) -> None:
    """Capture User/Tenant/Tier/FeatureFlag mutations before commit (P0-B 35.2)."""
    from src.app.modules.feature_flags.models import FeatureFlag
    from src.app.modules.tenants.models import Tenant
    from src.app.modules.tiers.models import Tier
    from src.app.modules.users.models import User

    for obj in (*sync_session.dirty, *sync_session.deleted, *sync_session.new):
        if isinstance(obj, User) and obj.id is not None:
            state = sa_inspect(obj)
            changed_security = any(
                state.attrs[field].history.has_changes()
                for field in _USER_SESSION_INVALIDATING_FIELDS
                if field in state.attrs
            )
            pending.append(
                (
                    "user",
                    {
                        "id": obj.id,
                        "username": obj.username,
                        "email": obj.email,
                        "tenant_id": obj.tenant_id,
                        "revoke_sessions": changed_security or obj in sync_session.deleted,
                    },
                )
            )
        elif isinstance(obj, Tenant) and obj.id is not None:
            state = sa_inspect(obj)
            slugs: set[str] = set()
            if obj.slug:
                slugs.add(obj.slug)
            if "slug" in state.attrs:
                for old_slug in state.attrs["slug"].history.deleted:
                    if isinstance(old_slug, str) and old_slug:
                        slugs.add(old_slug)
            pending.append(("tenant", {"id": obj.id, "slugs": sorted(slugs)}))
        elif isinstance(obj, Tier) and obj.id is not None:
            pending.append(("tier", {"id": obj.id}))
        elif isinstance(obj, FeatureFlag) and obj.key:
            pending.append(("feature_flag", {"key": obj.key}))


async def _dispatch_admin_invalidations(events: list[tuple[str, dict[str, Any]]]) -> None:
    """Propagate cache and session invalidations after a committed CRUDAdmin mutation (P0-B 35.2)."""
    if not events:
        return

    from src.app.core.db.rls import bypass_rls
    from src.app.modules.feature_flags import FeatureFlagService
    from src.app.modules.tenants import TenantService
    from src.app.modules.tiers import TierService
    from src.app.modules.users.session_invalidation import InvalidationReason, invalidate_user_sessions

    try:
        async with get_db_context() as inv_db:
            async with bypass_rls(inv_db, reason="CRUDAdmin post-commit cache/session invalidation"):
                tenant_service = TenantService(inv_db)
                tier_service = TierService(inv_db)
                flag_service = FeatureFlagService(inv_db)
                for kind, data in events:
                    try:
                        if kind == "user":
                            reason = (
                                InvalidationReason.CREDENTIAL_CHANGE
                                if data.get("revoke_sessions")
                                else InvalidationReason.PROFILE_EDIT
                            )
                            await invalidate_user_sessions(
                                inv_db,
                                [data["id"]],
                                reason=reason,
                                tenant_id=None,
                                flush_permissions=bool(data.get("revoke_sessions")),
                                commit=bool(data.get("revoke_sessions")),
                            )
                        elif kind == "tenant":
                            slugs = data.get("slugs") or [None]
                            for slug in slugs:
                                await tenant_service._invalidate_tenant_cache(data["id"], slug=slug)
                        elif kind == "tier":
                            await tier_service.on_deleted(data["id"])
                        elif kind == "feature_flag":
                            await flag_service._purge_registry_caches(data["key"])
                    except (OSError, RuntimeError, TimeoutError, ValueError, KeyError) as exc:
                        logger.warning("crudadmin_post_commit_invalidation_failed", kind=kind, error=str(exc))
    except (OSError, RuntimeError, TimeoutError) as exc:
        logger.warning("crudadmin_invalidation_session_failed", error=str(exc))


async def _get_db_session() -> AsyncGenerator[AsyncSession]:
    """Provide CRUDAdmin-compatible sessions with a cross-tenant contract and cache invalidation.

    C-2 tenancy contract: the admin panel is an operator surface that manages
    ALL tenants, so its sessions run inside an audited `bypass_rls` context
    (fail-closed: if the bypass audit write fails, the session fails to
    yield). TenantMiddleware exempts the admin mount path, so no
    `X-Tenant-ID` header is required or honored here — every admin query
    intentionally sees all tenants. See `src/app/admin/AGENTS.md`.
    """
    from src.app.core.db.rls import bypass_rls

    pending: list[tuple[str, dict[str, Any]]] = []
    committed: list[tuple[str, dict[str, Any]]] = []

    def _on_before_flush(sync_session: Any, _flush_context: Any, _instances: Any) -> None:
        _collect_admin_flush_targets(sync_session, pending)

    def _on_after_commit(_sync_session: Any) -> None:
        if pending:
            committed.extend(pending)
            pending.clear()

    def _on_after_rollback(_sync_session: Any) -> None:
        pending.clear()

    async with get_db_context() as session:
        attached_sync_session: Any = None
        if isinstance(session, AsyncSession):
            attached_sync_session = session.sync_session
            event.listen(attached_sync_session, "before_flush", _on_before_flush)
            event.listen(attached_sync_session, "after_commit", _on_after_commit)
            event.listen(attached_sync_session, "after_rollback", _on_after_rollback)
        try:
            async with bypass_rls(session, reason="CRUDAdmin panel data access (cross-tenant operator view)"):
                yield session
        finally:
            if attached_sync_session is not None:
                event.remove(attached_sync_session, "before_flush", _on_before_flush)
                event.remove(attached_sync_session, "after_commit", _on_after_commit)
                event.remove(attached_sync_session, "after_rollback", _on_after_rollback)

    if committed:
        await _dispatch_admin_invalidations(committed)


def create_admin_interface() -> CRUDAdmin | None:
    """Create and configure the admin interface."""
    if not settings.admin.CRUD_ADMIN_ENABLED:
        return None

    session_backend = "memory"
    redis_config = None

    if settings.admin.CRUD_ADMIN_REDIS_ENABLED:
        session_backend = "redis"
        redis_config = {
            "host": settings.admin.CRUD_ADMIN_REDIS_HOST,
            "port": settings.admin.CRUD_ADMIN_REDIS_PORT,
            "db": settings.admin.CRUD_ADMIN_REDIS_DB,
            "password": (
                settings.admin.CRUD_ADMIN_REDIS_PASSWORD.get_secret_value()
                if settings.admin.CRUD_ADMIN_REDIS_PASSWORD
                and settings.admin.CRUD_ADMIN_REDIS_PASSWORD.get_secret_value() != "None"
                else None
            ),
        }

    assert settings.crypt.SECRET_KEY is not None
    admin = CRUDAdmin(
        session=_get_db_session,  # type: ignore[arg-type]
        SECRET_KEY=_derive_admin_secret_key(settings.crypt.SECRET_KEY.get_secret_value()),
        mount_path=settings.admin.CRUD_ADMIN_MOUNT_PATH,
        session_backend=session_backend,
        redis_config=redis_config,
        allowed_ips=settings.admin.CRUD_ADMIN_ALLOWED_IPS_LIST if settings.admin.CRUD_ADMIN_ALLOWED_IPS_LIST else None,
        allowed_networks=settings.admin.CRUD_ADMIN_ALLOWED_NETWORKS_LIST
        if settings.admin.CRUD_ADMIN_ALLOWED_NETWORKS_LIST
        else None,
        max_sessions_per_user=settings.admin.CRUD_ADMIN_MAX_SESSIONS,
        session_timeout_minutes=settings.admin.CRUD_ADMIN_SESSION_TIMEOUT,
        secure_cookies=settings.admin.SESSION_SECURE_COOKIES,
        enforce_https=settings.env.ENVIRONMENT in (EnvironmentOption.PRODUCTION, EnvironmentOption.STAGING),
        track_events=settings.admin.CRUD_ADMIN_TRACK_EVENTS,
        track_sessions_in_db=settings.admin.CRUD_ADMIN_TRACK_SESSIONS,
        initial_admin=(
            {
                "username": settings.first_user.ADMIN_USERNAME,
                # BUG FIX: get_secret_value() is called here explicitly so we can also check
                # that the secret is non-empty. SecretStr("") is truthy, so the outer
                # `and settings.first_user.ADMIN_PASSWORD` guard would pass even for empty passwords.
                "password": settings.first_user.ADMIN_PASSWORD.get_secret_value(),
            }
            if settings.first_user.ADMIN_USERNAME
            and settings.first_user.ADMIN_PASSWORD
            and settings.first_user.ADMIN_PASSWORD.get_secret_value()  # BUG FIX: reject empty string
            else None
        ),
    )

    register_admin_views(admin)

    return admin
