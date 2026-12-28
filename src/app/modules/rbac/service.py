"""RBAC Role Service - Business logic for role management.

Performance Optimization (R2-HYBRID MED-2):
- L1 in-memory cache (TTLCache) reduces DB queries for repeated permission checks
- Process-local, 30-second TTL; the admin role-permission listing is the only caller
"""

import warnings
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any
from uuid import UUID

import structlog
from cachetools import TTLCache
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.cache.l1 import L1Cache, RawKeyCodec
from src.app.core.db.scoped import execute_scoped
from src.app.core.observability.metrics import record_rbac_cache_hit, record_rbac_cache_miss
from src.app.core.pagination import MAX_PER_PAGE
from src.app.core.rbac.dependencies import get_user_permissions
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.modules.rbac.crud import crud_associations, crud_permissions, crud_roles
from src.app.modules.rbac.models import Permission, Role, RolePermission, UserRole
from src.app.modules.rbac.schemas import RoleCreate, RoleUpdate
from src.app.modules.users.session_invalidation import InvalidationReason
from src.app.shared.exceptions import DuplicateError, ForbiddenError, ModelNotFoundError

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = structlog.get_logger(__name__)
# L1 In-Memory Cache for RBAC permissions (R2-HYBRID MED-2)
# - maxsize: 500 role-permission sets (covers most deployments)
# - ttl: 30 seconds (balance between freshness and performance)
# - Thread-safe: asyncio runs cache ops synchronously (no awaits inside), so
#   bare get/set/pop are atomic; values are published copy-on-write.
# - Key format: "{tenant_id}:{role_id}" -> list of permission dicts
_L1_RBAC_CACHE: TTLCache[str, list[dict[str, Any]]] = TTLCache(maxsize=500, ttl=30.0)
_RBAC_L1_INVALIDATION_CHANNEL = "rbac:roles:l1_invalidate"
# P1.4.3: Wire role-permission L1 into the shared cross-worker pub/sub registry
# so role mutations drop peer workers' L1 entries immediately.
_rbac_roles_l1_seam = L1Cache(
    name="rbac_roles_l1",
    channel=_RBAC_L1_INVALIDATION_CHANNEL,
    codec=RawKeyCodec(empty_is_broadcast=True),
    caches=[_L1_RBAC_CACHE],
    logger_name="rbac_roles_l1",
)


class RoleService:
    """Service for managing roles within a tenant."""

    def __init__(
        self,
        db: AsyncSession,
        tenant_id: UUID,
        redis_client: "Redis | None" = None,
    ) -> None:
        self.db = db
        self.tenant_id = tenant_id
        if redis_client is not None:
            # The L2 Redis tier is gone, so the argument cannot do what its
            # name promises. Silently accepting it would tell a caller its
            # permission reads are distributed when they are process-local.
            warnings.warn(
                "RoleService(redis_client=...) is deprecated and ignored: the RBAC L2 Redis "
                "cache was removed because no production caller supplied a client. Permission "
                "reads use the process-local L1 cache only.",
                DeprecationWarning,
                stacklevel=2,
            )

    async def get_roles(self, skip: int = 0, limit: int = min(100, MAX_PER_PAGE)) -> Sequence[Role]:
        """Get all roles for the current tenant."""
        return await crud_roles.get_roles(self.db, self.tenant_id, skip=skip, limit=limit)

    async def get_role(self, role_id: int) -> Role:
        """Get a role by ID within the current tenant."""
        role = await crud_roles.get_by_id(self.db, self.tenant_id, role_id)
        if not role:
            raise ModelNotFoundError("Role", role_id)
        return role

    async def get_role_by_name(self, name: str) -> Role | None:
        """Get a role by name within the current tenant."""
        return await crud_roles.get_by_name(self.db, self.tenant_id, name)

    async def create_role(self, role_in: RoleCreate) -> Role:
        """Create a new custom role for the current tenant."""
        # Check for duplicate name
        existing = await self.get_role_by_name(role_in.name)
        if existing:
            raise DuplicateError("name", role_in.name)

        role = Role(
            tenant_id=self.tenant_id,
            name=role_in.name,
            description=role_in.description,
            is_system=False,  # Custom roles are never system roles
        )
        self.db.add(role)
        try:
            await self.db.commit()
            await self.db.refresh(role)
        except IntegrityError:
            await self.db.rollback()
            raise DuplicateError("name", role_in.name)
        return role

    async def update_role(self, role_id: int, role_in: RoleUpdate) -> Role:
        """Update an existing role. System roles cannot be modified."""
        role = await self.get_role(role_id)

        if role.is_system:
            raise ForbiddenError("System roles cannot be modified", reason="system_role")

        # Check for duplicate name if name is being changed
        if role_in.name is not None and role_in.name != role.name:
            existing = await self.get_role_by_name(role_in.name)
            if existing:
                raise DuplicateError("name", role_in.name)
            role.name = role_in.name
        if role_in.description is not None:
            role.description = role_in.description

        try:
            await self.db.commit()
            await self.db.refresh(role)
        except IntegrityError:
            await self.db.rollback()
            raise DuplicateError("name", role.name)

        # C2: invalidate the role cache on rename/describe, like every
        # sibling role mutation does (delete_role, add_permission_to_role,
        # remove_permission_from_role).
        #
        # WHY, HONESTLY: the cached payload holds the role's PERMISSIONS
        # (each permission's id/slug/description), not the role's own name or
        # description — and a rename does not change a role's permissions. So
        # today this call has no stale-read consequence: role NAMES are read
        # fresh from the DB on every access (``get_role`` -> ``get_by_id``),
        # never through this cache. It is added for CONSISTENCY: every other
        # role mutation invalidates, and a future change to the cached
        # payload's shape would otherwise silently inherit this one gap.
        await self._invalidate_role_cache(role_id)
        return role

    async def _enforce_role_permission_ceiling(
        self,
        role_id: int,
        *,
        actor_user_id: int | None,
        actor_is_superuser: bool,
        action_verb: str,
    ) -> None:
        """Enforce that a non-superuser actor holds every permission on ``role_id`` (P0-B 26.2)."""
        if actor_user_id is None or actor_is_superuser:
            return
        actor_perms = await get_user_permissions(actor_user_id, self.tenant_id, self.db)
        role_perms = {p.slug for p in await crud_permissions.get_by_role(self.db, role_id)}
        if not role_perms.issubset(actor_perms):
            raise ForbiddenError(
                f"Cannot {action_verb} a role containing permissions that you do not hold.",
                reason="permission_ceiling",
            )

    async def delete_role(
        self,
        role_id: int,
        *,
        actor_user_id: int | None = None,
        actor_is_superuser: bool = False,
    ) -> None:
        """Delete a role. System roles cannot be deleted; honors actor permission ceiling."""
        role = await self.get_role(role_id)

        if role.is_system:
            raise ForbiddenError("System roles cannot be deleted", reason="system_role")

        await self._enforce_role_permission_ceiling(
            role_id,
            actor_user_id=actor_user_id,
            actor_is_superuser=actor_is_superuser,
            action_verb="delete",
        )
        affected_user_ids = await crud_associations.get_role_affected_user_ids(self.db, self.tenant_id, role_id)
        await crud_roles.delete_relations(self.db, role_id, tenant_id=self.tenant_id)
        await self.db.delete(role)

        # BUG FIX: Also invalidate permission caches and bump token_version for all affected users
        if affected_user_ids:
            from src.app.modules.users.session_invalidation import (
                InvalidationReason,
                invalidate_user_sessions,
            )

            # One seam call owns the whole mutation-time transition: SQL bump,
            # commit, permission-cache flush (batched internally, P-M7), and
            # user-cache invalidation.
            await invalidate_user_sessions(
                self.db,
                affected_user_ids,
                reason=InvalidationReason.CREDENTIAL_CHANGE,
                tenant_id=self.tenant_id,
                flush_permissions=True,
                commit=True,
            )
        else:
            await self.db.commit()

        # P2-A (26.4): Invalidate role cache AFTER commit so concurrent readers
        # cannot repopulate stale permissions before the deletion is durable.
        await self._invalidate_role_cache(role_id)

    async def get_all_permissions(self) -> Sequence[Permission]:
        """Get all available permissions in the system.

        Returns all permissions that can be assigned to roles.
        This is a system-wide query and not tenant-specific.

        Returns:
            Sequence of all Permission objects
        """
        return await crud_permissions.get_all(self.db)

    async def get_role_permissions(self, role_id: int) -> Sequence[Permission]:
        """Get all permissions for a role with L1 caching.

        The admin role-permission listing is the only caller. L1 is a
        process-local TTLCache with a 30-second TTL; on a miss the role
        existence check and permission query hit the database. There is no
        Redis cache tier.

        Args:
            role_id: Role ID to get permissions for

        Returns:
            Sequence of Permission objects

        Performance:
            - L1 cache hit: ~0.01-0.05ms (in-process)
            - Cache miss: ~2-5ms (DB query + cache write)
        """
        l1_cache_key = f"{self.tenant_id}:{role_id}"

        # L1: Check in-memory cache first (fastest path).
        # Lock-free: TTLCache.get is synchronous (no awaits), hence atomic
        # under asyncio; expiry eviction happens inline.
        try:
            cached_perms = _L1_RBAC_CACHE.get(l1_cache_key)
            if cached_perms is not None:
                # L1 hit - reconstruct Permission objects
                permissions = self._deserialize_permissions(cached_perms)
                record_rbac_cache_hit()
                logger.debug(
                    "RBAC L1 cache HIT",
                    role_id=role_id,
                    tenant_id=self.tenant_id,
                    permission_count=len(permissions),
                )
                return permissions
        except Exception as e:
            logger.warning("rbac_l1_cache_read_failed", error=str(e))

        # Cache miss - query database
        record_rbac_cache_miss()
        await self.get_role(role_id)  # Verify role exists and belongs to tenant

        permissions = list(await crud_permissions.get_by_role(self.db, role_id))

        # Serialize for caching
        perm_dicts = [
            {
                "id": p.id,
                "slug": p.slug,
                "description": p.description,
            }
            for p in permissions
        ]

        # Only cache non-empty permission sets.
        # Empty lists may indicate a role has no permissions yet; caching them
        # risks propagating a stale empty list if permissions are added shortly after.
        if perm_dicts:
            try:
                _L1_RBAC_CACHE[l1_cache_key] = list(perm_dicts)
            except Exception as e:
                logger.warning("rbac_l1_cache_write_failed", error=str(e))

        return permissions

    def _deserialize_permissions(self, perm_dicts: list[dict[str, Any]]) -> list[Permission]:
        """Deserialize permission dicts to Permission objects.

        Creates minimal Permission objects from cached data without
        touching the database. These are transient objects suitable
        for permission checking.

        C1 FIX: ``Permission.id`` is ``init=False`` (SQLAlchemy 2.0 typed
        dataclass style), so it cannot be passed to the constructor. The prior
        ``perm.__dict__["id"] = ...`` write bypassed instrumentation exactly
        like the ``object.__setattr__`` it claimed to replace — its comment was
        misleading. ``set_committed_value`` is the canonical SQLAlchemy API for
        populating a column on a detached instance without marking it dirty or
        triggering session side-effects.
        """
        from sqlalchemy.orm.attributes import set_committed_value

        permissions = []
        for p in perm_dicts:
            perm = Permission(
                slug=p["slug"],
                description=p.get("description"),
            )
            set_committed_value(perm, "id", p["id"])
            permissions.append(perm)
        return permissions

    async def _invalidate_role_cache(self, role_id: int) -> None:
        """Invalidate the local L1 cache for a specific role.

        Called when role permissions are modified. The cache is process-local;
        other workers expire their own entries after the 30-second TTL.
        """
        l1_cache_key = f"{self.tenant_id}:{role_id}"

        # Clear L1 cache first (always)
        try:
            _L1_RBAC_CACHE.pop(l1_cache_key, None)
            logger.debug(
                "RBAC L1 cache INVALIDATED",
                role_id=role_id,
                tenant_id=self.tenant_id,
            )
        except Exception as e:
            logger.warning("rbac_l1_cache_invalidation_failed", error=str(e))
        await _rbac_roles_l1_seam.publish(l1_cache_key)

    async def _invalidate_all_role_caches(self) -> None:
        """Invalidate all local L1 role caches for this tenant.

        Called when a permission is modified (affects all roles). The cache is
        process-local; other workers expire their own entries after the
        30-second TTL.
        """
        # Clear all L1 cache entries for this tenant (synchronous scan+pop:
        # no awaits, hence atomic under asyncio).
        try:
            tenant_prefix = f"{self.tenant_id}:"
            keys_to_remove = [k for k in _L1_RBAC_CACHE.keys() if k.startswith(tenant_prefix)]
            for key in keys_to_remove:
                _L1_RBAC_CACHE.pop(key, None)
            logger.debug(
                "RBAC L1 cache INVALIDATED ALL",
                tenant_id=self.tenant_id,
                deleted_keys=len(keys_to_remove),
            )
        except Exception as e:
            logger.warning("rbac_l1_cache_invalidation_failed", error=str(e))
        await _rbac_roles_l1_seam.publish("*")

    async def add_permission_to_role(
        self,
        role_id: int,
        permission_slug: str,
        *,
        actor_user_id: int | None = None,
        actor_is_superuser: bool = False,
    ) -> None:
        """Add a permission to a role with grant ceiling and atomic session invalidation."""
        role = await self.get_role(role_id)

        if role.is_system:
            raise ForbiddenError("System role permissions cannot be modified", reason="system_role")

        permission = await crud_permissions.get_by_slug(self.db, permission_slug)
        if not permission:
            raise ModelNotFoundError("Permission", permission_slug)

        # P1.4.1: Permission grant ceiling for non-superusers.
        if actor_user_id is not None and not actor_is_superuser:
            actor_perms = await get_user_permissions(actor_user_id, self.tenant_id, self.db)
            if permission.slug not in actor_perms:
                raise ForbiddenError(
                    f"Cannot grant permission '{permission.slug}' that you do not hold.",
                    reason="permission_ceiling",
                )

        existing = await crud_associations.get_role_permission(self.db, self.tenant_id, role_id, permission.id)
        if existing:
            return
        role_permission = RolePermission(role_id=role_id, permission_id=permission.id)

        # P1.4.2: Stage inside savepoint and commit atomically with session invalidation.
        try:
            async with self.db.begin_nested():
                self.db.add(role_permission)
                await self.db.flush()
        except IntegrityError:
            return

        affected_user_ids = await crud_associations.get_role_affected_user_ids(self.db, self.tenant_id, role_id)
        if affected_user_ids:
            from src.app.modules.users.session_invalidation import InvalidationReason, invalidate_user_sessions

            await invalidate_user_sessions(
                self.db,
                affected_user_ids,
                reason=InvalidationReason.CREDENTIAL_CHANGE,
                tenant_id=self.tenant_id,
                flush_permissions=True,
                commit=True,
            )
        else:
            await self.db.commit()

        await self._invalidate_role_cache(role_id)

    async def remove_permission_from_role(
        self,
        role_id: int,
        permission_slug: str,
        *,
        actor_user_id: int | None = None,
        actor_is_superuser: bool = False,
    ) -> None:
        """Remove a permission from a role, honoring system-role and permission-ceiling guards."""
        role = await self.get_role(role_id)

        if role.is_system:
            raise ForbiddenError("System role permissions cannot be modified", reason="system_role")

        # Get permission by slug
        permission = await crud_permissions.get_by_slug(self.db, permission_slug)
        if not permission:
            raise ModelNotFoundError("Permission", permission_slug)

        # P0-B (26.2): Enforce actor permission ceiling before mutating higher-privileged roles.
        if actor_user_id is not None and not actor_is_superuser:
            actor_perms = await get_user_permissions(actor_user_id, self.tenant_id, self.db)
            role_perms = {p.slug for p in await crud_permissions.get_by_role(self.db, role_id)}
            if permission.slug not in actor_perms or not role_perms.issubset(actor_perms):
                raise ForbiddenError(
                    f"Cannot remove permission '{permission.slug}' from a role exceeding your permissions.",
                    reason="permission_ceiling",
                )

        # Find and delete the role permission (staged; commits atomically below)
        removed = await crud_associations.remove_role_permission(self.db, self.tenant_id, role_id, permission.id)
        if removed:
            affected_user_ids = await crud_associations.get_role_affected_user_ids(self.db, self.tenant_id, role_id)
            if affected_user_ids:
                from src.app.modules.users.session_invalidation import InvalidationReason, invalidate_user_sessions

                await invalidate_user_sessions(
                    self.db,
                    affected_user_ids,
                    reason=InvalidationReason.CREDENTIAL_CHANGE,
                    tenant_id=self.tenant_id,
                    flush_permissions=True,
                    commit=True,
                )
            else:
                await self.db.commit()

            await self._invalidate_role_cache(role_id)

    async def assign_role_to_user(
        self,
        user_id: int,
        role_id: int,
        *,
        actor_user_id: int | None = None,
        actor_is_superuser: bool = False,
    ) -> None:
        """Assign a role to a user within the current tenant.

        Security: Validates both role AND user belong to the current tenant.
        System roles cannot be granted, matching the guard on update/delete
        and the permission-edit siblings.
        """
        role = await self.get_role(role_id)  # Verify role exists and belongs to tenant

        if role.is_system:
            raise ForbiddenError("System roles cannot be assigned to users", reason="system_role")

        # P1.4.1: Permission grant ceiling for non-superusers.
        if actor_user_id is not None and not actor_is_superuser:
            actor_perms = await get_user_permissions(actor_user_id, self.tenant_id, self.db)
            role_perms = {p.slug for p in await crud_permissions.get_by_role(self.db, role_id)}
            if not role_perms.issubset(actor_perms):
                raise ForbiddenError(
                    "Cannot assign a role containing permissions that you do not hold.",
                    reason="permission_ceiling",
                )

        # Verify user belongs to the same tenant (P1 fix: tenant isolation).
        # Membership seam (not the active gate): role bookkeeping must also
        # work for inactive users (onboarding: assign-then-activate; cleanup:
        # strip roles from deactivated users). Enforces is_deleted=False +
        # tenant scope in one place instead of a hand-rolled scoped_query.
        from src.app.modules.users import UserDirectory

        user_record = await UserDirectory(self.db).member(id=user_id, tenant_id=self.tenant_id)
        if user_record is None:
            raise ModelNotFoundError("User", user_id)

        # Check if already assigned
        scope = ExplicitTenant(self.tenant_id, reason="rbac:assign_role_exists_check")
        stmt = select(UserRole).where(UserRole.user_id == user_id, UserRole.role_id == role_id)
        result = await execute_scoped(stmt, db=self.db, model=UserRole, scope=scope)
        if result.scalar_one_or_none():
            return  # Already assigned, idempotent

        user_role = UserRole(
            user_id=user_id,
            tenant_id=self.tenant_id,
            role_id=role_id,
        )
        # Idempotent-concurrent-assign handling scoped to a savepoint: a
        # full-session rollback here would silently discard unrelated staged
        # changes sharing this AsyncSession.
        try:
            async with self.db.begin_nested():
                self.db.add(user_role)
                await self.db.flush()
        except IntegrityError:
            return  # Already assigned concurrently, idempotent

        # 1B: the seam owns the SQL bump + commit + cache + permission flush,
        # so a role grant can never bump twice or diverge Redis from the DB.
        # The flushed UserRole insert commits atomically with the seam's bump.
        from src.app.modules.users.session_invalidation import invalidate_user_sessions

        await invalidate_user_sessions(
            self.db,
            user_record,
            InvalidationReason.CREDENTIAL_CHANGE,
            tenant_id=self.tenant_id,
            flush_permissions=True,
            commit=True,
        )

    async def remove_role_from_user(
        self,
        user_id: int,
        role_id: int,
        *,
        actor_user_id: int | None = None,
        actor_is_superuser: bool = False,
    ) -> None:
        """Remove a role from a user within the current tenant.

        Security (P0-B 26.2): Loads the role first, rejects stripping system
        roles (such as workspace ``Owner``), enforces the actor's permission
        ceiling, and validates the target user belongs to the current tenant.
        """
        role = await self.get_role(role_id)
        if role.is_system:
            raise ForbiddenError("System roles cannot be removed from users", reason="system_role")

        await self._enforce_role_permission_ceiling(
            role_id,
            actor_user_id=actor_user_id,
            actor_is_superuser=actor_is_superuser,
            action_verb="remove",
        )

        # Verify user belongs to the same tenant (P1 fix: tenant isolation).
        # Role cleanup must also work for suspended/revoked home-tenant members
        # so admins can strip lingering roles without hitting 404 (while
        # assign_role_to_user keeps exclude_revoked_membership=True).
        from src.app.modules.users import UserDirectory

        user_record = await UserDirectory(self.db).member(
            id=user_id,
            tenant_id=self.tenant_id,
            exclude_revoked_membership=False,
        )
        if user_record is None:
            raise ModelNotFoundError("User", user_id)

        removed = await crud_associations.remove_user_role(self.db, self.tenant_id, user_id, role_id)
        if removed:
            # 1B: the seam owns the SQL bump + commit + cache + permission
            # flush. The DELETE staged above commits atomically with the bump.
            from src.app.modules.users.session_invalidation import invalidate_user_sessions

            await invalidate_user_sessions(
                self.db,
                user_record,
                InvalidationReason.CREDENTIAL_CHANGE,
                tenant_id=self.tenant_id,
                flush_permissions=True,
                commit=True,
            )

    async def get_user_roles(self, user_id: int) -> Sequence[Role]:
        """Get all roles for a user within the current tenant."""
        return await crud_roles.get_user_roles(self.db, self.tenant_id, user_id)


