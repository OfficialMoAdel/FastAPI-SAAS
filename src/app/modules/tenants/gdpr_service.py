"""GDPR data export, user anonymization, and tenant offboarding service (P4.4.3).

Implements GDPR Art. 15/20 (data portability export) and Art. 17 (right to
erasure via irreversible PII scrubbing) while preserving anonymized financial
(``billing_records``, ``user_subscriptions``) and compliance (``audit_logs``)
ledgers.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from redis.exceptions import RedisError
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.db.rls import bypass_rls
from src.app.core.db.scoped import execute_scoped
from src.app.core.events import EventPriority, enqueue_outbox_event
from src.app.core.logger import get_logger
from src.app.core.rbac.dependencies import invalidate_user_permissions_cache
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.modules.ai.models import AIChatSession, AISettings
from src.app.modules.api_keys.models import APIKey
from src.app.modules.audit_logs import AuditGuarantee, AuditLog, audit
from src.app.modules.auth.models import (
    EmailVerificationToken,
    MagicLink,
    MFAMethod,
    PasskeyCredential,
    PasswordResetToken,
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


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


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

        subs = list(
            (
                await execute_scoped(
                    select(UserSubscription).where(UserSubscription.user_id == user_id),
                    db=self.db,
                    model=UserSubscription,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        records = list(
            (
                await execute_scoped(
                    select(BillingRecord).where(BillingRecord.user_id == user_id),
                    db=self.db,
                    model=BillingRecord,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        notifs = list(
            (
                await execute_scoped(
                    select(Notification).where(Notification.user_id == user_id),
                    db=self.db,
                    model=Notification,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        files = list(
            (
                await execute_scoped(
                    select(File).where(File.user_id == user_id),
                    db=self.db,
                    model=File,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        sessions = list(
            (
                await execute_scoped(
                    select(AIChatSession).where(AIChatSession.user_id == user_id),
                    db=self.db,
                    model=AIChatSession,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )
        audits = list(
            (
                await execute_scoped(
                    select(AuditLog)
                    .where(AuditLog.user_id == user_id)
                    .order_by(AuditLog.created_at.desc())
                    .limit(_AUDIT_EXPORT_LIMIT),
                    db=self.db,
                    model=AuditLog,
                    scope=scope,
                )
            )
            .scalars()
            .all()
        )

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
    ) -> None:
        try:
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
        except (RedisError, OSError, RuntimeError, TimeoutError) as exc:
            logger.warning("gdpr_anonymize_session_invalidation_failed", user_id=user_id, error=str(exc))

        await audit(
            action="gdpr.user_anonymized",
            entity_type="user",
            entity_id=str(user_id),
            tenant_id=tenant_id,
            user_id=actor_user_id,
            details={
                "reason": reason,
                "credentials_revoked": summary["credentials_revoked"],
                "notifications_scrubbed": summary["notifications_scrubbed"],
                "audit_logs_anonymized": summary["audit_logs_anonymized"],
                "billing_records_retained": summary["billing_records_retained"],
                "subscriptions_retained": summary["subscriptions_retained"],
            },
            guarantee=AuditGuarantee.BEST_EFFORT,
        )

    async def anonymize_user(
        self,
        *,
        user_id: int,
        tenant_id: UUID,
        actor_user_id: int | None = None,
        reason: str = "gdpr_erasure",
        commit: bool = True,
        _deferred_side_effects: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Irreversibly scrub a user's PII & credentials while retaining financial/audit ledgers."""
        user_res = await self.db.execute(
            select(User).where(User.id == user_id, User.tenant_id == tenant_id)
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

        # 2. Delete preferences, memberships, RBAC grants, AI personal state, and credentials.
        await self.db.execute(delete(UserPreferences).where(UserPreferences.user_id == user_id))
        await self.db.execute(
            delete(UserRole).where(
                UserRole.tenant_id == tenant_id,
                UserRole.user_id == user_id,
            )
        )
        await self.db.execute(
            delete(TenantMembership).where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.user_id == user_id,
            )
        )
        await self.db.execute(
            delete(AIChatSession).where(
                AIChatSession.tenant_id == tenant_id,
                AIChatSession.user_id == user_id,
            )
        )
        await self.db.execute(
            delete(AISettings).where(
                AISettings.tenant_id == tenant_id,
                AISettings.user_id == user_id,
            )
        )
        await self.db.execute(
            delete(TenantInvitation).where(
                TenantInvitation.tenant_id == tenant_id,
                func.lower(TenantInvitation.email) == old_email.lower(),
            )
        )

        credentials_revoked = 0
        for cred_model in (
            MFAMethod,
            PasskeyCredential,
            MagicLink,
            PasswordResetToken,
            EmailVerificationToken,
            UserSSOConnection,
            APIKey,
        ):
            res = await self.db.execute(
                delete(cred_model).where(
                    cred_model.tenant_id == tenant_id,
                    cred_model.user_id == user_id,
                )
            )
            credentials_revoked += int(getattr(res, "rowcount", 0) or 0)

        # 3. Scrub recipient email & body from notifications while keeping delivery history.
        notif_res = await self.db.execute(
            update(Notification)
            .where(Notification.tenant_id == tenant_id, Notification.user_id == user_id)
            .values(to_email=anon_email, body=None)
        )
        notifications_scrubbed = int(getattr(notif_res, "rowcount", 0) or 0)

        # 4. Scrub IP/user-agent from audit_logs while preserving immutable compliance entries.
        audit_res = await self.db.execute(
            update(AuditLog)
            .where(AuditLog.tenant_id == tenant_id, AuditLog.user_id == user_id)
            .values(ip_address=None, user_agent=None)
        )
        audit_logs_anonymized = int(getattr(audit_res, "rowcount", 0) or 0)

        # 5. Count retained financial ledgers (BillingRecord & UserSubscription stay untouched).
        billing_retained = int(
            (
                await self.db.execute(
                    select(func.count())
                    .select_from(BillingRecord)
                    .where(BillingRecord.tenant_id == tenant_id, BillingRecord.user_id == user_id)
                )
            ).scalar_one()
        )
        subs_retained = int(
            (
                await self.db.execute(
                    select(func.count())
                    .select_from(UserSubscription)
                    .where(UserSubscription.tenant_id == tenant_id, UserSubscription.user_id == user_id)
                )
            ).scalar_one()
        )

        summary = {
            "user_id": user_id,
            "tenant_id": tenant_id,
            "anonymized_at": now,
            "anonymized_email": anon_email,
            "credentials_revoked": credentials_revoked,
            "notifications_scrubbed": notifications_scrubbed,
            "audit_logs_anonymized": audit_logs_anonymized,
            "billing_records_retained": billing_retained,
            "subscriptions_retained": subs_retained,
        }
        side_effect_ctx: dict[str, Any] = {
            "user_id": user_id,
            "tenant_id": tenant_id,
            "old_username": old_username,
            "old_email": old_email,
            "token_version": user.token_version,
            "actor_user_id": actor_user_id,
            "reason": reason,
            "summary": summary,
        }

        if commit:
            await self.db.commit()
            await self._post_anonymize_side_effects(**side_effect_ctx)
        elif _deferred_side_effects is not None:
            _deferred_side_effects.append(side_effect_ctx)
        else:
            await self._post_anonymize_side_effects(**side_effect_ctx)

        return summary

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
        deferred_side_effects: list[dict[str, Any]] = []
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

            # 3. Anonymize every user belonging to the tenant (without per-user commit).
            users = list(
                (await self.db.execute(select(User).where(User.tenant_id == tenant_id))).scalars().all()
            )
            users_anonymized = 0
            for u in users:
                if not u.is_deleted or not u.email.endswith("@anonymized.invalid"):
                    await self.anonymize_user(
                        user_id=u.id,
                        tenant_id=tenant_id,
                        actor_user_id=actor_user_id,
                        reason=reason,
                        commit=False,
                        _deferred_side_effects=deferred_side_effects,
                    )
                    users_anonymized += 1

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
                idempotency_key=f"tenant:offboard:{tenant_id}:{int(now.timestamp())}",
            )
            await self.db.commit()

        # 6. Execute deferred per-user cache invalidation & audits ONLY after DB commit succeeded.
        for side_effect_ctx in deferred_side_effects:
            await self._post_anonymize_side_effects(**side_effect_ctx)

        # 7. Best-effort tenant L1/L2 cache invalidation.
        try:
            from src.app.modules.tenants import TenantService

            await TenantService(self.db)._invalidate_tenant_cache(tenant_id, slug=tenant_slug)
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
        }


def get_gdpr_service(db: AsyncSession) -> GDPRService:
    """Factory for ``GDPRService``."""
    return GDPRService(db)


__all__ = ["GDPRService", "get_gdpr_service"]
