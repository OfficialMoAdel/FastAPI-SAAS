"""Authentication database operations and CRUD classes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from fastcrud import FastCRUD
from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.db.scoped import execute_scoped
from src.app.core.db.tenant_crud import TenantAwareCRUD
from src.app.core.pagination import validate_offset_limit
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.core.utils.ip_utils import sanitize_ip_for_db
from src.app.modules.auth.models import (
    MagicLink,
    MFAMethod,
    PasskeyCredential,
    SSOSettings,
    UserSSOConnection,
)
from src.app.modules.auth.schemas import (
    PasskeyCredentialCreate,
    PasskeyCredentialRead,
    PasskeyCredentialUpdate,
    SSOSettingsCreateInternal,
    SSOSettingsDelete,
    SSOSettingsRead,
    SSOSettingsUpdateInternal,
    UserSSOConnectionCreate,
    UserSSOConnectionRead,
    UserSSOConnectionUpdate,
)

# ============================================================================
# SSO Settings CRUD
# ============================================================================


class CRUDSSOSettings(
    FastCRUD[
        SSOSettings,
        SSOSettingsCreateInternal,
        SSOSettingsUpdateInternal,
        SSOSettingsUpdateInternal,
        SSOSettingsDelete,
        SSOSettingsRead,
    ]
):
    pass


crud_sso_settings = CRUDSSOSettings(SSOSettings)


# ============================================================================
# User SSO Connection CRUD
# ============================================================================


class CRUDUserSSOConnection(
    TenantAwareCRUD[
        UserSSOConnection,
        UserSSOConnectionCreate,
        UserSSOConnectionUpdate,
        UserSSOConnectionUpdate,
        UserSSOConnectionUpdate,
        UserSSOConnectionRead,
    ]
):
    async def get_by_criteria(
        self,
        db: AsyncSession,
        *,
        id: int | None = None,
        user_id: int | None = None,
        provider: str | None = None,
        provider_user_id: str | None = None,
        tenant_id: UUID | None = None,
    ) -> UserSSOConnection | None:
        """Get SSO connection by various criteria."""
        scope = ExplicitTenant(tenant_id, reason="auth:sso_get_by_criteria") if tenant_id is not None else None
        query = select(UserSSOConnection)
        if id is not None:
            query = query.where(UserSSOConnection.id == id)
        if user_id is not None:
            query = query.where(UserSSOConnection.user_id == user_id)
        if provider is not None:
            query = query.where(UserSSOConnection.provider == provider)
        if provider_user_id is not None:
            query = query.where(UserSSOConnection.provider_user_id == provider_user_id)

        result = await execute_scoped(query, db=db, model=UserSSOConnection, scope=scope)
        return result.scalar_one_or_none()
    async def get_by_provider_user_id(
        self,
        db: AsyncSession,
        provider: str,
        provider_user_id: str,
        tenant_id: UUID | None = None,
    ) -> UserSSOConnection | None:
        """Global lookup for SSO login by unique provider ID."""
        stmt = select(UserSSOConnection).where(
            UserSSOConnection.provider == provider,
            UserSSOConnection.provider_user_id == provider_user_id,
        )
        if tenant_id is not None:
            result = await execute_scoped(
                stmt,
                db=db,
                model=UserSSOConnection,
                scope=ExplicitTenant(tenant_id=tenant_id, reason="legacy-criterion:UserSSOConnection"),
            )
        else:
            result = await db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_provider_email(
        self,
        db: AsyncSession,
        provider: str,
        provider_email: str,
        tenant_id: UUID | None = None,
    ) -> UserSSOConnection | None:
        """Look up a connection by its provider-side email, case-insensitively.

        Used to migrate Microsoft connections created before the identity
        claim moved from Graph ``id`` to OIDC ``sub``: the row still carries
        the old id, but the same provider email. Ambiguity (more than one
        match) returns ``None`` — two rows sharing an address cannot be
        safely collapsed onto one subject, so the caller keeps the normal
        collision path.
        """
        stmt = select(UserSSOConnection).where(
            UserSSOConnection.provider == provider,
            func.lower(UserSSOConnection.provider_email) == provider_email.lower(),
        )
        if tenant_id is not None:
            result = await execute_scoped(
                stmt,
                db=db,
                model=UserSSOConnection,
                scope=ExplicitTenant(tenant_id=tenant_id, reason="legacy-criterion:UserSSOConnection"),
            )
        else:
            result = await db.execute(stmt)
        matches = list(result.scalars().all())
        return matches[0] if len(matches) == 1 else None

    async def exists_for_user(
        self,
        db: AsyncSession,
        user_id: int,
        provider: str,
        tenant_id: UUID | None = None,
    ) -> bool:
        """Check if SSO connection exists for user and provider."""
        query = (
            select(func.count(UserSSOConnection.id))
            .where(
                UserSSOConnection.user_id == user_id,
                UserSSOConnection.provider == provider,
            )
        )
        scope = (
            ExplicitTenant(tenant_id=tenant_id, reason="legacy-criterion:UserSSOConnection")
            if tenant_id is not None
            else None
        )
        result = await execute_scoped(query, db=db, model=UserSSOConnection, scope=scope)
        count = result.scalar()
        return (count or 0) > 0

    async def count_for_user(
        self,
        db: AsyncSession,
        user_id: int | None = None,
        tenant_id: UUID | None = None,
        id: int | None = None,
        **kwargs: Any,
    ) -> int:
        """Count SSO connections for a user."""
        if id is not None:
            return await super().count(db=db, id=id, **kwargs)  # type: ignore[no-any-return]
        query = select(func.count(UserSSOConnection.id))
        if user_id is not None:
            query = query.where(UserSSOConnection.user_id == user_id)
        scope = (
            ExplicitTenant(tenant_id=tenant_id, reason="legacy-criterion:UserSSOConnection")
            if tenant_id is not None
            else None
        )
        result = await execute_scoped(query, db=db, model=UserSSOConnection, scope=scope)
        return result.scalar() or 0
    async def delete_by_criteria(
        self,
        db: AsyncSession,
        *,
        id: int | None = None,
        user_id: int | None = None,
        provider: str | None = None,
        tenant_id: UUID | None = None,
    ) -> None:
        """Delete SSO connection by ID or by user/provider combo."""
        if id is not None and user_id is None and provider is None:
            await super().delete(db=db, id=id)
            return
        conn = await self.get_by_criteria(db, id=id, user_id=user_id, provider=provider, tenant_id=tenant_id)
        if conn:
            await db.delete(conn)
            await db.commit()

crud_user_sso_connections = CRUDUserSSOConnection(UserSSOConnection)


# ============================================================================
# Passkey CRUD
# ============================================================================


class CRUDPasskeyCredential(
    FastCRUD[
        PasskeyCredential,
        PasskeyCredentialCreate,
        PasskeyCredentialUpdate,
        PasskeyCredentialUpdate,
        Any,
        PasskeyCredentialRead,
    ]
):
    """CRUD operations for passkey credentials."""

    MAX_PASSKEYS_PER_USER = 10

    async def get_credential(
        self,
        db: AsyncSession,
        *,
        id: int | None = None,
        credential_id: bytes | None = None,
        credential_id_hash: str | None = None,
        user_id: int | None = None,
    ) -> PasskeyCredential | None:
        """Get passkey credential by ID, credential_id, or credential_id_hash."""
        query = select(PasskeyCredential)
        if id is not None:
            query = query.where(PasskeyCredential.id == id)
        elif credential_id_hash is not None:
            query = query.where(PasskeyCredential.credential_id_hash == credential_id_hash)
        elif credential_id is not None:
            query = query.where(PasskeyCredential.credential_id == credential_id)

        if user_id is not None:
            query = query.where(PasskeyCredential.user_id == user_id)

        result = await db.execute(query)
        return result.scalar_one_or_none()
    async def get_by_user(
        self,
        db: AsyncSession,
        user_id: int,
    ) -> list[PasskeyCredential]:
        """Get all passkey credentials for a user."""
        query = (
            select(PasskeyCredential)
            .where(PasskeyCredential.user_id == user_id)
            .order_by(PasskeyCredential.created_at.desc())
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def get_page_by_user(
        self,
        db: AsyncSession,
        user_id: int,
        *,
        offset: int,
        limit: int,
    ) -> dict[str, Any]:
        """Get ONE PAGE of a user's passkey credentials, with the total.

        The page and the total come from a single round trip: the
        total is computed by a window function over the same rows the
        page is drawn from, so the count can never disagree with the
        rows it counts. An out-of-range page has no row carrying the
        window value, so it falls back to an explicit count - the total
        must not depend on the page being non-empty.

        The ORDER BY matches ``get_by_user`` (newest first) and adds the
        primary key as a tiebreaker, so rows created at the same
        timestamp cannot be skipped or duplicated across pages.
        """
        validate_offset_limit(offset, limit)
        total_expr = func.count(PasskeyCredential.id).over().label("total_count")
        query = (
            select(PasskeyCredential, total_expr)
            .where(PasskeyCredential.user_id == user_id)
            .order_by(PasskeyCredential.created_at.desc(), PasskeyCredential.id.desc())
            .offset(offset)
            .limit(limit)
        )
        result = await db.execute(query)
        rows = result.all()

        data = [row[0] for row in rows]
        total_count = rows[0][1] if rows else await self.count_by_user(db, user_id)
        return {"data": data, "total_count": total_count}

    async def count_by_user(
        self,
        db: AsyncSession,
        user_id: int,
    ) -> int:
        """Count passkey credentials for a user."""
        query = select(func.count(PasskeyCredential.id)).where(PasskeyCredential.user_id == user_id)
        result = await db.execute(query)
        return result.scalar() or 0

    async def can_create(
        self,
        db: AsyncSession,
        user_id: int,
    ) -> bool:
        """Check if user can create another passkey (under limit)."""
        count = await self.count_by_user(db, user_id)
        return count < self.MAX_PASSKEYS_PER_USER

    async def delete_credential(
        self,
        db: AsyncSession,
        credential_id: int | None = None,
        user_id: int | None = None,
        db_object: PasskeyCredential | None = None,
    ) -> None:
        """Delete a passkey credential."""
        if db_object is not None:
            await db.delete(db_object)
            await db.commit()
            return
        query = select(PasskeyCredential)
        if credential_id is not None:
            query = query.where(PasskeyCredential.id == credential_id)
        if user_id is not None:
            query = query.where(PasskeyCredential.user_id == user_id)
        result = await db.execute(query)
        cred = result.scalar_one_or_none()
        if cred:
            await db.delete(cred)
            await db.commit()


crud_passkey_credentials = CRUDPasskeyCredential(PasskeyCredential)



# ============================================================================
# Magic Link CRUD
# ============================================================================


def _hash_token(token: str) -> str:
    """Hash a magic link token (I2: delegated to the peppered seam)."""
    from src.app.core.security.tokens import hash_token as _ht

    return _ht(token)


async def create_magic_link(
    db: AsyncSession,
    *,
    user_id: int,
    tenant_id: UUID,
    token: str,
    action: str,
    ip_address: str | None = None,
    user_agent: str | None = None,
    expires_in_minutes: int = 15,
    commit: bool = True,
) -> MagicLink:
    """Create a magic link record in the database."""
    expires_at = datetime.now(UTC) + timedelta(minutes=expires_in_minutes)
    hashed_token = _hash_token(token)

    magic_link = MagicLink(
        user_id=user_id,
        tenant_id=tenant_id,
        token=hashed_token,
        action=action,
        expires_at=expires_at,
        ip_address=sanitize_ip_for_db(ip_address),
        user_agent=user_agent,
    )
    db.add(magic_link)
    if commit:
        await db.commit()
        await db.refresh(magic_link)
    return magic_link


async def get_magic_link_by_token(
    db: AsyncSession,
    token: str,
    *,
    for_update: bool = False,
) -> MagicLink | None:
    """Get a magic link by token.

    I2 bridge: the stored digest changed from bare SHA-256 to peppered HMAC,
    so links issued before that change are invisible to a single-digest
    lookup. Query both; a legacy hit is re-hashed so the row migrates
    forward on first use (subsequent lookups hit the current digest).

    ``for_update=True`` is the redemption path's lock, mirroring the
    ``SELECT ... FOR UPDATE`` that ``passwords.reset_password`` and
    ``email_verification.verify_email`` take before reading ``used`` and
    writing the single-use marker. It also changes the legacy re-hash from a
    COMMIT to a FLUSH: committing there would release the row lock while the
    link was still unused — the exact bug fixed in both of those flows.
    The caller owns the commit and must keep the transaction open until the
    single-use marker is written (or the session is rolled back on raise).
    """
    from src.app.core.security.tokens import token_digest_candidates

    current_digest, legacy_digest = token_digest_candidates(token)
    stmt = select(MagicLink).where(MagicLink.token.in_((current_digest, legacy_digest)))
    if for_update:
        stmt = stmt.with_for_update()
    result = await db.execute(stmt)
    magic_link = result.scalar_one_or_none()

    if magic_link is not None and magic_link.token == legacy_digest:
        magic_link.token = current_digest
        if for_update:
            await db.flush()
        else:
            await db.commit()
            await db.refresh(magic_link)
    return magic_link


async def mark_magic_link_used(
    db: AsyncSession,
    magic_link: MagicLink,
) -> MagicLink:
    """Mark a magic link as used.

    R1-3: conditional UPDATE — claims the row only when ``used_at IS NULL``.
    Zero affected rows means a concurrent verify won the race, so raise
    instead of silently double-issuing sessions.
    """
    from src.app.modules.auth.errors import MagicLinkAlreadyUsedError

    stmt = (
        update(MagicLink)
        .where(MagicLink.id == magic_link.id, MagicLink.used_at.is_(None))
        .values(used_at=datetime.now(UTC))
    )
    result = await db.execute(stmt)
    if cast(CursorResult[Any], result).rowcount == 0:
        raise MagicLinkAlreadyUsedError("Token already used")
    await db.commit()
    await db.refresh(magic_link)
    return magic_link


async def is_token_expired(magic_link: MagicLink) -> bool:
    """Check if a magic link token has expired."""
    return datetime.now(UTC) > magic_link.expires_at


async def is_token_used(magic_link: MagicLink) -> bool:
    """Check if a magic link token has been used."""
    return magic_link.used_at is not None


# ============================================================================
# MFA CRUD
# ============================================================================

crud_mfa_methods: FastCRUD[MFAMethod, None, None, None, None, None] = FastCRUD(MFAMethod)  # type: ignore[type-var]


__all__ = [
    "CRUDSSOSettings",
    "crud_sso_settings",
    "CRUDUserSSOConnection",
    "crud_user_sso_connections",
    "CRUDPasskeyCredential",
    "crud_passkey_credentials",
    "create_magic_link",
    "get_magic_link_by_token",
    "mark_magic_link_used",
    "is_token_expired",
    "is_token_used",
    "crud_mfa_methods",
]
