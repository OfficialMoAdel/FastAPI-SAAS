"""API Key service layer - business logic for API key management."""

import secrets
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.json_utils import json_dumps, json_loads
from src.app.core.logger import get_logger

logger = get_logger(__name__)
from src.app.core.cache.client import cache_client
from src.app.core.db.scoped import execute_scoped
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.modules._base.service import BaseService
from src.app.modules.api_keys.models import APIKey
from src.app.modules.api_keys.schemas import (
    APIKeyCreate,
    APIKeyRead,
    APIKeyResponse,
    APIKeyRotateResponse,
)
from src.app.modules.audit_logs import audit
from src.app.shared.exceptions import DuplicateError, ForbiddenError, ModelNotFoundError

MAX_GRACE_PERIOD_DAYS: int = 90
__all__ = ["APIKeyService", "MAX_GRACE_PERIOD_DAYS"]

# Cache configuration for API key validation.
# ADR-0023 (bead hfps): the cache-key FORMAT and the "is this cached payload
# still a grant?" rules now have ONE owner in core, because admission reads
# this cache before the auth deps do and the two must never disagree about
# which entry belongs to which key.
#
# `X as X` is the explicit re-export marker, not redundancy: these names used to
# be DEFINED here, and importers (and tests) still read them off this module.
# Written as a bare import, ruff's F401 would delete the binding as "unused"
# the first time it ran - which is exactly the kind of silent removal that
# turns a compatibility surface into a broken one.
from src.app.core.security.api_key_identity import (
    API_KEY_CACHE_PREFIX as API_KEY_CACHE_PREFIX,
)
from src.app.core.security.api_key_identity import (
    API_KEY_CACHE_TTL,
    ApiKeyIdentity,
    api_key_cache_key,
    read_cached_grant,
)


class APIKeyService(BaseService[APIKey, APIKeyRead]):
    """Service class for API key-related business logic."""

    KEY_PREFIX_LENGTH = 8
    KEY_LENGTH = 32  # 256 bits of entropy

    def __init__(self, db: AsyncSession):
        """Initialize APIKeyService with database session.

        Parameters
        ----------
        db : AsyncSession
            Database session
        """
        super().__init__(APIKey, db, select_schema=APIKeyRead)

    def _generate_key(self) -> tuple[str, str, str]:
        """Generate a new API key.

        Returns
        -------
            Tuple of (full_key, prefix, hashed_key)
        """
        # Generate a secure random key
        raw_key = secrets.token_urlsafe(self.KEY_LENGTH)
        prefix = raw_key[: self.KEY_PREFIX_LENGTH]

        # Hash the key for storage (I2: peppered HMAC via the token seam)
        from src.app.core.security.tokens import hash_token as _ht

        hashed = _ht(raw_key)

        return raw_key, prefix, hashed

    def _hash_key(self, key: str) -> str:
        """Hash an API key for comparison (I2: peppered HMAC via the token seam)."""
        from src.app.core.security.tokens import hash_token as _ht

        return _ht(key)

    async def _resolve_key_owner(
        self,
        target_user_id: int | None,
        *,
        caller_user_id: int,
        tenant_id: UUID,
    ) -> int:
        """The account a key is being minted for.

        Minting for yourself - the case every pre-aepv request took - returns the
        caller immediately and issues NO query. That is deliberate: key creation
        is not a hot path in the way admission is, but a capability that costs a
        users-table read on every ordinary self-service key is a capability
        people will work around, and `target_user_id == caller_user_id` would
        otherwise buy nothing the caller did not already have.

        A DIFFERENT target is a claim about another account, so it is verified:
        the row must exist, belong to the caller's tenant and not be
        soft-deleted. Absence - whether it is another tenant, a deleted row or a
        user id nobody ever had - raises `ModelNotFoundError`, so this endpoint
        never becomes an oracle for which user ids are real. An INACTIVE row is
        a different answer, because the row is visible to this tenant already:
        `ForbiddenError` says the account exists and cannot hold a credential,
        which is more actionable than a 404 and leaks nothing extra.

        The lookup reads `users.models.User` directly rather than importing
        `users.UserDirectory`: a model read is a data cell, which
        `scripts/checks/cross_module_seams.py` explicitly does not govern, while
        the behaviour layer would need a sanctioned seam to be added.
        """
        if target_user_id is None or target_user_id == caller_user_id:
            return caller_user_id

        from sqlalchemy import select

        from src.app.core.rbac.dependencies import get_user_permissions
        from src.app.modules.users.models import User

        result = await self.db.execute(
            select(User.id, User.is_active, User.is_superuser).where(
                User.id == target_user_id,
                User.tenant_id == tenant_id,
                User.is_deleted.is_(False),
            )
        )
        row = result.first()
        if row is None:
            raise ModelNotFoundError("User", target_user_id)
        if not row[1]:
            raise ForbiddenError(f"User {target_user_id} is not active and cannot hold an API key")

        target_is_superuser = bool(row[2]) if len(row) > 2 else False

        # P0.1: Privilege-escalation guard for cross-user key issuance.
        # Resolve the caller's own superuser status from the DB (authoritative,
        # tamper-proof even for direct service callers). Non-superusers cannot
        # mint a key for a superuser or for any user whose RBAC permissions
        # exceed their own.
        caller_result = await self.db.execute(
            select(User.is_superuser).where(
                User.id == caller_user_id,
                User.is_deleted.is_(False),
            )
        )
        caller_row = caller_result.first()
        caller_is_superuser = bool(caller_row[0]) if caller_row is not None else False

        if not caller_is_superuser:
            if target_is_superuser:
                raise ForbiddenError("Only a superuser may issue an API key for a superuser account.")
            caller_perms = await get_user_permissions(caller_user_id, tenant_id, self.db)
            target_perms = await get_user_permissions(target_user_id, tenant_id, self.db)
            if not target_perms.issubset(caller_perms):
                raise ForbiddenError(
                    "Cannot issue an API key for a user whose permissions exceed your own."
                )

        return int(row[0])

    async def create_api_key(
        self,
        api_key_data: APIKeyCreate,
        user_id: int,
        tenant_id: UUID,
    ) -> APIKeyResponse:
        """Create a new API key for a user.

        Parameters
        ----------
        api_key_data : APIKeyCreate
            API key creation data. `api_key_data.user_id` may name ANOTHER
            account in this tenant to issue the key on their behalf; it is
            resolved by `_resolve_key_owner` before anything is written.
        user_id : int
            ID of the user creating the key (the caller). This parameter is the
            CALLER and stays the caller: the target arrives on the schema.
        tenant_id : int
            ID of the tenant

        Returns
        -------
        APIKeyResponse
            Created API key with the actual key (only shown once)
        """
        # SECURITY FIX: Prevent duplicate API key names within the same tenant
        from sqlalchemy import select

        # P0.1: Wildcard "admin" scope requires superuser authority. Checked
        # lazily only when requested so default self-service keys pay 0 queries.
        requested_scopes = {s.lower() for s in (api_key_data.scopes or []) if isinstance(s, str)}
        if "admin" in requested_scopes:
            from src.app.modules.users.models import User

            caller_su_row = (
                await self.db.execute(
                    select(User.is_superuser).where(
                        User.id == user_id,
                        User.is_deleted.is_(False),
                    )
                )
            ).first()
            if not (caller_su_row is not None and bool(caller_su_row[0])):
                raise ForbiddenError("Only a superuser may issue an API key with the wildcard 'admin' scope.")

        # Resolved BEFORE the write so a bad target costs one read and no row.
        # Everything below this line is about the OWNER, not the caller.
        owner_user_id = await self._resolve_key_owner(
            api_key_data.user_id,
            caller_user_id=user_id,
            tenant_id=tenant_id,
        )

        stmt = select(APIKey).where(APIKey.name == api_key_data.name)
        existing_result = await execute_scoped(
            stmt,
            db=self.db,
            model=APIKey,
            scope=ExplicitTenant(tenant_id, reason="legacy-criterion:APIKey"),
        )
        if existing_result.scalar_one_or_none():
            raise DuplicateError("name", api_key_data.name)

        # Generate the key
        full_key, prefix, hashed_key = self._generate_key()

        # Prepare scopes as JSON string if provided
        scopes_json: str | None = None
        if api_key_data.scopes:
            scopes_result = json_dumps(api_key_data.scopes, as_str=True)
            scopes_json = scopes_result if isinstance(scopes_result, str) else scopes_result.decode("utf-8")

        # Create the API key record using SQLAlchemy model directly
        key_record = APIKey(
            name=api_key_data.name,
            key_prefix=prefix,
            hashed_key=hashed_key,
            user_id=owner_user_id,
            tenant_id=tenant_id,
            scopes=scopes_json,
            expires_at=api_key_data.expires_at,
            is_active=True,
        )
        self.db.add(key_record)
        try:
            # P1-11 + Wave 2 P2-15 (R2-29): Flush the API key row FIRST inside the
            # duplicate-name IntegrityError guard so an IntegrityError originating
            # from the transactional outbox row cannot be misclassified as 409
            # DuplicateError("name").
            await self.db.flush()
        except IntegrityError:
            # G-1: concurrent duplicate-name race — the SELECT pre-check
            # above passed on both sides. Same domain duplicate as the
            # pre-check (409 via the table) so the contract is identical
            # with or without the race.
            await self.db.rollback()
            raise DuplicateError("name", api_key_data.name) from None

        from src.app.core.events import EventPriority, enqueue_outbox_event

        await enqueue_outbox_event(
            self.db,
            event_name="api_key.created",
            payload={
                "key_id": key_record.id,
                "user_id": owner_user_id,
                "tenant_id": str(tenant_id),
                "key_name": key_record.name,
                "key_prefix": prefix,
                "scopes": list(api_key_data.scopes or []),
            },
            tenant_id=tenant_id,
            priority=EventPriority.NORMAL,
        )
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            orig_msg = str(getattr(exc, "orig", exc)).lower()
            if "uq_api_key_name_tenant" in orig_msg or (
                "api_keys.name" in orig_msg and "api_keys.tenant_id" in orig_msg
            ):
                raise DuplicateError("name", api_key_data.name) from None
            raise
        await self.db.refresh(key_record)

        # Snapshot scalar attributes before the best-effort warm-up: a SQLAlchemyError
        # during the warm-up SELECT triggers self.db.rollback(), which unconditionally
        # expires persistent ORM instances regardless of expire_on_commit=False and
        # would otherwise raise MissingGreenlet on subsequent attribute reads.
        key_id = key_record.id
        key_name = key_record.name
        key_prefix = key_record.key_prefix
        expires_at = key_record.expires_at
        valid_from = key_record.valid_from
        created_at = key_record.created_at
        expires_at_iso = expires_at.isoformat() if expires_at else None
        valid_from_iso = valid_from.isoformat() if valid_from else None

        # P0-B (15.2) + P1 (R0-23): Eagerly warm the newly created key into Redis so its
        # very first request resolves `ctx.api_key_identity` at the admission edge.
        # Best-effort only: the key is already committed and `full_key` is only returned
        # once, so a warm-up failure must NEVER turn creation into a 500 and lose the secret.
        if cache_client.client is not None:
            from redis.exceptions import RedisError
            from sqlalchemy.exc import SQLAlchemyError

            try:
                tier_id: int | None = None
                tier_name: str | None = None
                from src.app.modules.tiers.models import Tier
                from src.app.modules.users.models import User

                tier_result = await self.db.execute(
                    select(User.tier_id, Tier.name)
                    .outerjoin(Tier, User.tier_id == Tier.id)
                    .where(User.id == owner_user_id)
                )
                tier_row = tier_result.first()
                if tier_row is not None:
                    raw_tid, raw_tname = tier_row[0], tier_row[1]
                    tier_id = raw_tid if isinstance(raw_tid, int) else None
                    tier_name = raw_tname if isinstance(raw_tname, str) else None

                warm_payload = json_dumps(
                    {
                        "user_id": owner_user_id,
                        "tenant_id": str(tenant_id),
                        "scopes": list(api_key_data.scopes or []),
                        "key_id": key_id,
                        "expires_at": expires_at_iso,
                        "valid_from": valid_from_iso,
                        "is_active": True,
                        "tier_id": tier_id,
                        "tier_name": tier_name,
                        "cached_at": datetime.now(UTC).timestamp(),
                    },
                    as_str=True,
                )
                await cache_client.set(api_key_cache_key(hashed_key), str(warm_payload), ttl=API_KEY_CACHE_TTL)
            except SQLAlchemyError as warm_err:
                # Wave 2 P2-15 (R1-60): Roll back the failed read transaction so
                # self.db is not left in PendingRollbackError state for later use.
                try:
                    await self.db.rollback()
                except (SQLAlchemyError, OSError, RuntimeError):
                    pass
                logger.warning(
                    "api_key_cache_warmup_failed",
                    key_id=key_id,
                    error=str(warm_err),
                )
            except (
                RedisError,
                OSError,
                TimeoutError,
                RuntimeError,
                ValueError,
                TypeError,
            ) as warm_err:
                logger.warning(
                    "api_key_cache_warmup_failed",
                    key_id=key_id,
                    error=str(warm_err),
                )

        # Audit log the creation. The OWNER is the subject, because the row
        # belongs to them; `issued_for_user_id` is recorded alongside so an audit
        # reader can still tell "admin issued this" from "user issued this".
        await audit(
            action="api_key.created",
            entity_type="api_key",
            entity_id=key_id,
            tenant_id=tenant_id,
            user_id=owner_user_id,
            details={
                "key_name": key_name,
                "key_prefix": key_prefix,
                "expires_at": expires_at_iso,
                "scopes": api_key_data.scopes,
                "issued_for_user_id": owner_user_id,
                "actor_user_id": user_id,
            },
        )

        logger.info(
            f"API key created | user={owner_user_id} | tenant={tenant_id} | "
            f"key_id={key_id} | key_name={key_name}"
        )

        return APIKeyResponse(
            id=key_id,
            name=key_name,
            key=full_key,  # Only returned on creation!
            key_prefix=prefix,
            expires_at=expires_at,
            created_at=created_at,
        )

    async def list_api_keys(
        self,
        user_id: int,
        tenant_id: UUID,
        page: int = 1,
        items_per_page: int = 10,
    ) -> dict[str, Any]:
        """List API keys for a user.

        Parameters
        ----------
        user_id : int
            ID of the user
        tenant_id : int
            ID of the tenant
        page : int
            Page number
        items_per_page : int
            Items per page

        Returns
        -------
        dict
            Paginated list of API keys (without actual keys)
        """
        return await self.get_page_with_total(
            user_id=user_id,
            tenant_id=tenant_id,
            offset=(page - 1) * items_per_page,
            limit=items_per_page,
            schema_to_select=APIKeyRead,  # type: ignore[arg-type]
        )

    async def revoke_api_key(
        self,
        key_id: int,
        user_id: int,
        tenant_id: UUID,
        *,
        actor_user_id: int | None = None,
    ) -> dict[str, str]:
        """Revoke an API key.

        Parameters
        ----------
        key_id : int
            ID of the API key to revoke
        user_id : int
            ID of the user making the request
        tenant_id : int
            ID of the tenant

        Returns
        -------
        dict[str, str]
            Success message

        Raises
        ------
        ModelNotFoundError
            If key not found
        ForbiddenError
            If user doesn't own the key
        """
        from sqlalchemy import select

        # T7 FIX: fetch inside the tenant/user scope so a foreign key id is
        # indistinguishable from a missing one. The previous unscoped lookup +
        # post-hoc ownership check returned 403 for existing foreign keys,
        # giving callers an existence oracle over other tenants' key ids.
        key_stmt = select(APIKey).where(
            APIKey.id == key_id,
            APIKey.user_id == user_id,
        )
        key_result = await execute_scoped(
            key_stmt,
            db=self.db,
            model=APIKey,
            scope=ExplicitTenant(tenant_id, reason="legacy-criterion:APIKey"),
        )
        key = key_result.scalar_one_or_none()

        if key is None:
            raise ModelNotFoundError("APIKey", key_id)

        api_key_hashed = key.hashed_key
        api_key_name = key.name
        api_key_prefix = key.key_prefix
        api_key_is_active = key.is_active

        # S-01 FIX (3/3): evict the cache AFTER the revoke commits, not before.
        # Two reasons:
        #   * a failed update must not clear the cache of a key that is still
        #     live (the old order left a revoked-in-cache / active-in-DB split);
        #   * a concurrent validate between the delete and the commit could
        #     re-populate the entry from the still-active row, re-arming the
        #     exact window this finding is about.
        # P0-C (42.1) / P1-11: Stage api_key.deleted webhook event once per key in
        # the same transaction right before crud.update() commits both atomically.
        from src.app.core.events import EventPriority, enqueue_outbox_event

        if api_key_is_active:
            await enqueue_outbox_event(
                self.db,
                event_name="api_key.deleted",
                payload={
                    "key_id": key_id,
                    "user_id": user_id,
                    "tenant_id": str(tenant_id),
                    "key_name": api_key_name,
                    "key_prefix": api_key_prefix,
                },
                tenant_id=tenant_id,
                priority=EventPriority.NORMAL,
                idempotency_key=f"api_key.deleted:{key_id}",
            )
        await self.crud.update(
            db=self.db,
            id=key_id,
            object={"is_active": False},
        )

        # The adapter is None-safe: noop when Redis is down.
        #
        # A TOMBSTONE, not a delete. Deleting the key looks correct but is not:
        # the cached payload IS the authentication grant, and nothing else in
        # the write path carries revocation state, so a plain delete leaves the
        # read-side `is_active is False` guard with nothing to match and the
        # revoked key authenticating until its TTL expires. The tombstone gives
        # that guard something to reject on.
        if api_key_hashed:
            from src.app.core.security.api_key_identity import api_key_revocation_tombstone_payload

            tombstone = api_key_revocation_tombstone_payload()
            await cache_client.set(self._get_cache_key(api_key_hashed), tombstone, ttl=API_KEY_CACHE_TTL)

        resolved_actor_id = actor_user_id if actor_user_id is not None else user_id
        # Audit log the revocation (P1-11: top-level user_id records the actor; owner kept in details)
        await audit(
            action="api_key.revoked",
            entity_type="api_key",
            entity_id=key_id,
            tenant_id=tenant_id,
            user_id=resolved_actor_id,
            details={
                "key_name": api_key_name,
                "key_prefix": api_key_prefix,
                "was_active": api_key_is_active,
                "owner_user_id": user_id,
                "actor_user_id": resolved_actor_id,
            },
        )

        logger.info(
            f"API key revoked | user={user_id} | tenant={tenant_id} | key_id={key_id} | key_name={api_key_name}"
        )

        return {"message": "API key revoked successfully"}

    def _get_cache_key(self, api_key_hash: str) -> str:
        """Get Redis cache key for an API key hash.

        Uses full hash to prevent any theoretical collision risk.
        """
        # S7 FIX: Use full hash instead of truncating to 16 chars
        return api_key_cache_key(api_key_hash)

    async def _get_cached_tenant_active(self, tenant_id: Any) -> bool | None:
        """Probe the shared L2 tenant cache for liveness (T8).

        Returns True when the cached tenant is active, False when it is
        suspended/deleted, and None when no cache entry exists (or probing
        fails) so the caller falls back to the authoritative DB check.

        K-R1-03 PERF (not correctness — a miss is always safe, only slow):
        the request path writes ONE tenant L2 key, ``tenant:slug:{slug}``
        (the startup warmer and the middleware resolver's L3 fill both go
        through ``tenancy.resolver.slug_cache_key``), while the
        id-keyed ``tenant:{id}`` entry is written only by
        ``TenantService._cache_tenant``. Probing the id key alone therefore
        missed on every request for a tenant the tenants service had never
        touched, paying a full DB validation (measured 0/20000 hits). So the
        probe now reads the writer's key first, from the current tenant
        context, and falls back to the id key.

        The slug entry is only trusted when its ``id`` matches the tenant
        the API key is bound to — a slug rename can leave an entry under the
        old slug. On any mismatch the probe returns None, i.e. the
        fail-safe DB path.
        """
        if not tenant_id:
            return None
        try:
            from src.app.core.tenancy.cache import get_tenant_cache_key
            from src.app.core.tenancy.context import NO_TENANT, get_current_tenant
            from src.app.core.tenancy.resolver import slug_cache_key

            ctx = get_current_tenant()
            # Probe the writer's key first. The context's slug belongs to
            # the request already; the id check below binds it to the key.
            keys: list[str] = []
            if ctx is not None and ctx is not NO_TENANT and ctx.tenant_slug:
                keys.append(slug_cache_key(ctx.tenant_slug))
            id_key = get_tenant_cache_key(tenant_id)
            if id_key not in keys:
                keys.append(id_key)

            probes = await cache_client.get_json_many(keys)
            for probe_key, data in zip(keys, probes, strict=True):
                if not isinstance(data, dict) or "is_active" not in data:
                    continue
                cached_id = data.get("id")
                if cached_id is not None and str(cached_id) != str(tenant_id):
                    # Stale entry from a slug rename — not this tenant.
                    logger.debug(
                        "tenant_liveness_probe_key_mismatch",
                        cache_key=probe_key,
                        cached_tenant_id=str(cached_id),
                    )
                    continue
                is_active = bool(data["is_active"])
                logger.info(
                    f"API key tenant liveness probe {'HIT' if is_active else 'MISS(inactive)'} | "
                    f"tenant_id={tenant_id} | key={probe_key}"
                )
                return is_active

            logger.info(f"API key tenant liveness probe MISS | tenant_id={tenant_id} | keys={','.join(keys)}")
            return None
        except Exception as e:  # noqa: BLE001 - probe must never break validation
            logger.debug("tenant_liveness_probe_failed", error=str(e))
            return None

    async def validate_api_key(
        self,
        api_key: str,
        *,
        identity: ApiKeyIdentity | None = None,
    ) -> dict[str, Any] | None:
        """Validate an API key and return the associated user info.

        Security: Verifies tenant is active to prevent suspended tenant access.
        Performance: Uses Redis caching with 5-minute TTL to reduce DB load.

        Parameters
        ----------
        api_key : str
            The API key to validate
        identity : ApiKeyIdentity | None
            ADR-0023 (bead hfps): a grant admission ALREADY resolved from this
            same cache, one call earlier in the request. When it is present the
            cache probe below is skipped — the entry was read a moment ago, so
            probing again would be the second read of the same line item. The
            tenant-liveness probe, the "not yet valid" refusal and the
            authoritative database fallback are all still performed: skipping
            the probe skips a GET, not a check.

        Returns
        -------
        dict | None
            User info if valid, None otherwise
        """
        if identity is not None:
            # The resolution admission performed. `read_cached_grant` has
            # already applied the revoked/expired/not-yet-valid rules to get
            # here, so this is the same state the loop below would have found —
            # only the GET is elided.
            tenant_state = await self._get_cached_tenant_active(identity.tenant_id)
            if tenant_state is False:
                return None
            if tenant_state is not None:
                return identity.as_key_info()
            # The tenant entry was invalidated, so distrust the key cache and
            # take the authoritative DB path below. `api_key` is still needed
            # there to recompute the digests.

        # I2 bridge: the stored digest changed from bare SHA-256 to peppered
        # HMAC, so keys created before that change are invisible to a
        # single-digest lookup — the row never matches and the key silently
        # stops authenticating. Try both digests, re-hash a legacy row so
        # it migrates forward on first use, and cache under BOTH keys so
        # the next lookup hits the cache whichever digest ran.
        from src.app.core.security.tokens import token_digest_candidates

        current_digest, legacy_digest = token_digest_candidates(api_key)
        cache_key = self._get_cache_key(current_digest)
        legacy_cache_key = self._get_cache_key(legacy_digest)

        # Check cache first (O(1) lookup; adapter is None-safe).
        #
        # Skipped entirely when an identity was supplied: that entry was read
        # moments ago and its grant rules already applied. Re-reading it would
        # be a second GET of a line item already in hand, and the one case that
        # reaches here (the tenant cache entry was invalidated) is precisely a
        # reason to distrust that entry, not to fetch it again.
        if identity is None:
            for candidate_cache_key in (cache_key, legacy_cache_key):
                cached = await cache_client.get(candidate_cache_key)
                if cached is None:
                    continue
                grant = read_cached_grant(json_loads(cached))
                # The three rules below used to be inline here. They now live in
                # `read_cached_grant` (ADR-0023) so that admission, which reads
                # the same cache BEFORE this function runs, cannot drift into a
                # different answer about the same entry. A refusal carries no
                # identity by construction, so this is the single branch that
                # decides "not a grant".
                identity_hit = grant.identity
                if identity_hit is None:
                    # `revoked` and `expired` mean the entry is STALE — drop it,
                    # so the next request is answered from the database.
                    # `not_yet_valid` means the entry is not wrong, it is EARLY:
                    # refuse, keep it.
                    if grant.refusal != "not_yet_valid":
                        await cache_client.delete(candidate_cache_key)
                    return None
                # T8 FIX: cached key entries previously outlived tenant/key
                # suspension because nothing evicted them. Probe the shared L2
                # tenant cache: False => suspended (reject); missing => the
                # tenant entry was invalidated, so distrust the key cache and
                # take the authoritative DB path below.
                tenant_state = await self._get_cached_tenant_active(identity_hit.tenant_id)
                if tenant_state is False:
                    return None
                if tenant_state is None:
                    break  # fall through to DB validation
                return identity_hit.as_key_info()

        # Cache miss - query database under BOTH digests
        result = await self._validate_from_db(current_digest, legacy_digest)
        if result is None:
            return None

        write_cache_key = cache_key
        if result.pop("_legacy_digest", False):
            # P0-B (32.1) / P0-4: Commit the legacy SHA-256 -> HMAC digest migration
            # BEFORE writing to `api_key:{current_digest}` using an isolated short-lived
            # DB session so we never commit or poison the caller's shared request session.
            # If the upgrade fails, roll back the isolated session and cache only under
            # `legacy_cache_key` so revocation still tombstones it.
            upgraded = await self._upgrade_legacy_digest_isolated(
                key_id=result["key_id"],
                tenant_id=result.get("tenant_id"),
                current_digest=current_digest,
            )
            if not upgraded:
                write_cache_key = legacy_cache_key
                # P2-6: Isolated upgrade failed and its session is already closed
                # (no row-lock contention remains); fall back to best-effort
                # last_used_at tracking on self.db so usage tracking never stalls.
                await self._touch_last_used_best_effort(
                    key_id=result["key_id"],
                    tenant_id=result.get("tenant_id"),
                )

        # Cache the result (adapter noops when Redis is down).
        #
        # S-01 FIX (1/2): only the PRIMARY cache key is written now.
        # Both were written before, under the same payload, and the read loop
        # above checks `cache_key` FIRST — so the legacy entry was never needed
        # to serve a hit; it was an orphan. Worse, it is unreclaimable: the row
        # is migrated to the HMAC digest on first use, so a later revoke can
        # only compute the cache key from the stored HMAC and could never
        # delete the SHA-256 entry, which then authenticated for the full TTL.
        #
        # The legacy DB lookup is untouched — `_validate_from_db` still tries
        # both digests, so pre-I2 rows still resolve and migrate forward.
        cache_data = {
            "user_id": result["user_id"],
            "tenant_id": result["tenant_id"],
            "scopes": result["scopes"],
            "key_id": result["key_id"],
            "expires_at": result["expires_at"].isoformat() if result["expires_at"] else None,
            # BUG FIX: Cache valid_from so it can be enforced on cache hits too.
            "valid_from": result["valid_from"].isoformat() if result.get("valid_from") else None,
            # S-01 FIX (2/2): record that this grant is for an ACTIVE key.
            # `_validate_from_db` filters `APIKey.is_active.is_(True)`, so an
            # entry is only ever written for a live key; stating it lets the hit
            # path above detect a revoke that raced the write.
            "is_active": True,
            # ADR-0023: the owner's TIER rides along. Admission needs it to
            # choose the owner's own budget, and it costs nothing here because
            # the database read below already joined the user for it.
            "tier_id": result.get("tier_id"),
            "tier_name": result.get("tier_name"),
            "cached_at": datetime.now(UTC).timestamp(),
        }
        payload = json_dumps(cache_data, as_str=True)
        await cache_client.set(write_cache_key, payload, ttl=API_KEY_CACHE_TTL)

        return {
            "user_id": result["user_id"],
            "tenant_id": result["tenant_id"],
            "scopes": result["scopes"],
            "key_id": result["key_id"],
        }

    async def _apply_legacy_digest_update(
        self,
        upgrade_db: AsyncSession,
        *,
        key_id: int,
        tenant_id: UUID | str | None,
        current_digest: str,
    ) -> bool:
        """Execute and commit the legacy digest update on an isolated session with rollback on failure."""
        from src.app.core.db.rls import rls_context

        update_payload = {"hashed_key": current_digest, "last_used_at": datetime.now(UTC)}
        try:
            if tenant_id is not None:
                async with rls_context(upgrade_db, str(tenant_id)):
                    await self.crud.update(
                        db=upgrade_db,
                        id=key_id,
                        object=update_payload,
                        commit=True,
                    )
            else:
                await self.crud.update(
                    db=upgrade_db,
                    id=key_id,
                    object=update_payload,
                    commit=True,
                )
            return True
        except (SQLAlchemyError, OSError, RuntimeError) as exc:
            try:
                await upgrade_db.rollback()
            except (SQLAlchemyError, OSError, RuntimeError):
                pass
            logger.warning("legacy_api_key_digest_upgrade_failed", key_id=key_id, error=str(exc))
            return False

    async def _upgrade_legacy_digest_isolated(
        self,
        *,
        key_id: int,
        tenant_id: UUID | str | None,
        current_digest: str,
    ) -> bool:
        """Persist a legacy SHA-256 -> HMAC digest upgrade in an isolated DB session (P0-4 + Wave 2 P2-15)."""
        from sqlalchemy.ext.asyncio import AsyncEngine

        from src.app.core.db.database import get_db_context

        try:
            custom_factory = getattr(self, "_isolated_session_factory", None)
            if callable(custom_factory):
                async with custom_factory() as upgrade_db:
                    return await self._apply_legacy_digest_update(
                        upgrade_db,
                        key_id=key_id,
                        tenant_id=tenant_id,
                        current_digest=current_digest,
                    )
            if isinstance(self.db, AsyncSession):
                bind = self.db.bind
                engine = bind if isinstance(bind, AsyncEngine) else getattr(bind, "engine", None)
                if isinstance(engine, AsyncEngine):
                    async with AsyncSession(bind=engine, expire_on_commit=False) as upgrade_db:
                        return await self._apply_legacy_digest_update(
                            upgrade_db,
                            key_id=key_id,
                            tenant_id=tenant_id,
                            current_digest=current_digest,
                        )
            async with get_db_context() as upgrade_db:
                return await self._apply_legacy_digest_update(
                    upgrade_db,
                    key_id=key_id,
                    tenant_id=tenant_id,
                    current_digest=current_digest,
                )
        except (SQLAlchemyError, OSError, RuntimeError) as exc:
            logger.warning("legacy_api_key_digest_upgrade_failed", key_id=key_id, error=str(exc))
            return False

    async def _validate_from_db(self, current_digest: str, legacy_digest: str | None = None) -> dict[str, Any] | None:
        """Validate API key from database.

        I2 bridge: accepts the legacy digest too, so keys stored under the
        pre-pepper bare SHA-256 still resolve. A legacy match sets the
        ``_legacy_digest`` flag so the caller re-hashes the row forward.

        Parameters
        ----------
        current_digest: Peppered HMAC digest (the write format).
        legacy_digest: Pre-I2 bare SHA-256 digest, tried only when the
            current digest has no row.

        Returns
        -------
        dict | None
            Key info if valid, None otherwise. Carries an internal
            ``_legacy_digest`` marker for the caller's re-hash step.
        """
        from sqlalchemy import select
        from sqlalchemy.orm import joinedload

        from src.app.modules.api_keys.models import APIKey
        from src.app.modules.tenants.models import Tenant
        from src.app.modules.users.models import User

        # JOIN with tenant to check tenant.is_active
        #
        # ADR-0023: the owner's TIER comes along on the SAME round trip. It is
        # a LEFT OUTER JOIN chain (key -> user -> tier) because `tier_id` is
        # nullable and an owner with no tier must still authenticate; `outerjoin`
        # is therefore mandatory, not an optimisation. The loader option is
        # equally mandatory: `User.tier` and `APIKey.user` are both
        # `lazy="noload"`, so without it these reads would silently return
        # `None` on a real session and the tier would look absent forever.
        digests = (current_digest,) if legacy_digest is None else (current_digest, legacy_digest)
        stmt = (
            select(APIKey)
            .join(Tenant, APIKey.tenant_id == Tenant.id)
            .options(joinedload(APIKey.user).joinedload(User.tier))
            .where(
                APIKey.hashed_key.in_(digests),
                APIKey.is_active.is_(True),
                Tenant.is_active.is_(True),  # Prevent suspended tenant access
            )
        )

        result = await self.db.execute(stmt)
        key = result.scalar_one_or_none()

        if not key:
            return None

        is_legacy = bool(key.hashed_key == legacy_digest and legacy_digest is not None)

        # Check valid_from (grace period rotation support)
        # Key is not valid before this timestamp
        if key.valid_from and key.valid_from > datetime.now(UTC):
            return None

        # Check expiration
        if key.expires_at and key.expires_at < datetime.now(UTC):
            return None

        # Update last_used_at without committing — let the request lifecycle handle commit.
        # SECURITY FIX (C4): Previously committed here on the shared request-scoped session,
        # which could flush unrelated pending changes from other parts of the request.
        # P0-1 (R2-60): Skip writing last_used_at on self.db for legacy digests so the
        # request transaction holds NO row-level lock on api_keys before
        # _upgrade_legacy_digest_isolated opens a second connection to UPDATE the same
        # row (avoiding a PostgreSQL self-deadlock). Both hashed_key and last_used_at
        # are updated atomically inside the isolated session instead.
        if not is_legacy:
            await self._touch_last_used_best_effort(key_id=key.id, tenant_id=key.tenant_id)

        return {
            "user_id": key.user_id,
            "tenant_id": key.tenant_id,
            "scopes": json_loads(key.scopes) if key.scopes else [],
            "key_id": key.id,
            "expires_at": key.expires_at,
            # Include valid_from so cache can enforce it on hits
            "valid_from": key.valid_from if hasattr(key, "valid_from") else None,
            # ADR-0023: the owner's tier, so admission can meter this key
            # against its owner's budget instead of the per-source-IP default.
            # Absent for an owner with no tier — which is a real, valid state,
            # and admission treats it as "no identity yet" by design.
            "tier_id": key.user.tier_id if key.user is not None else None,
            "tier_name": key.user.tier.name if key.user is not None and key.user.tier is not None else None,
            # I2 bridge: tells the caller to re-hash this row forward.
            "_legacy_digest": is_legacy,
        }

    async def _touch_last_used_best_effort(self, *, key_id: int, tenant_id: UUID | str | None = None) -> None:
        """Best-effort update of ``last_used_at`` without committing; never breaks API key auth."""
        from src.app.core.tenancy.context import TenantContextError

        now_ts = datetime.now(UTC)
        try:
            try:
                await self.crud.update(
                    db=self.db,
                    id=key_id,
                    object={"last_used_at": now_ts},
                    commit=False,
                )
            except TenantContextError:
                if tenant_id is None:
                    raise
                from sqlalchemy import update as sa_update

                from src.app.core.db.rls import rls_context

                async with rls_context(self.db, str(tenant_id)):
                    result = await execute_scoped(
                        sa_update(APIKey).where(APIKey.id == key_id).values(last_used_at=now_ts),
                        db=self.db,
                        model=APIKey,
                        scope=ExplicitTenant(
                            tenant_id=tenant_id,
                            reason="api_keys:touch_last_used",
                        ),
                    )
                    rowcount = getattr(result, "rowcount", None)
                    if isinstance(rowcount, int) and rowcount == 0:
                        logger.warning("api_key_last_used_update_no_rows", key_id=key_id)
        except Exception as e:
            # Best-effort usage tracking must never break API key auth.
            logger.warning("failed_to_update_api_key_last_used", key_id=key_id, error=str(e))

    async def rotate_api_key(
        self,
        key_id: int,
        user_id: int,
        tenant_id: UUID,
        grace_period_days: int = 7,
    ) -> APIKeyRotateResponse:
        """Rotate an API key with grace period for zero-downtime rotation.

        Flow:
        1. The NEW key is created and is valid IMMEDIATELY (``valid_from=None``)
        2. The OLD key's ``expires_at`` is moved to the end of the overlap
           window: ``min(now + grace_period_days, the old key's own expiry)``
        3. Both keys work during that window (seamless transition)

        The grace window belongs to the OLD key. An earlier revision set
        ``valid_from = now + grace_period`` on the NEW key instead, which made
        the replacement unusable during the very window it was meant to cover
        and never expired the OLD key, leaving it valid indefinitely.

        Parameters
        ----------
        key_id : int
            ID of the API key to rotate
        user_id : int
            ID of the user making the request
        tenant_id : int
            ID of the tenant
        grace_period_days : int
            Overlap window in days (default: 7), clamped to
            ``MAX_GRACE_PERIOD_DAYS``.

        Returns
        -------
        APIKeyRotateResponse
            New API key (only shown once) plus the overlap window that was
            actually applied.

        Raises
        ------
        ModelNotFoundError
            If key not found
        ForbiddenError
            If user doesn't own the key
        """
        from datetime import timedelta

        from sqlalchemy import select

        # Get the existing key
        # Scope lookup to tenant and user to eliminate existence oracle (K-R1-01)
        old_key_stmt = select(APIKey).where(
            APIKey.id == key_id,
            APIKey.user_id == user_id,
        )
        old_key_result = await execute_scoped(
            old_key_stmt,
            db=self.db,
            model=APIKey,
            scope=ExplicitTenant(tenant_id, reason="legacy-criterion:APIKey"),
        )
        old_key = old_key_result.scalar_one_or_none()

        if old_key is None:
            raise ModelNotFoundError("APIKey", key_id)

        # Item 8: the scoped lookup above (tenant + user filter) already
        # 404s cross-tenant/cross-user keys — the old explicit ownership
        # check was unreachable dead code (K-R1-01 oracle removal made it
        # so). Ownership of the found row holds by construction.
        if not old_key.is_active:
            raise ForbiddenError("Cannot rotate a revoked key")

        now = datetime.now(UTC)
        if old_key.expires_at is not None and isinstance(old_key.expires_at, datetime):
            old_expires_at = old_key.expires_at
            if old_expires_at.tzinfo is None:
                old_expires_at = old_expires_at.replace(tzinfo=UTC)
            if old_expires_at <= now:
                raise ForbiddenError("Cannot rotate an expired key")

        api_key = old_key
        api_key_name = api_key.name
        api_key_scopes = api_key.scopes
        api_key_expires_at = api_key.expires_at
        api_key_id = api_key.id
        api_key_prefix = api_key.key_prefix

        # BUG FIX: The old logic set valid_from=now+grace on the NEW key, making it unusable
        # during the grace period and never expired the OLD key, leaving it valid indefinitely.
        # Correct behaviour:
        #   - New key: valid immediately (valid_from=None)
        #   - Old key: expires_at = min(now + grace_period, original_expires_at)  (auto-expires after grace window)
        capped_grace_days = min(max(0, grace_period_days), MAX_GRACE_PERIOD_DAYS)
        grace_expires_at = now + timedelta(days=capped_grace_days)
        if api_key_expires_at and isinstance(api_key_expires_at, datetime):
            comparable_expires_at = (
                api_key_expires_at.replace(tzinfo=UTC) if api_key_expires_at.tzinfo is None else api_key_expires_at
            )
            if comparable_expires_at < grace_expires_at:
                grace_expires_at = api_key_expires_at

        # Generate the new key
        full_key, prefix, hashed_key = self._generate_key()

        # Create new key record — valid immediately (no valid_from restriction)
        import re

        # P1-A (32.2): Strip any prior rotation suffix and append a short UTC date
        # + random hex suffix so repeated rotations never collide on
        # ``uq_api_key_name_tenant`` while staying within the 100-char column cap.
        base_name = re.sub(r" \(Rotated.*\)$", "", api_key_name)
        rotation_suffix = f"{now.strftime('%Y%m%d')}-{secrets.token_hex(3)}"
        new_name = f"{base_name[:72]} (Rotated {rotation_suffix})"

        # K-R1-02 / P3-6: Guard against rare same-day random suffix collisions on
        # ``uq_api_key_name_tenant``. Pre-check mirrors ``create_api_key``'s
        # pre-check so the caller receives a clean 409 instead of a 500.
        name_taken = await execute_scoped(
            select(APIKey).where(APIKey.name == new_name),
            db=self.db,
            model=APIKey,
            scope=ExplicitTenant(tenant_id, reason="legacy-criterion:APIKey"),
        )
        if name_taken.scalar_one_or_none() is not None:
            logger.warning(
                f"API key rotation name collision | user={user_id} | tenant={tenant_id} | "
                f"old_key_id={api_key_id} | new_name={new_name}"
            )
            raise DuplicateError("name", new_name)
        new_key_record = APIKey(
            name=new_name,
            key_prefix=prefix,
            hashed_key=hashed_key,
            user_id=user_id,
            tenant_id=tenant_id,
            scopes=api_key_scopes,  # Copy scopes as JSON string
            expires_at=api_key_expires_at,  # Copy original expiration
            is_active=True,
            valid_from=None,  # Active immediately
        )
        self.db.add(new_key_record)

        # Mark old key to expire after the grace period (atomic update in same transaction)
        await self.crud.update(
            db=self.db,
            id=api_key_id,
            object={"expires_at": grace_expires_at},
            commit=False,
        )

        try:
            await self.db.commit()
        except IntegrityError:
            # Same domain duplicate as the pre-check above, reached via the
            # concurrent-insert race (the SELECT passed on both sides) —
            # identical contract with or without the race, exactly as in
            # ``create_api_key``.
            await self.db.rollback()
            logger.warning(
                f"API key rotation integrity error (name race) | user={user_id} | "
                f"tenant={tenant_id} | old_key_id={api_key_id} | new_name={new_name}"
            )
            raise DuplicateError("name", new_name) from None
        await self.db.refresh(new_key_record)

        old_key_hashed = api_key.hashed_key
        if old_key_hashed:
            await cache_client.delete(self._get_cache_key(old_key_hashed))

        # Audit log the rotation
        await audit(
            action="api_key.rotated",
            entity_type="api_key",
            entity_id=new_key_record.id,
            tenant_id=tenant_id,
            user_id=user_id,
            details={
                "old_key_id": api_key_id,
                "old_key_name": api_key_name,
                "old_key_prefix": api_key_prefix,
                "new_key_id": new_key_record.id,
                "new_key_name": new_key_record.name,
                "new_key_prefix": new_key_record.key_prefix,
                "grace_period_days": capped_grace_days,
                "old_key_expires_at": grace_expires_at.isoformat(),
            },
        )

        logger.info(
            f"API key rotated | user={user_id} | tenant={tenant_id} | "
            f"old_key_id={api_key_id} | new_key_id={new_key_record.id} | "
            f"grace_period={capped_grace_days}d | old_key_expires_at={grace_expires_at.isoformat()}"
        )

        return APIKeyRotateResponse(
            id=new_key_record.id,
            name=new_key_record.name,
            key=full_key,  # Only returned on creation!
            key_prefix=prefix,
            expires_at=new_key_record.expires_at,
            created_at=new_key_record.created_at,
            # The new key is valid immediately; the grace window applies to
            # the OLD key's expiry, so this is the new key's own value (None).
            valid_from=new_key_record.valid_from,
            # The window that was APPLIED, not the one that was requested:
            # a request above MAX_GRACE_PERIOD_DAYS is clamped.
            grace_period_days=capped_grace_days,
        )


def get_api_key_service(db: AsyncSession) -> APIKeyService:
    """Dependency injection factory for APIKeyService.

    Parameters
    ----------
    db : AsyncSession
        Database session from async_get_db

    Returns
    -------
    APIKeyService
        Service instance with database session
    """
    return APIKeyService(db)
