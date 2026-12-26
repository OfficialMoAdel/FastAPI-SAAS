"""UserDirectory — narrow read Interface over user identity.

Deep-module split of the ``UserService`` read surface: every auth-gated or
membership lookup (by id/username/email, tier-eager or cached) lives here
behind typed returns, while ``UserService`` keeps writes, privileged
management flows (``_get_active_user``), and listing/aggregation. External
readers must use this, not the service or ``crud_users``.

Return contracts
----------------
- ``auth_info_dict`` is the raw tier-eager auth payload (cache -> DB ->
  write-through) with NO schema validation: the caller validates.
- Tier-eager auth payloads (``auth_info`` / ``active`` / ``member``) return
  :class:`UserAuthInfo` — the full ``get_user_with_tier_eager`` dict
  (``hashed_password``, ``token_version``, nested ``tier``) as a model.
  ``auth_info`` is ``auth_info_dict`` plus that validation.
- Plain lookups (``by_id`` / ``by_username`` / ``by_email`` / ``profile``) return
  :class:`UserRead`, exactly as ``UserService.get`` / ``get_by_username``
  validated before.

Caching moves with the reads: auth-payload caching
(``_user_auth_cache_key``) and plain-lookup caching (``_user_cache_key`` /
``_user_username_cache_key``) are owned here, via ``UserCacheInvalidator``.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.db.scoped import execute_scoped
from src.app.core.logger import get_logger
from src.app.core.security.jwt_service import subject_log_ref
from src.app.modules.users.cache import UserCacheInvalidator, get_auth_info_epoch, track_auth_info_fill
from src.app.modules.users.cache_keys import (
    _user_auth_cache_key,
    _user_cache_key,
    _user_email_cache_key,
    _user_username_cache_key,
)
from src.app.modules.users.crud import crud_users
from src.app.modules.users.models import User
from src.app.modules.users.schemas import UserAuthInfo, UserRead
from src.app.shared.exceptions import ModelNotFoundError

logger = get_logger(__name__)


class UserDirectory:
    """Narrow read Interface over user identity (auth payloads + lookups)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def auth_info_dict(
        self, *, username: str | None = None, email: str | None = None, tenant_id: Any = None
    ) -> dict[str, Any] | None:
        """Raw tier-eager auth payload, cached, WITHOUT model validation.

        The single read path behind ``auth_info``: the per-request bearer
        dependency (``api.deps.auth._load_and_validate_user``) takes the raw
        dict because it builds an ``AuthenticatedUser`` next, and that model
        validates the same fields. Validating into ``UserAuthInfo`` first and
        then ``model_dump()``-ing it back to a dict was a redundant round trip
        per request — it always changed shape and never changed value.

        The payload shape is guaranteed by PROVENANCE, not by this method:
        both the cache entry and the DB row are the ``get_user_with_tier_eager``
        dict (the cache is written from it, guarded by
        ``assert_user_payload_shape``). Payloads that do not come from that
        seam must go through ``auth_info`` (or their own validation) instead.

        ``tenant_id`` scopes both the cache key and the DB lookup, matching
        ``active`` / ``member``. ``None`` falls back to the ambient tenant
        context (pre-auth callers); callers that already hold a tenant must
        pass it explicitly so the key never collapses to ``global:``.
        """
        identifier = email if email else username
        if not identifier:
            return None

        cache_key = _user_auth_cache_key(identifier, tenant_id)

        cached = await UserCacheInvalidator.get_cached_user(cache_key)
        if cached:
            return cached

        # P1-6 (22.3): Snapshot the invalidation epoch AND register a per-key
        # in-flight fill fence BEFORE the DB query so a concurrent deactivation,
        # deletion, or negative-lookup eviction cannot be overwritten by this
        # in-flight read even when the key is absent from both L1 and Redis.
        with track_auth_info_fill(cache_key) as fill_fence:
            epoch_before = get_auth_info_epoch()
            user_with_tier = await crud_users.get_user_with_tier_eager(
                db=self.db,
                username=username,
                email=email,
                tenant_id=tenant_id,
                exclude_revoked_membership=True,
            )
            if not user_with_tier:
                # Wave 2 P2-6 (R1-73) + P1-5: Evict across in-flight fills, epoch,
                # L1, L2, and peers when DB confirms user is absent or revoked.
                await UserCacheInvalidator.evict_auth_info_key(cache_key)
                return None

            await UserCacheInvalidator.cache_user_auth_info(
                cache_key,
                user_with_tier,
                expected_epoch=epoch_before,
                fill_fence=fill_fence,
            )
        return user_with_tier

    async def auth_info(
        self, *, username: str | None = None, email: str | None = None, tenant_id: Any = None
    ) -> UserAuthInfo | None:
        """Tier-eager auth payload, cached, as a validated model.

        The model form for callers that consume ``UserAuthInfo`` fields
        directly (password/MFA/SSO verification, ``_resolve_user_auth_info``).
        Reads through ``auth_info_dict``, so there is exactly one cache/DB
        path no matter which shape the caller needs.
        """
        payload = await self.auth_info_dict(username=username, email=email, tenant_id=tenant_id)
        return UserAuthInfo.model_validate(payload) if payload else None

    async def active(
        self,
        *,
        id: int | None = None,
        username: str | None = None,
        email: str | None = None,
        tenant_id: Any = None,
        exclude_revoked_membership: bool = True,
    ) -> UserAuthInfo | None:
        """Non-deleted, active, tenant-scoped user (moved from ``UserService.get_active_user``).

        Wave 2 P2-6 (R1-70): Defaults ``exclude_revoked_membership=True`` so
        passkey, MFA completion, and other login doors enforce the same
        home-tenant revocation gate as ``auth_info_dict``.
        """
        user = await crud_users.get_user_with_tier_eager(
            db=self.db,
            id=id,
            username=username,
            email=email,
            require_active=True,
            tenant_id=tenant_id,
            exclude_revoked_membership=exclude_revoked_membership,
        )
        return UserAuthInfo.model_validate(user) if user else None

    async def member(
        self,
        *,
        id: int | None = None,
        username: str | None = None,
        email: str | None = None,
        tenant_id: Any = None,
        exclude_revoked_membership: bool = True,
    ) -> UserAuthInfo | None:
        """Non-deleted, tenant-scoped user without the active gate (moved from
        ``UserService.get_tenant_user``) — used by MFA/passkey/step-up doors and
        role bookkeeping.

        Defaults ``exclude_revoked_membership=True`` so auth doors (MFA completion,
        passkey login, step-up verification) enforce the same home-tenant revocation
        gate as ``active()`` and ``auth_info_dict()``. Bookkeeping callers that must
        inspect revoked home-tenant members can opt out explicitly.

        Note (P1-3): When resolved via the Multi-Org ``TenantMembership`` fallback,
        the returned ``UserAuthInfo.tenant_id`` holds the user's HOME ``User.tenant_id``
        (relied upon by ``_partition_member_ids``), not necessarily the ``tenant_id``
        workspace argument.
        """
        user = await crud_users.get_user_with_tier_eager(
            db=self.db,
            id=id,
            username=username,
            email=email,
            require_active=False,
            tenant_id=tenant_id,
            exclude_revoked_membership=exclude_revoked_membership,
        )
        if user is None and tenant_id is not None:
            # P0-B (26.1): Recognize Multi-Org workspace members whose home User.tenant_id
            # belongs to another tenant but who hold an active TenantMembership here.
            user = await crud_users.get_multi_org_member_with_tier_eager(
                db=self.db,
                id=id,
                username=username,
                email=email,
                require_active=False,
                tenant_id=tenant_id,
            )
        return UserAuthInfo.model_validate(user) if user else None

    async def by_id(self, user_id: Any) -> UserRead | None:
        """Cached lookup by ID (moved from ``UserService.get``)."""
        cached = await UserCacheInvalidator.get_cached_user(_user_cache_key(user_id))
        if cached:
            logger.debug("Cache hit for user", user_id=user_id)
            return UserRead.model_validate(cached)

        user = await crud_users.get(db=self.db, id=user_id, is_deleted=False)
        if user:
            await UserCacheInvalidator.cache_user(user)
            return UserRead.model_validate(user)
        return None

    async def by_username(self, username: str) -> UserRead:
        """Cached lookup by username, raises when missing (case-insensitive, P1-6 22.2)."""
        normalized = username.strip().lower()
        cached = await UserCacheInvalidator.get_cached_user(_user_username_cache_key(normalized))
        if cached:
            logger.debug("user_lookup_cache_hit", lookup="by_username", user_ref=subject_log_ref(normalized))
            return UserRead.model_validate(cached)

        res = await execute_scoped(
            select(User)
            .where(func.lower(User.username) == normalized, User.is_deleted.is_(False))
            .order_by(User.id.asc())
            .limit(1),
            db=self.db,
            model=User,
        )
        db_user = res.scalar_one_or_none()
        if db_user is None:
            raise ModelNotFoundError("User", username)

        await UserCacheInvalidator.cache_user(db_user)
        return UserRead.model_validate(db_user)

    async def by_email(self, email: str) -> UserRead:
        """Cached lookup by email, raises when missing (case-insensitive, P1-6 22.2)."""
        normalized = email.strip().lower()
        cached = await UserCacheInvalidator.get_cached_user(_user_email_cache_key(normalized))
        if cached:
            logger.debug("user_lookup_cache_hit", lookup="by_email", user_ref=subject_log_ref(normalized))
            return UserRead.model_validate(cached)

        res = await execute_scoped(
            select(User)
            .where(func.lower(User.email) == normalized, User.is_deleted.is_(False))
            .order_by(User.id.asc())
            .limit(1),
            db=self.db,
            model=User,
        )
        db_user = res.scalar_one_or_none()
        if db_user is None:
            raise ModelNotFoundError("User", email)

        await UserCacheInvalidator.cache_user(db_user)
        return UserRead.model_validate(db_user)

    async def profile(self, identifier: str, *, tenant_id: Any) -> UserRead:
        """Load by ID-or-username and enforce tenant isolation (moved from
        ``UserService.get_profile``) — cross-tenant reads raise
        ``ModelNotFoundError`` (404, not 403)."""
        try:
            user = await self.by_id(int(identifier))
        except (ValueError, TypeError):
            try:
                user = await self.by_username(identifier)
            except ModelNotFoundError:
                user = None
        if user is None:
            raise ModelNotFoundError("User", identifier)
        if tenant_id is not None and str(user.tenant_id) != str(tenant_id):
            raise ModelNotFoundError("User", identifier)
        return user


def get_user_directory(db: AsyncSession) -> UserDirectory:
    """Factory for the narrow user-read Interface (facade parity with ``get_user_service``)."""
    return UserDirectory(db)
