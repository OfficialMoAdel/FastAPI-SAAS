"""GDPR data export, user anonymization, and tenant offboarding service (P4.4.3).

Implements GDPR Art. 15/20 (data portability export) and Art. 17 (right to
erasure via irreversible PII scrubbing) while preserving anonymized financial
(``billing_records``, ``user_subscriptions``) and compliance (``audit_logs``)
ledgers.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from redis.exceptions import RedisError
from sqlalchemy import ColumnElement, String, and_, case, cast, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.db.rls import bypass_rls
from src.app.core.db.scoped import execute_scoped
from src.app.core.events import EventPriority, enqueue_outbox_event
from src.app.core.idempotency.models import IdempotencyKey
from src.app.core.logger import get_logger
from src.app.core.rbac.dependencies import invalidate_user_permissions_cache
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.modules.ai.models import AIChatMessage, AIChatSession, AISettings
from src.app.modules.api_keys.models import APIKey
from src.app.modules.audit_logs import AuditGuarantee, AuditLog, audit
from src.app.modules.auth.models import (
    EmailVerificationToken,
    MagicLink,
    MFAMethod,
    PasskeyCredential,
    PasswordResetToken,
    TenantSSOProvider,
    UserSSOConnection,
)
from src.app.modules.billing.models import BillingRecord, SubscriptionPlan, UserSubscription
from src.app.modules.feature_flags.models import FeatureFlagOverride
from src.app.modules.notifications.models import Notification
from src.app.modules.rbac import UserRole
from src.app.modules.storage.models import File
from src.app.modules.tenants.models import Tenant, TenantInvitation, TenantMembership
from src.app.modules.user_preferences.models import UserPreferences
from src.app.modules.users import InvalidationReason, User
from src.app.modules.users.session_invalidation import invalidate_user_sessions
from src.app.modules.webhooks.models import WebhookEndpoint
from src.app.shared.exceptions import ModelNotFoundError

logger = get_logger(__name__)

_AUDIT_EXPORT_LIMIT = 1000
_USER_EXPORT_COLLECTION_LIMIT = 1000
_USER_EXPORT_MESSAGES_LIMIT = 5000
_PII_AUDIT_DETAIL_KEYS: frozenset[str] = frozenset(
    {
        "email",
        "to_email",
        "invitee_email",
        "provider_email",
        "username",
        "ip",
        "ip_address",
        "user_agent",
    }
)
_REDACTED = "[REDACTED]"


_AUDIT_ANONYMIZE_BATCH_SIZE = 500
_AUDIT_SCRUB_IDENTITY_CHUNK_SIZE = 50
_AUDIT_DISCOVERY_BATCH_SIZE = 500
_AUDIT_SCRUB_SEEN_IDS_CAP = 50_000


@dataclass(slots=True)
class _DeferredAnonymizeSideEffect:
    """Typed container for post-commit GDPR anonymization side effects."""

    user_id: int
    tenant_id: UUID
    old_username: str
    old_email: str
    token_version: int
    actor_user_id: int | None
    reason: str
    summary: dict[str, Any]
    extra_tenant_ids: list[UUID]
    storage_paths: list[str]
    api_key_hashes: list[str]


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _escape_ilike(token: str) -> str:
    """Escape LIKE/ILIKE metacharacters using backslash as escape char."""
    return token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_audit_scrub_predicates(
    user_ids: set[int],
    global_email_pii: frozenset[str],
    usernames_by_tenant: dict[UUID, set[str]],
) -> list[ColumnElement[bool]]:
    """Build SQL WHERE clauses for global (id/email) and tenant-scoped (username) audit scrubbing."""
    user_id_strs = [str(uid) for uid in user_ids]
    predicates: list[ColumnElement[bool]] = [
        AuditLog.user_id.in_(user_ids),
        and_(AuditLog.entity_type == "user", AuditLog.entity_id.in_(user_id_strs)),
    ]
    for token in sorted(global_email_pii):
        predicates.append(cast(AuditLog.details, String).ilike(f"%{_escape_ilike(token)}%", escape="\\"))
    for tid, tenant_usernames in sorted(usernames_by_tenant.items(), key=lambda item: str(item[0])):
        uname_preds = [
            cast(AuditLog.details, String).ilike(f"%{_escape_ilike(uname)}%", escape="\\")
            for uname in sorted(tenant_usernames)
        ]
        if uname_preds:
            predicates.append(and_(AuditLog.tenant_id == tid, or_(*uname_preds)))
    return predicates


def _resolve_row_pii_tokens(
    audit_row: AuditLog,
    *,
    is_author: bool,
    global_email_pii: frozenset[str],
    author_usernames: dict[int, str],
    usernames_by_tenant: dict[UUID, set[str]],
) -> frozenset[str]:
    """Return the exact PII token set allowed to redact ``audit_row`` without cross-tenant leakage."""
    tenant_unames = usernames_by_tenant.get(audit_row.tenant_id)
    author_uname = author_usernames.get(audit_row.user_id) if is_author and audit_row.user_id is not None else None
    if not tenant_unames and not author_uname:
        return global_email_pii
    row_tokens = set(global_email_pii)
    if tenant_unames:
        row_tokens.update(tenant_unames)
    if author_uname:
        row_tokens.add(author_uname)
    return frozenset(row_tokens)


def _build_email_token_pattern(tokens: frozenset[str]) -> re.Pattern[str] | None:
    """Compile a case-insensitive regex matching whole email PII tokens (longest-first)."""
    emails = sorted((tok for tok in tokens if tok and "@" in tok), key=len, reverse=True)
    if not emails:
        return None
    joined = "|".join(re.escape(tok) for tok in emails)
    return re.compile(rf"(?<![\w.+-])(?:{joined})(?!(?:[\w-]|\.[A-Za-z0-9-]))", re.IGNORECASE)


def _build_non_email_token_pattern(tokens: frozenset[str]) -> re.Pattern[str] | None:
    """Compile a word-boundary regex for non-email PII tokens (e.g. usernames)."""
    non_email = sorted((tok for tok in tokens if tok and "@" not in tok), key=len, reverse=True)
    if not non_email:
        return None
    joined = "|".join(re.escape(tok) for tok in non_email)
    return re.compile(rf"(?<!\w)(?:{joined})(?!\w)", re.IGNORECASE)


def _redact_audit_details(
    value: Any,
    *,
    known_pii: frozenset[str],
    redact_all_pii_keys: bool = True,
    _email_pattern: re.Pattern[str] | None = None,
    _token_pattern: re.Pattern[str] | None = None,
    _pattern_computed: bool = False,
) -> tuple[Any, bool]:
    """Recursively redact PII keys and known user identifiers inside ``AuditLog.details`` (P0-C2 12.2 + P1 R0-17).

    When ``redact_all_pii_keys`` is True (rows authored by the erased user),
    every key in ``_PII_AUDIT_DETAIL_KEYS`` is redacted unconditionally.
    When False (rows authored by another actor where the erased user is the
    target/subject), only PII tokens matching ``known_pii`` are redacted
    (using token-level substitution on free-text strings so surrounding
    compliance evidence is preserved while PII is completely scrubbed).
    """
    if not _pattern_computed:
        _email_pattern = _build_email_token_pattern(known_pii)
        _token_pattern = _build_non_email_token_pattern(known_pii)
        _pattern_computed = True
    if isinstance(value, dict):
        changed = False
        out: dict[str, Any] = {}
        for k, v in value.items():
            if redact_all_pii_keys and isinstance(k, str) and k.lower() in _PII_AUDIT_DETAIL_KEYS:
                if v is not None and v != _REDACTED:
                    changed = True
                out[k] = _REDACTED if v is not None else None
                continue
            new_v, child_changed = _redact_audit_details(
                v,
                known_pii=known_pii,
                redact_all_pii_keys=redact_all_pii_keys,
                _email_pattern=_email_pattern,
                _token_pattern=_token_pattern,
                _pattern_computed=True,
            )
            if child_changed:
                changed = True
            out[k] = new_v
        return out, changed
    if isinstance(value, list):
        changed = False
        out_list: list[Any] = []
        for item in value:
            new_item, child_changed = _redact_audit_details(
                item,
                known_pii=known_pii,
                redact_all_pii_keys=redact_all_pii_keys,
                _email_pattern=_email_pattern,
                _token_pattern=_token_pattern,
                _pattern_computed=True,
            )
            if child_changed:
                changed = True
            out_list.append(new_item)
        return out_list, changed
    if isinstance(value, str) and value and value != _REDACTED and known_pii:
        lowered = value.lower()
        if lowered in known_pii:
            return _REDACTED, True
        updated = value
        # Scrub full email addresses BEFORE username tokens so "alice@acme.local"
        # never degrades to "[REDACTED]@acme.local".
        if _email_pattern is not None:
            updated = _email_pattern.sub(_REDACTED, updated)
        if _token_pattern is not None:
            # Skip already-inserted "[REDACTED]" placeholders so common usernames
            # like "redacted" remain idempotent across passes.
            if _REDACTED in updated:
                updated = _REDACTED.join(_token_pattern.sub(_REDACTED, part) for part in updated.split(_REDACTED))
            else:
                updated = _token_pattern.sub(_REDACTED, updated)
        if updated != value:
            return updated, True
    return value, False


class GDPRService:
    """Service orchestrating GDPR-compliant data exports and PII anonymization.

    Deliberately does not inherit ``BaseService`` because every workflow spans
    multiple tenant-scoped tables under explicit ``ExplicitTenant`` scopes
    rather than single-model CRUD.
    """

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def export_user_data(
        self,
        *,
        user_id: int,
        tenant_id: UUID,
        actor_user_id: int | None = None,
    ) -> dict[str, Any]:
        """Export a portable JSON bundle of a user's personal data (excludes secrets/hashes)."""
        scope = ExplicitTenant(tenant_id=tenant_id, reason="gdpr:export_user_data")

        user_res = await execute_scoped(
            select(User).where(User.id == user_id),
            db=self.db,
            model=User,
            scope=scope,
        )
        user = user_res.scalar_one_or_none()
        if user is None:
            raise ModelNotFoundError("User", user_id)

        prefs = (
            await self.db.execute(select(UserPreferences).where(UserPreferences.user_id == user_id))
        ).scalar_one_or_none()

        # P1-5 (12.3) + P2 (R1-66 + R1-67): Bound every GDPR user export collection
        # with limit+1 to detect truncation explicitly, export the newest
        # AIChatMessage rows per session (returned in chronological order), and
        # expose `truncation` flags in the bundle.
        subs_raw = list(
            (
                await execute_scoped(
                    select(UserSubscription)
                    .where(UserSubscription.user_id == user_id)
                    .order_by(UserSubscription.id.desc())
                    .limit(_USER_EXPORT_COLLECTION_LIMIT + 1),
                    db=self.db,
                    model=UserSubscription,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        subs_truncated = len(subs_raw) > _USER_EXPORT_COLLECTION_LIMIT
        subs = subs_raw[:_USER_EXPORT_COLLECTION_LIMIT]

        records_raw = list(
            (
                await execute_scoped(
                    select(BillingRecord)
                    .where(BillingRecord.user_id == user_id)
                    .order_by(BillingRecord.created_at.desc())
                    .limit(_USER_EXPORT_COLLECTION_LIMIT + 1),
                    db=self.db,
                    model=BillingRecord,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        records_truncated = len(records_raw) > _USER_EXPORT_COLLECTION_LIMIT
        records = records_raw[:_USER_EXPORT_COLLECTION_LIMIT]

        notifs_raw = list(
            (
                await execute_scoped(
                    select(Notification)
                    .where(Notification.user_id == user_id)
                    .order_by(Notification.created_at.desc())
                    .limit(_USER_EXPORT_COLLECTION_LIMIT + 1),
                    db=self.db,
                    model=Notification,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        notifs_truncated = len(notifs_raw) > _USER_EXPORT_COLLECTION_LIMIT
        notifs = notifs_raw[:_USER_EXPORT_COLLECTION_LIMIT]

        files_raw = list(
            (
                await execute_scoped(
                    select(File)
                    .where(File.user_id == user_id)
                    .order_by(File.created_at.desc())
                    .limit(_USER_EXPORT_COLLECTION_LIMIT + 1),
                    db=self.db,
                    model=File,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        files_truncated = len(files_raw) > _USER_EXPORT_COLLECTION_LIMIT
        files = files_raw[:_USER_EXPORT_COLLECTION_LIMIT]

        sessions_raw = list(
            (
                await execute_scoped(
                    select(AIChatSession)
                    .where(AIChatSession.user_id == user_id)
                    .order_by(AIChatSession.created_at.desc())
                    .limit(_USER_EXPORT_COLLECTION_LIMIT + 1),
                    db=self.db,
                    model=AIChatSession,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        sessions_truncated = len(sessions_raw) > _USER_EXPORT_COLLECTION_LIMIT
        sessions = sessions_raw[:_USER_EXPORT_COLLECTION_LIMIT]

        messages_by_session: dict[int, list[dict[str, Any]]] = {}
        messages_truncated = sessions_truncated
        session_ids = [s.id for s in sessions]
        if session_ids:
            # P2 (R1-66): Fetch the NEWEST messages first so active conversations
            # are not truncated to only the oldest turns, then reverse back to
            # chronological order per session.
            chat_messages_raw = list(
                (
                    await execute_scoped(
                        select(AIChatMessage)
                        .where(AIChatMessage.session_id.in_(session_ids))
                        .order_by(AIChatMessage.created_at.desc(), AIChatMessage.id.desc())
                        .limit(_USER_EXPORT_MESSAGES_LIMIT + 1),
                        db=self.db,
                        model=AIChatMessage,
                        scope=scope,
                    )
                )
                .scalars()
                .all()
            )
            messages_truncated = sessions_truncated or len(chat_messages_raw) > _USER_EXPORT_MESSAGES_LIMIT
            chat_messages = list(reversed(chat_messages_raw[:_USER_EXPORT_MESSAGES_LIMIT]))
            for msg in chat_messages:
                messages_by_session.setdefault(msg.session_id, []).append(
                    {
                        "id": msg.id,
                        "role": msg.role,
                        "content": msg.content,
                        "token_count": msg.token_count,
                        "created_at": _iso(msg.created_at),
                    }
                )
        audits_raw = list(
            (
                await execute_scoped(
                    select(AuditLog)
                    .where(AuditLog.user_id == user_id)
                    .order_by(AuditLog.created_at.desc())
                    .limit(_AUDIT_EXPORT_LIMIT + 1),
                    db=self.db,
                    model=AuditLog,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        audits_truncated = len(audits_raw) > _AUDIT_EXPORT_LIMIT
        audits = audits_raw[:_AUDIT_EXPORT_LIMIT]

        exported_at = datetime.now(UTC)
        bundle: dict[str, Any] = {
            "schema_version": "1.0",
            "exported_at": exported_at,
            "tenant_id": tenant_id,
            "profile": {
                "id": user.id,
                "uuid": str(user.uuid),
                "name": user.name,
                "username": user.username,
                "email": user.email,
                "profile_image_url": user.profile_image_url,
                "is_active": user.is_active,
                "is_email_verified": user.is_email_verified,
                "is_deleted": user.is_deleted,
                "created_at": _iso(user.created_at),
                "updated_at": _iso(user.updated_at),
            },
            "preferences": (
                {
                    "preferences": dict(prefs.preferences or {}),
                    "email_notifications_enabled": prefs.email_notifications_enabled,
                    "push_notifications_enabled": prefs.push_notifications_enabled,
                    "disabled_notification_types": list(prefs.disabled_notification_types or []),
                    "quiet_hours_enabled": prefs.quiet_hours_enabled,
                    "quiet_hours_start": prefs.quiet_hours_start,
                    "quiet_hours_end": prefs.quiet_hours_end,
                }
                if prefs is not None
                else None
            ),
            "subscriptions": [
                {
                    "id": s.id,
                    "subscription_plan_id": s.subscription_plan_id,
                    "status": s.status,
                    "billing_interval": s.billing_interval,
                    "current_period_start": _iso(s.current_period_start),
                    "current_period_end": _iso(s.current_period_end),
                    "cancel_at_period_end": s.cancel_at_period_end,
                }
                for s in subs
            ],
            "billing_records": [
                {
                    "id": r.id,
                    "amount_cents": r.amount_cents,
                    "currency": r.currency,
                    "status": r.status,
                    "description": r.description,
                    "created_at": _iso(r.created_at),
                }
                for r in records
            ],
            "notifications": [
                {
                    "id": str(n.id),
                    "template_name": n.template_name,
                    "to_email": n.to_email,
                    "status": str(n.status),
                    "sent_at": _iso(n.sent_at),
                    "created_at": _iso(n.created_at),
                }
                for n in notifs
            ],
            "files": [
                {
                    "id": f.id,
                    "original_name": f.original_name,
                    "mime_type": f.mime_type,
                    "size_bytes": f.size_bytes,
                    "is_public": f.is_public,
                    "created_at": _iso(f.created_at),
                }
                for f in files
            ],
            "ai_sessions": [
                {
                    "id": s.id,
                    "title": s.title,
                    "model": s.model,
                    "created_at": _iso(s.created_at),
                    "messages": messages_by_session.get(s.id, []),
                }
                for s in sessions
            ],
            "audit_logs": [
                {
                    "id": str(a.id),
                    "action": a.action,
                    "entity_type": a.entity_type,
                    "entity_id": a.entity_id,
                    "created_at": _iso(a.created_at),
                }
                for a in audits
            ],
            "truncation": {
                "subscriptions": subs_truncated,
                "billing_records": records_truncated,
                "notifications": notifs_truncated,
                "files": files_truncated,
                "ai_sessions": sessions_truncated,
                "ai_messages": messages_truncated,
                "audit_logs": audits_truncated,
            },
        }

        await audit(
            action="gdpr.user_data_exported",
            entity_type="user",
            entity_id=str(user_id),
            tenant_id=tenant_id,
            user_id=actor_user_id or user_id,
            details={"schema_version": "1.0"},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )
        return bundle

    async def _reconcile_tenant_storage_quota(
        self,
        tenant_id: UUID,
        *,
        file_count_delta: int,
        size_bytes_delta: int,
    ) -> None:
        """Decrement denormalized tenant storage counters cleanly, flooring at 0 (SQLite + PostgreSQL)."""
        if file_count_delta <= 0 and size_bytes_delta <= 0:
            return
        current_count = func.coalesce(Tenant.file_count, 0)
        current_bytes = func.coalesce(Tenant.storage_usage_bytes, 0)
        await self.db.execute(
            update(Tenant)
            .where(Tenant.id == tenant_id)
            .values(
                file_count=case(
                    (current_count > file_count_delta, current_count - file_count_delta),
                    else_=0,
                ),
                storage_usage_bytes=case(
                    (current_bytes > size_bytes_delta, current_bytes - size_bytes_delta),
                    else_=0,
                ),
            )
        )

    async def _tombstone_api_keys(self, hashed_keys: list[str]) -> None:
        """Write Redis revocation tombstones for bulk-deleted API keys (P0-C R0-33).

        Matches ``APIKeyService.revoke_api_key`` so erased users' or offboarded
        tenants' cached keys stop authenticating immediately instead of staying
        valid for up to ``API_KEY_CACHE_TTL`` (300s).
        """
        if not hashed_keys:
            return
        from src.app.core.redis_provider import get_redis
        from src.app.core.security.api_key_identity import (
            API_KEY_CACHE_TTL,
            api_key_cache_key,
            api_key_revocation_tombstone_payload,
        )

        redis_client = get_redis()
        if redis_client is None:
            return
        tombstone = api_key_revocation_tombstone_payload()
        try:
            async with redis_client.pipeline(transaction=False) as pipe:
                for hashed_key in hashed_keys:
                    pipe.set(api_key_cache_key(hashed_key), tombstone, ex=API_KEY_CACHE_TTL)
                await pipe.execute()
        except (RedisError, OSError, RuntimeError, TimeoutError) as exc:
            logger.warning(
                "gdpr_api_key_tombstone_failed",
                key_count=len(hashed_keys),
                error=str(exc),
            )

    async def _purge_physical_storage_objects(
        self,
        tenant_id: UUID,
        storage_paths: list[str],
        *,
        actor_user_id: int | None = None,
    ) -> None:
        """Best-effort post-commit deletion of physical storage objects (P0-C2 12.1 + R0-34/R0-26)."""
        if not storage_paths:
            return
        from src.app.core.tenancy.context import NO_TENANT
        from src.app.core.tenancy.lifecycle import bound_tenant
        from src.app.modules.storage.admin import StorageAdminService
        from src.app.modules.storage.errors import StorageError

        actor_ref = str(actor_user_id) if actor_user_id is not None else None
        try:
            # P0-C (R0-34): Resolve storage settings inside a short audited
            # bypass_rls + NO_TENANT context so PostgreSQL RLS does not hide
            # the offboarded tenant's StorageSettings row and an active caller
            # ContextVar cannot override ExplicitTenant(tenant_id).
            with bound_tenant(NO_TENANT):
                async with bypass_rls(
                    self.db,
                    reason="GDPR physical storage purge provider lookup",
                    user_id=actor_ref,
                ):
                    resolved = await StorageAdminService(self.db).resolve(tenant_id)
        except (StorageError, ValueError, TypeError, ImportError, OSError, RuntimeError, TimeoutError) as exc:
            logger.warning(
                "gdpr_storage_purge_provider_unavailable",
                tenant_id=str(tenant_id),
                file_count=len(storage_paths),
                error=str(exc),
            )
            return

        for path in storage_paths:
            try:
                res = await resolved.provider.delete(path)
                if hasattr(res, "success") and not res.success:
                    logger.warning(
                        "gdpr_storage_object_delete_failed",
                        tenant_id=str(tenant_id),
                        storage_path=path,
                        error=getattr(res, "error", "unknown"),
                    )
            except (StorageError, OSError, RuntimeError, TimeoutError, ValueError, TypeError) as exc:
                logger.warning(
                    "gdpr_storage_object_delete_error",
                    tenant_id=str(tenant_id),
                    storage_path=path,
                    error=str(exc),
                )

    async def _invalidate_webhook_endpoints_cache(self, tenant_id: UUID) -> None:
        """Drop Redis active-webhook-endpoints cache for an offboarded tenant (P0-C2 12.2)."""
        from src.app.core.redis_provider import get_redis

        redis_client = get_redis()
        if redis_client is None:
            return
        try:
            index_key = f"webhook:tenant_endpoints:{tenant_id}"
            redis_any: Any = redis_client
            members = await redis_any.smembers(index_key)
            keys = [k.decode("utf-8") if isinstance(k, bytes) else str(k) for k in (members or set())]
            keys.append(index_key)
            async with redis_client.pipeline(transaction=False) as pipe:
                for key in keys:
                    pipe.delete(key)
                await pipe.execute()
        except (RedisError, OSError, RuntimeError, TimeoutError) as exc:
            logger.warning(
                "gdpr_webhook_cache_invalidation_failed",
                tenant_id=str(tenant_id),
                error=str(exc),
            )

    async def _post_anonymize_side_effects(
        self,
        *,
        user_id: int,
        tenant_id: UUID,
        old_username: str,
        old_email: str,
        token_version: int,
        actor_user_id: int | None,
        reason: str,
        summary: dict[str, Any],
        extra_tenant_ids: list[UUID] | None = None,
        storage_paths: list[str] | None = None,
        api_key_hashes: list[str] | None = None,
    ) -> None:
        try:
            from src.app.core.security.multi_org_auth_cache import (
                publish_multi_org_member_auth_invalidation,
            )

            await publish_multi_org_member_auth_invalidation(user_id=user_id)
            await invalidate_user_sessions(
                self.db,
                {
                    "id": user_id,
                    "username": old_username,
                    "email": old_email,
                    "tenant_id": tenant_id,
                },
                InvalidationReason.DELETION,
                tenant_id=tenant_id,
                flush_permissions=True,
                commit=False,
                explicit_token_version=token_version,
            )
            await invalidate_user_permissions_cache(user_id, tenant_id)
            for other_tid in extra_tenant_ids or []:
                if other_tid != tenant_id:
                    await invalidate_user_permissions_cache(user_id, other_tid)
        except (RedisError, OSError, RuntimeError, TimeoutError) as exc:
            logger.warning("gdpr_anonymize_session_invalidation_failed", user_id=user_id, error=str(exc))

        if api_key_hashes:
            await self._tombstone_api_keys(api_key_hashes)

        if storage_paths:
            await self._purge_physical_storage_objects(
                tenant_id, storage_paths, actor_user_id=actor_user_id
            )

        await audit(
            action="gdpr.user_anonymized",
            entity_type="user",
            entity_id=str(user_id),
            tenant_id=tenant_id,
            user_id=actor_user_id,
            details={
                "reason": reason,
                "credentials_revoked": summary["credentials_revoked"],
                "files_deleted": summary.get("files_deleted", 0),
                "notifications_scrubbed": summary["notifications_scrubbed"],
                "audit_logs_anonymized": summary["audit_logs_anonymized"],
                "billing_records_retained": summary["billing_records_retained"],
                "subscriptions_retained": summary["subscriptions_retained"],
            },
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

    async def _discover_participating_audit_tenants(
        self,
        user_ids: set[int],
    ) -> dict[int, set[UUID]]:
        """Find tenants where erased users authored or were subject of existing AuditLog rows.

        Covers historical workspaces where a user's ``TenantMembership`` was already
        removed prior to erasure without exposing unrelated tenants that happen to
        hold a homonymous per-tenant ``username``.
        """
        user_id_strs = {str(uid): uid for uid in user_ids}
        stmt = (
            select(AuditLog.tenant_id, AuditLog.user_id, AuditLog.entity_type, AuditLog.entity_id)
            .where(
                or_(
                    AuditLog.user_id.in_(user_ids),
                    and_(AuditLog.entity_type == "user", AuditLog.entity_id.in_(list(user_id_strs))),
                )
            )
            .distinct()
        )
        rows = (await self.db.execute(stmt)).all()
        discovered: dict[int, set[UUID]] = {}
        for row_tid, row_uid, row_etype, row_eid in rows:
            if row_tid is None:
                continue
            if row_uid in user_ids:
                discovered.setdefault(row_uid, set()).add(row_tid)
            if row_etype == "user" and row_eid in user_id_strs:
                discovered.setdefault(user_id_strs[row_eid], set()).add(row_tid)
        return discovered

    @staticmethod
    def _record_anonymized_audit_id(
        audit_id: UUID,
        seen_audit_ids: set[UUID] | None,
        seen_cap_warned: list[bool] | None,
    ) -> int:
        """Track cross-chunk audit log deduplication and return the counter increment (0 or 1)."""
        if seen_audit_ids is None:
            return 1
        if audit_id in seen_audit_ids:
            return 0
        if len(seen_audit_ids) < _AUDIT_SCRUB_SEEN_IDS_CAP:
            seen_audit_ids.add(audit_id)
        elif seen_cap_warned is None or not seen_cap_warned[0]:
            if seen_cap_warned is not None:
                seen_cap_warned[0] = True
            logger.warning(
                "gdpr_audit_scrub_seen_ids_cap_reached",
                cap=_AUDIT_SCRUB_SEEN_IDS_CAP,
            )
        return 1

    async def _scrub_audit_logs_chunk(
        self,
        *,
        user_identities: Sequence[tuple[int, str, str] | tuple[int, str, str, Iterable[UUID]]],
        default_scoped_tenants: frozenset[UUID],
        seen_audit_ids: set[UUID] | None,
        participating_tenants: dict[int, set[UUID]] | None = None,
        seen_cap_warned: list[bool] | None = None,
    ) -> int:
        """Execute one keyset-paginated scrub pass for a bounded chunk of user identities."""
        user_ids: set[int] = set()
        global_emails: set[str] = set()
        author_usernames: dict[int, str] = {}
        usernames_by_tenant: dict[UUID, set[str]] = {}

        for entry in user_identities:
            if len(entry) == 4:
                uid, email, username, entry_tenants = entry
                user_tenants = frozenset(entry_tenants)
            else:
                uid, email, username = entry
                user_tenants = default_scoped_tenants
            user_ids.add(uid)
            if email:
                global_emails.add(email.lower())
            if username:
                uname_lower = username.lower()
                author_usernames[uid] = uname_lower
                for tid in user_tenants:
                    usernames_by_tenant.setdefault(tid, set()).add(uname_lower)

        global_email_pii = frozenset(global_emails)
        pattern_cache: dict[frozenset[str], tuple[re.Pattern[str] | None, re.Pattern[str] | None]] = {}
        audit_logs_anonymized = 0
        audit_batch_size = _AUDIT_ANONYMIZE_BATCH_SIZE
        last_audit_id: UUID | None = None

        if author_usernames:
            participating = (
                participating_tenants
                if participating_tenants is not None
                else await self._discover_participating_audit_tenants(user_ids)
            )
            for uid in user_ids:
                uname = author_usernames.get(uid)
                if not uname:
                    continue
                for tid in participating.get(uid, ()):
                    usernames_by_tenant.setdefault(tid, set()).add(uname)

        audit_predicates = _build_audit_scrub_predicates(
            user_ids=user_ids,
            global_email_pii=global_email_pii,
            usernames_by_tenant=usernames_by_tenant,
        )

        while True:
            batch_stmt = select(AuditLog).where(or_(*audit_predicates))
            if last_audit_id is not None:
                batch_stmt = batch_stmt.where(AuditLog.id > last_audit_id)
            batch_stmt = batch_stmt.order_by(AuditLog.id.asc()).limit(audit_batch_size)
            audit_rows = list((await self.db.execute(batch_stmt)).scalars().all())
            if not audit_rows:
                break
            for audit_row in audit_rows:
                is_author = audit_row.user_id in user_ids
                row_changed = False
                if is_author and (audit_row.ip_address is not None or audit_row.user_agent is not None):
                    audit_row.ip_address = None
                    audit_row.user_agent = None
                    row_changed = True
                if audit_row.details is not None:
                    row_known_pii = _resolve_row_pii_tokens(
                        audit_row,
                        is_author=is_author,
                        global_email_pii=global_email_pii,
                        author_usernames=author_usernames,
                        usernames_by_tenant=usernames_by_tenant,
                    )
                    if row_known_pii not in pattern_cache:
                        pattern_cache[row_known_pii] = (
                            _build_email_token_pattern(row_known_pii),
                            _build_non_email_token_pattern(row_known_pii),
                        )
                    email_pattern, token_pattern = pattern_cache[row_known_pii]
                    redacted_details, changed = _redact_audit_details(
                        audit_row.details,
                        known_pii=row_known_pii,
                        redact_all_pii_keys=is_author,
                        _email_pattern=email_pattern,
                        _token_pattern=token_pattern,
                        _pattern_computed=True,
                    )
                    if changed:
                        audit_row.details = redacted_details
                        row_changed = True
                if row_changed:
                    audit_logs_anonymized += self._record_anonymized_audit_id(
                        audit_row.id,
                        seen_audit_ids,
                        seen_cap_warned,
                    )
            await self.db.flush()
            last_audit_id = audit_rows[-1].id
            if len(audit_rows) < audit_batch_size:
                break
        return audit_logs_anonymized

    async def _scrub_audit_logs_for_users(
        self,
        *,
        user_identities: Sequence[tuple[int, str, str] | tuple[int, str, str, Iterable[UUID]]],
        scoped_tenant_ids: Iterable[UUID] | None = None,
        actor_ref: str | None = None,
    ) -> int:
        """Keyset-paginated cross-tenant audit_logs PII scrub chunked by identity count (P0-5 + P1-10)."""
        if not user_identities:
            return 0
        default_scoped_tenants = frozenset(scoped_tenant_ids or ())
        multi_chunk = len(user_identities) > _AUDIT_SCRUB_IDENTITY_CHUNK_SIZE
        # Within a single chunk, keyset pagination visits every AuditLog.id at most once;
        # only multi-chunk offboards need bounded cross-chunk deduplication.
        seen_audit_ids: set[UUID] | None = set() if multi_chunk else None
        seen_cap_warned: list[bool] = [False]
        total_anonymized = 0
        async with bypass_rls(
            self.db,
            reason="GDPR Art. 17 cross-tenant audit log PII erasure",
            user_id=actor_ref,
        ):
            # Discover participating tenants once up front (in bounded IN batches)
            # instead of repeating the discovery scan for every 50-user chunk.
            all_username_uids = [entry[0] for entry in user_identities if entry[2]]
            participating_tenants: dict[int, set[UUID]] = {}
            for d_start in range(0, len(all_username_uids), _AUDIT_DISCOVERY_BATCH_SIZE):
                uid_batch = set(all_username_uids[d_start : d_start + _AUDIT_DISCOVERY_BATCH_SIZE])
                discovered = await self._discover_participating_audit_tenants(uid_batch)
                for uid, tids in discovered.items():
                    participating_tenants.setdefault(uid, set()).update(tids)

            for start in range(0, len(user_identities), _AUDIT_SCRUB_IDENTITY_CHUNK_SIZE):
                chunk = user_identities[start : start + _AUDIT_SCRUB_IDENTITY_CHUNK_SIZE]
                total_anonymized += await self._scrub_audit_logs_chunk(
                    user_identities=chunk,
                    default_scoped_tenants=default_scoped_tenants,
                    seen_audit_ids=seen_audit_ids,
                    participating_tenants=participating_tenants,
                    seen_cap_warned=seen_cap_warned,
                )
        return total_anonymized

    async def anonymize_user(
        self,
        *,
        user_id: int,
        tenant_id: UUID,
        actor_user_id: int | None = None,
        reason: str = "gdpr_erasure",
        commit: bool = True,
        _deferred_side_effects: list[_DeferredAnonymizeSideEffect] | None = None,
        _skip_audit_scrub: bool = False,
    ) -> dict[str, Any]:
        """Irreversibly scrub a user's PII & credentials while retaining financial/audit ledgers."""
        # P1-5 (12.3): Route tenant-scoped queries in anonymize_user through
        # execute_scoped() so db_circuit_guard() and ExplicitTenant scoping apply.
        scope = ExplicitTenant(tenant_id=tenant_id, reason="gdpr:anonymize_user")
        user_res = await execute_scoped(
            select(User).where(User.id == user_id),
            db=self.db,
            model=User,
            scope=scope,
        )
        user = user_res.scalar_one_or_none()
        if user is None:
            raise ModelNotFoundError("User", user_id)

        old_username = user.username
        old_email = user.email
        now = datetime.now(UTC)
        anon_tag = user.uuid.hex[:16]
        anon_username = f"deleted-{anon_tag[:12]}"
        anon_email = f"deleted-{anon_tag}@anonymized.invalid"

        # 1. Scrub PII on the User tombstone row and bump token_version to invalidate JWTs.
        user.name = "Deleted User"
        user.username = anon_username
        user.email = anon_email
        user.hashed_password = f"!anonymized:{secrets.token_hex(16)}"
        user.profile_image_url = None
        user.is_active = False
        user.is_deleted = True
        user.is_email_verified = False
        user.deleted_at = now
        user.updated_at = now
        user.token_version = int(user.token_version) + 1

        # 2. Delete preferences, cross-tenant memberships/RBAC grants, files, AI state, and credentials.
        await self.db.execute(delete(UserPreferences).where(UserPreferences.user_id == user_id))

        # P0-C2 (12.1): Delete user's File rows and collect storage_paths for post-commit
        # physical object deletion, reconciling denormalized tenant quota counters.
        user_files: list[Any] = list(
            (
                await execute_scoped(
                    select(File.id, File.storage_path, File.size_bytes).where(File.user_id == user_id),
                    db=self.db,
                    model=File,
                    scope=scope,
                )
            ).all()
        )
        user_storage_paths = [str(row[1]) for row in user_files if row[1]]
        user_files_bytes = sum(int(row[2] or 0) for row in user_files)
        files_deleted = len(user_files)
        if files_deleted > 0:
            await execute_scoped(
                delete(File).where(File.user_id == user_id),
                db=self.db,
                model=File,
                scope=scope,
            )
            await self._reconcile_tenant_storage_quota(
                tenant_id,
                file_count_delta=files_deleted,
                size_bytes_delta=user_files_bytes,
            )

        # P0-C2 (12.2): Purge UserRole, TenantMembership, and APIKey across ALL tenants
        # (re-entrant bypass_rls ensures cross-tenant rows are removed under PostgreSQL RLS
        # without stripping any outer offboard_tenant bypass).
        extra_tenant_ids: list[UUID] = []
        actor_ref = str(actor_user_id) if actor_user_id is not None else None
        async with bypass_rls(
            self.db,
            reason="GDPR Art. 17 cross-tenant membership and role erasure",
            user_id=actor_ref,
        ):
            membership_tids = list(
                (
                    await self.db.execute(
                        select(TenantMembership.tenant_id).where(TenantMembership.user_id == user_id)
                    )
                )
                .scalars()
                .all()
            )
            role_tids = list(
                (await self.db.execute(select(UserRole.tenant_id).where(UserRole.user_id == user_id)))
                .scalars()
                .all()
            )
            extra_tenant_ids = sorted(
                {tid for tid in (*membership_tids, *role_tids) if tid is not None and tid != tenant_id},
                key=str,
            )
            user_api_key_hashes = [
                str(h)
                for h in (
                    await self.db.execute(select(APIKey.hashed_key).where(APIKey.user_id == user_id))
                )
                .scalars()
                .all()
                if h
            ]
            await self.db.execute(delete(UserRole).where(UserRole.user_id == user_id))
            await self.db.execute(delete(TenantMembership).where(TenantMembership.user_id == user_id))
            await self.db.execute(delete(IdempotencyKey).where(IdempotencyKey.user_id == user_id))
            api_key_res = await self.db.execute(delete(APIKey).where(APIKey.user_id == user_id))

        # P1 (R1-68): Explicitly delete AIChatMessage rows before AIChatSession
        # so Art. 17 erasure works even when FK cascades are disabled (e.g. SQLite).
        user_session_ids = select(AIChatSession.id).where(AIChatSession.user_id == user_id)
        await execute_scoped(
            delete(AIChatMessage).where(AIChatMessage.session_id.in_(user_session_ids)),
            db=self.db,
            model=AIChatMessage,
            scope=scope,
        )
        await execute_scoped(
            delete(AIChatSession).where(AIChatSession.user_id == user_id),
            db=self.db,
            model=AIChatSession,
            scope=scope,
        )
        await execute_scoped(
            delete(AISettings).where(AISettings.user_id == user_id),
            db=self.db,
            model=AISettings,
            scope=scope,
        )
        await execute_scoped(
            delete(TenantInvitation).where(func.lower(TenantInvitation.email) == old_email.lower()),
            db=self.db,
            model=TenantInvitation,
            scope=scope,
        )

        credentials_revoked = int(getattr(api_key_res, "rowcount", 0) or 0)
        for cred_model in (
            MFAMethod,
            PasskeyCredential,
            MagicLink,
            PasswordResetToken,
            EmailVerificationToken,
            UserSSOConnection,
        ):
            res = await execute_scoped(
                delete(cred_model).where(cred_model.user_id == user_id),
                db=self.db,
                model=cred_model,
                scope=scope,
            )
            credentials_revoked += int(getattr(res, "rowcount", 0) or 0)

        # 3. Scrub recipient email & body from notifications while keeping delivery history.
        notif_res = await execute_scoped(
            update(Notification).where(Notification.user_id == user_id).values(to_email=anon_email, body=None),
            db=self.db,
            model=Notification,
            scope=scope,
        )
        notifications_scrubbed = int(getattr(notif_res, "rowcount", 0) or 0)

        # 4. Scrub IP, user-agent, AND PII inside JSONB details from audit_logs
        # (P0-C2 12.2 + P1 R0-17 + Wave 1 P1-6 + Wave 2 P2-22).
        # offboard_tenant passes _skip_audit_scrub=True to execute a single
        # consolidated scan across all offboarded users instead of N full scans.
        audit_logs_anonymized = (
            0
            if _skip_audit_scrub
            else await self._scrub_audit_logs_for_users(
                user_identities=[(user_id, old_email, old_username)],
                scoped_tenant_ids={tenant_id, *extra_tenant_ids},
                actor_ref=actor_ref,
            )
        )

        # 5. Count retained financial ledgers (BillingRecord & UserSubscription stay untouched).
        billing_retained = int(
            (
                await execute_scoped(
                    select(func.count()).select_from(BillingRecord).where(BillingRecord.user_id == user_id),
                    db=self.db,
                    model=BillingRecord,
                    scope=scope,
                )
            ).scalar_one()
        )
        subs_retained = int(
            (
                await execute_scoped(
                    select(func.count()).select_from(UserSubscription).where(UserSubscription.user_id == user_id),
                    db=self.db,
                    model=UserSubscription,
                    scope=scope,
                )
            ).scalar_one()
        )

        summary = {
            "user_id": user_id,
            "tenant_id": tenant_id,
            "anonymized_at": now,
            "anonymized_email": anon_email,
            "credentials_revoked": credentials_revoked,
            "files_deleted": files_deleted,
            "notifications_scrubbed": notifications_scrubbed,
            "audit_logs_anonymized": audit_logs_anonymized,
            "billing_records_retained": billing_retained,
            "subscriptions_retained": subs_retained,
        }
        side_effect = _DeferredAnonymizeSideEffect(
            user_id=user_id,
            tenant_id=tenant_id,
            old_username=old_username,
            old_email=old_email,
            token_version=user.token_version,
            actor_user_id=actor_user_id,
            reason=reason,
            summary=summary,
            extra_tenant_ids=extra_tenant_ids,
            storage_paths=user_storage_paths,
            api_key_hashes=user_api_key_hashes,
        )

        if commit:
            await self.db.commit()
            await self._run_deferred_side_effect(side_effect)
        elif _deferred_side_effects is not None:
            _deferred_side_effects.append(side_effect)
        else:
            await self._run_deferred_side_effect(side_effect)

        return summary

    async def _run_deferred_side_effect(self, effect: _DeferredAnonymizeSideEffect) -> None:
        """Dispatch a typed ``_DeferredAnonymizeSideEffect`` to ``_post_anonymize_side_effects``."""
        await self._post_anonymize_side_effects(
            user_id=effect.user_id,
            tenant_id=effect.tenant_id,
            old_username=effect.old_username,
            old_email=effect.old_email,
            token_version=effect.token_version,
            actor_user_id=effect.actor_user_id,
            reason=effect.reason,
            summary=effect.summary,
            extra_tenant_ids=effect.extra_tenant_ids,
            storage_paths=effect.storage_paths,
            api_key_hashes=effect.api_key_hashes,
        )

    async def export_tenant_data(
        self,
        *,
        tenant_id: UUID,
        actor_user_id: int | None = None,
    ) -> dict[str, Any]:
        """Export a portable JSON bundle of a tenant's workspace data (zero secrets/hashes)."""
        actor_ref = str(actor_user_id) if actor_user_id is not None else None
        async with bypass_rls(self.db, reason="GDPR tenant data portability export", user_id=actor_ref):
            tenant = await self.db.get(Tenant, tenant_id)
            if tenant is None:
                raise ModelNotFoundError("Tenant", tenant_id)

            users = list(
                (await self.db.execute(select(User).where(User.tenant_id == tenant_id))).scalars().all()
            )
            plans = list(
                (
                    await self.db.execute(
                        select(SubscriptionPlan).where(SubscriptionPlan.tenant_id == tenant_id)
                    )
                )
                .scalars()
                .all()
            )
            subs = list(
                (
                    await self.db.execute(
                        select(UserSubscription).where(UserSubscription.tenant_id == tenant_id)
                    )
                )
                .scalars()
                .all()
            )
            records = list(
                (
                    await self.db.execute(
                        select(BillingRecord).where(BillingRecord.tenant_id == tenant_id)
                    )
                )
                .scalars()
                .all()
            )
            files = list(
                (await self.db.execute(select(File).where(File.tenant_id == tenant_id))).scalars().all()
            )
            webhooks = list(
                (
                    await self.db.execute(
                        select(WebhookEndpoint).where(WebhookEndpoint.tenant_id == tenant_id)
                    )
                )
                .scalars()
                .all()
            )
            overrides = list(
                (
                    await self.db.execute(
                        select(FeatureFlagOverride).where(FeatureFlagOverride.tenant_id == tenant_id)
                    )
                )
                .scalars()
                .all()
            )
            audits = list(
                (
                    await self.db.execute(
                        select(AuditLog)
                        .where(AuditLog.tenant_id == tenant_id)
                        .order_by(AuditLog.created_at.desc())
                        .limit(_AUDIT_EXPORT_LIMIT)
                    )
                )
                .scalars()
                .all()
            )

        exported_at = datetime.now(UTC)
        bundle: dict[str, Any] = {
            "schema_version": "1.0",
            "exported_at": exported_at,
            "tenant": {
                "id": str(tenant.id),
                "name": tenant.name,
                "slug": tenant.slug,
                "is_active": tenant.is_active,
                "storage_usage_bytes": tenant.storage_usage_bytes,
                "file_count": tenant.file_count,
                "created_at": _iso(tenant.created_at),
            },
            "users": [
                {
                    "id": u.id,
                    "uuid": str(u.uuid),
                    "name": u.name,
                    "username": u.username,
                    "email": u.email,
                    "is_active": u.is_active,
                    "is_deleted": u.is_deleted,
                    "created_at": _iso(u.created_at),
                }
                for u in users
            ],
            "subscription_plans": [
                {"id": p.id, "name": p.name, "is_active": p.is_active} for p in plans
            ],
            "subscriptions": [
                {
                    "id": s.id,
                    "user_id": s.user_id,
                    "status": s.status,
                    "billing_interval": s.billing_interval,
                    "current_period_start": _iso(s.current_period_start),
                    "current_period_end": _iso(s.current_period_end),
                }
                for s in subs
            ],
            "billing_records": [
                {
                    "id": r.id,
                    "user_id": r.user_id,
                    "amount_cents": r.amount_cents,
                    "currency": r.currency,
                    "status": r.status,
                    "created_at": _iso(r.created_at),
                }
                for r in records
            ],
            "files": [
                {
                    "id": f.id,
                    "original_name": f.original_name,
                    "mime_type": f.mime_type,
                    "size_bytes": f.size_bytes,
                    "created_at": _iso(f.created_at),
                }
                for f in files
            ],
            "webhook_endpoints": [
                {
                    "id": str(w.id),
                    "url": w.url,
                    "event_type": w.event_type,
                    "is_active": w.is_active,
                }
                for w in webhooks
            ],
            "feature_flag_overrides": [
                {
                    "feature_flag_id": o.feature_flag_id,
                    "custom_value": o.custom_value,
                    "reason": o.reason,
                }
                for o in overrides
            ],
            "audit_logs": [
                {
                    "id": str(a.id),
                    "user_id": a.user_id,
                    "action": a.action,
                    "entity_type": a.entity_type,
                    "entity_id": a.entity_id,
                    "created_at": _iso(a.created_at),
                }
                for a in audits
            ],
        }

        await audit(
            action="gdpr.tenant_data_exported",
            entity_type="tenant",
            entity_id=str(tenant_id),
            tenant_id=tenant_id,
            user_id=actor_user_id,
            details={"user_count": len(users), "billing_record_count": len(records)},
            guarantee=AuditGuarantee.BEST_EFFORT,
        )
        return bundle

    async def offboard_tenant(
        self,
        *,
        tenant_id: UUID,
        actor_user_id: int | None = None,
        reason: str = "gdpr_tenant_offboarding",
    ) -> dict[str, Any]:
        """Deactivate tenant, anonymize all users, purge pending invitations, and stage outbox event."""
        actor_ref = str(actor_user_id) if actor_user_id is not None else None
        deferred_side_effects: list[_DeferredAnonymizeSideEffect] = []
        now = datetime.now(UTC)

        async with bypass_rls(self.db, reason="GDPR tenant offboarding", user_id=actor_ref):
            tenant = await self.db.get(Tenant, tenant_id)
            if tenant is None:
                raise ModelNotFoundError("Tenant", tenant_id)

            tenant_slug = tenant.slug

            # 1. Deactivate tenant.
            tenant.is_active = False
            tenant.updated_at = now

            # 2. Remove pending/historical invitations (contain invitee email PII).
            inv_res = await self.db.execute(
                delete(TenantInvitation).where(TenantInvitation.tenant_id == tenant_id)
            )
            invitations_removed = int(getattr(inv_res, "rowcount", 0) or 0)

            # 3. Anonymize every user belonging to the tenant (without per-user commit),
            # deferring audit_logs ILIKE scrubbing into ONE consolidated pass (Wave 2 P2-22 / R1-72).
            users = list(
                (await self.db.execute(select(User).where(User.tenant_id == tenant_id))).scalars().all()
            )
            users_anonymized = 0
            offboarded_user_identities: list[tuple[int, str, str, frozenset[UUID]]] = []
            for u in users:
                if not u.is_deleted or not u.email.endswith("@anonymized.invalid"):
                    old_email = u.email
                    old_username = u.username
                    before_len = len(deferred_side_effects)
                    await self.anonymize_user(
                        user_id=u.id,
                        tenant_id=tenant_id,
                        actor_user_id=actor_user_id,
                        reason=reason,
                        commit=False,
                        _deferred_side_effects=deferred_side_effects,
                        _skip_audit_scrub=True,
                    )
                    user_extra_tids: list[UUID] = (
                        deferred_side_effects[-1].extra_tenant_ids
                        if len(deferred_side_effects) > before_len
                        else []
                    )
                    offboarded_user_identities.append(
                        (u.id, old_email, old_username, frozenset({tenant_id, *user_extra_tids}))
                    )
                    users_anonymized += 1

            audit_logs_anonymized = 0
            if offboarded_user_identities:
                audit_logs_anonymized = await self._scrub_audit_logs_for_users(
                    user_identities=offboarded_user_identities,
                    actor_ref=actor_ref,
                )

            # 3b. P0-C2 (12.1): Delete any remaining tenant File rows (e.g. external/deleted
            # uploaders), reset tenant storage counters, and collect paths for post-commit purge.
            remaining_files = list(
                (
                    await self.db.execute(
                        select(File.storage_path).where(File.tenant_id == tenant_id)
                    )
                )
                .scalars()
                .all()
            )
            remaining_storage_paths = [p for p in remaining_files if p]
            if remaining_files:
                await self.db.execute(delete(File).where(File.tenant_id == tenant_id))
            tenant.file_count = 0
            tenant.storage_usage_bytes = 0

            # 3c. P0-C2 (12.2): Purge external multi-org members' memberships, roles, and API keys
            # scoped to this offboarded tenant, disable all WebhookEndpoints, and delete
            # TenantSSOProvider rows so globally-unique email_domains are released.
            ext_member_ids = list(
                (
                    await self.db.execute(
                        select(TenantMembership.user_id).where(TenantMembership.tenant_id == tenant_id)
                    )
                )
                .scalars()
                .all()
            )
            ext_role_user_ids = list(
                (await self.db.execute(select(UserRole.user_id).where(UserRole.tenant_id == tenant_id)))
                .scalars()
                .all()
            )
            external_affected_user_ids = sorted({int(uid) for uid in (*ext_member_ids, *ext_role_user_ids)})

            remaining_api_key_hashes = [
                str(h)
                for h in (
                    await self.db.execute(select(APIKey.hashed_key).where(APIKey.tenant_id == tenant_id))
                )
                .scalars()
                .all()
                if h
            ]
            await self.db.execute(delete(UserRole).where(UserRole.tenant_id == tenant_id))
            await self.db.execute(delete(TenantMembership).where(TenantMembership.tenant_id == tenant_id))
            await self.db.execute(delete(APIKey).where(APIKey.tenant_id == tenant_id))
            await self.db.execute(delete(IdempotencyKey).where(IdempotencyKey.tenant_id == tenant_id))
            await self.db.execute(
                update(WebhookEndpoint)
                .where(WebhookEndpoint.tenant_id == tenant_id)
                .values(is_active=False, updated_at=now)
            )
            await self.db.execute(delete(TenantSSOProvider).where(TenantSSOProvider.tenant_id == tenant_id))

            # 4. Count retained financial and compliance ledgers.
            billing_retained = int(
                (
                    await self.db.execute(
                        select(func.count())
                        .select_from(BillingRecord)
                        .where(BillingRecord.tenant_id == tenant_id)
                    )
                ).scalar_one()
            )
            audit_retained = int(
                (
                    await self.db.execute(
                        select(func.count()).select_from(AuditLog).where(AuditLog.tenant_id == tenant_id)
                    )
                ).scalar_one()
            )

            # 5. Stage durable outbox event inside the same ACID transaction.
            await enqueue_outbox_event(
                self.db,
                event_name="tenant.offboarded",
                payload={
                    "tenant_id": str(tenant_id),
                    "slug": tenant_slug,
                    "reason": reason,
                    "users_anonymized": users_anonymized,
                    "offboarded_at": now.isoformat(),
                },
                tenant_id=tenant_id,
                priority=EventPriority.CRITICAL,
                # P1-5 (12.3): Deterministic idempotency_key (no per-second timestamp)
                # so retries >1s apart deduplicate cleanly on the outbox unique index.
                idempotency_key=f"tenant:offboard:{tenant_id}",
            )
            await self.db.commit()

        # 6. Execute deferred per-user cache invalidation, storage purges & audits ONLY after commit.
        for side_effect in deferred_side_effects:
            await self._run_deferred_side_effect(side_effect)

        if remaining_api_key_hashes:
            await self._tombstone_api_keys(remaining_api_key_hashes)

        if remaining_storage_paths:
            await self._purge_physical_storage_objects(
                tenant_id, remaining_storage_paths, actor_user_id=actor_user_id
            )

        for ext_uid in external_affected_user_ids:
            try:
                await invalidate_user_permissions_cache(ext_uid, tenant_id)
            except (RedisError, OSError, RuntimeError, TimeoutError) as exc:
                logger.warning(
                    "gdpr_offboard_external_rbac_invalidation_failed",
                    tenant_id=str(tenant_id),
                    user_id=ext_uid,
                    error=str(exc),
                )

        await self._invalidate_webhook_endpoints_cache(tenant_id)

        # 7. Best-effort tenant L1/L2 cache invalidation.
        try:
            from src.app.modules.tenants import TenantService

            await TenantService(self.db).invalidate_tenant_cache(tenant_id, slug=tenant_slug)
        except (RedisError, OSError, RuntimeError, TimeoutError) as exc:
            logger.warning("gdpr_offboard_tenant_cache_invalidation_failed", tenant_id=str(tenant_id), error=str(exc))

        await audit(
            action="gdpr.tenant_offboarded",
            entity_type="tenant",
            entity_id=str(tenant_id),
            tenant_id=tenant_id,
            user_id=actor_user_id,
            details={
                "reason": reason,
                "users_anonymized": users_anonymized,
                "invitations_removed": invitations_removed,
                "billing_records_retained": billing_retained,
                "audit_logs_retained": audit_retained,
                "audit_logs_anonymized": audit_logs_anonymized,
            },
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

        return {
            "tenant_id": tenant_id,
            "slug": tenant_slug,
            "offboarded_at": now,
            "is_active": False,
            "users_anonymized": users_anonymized,
            "invitations_removed": invitations_removed,
            "billing_records_retained": billing_retained,
            "audit_logs_retained": audit_retained,
            "audit_logs_anonymized": audit_logs_anonymized,
        }


def get_gdpr_service(db: AsyncSession) -> GDPRService:
    """Factory for ``GDPRService``."""
    return GDPRService(db)


__all__ = ["GDPRService", "get_gdpr_service"]
