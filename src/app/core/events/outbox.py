"""PostgreSQL Transactional Outbox for business-critical events (P4.4.2).

Guarantees ACID atomicity between business-state mutations and event dispatch:
callers call :func:`enqueue_outbox_event` on the SAME ``AsyncSession`` as their
domain writes (without committing). If the business transaction rolls back, the
outbox row rolls back with it; if it commits, the periodic ARQ relay
(:func:`drain_outbox_batch` via ``drain_outbox_events_task``) delivers the event
even if Redis was unreachable at commit time.
"""

from __future__ import annotations

import math
import time
import uuid as uuid_pkg
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, case, delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from uuid6 import uuid7

from src.app.core.db.database import Base
from src.app.core.events.priority import EventPriority
from src.app.core.json_utils import json_dumps, json_loads
from src.app.core.logger import get_logger
from src.app.core.security.encryption import DecryptionError, EncryptionError
from src.app.core.tenancy.context import get_current_tenant
from src.app.core.tenancy.lifecycle import bind_tenant, fabricate_job_tenant, preserved_tenant
from src.app.shared.exceptions import ServiceUnavailableError

if TYPE_CHECKING:
    from src.app.core.security.encryption import CredentialEncryption

logger = get_logger(__name__)

# Sentinel tenant UUID for system-level events (matches 01_foundation.py seed row).
SYSTEM_TENANT_UUID = UUID("00000000-0000-0000-0000-000000000000")

OUTBOX_DEFAULT_MAX_ATTEMPTS = 5
# P1-4 (13.3): Smaller default batch size (20 vs 100) + wall-clock budget
# (< 60s ARQ timeout) prevents holding FOR UPDATE SKIP LOCKED across slow
# dispatches until the worker times out and rolls back published rows.
OUTBOX_DEFAULT_BATCH_SIZE = 20
OUTBOX_DEFAULT_MAX_DURATION_SECONDS = 40.0
OUTBOX_BASE_RETRY_DELAY_SECONDS = 30
OUTBOX_MAX_RETRY_DELAY_SECONDS = 3600
OUTBOX_PUBLISHED_RETENTION_DAYS = 7
OUTBOX_DEAD_LETTER_RETENTION_DAYS = 30
OUTBOX_STALE_PENDING_THRESHOLD_SECONDS = 300

# P0-7: Protect live auth/invitation token URLs and secrets persisted inside
# outbox_events.payload["context"] — encrypted at rest while PENDING, decrypted
# at relay time, and scrubbed to "[REDACTED]" upon PUBLISHED or DEAD_LETTERED.
_SENSITIVE_CONTEXT_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "reset_link",
        "magic_link_url",
        "invite_url",
        "verification_link",
        "verify_url",
        "token",
        "raw_token",
        "secret",
        "password",
        "code",
        "otp",
        "api_key",
    }
)
_SENSITIVE_CONTEXT_SUFFIXES: tuple[str, ...] = ("_token", "_secret")
_ENCRYPTED_VALUE_MARKER = "__outbox_enc__"
_ENCRYPTED_JSON_MARKER = "__outbox_enc_json__"
_REDACTED_PLACEHOLDER = "[REDACTED]"


def _is_sensitive_context_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in _SENSITIVE_CONTEXT_EXACT_KEYS or lowered.endswith(_SENSITIVE_CONTEXT_SUFFIXES)


def _resolve_outbox_encryptor() -> CredentialEncryption | None:
    """Resolve Fernet encryptor for outbox protection; fail-closed outside local."""
    from src.app.core.config import EnvironmentOption, settings
    from src.app.core.security.encryption import get_encryption

    try:
        return get_encryption()
    except (ValueError, EncryptionError) as exc:
        if settings.env.ENVIRONMENT == EnvironmentOption.LOCAL:
            logger.warning("outbox_payload_encryption_skipped_local_no_key", error=str(exc))
            return None
        raise ServiceUnavailableError(
            "Outbox payload encryption is unavailable; check ENCRYPTION_KEY configuration."
        ) from exc


def protect_outbox_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Recursively encrypt sensitive fields inside ``payload['context']`` at rest (P0-7 + Wave 2 P2-19)."""
    protected = dict(payload)
    context = protected.get("context")
    if not isinstance(context, dict):
        return protected

    encryption: CredentialEncryption | None = None
    encryption_checked = False

    def _encrypt_str(val: str) -> Any:
        nonlocal encryption, encryption_checked
        if not val or val == _REDACTED_PLACEHOLDER:
            return val
        if not encryption_checked:
            encryption = _resolve_outbox_encryptor()
            encryption_checked = True
        if encryption is None:
            return val
        try:
            return {_ENCRYPTED_VALUE_MARKER: encryption.encrypt_column(val)}
        except EncryptionError as exc:
            raise ServiceUnavailableError("Failed to encrypt sensitive outbox payload.") from exc

    def _encrypt_scalar_json(val: int | float) -> Any:
        nonlocal encryption, encryption_checked
        if isinstance(val, float) and not math.isfinite(val):
            raise ValueError("Sensitive outbox scalar must be a finite number.")
        if not encryption_checked:
            encryption = _resolve_outbox_encryptor()
            encryption_checked = True
        if encryption is None:
            return val
        try:
            encoded = json_dumps(val, as_str=True)
        except TypeError as exc:
            raise ValueError("Sensitive outbox scalar cannot be JSON-encoded.") from exc
        try:
            return {
                _ENCRYPTED_VALUE_MARKER: encryption.encrypt_column(encoded),
                _ENCRYPTED_JSON_MARKER: True,
            }
        except EncryptionError as exc:
            raise ServiceUnavailableError("Failed to encrypt sensitive outbox payload.") from exc

    def _walk(node: Any, *, under_sensitive: bool) -> Any:
        if isinstance(node, dict):
            if _ENCRYPTED_VALUE_MARKER in node:
                return dict(node)
            out: dict[str, Any] = {}
            for k, v in node.items():
                is_sens = under_sensitive or (isinstance(k, str) and _is_sensitive_context_key(k))
                out[k] = _walk(v, under_sensitive=is_sens)
            return out
        if isinstance(node, list):
            return [_walk(item, under_sensitive=under_sensitive) for item in node]
        if under_sensitive and isinstance(node, str):
            return _encrypt_str(node)
        if under_sensitive and isinstance(node, int | float) and not isinstance(node, bool):
            return _encrypt_scalar_json(node)
        return node

    protected["context"] = _walk(context, under_sensitive=False)
    return protected


def unprotect_outbox_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Recursively decrypt protected ``payload['context']`` entries for live event relay (P0-7 + Wave 2 P2-19)."""
    unprotected = dict(payload)
    context = unprotected.get("context")
    if not isinstance(context, dict):
        return unprotected

    encryption: CredentialEncryption | None = None

    def _walk(node: Any) -> Any:
        nonlocal encryption
        if isinstance(node, dict):
            enc_val = node.get(_ENCRYPTED_VALUE_MARKER)
            is_typed_json = node.get(_ENCRYPTED_JSON_MARKER) is True
            if isinstance(enc_val, str) and (len(node) == 1 or (len(node) == 2 and is_typed_json)):
                if encryption is None:
                    from src.app.core.security.encryption import get_encryption

                    encryption = get_encryption()
                decrypted = encryption.decrypt_column(enc_val)
                return json_loads(decrypted) if is_typed_json else decrypted
            return {k: _walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_walk(item) for item in node]
        return node

    unprotected["context"] = _walk(context)
    return unprotected


def scrub_outbox_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Recursively redact sensitive/encrypted ``payload['context']`` fields once terminal (P0-7 + Wave 2 P2-19)."""
    scrubbed = dict(payload)
    context = scrubbed.get("context")
    if not isinstance(context, dict):
        return scrubbed

    def _walk(node: Any, *, under_sensitive: bool) -> Any:
        if isinstance(node, dict):
            if _ENCRYPTED_VALUE_MARKER in node:
                return _REDACTED_PLACEHOLDER
            out: dict[str, Any] = {}
            for k, v in node.items():
                is_sens = under_sensitive or (isinstance(k, str) and _is_sensitive_context_key(k))
                out[k] = _walk(v, under_sensitive=is_sens)
            return out
        if isinstance(node, list):
            return [_walk(item, under_sensitive=under_sensitive) for item in node]
        if under_sensitive:
            return _REDACTED_PLACEHOLDER
        return node

    scrubbed["context"] = _walk(context, under_sensitive=False)
    return scrubbed


class OutboxStatus(StrEnum):
    """Lifecycle states of a transactional outbox row."""

    PENDING = "pending"
    PUBLISHED = "published"
    DEAD_LETTERED = "dead_lettered"


class OutboxEvent(Base, kw_only=True):
    """ACID transactional outbox row drained by the ARQ relay worker."""

    __tablename__ = "outbox_events"

    id: Mapped[uuid_pkg.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        insert_default=uuid7,
        server_default=text("gen_random_uuid()"),
        init=False,
    )
    tenant_id: Mapped[uuid_pkg.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_name: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default_factory=dict)
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default=EventPriority.NORMAL.value)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default=OutboxStatus.PENDING.value)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=OUTBOX_DEFAULT_MAX_ATTEMPTS)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default_factory=lambda: datetime.now(UTC),
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default_factory=lambda: datetime.now(UTC),
        init=False,
    )

    __table_args__ = (
        Index(
            "idx_outbox_events_pending_due",
            "next_attempt_at",
            "created_at",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "idx_outbox_events_published_at",
            "published_at",
            postgresql_where=text("status = 'published'"),
        ),
        Index(
            "idx_outbox_events_dead_lettered_created",
            "created_at",
            postgresql_where=text("status = 'dead_lettered'"),
        ),
        Index(
            "uq_outbox_events_idempotency_key",
            "tenant_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("idx_outbox_events_tenant_created", "tenant_id", "created_at"),
    )


@dataclass(frozen=True, slots=True)
class OutboxDrainResult:
    """Summary counters for one outbox relay batch."""

    claimed: int = 0
    published: int = 0
    retried: int = 0
    dead_lettered: int = 0


@dataclass(frozen=True, slots=True)
class OutboxHealthSnapshot:
    """Aggregate backlog and dead-letter health metrics for ``outbox_events``."""

    pending_count: int = 0
    stale_pending_count: int = 0
    dead_lettered_count: int = 0
    oldest_pending_age_seconds: float | None = None


def _ensure_utc(dt: datetime) -> datetime:
    """Normalize timestamps to timezone-aware UTC (defensive against naive caller/SQLite values)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _resolve_outbox_tenant_id(tenant_id: UUID | str | None) -> UUID:
    if isinstance(tenant_id, UUID):
        return tenant_id
    if isinstance(tenant_id, str) and tenant_id.strip():
        return UUID(tenant_id.strip())
    active = get_current_tenant()
    if active is not None and getattr(active, "id", None) is not None:
        return UUID(str(active.id))
    return SYSTEM_TENANT_UUID


def _backoff_delay_seconds(attempts: int) -> int:
    """Bounded exponential backoff in seconds (30s, 60s, 120s, 240s, ... capped at 1h)."""
    exponent = max(0, attempts - 1)
    return int(min(OUTBOX_BASE_RETRY_DELAY_SECONDS * (2**exponent), OUTBOX_MAX_RETRY_DELAY_SECONDS))


async def enqueue_outbox_event(
    db: AsyncSession,
    *,
    event_name: str,
    payload: dict[str, Any],
    tenant_id: UUID | str | None = None,
    priority: EventPriority | str = EventPriority.NORMAL,
    idempotency_key: str | None = None,
    max_attempts: int = OUTBOX_DEFAULT_MAX_ATTEMPTS,
) -> OutboxEvent:
    """Stage an ``OutboxEvent`` inside the caller's open transaction (does NOT commit).

    If ``idempotency_key`` already exists in ``outbox_events``, returns the
    existing row without inserting a duplicate.
    """
    resolved_tenant = _resolve_outbox_tenant_id(tenant_id)
    if idempotency_key:
        existing = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.tenant_id == resolved_tenant,
                    OutboxEvent.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing

    priority_val = priority.value if isinstance(priority, EventPriority) else str(priority).upper()
    row = OutboxEvent(
        tenant_id=resolved_tenant,
        event_name=event_name,
        payload=protect_outbox_payload(payload),
        priority=priority_val,
        idempotency_key=idempotency_key,
        max_attempts=max(1, max_attempts),
    )
    if idempotency_key:
        try:
            async with db.begin_nested():
                db.add(row)
                await db.flush()
            return row
        except IntegrityError:
            existing = (
                await db.execute(
                    select(OutboxEvent).where(
                        OutboxEvent.tenant_id == resolved_tenant,
                        OutboxEvent.idempotency_key == idempotency_key,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing
            raise
    db.add(row)
    return row


OutboxPublisher = Callable[[str, dict[str, Any], EventPriority], Awaitable[None]]


async def _default_publish(event_name: str, payload: dict[str, Any], priority: EventPriority) -> None:
    from src.app.core.events import event_bus

    if not event_bus.get_handlers(event_name):
        raise RuntimeError(f"No event handler registered for {event_name!r}")
    outbox_id = payload.get("_outbox_id")
    event_id = str(outbox_id) if outbox_id else None
    await event_bus.publish_strict(event_name, payload, priority=priority, event_id=event_id)


async def drain_outbox_batch(
    db: AsyncSession,
    *,
    batch_size: int = OUTBOX_DEFAULT_BATCH_SIZE,
    publisher: OutboxPublisher | None = None,
    now: datetime | None = None,
    max_duration_seconds: float = OUTBOX_DEFAULT_MAX_DURATION_SECONDS,
) -> OutboxDrainResult:
    """Claim due ``pending`` outbox rows with ``FOR UPDATE SKIP LOCKED`` and relay them.

    Intended to run inside an audited RLS bypass context (ARQ relay cron).
    Commits once per batch after updating row statuses and retry schedules,
    stopping cleanly before ``max_duration_seconds`` so ARQ timeouts never
    roll back already-published rows.
    """
    current_time = _ensure_utc(now) if now is not None else datetime.now(UTC)
    publish_fn = publisher or _default_publish
    deadline = time.monotonic() + max_duration_seconds if max_duration_seconds > 0 else None

    stmt = (
        select(OutboxEvent)
        .where(
            OutboxEvent.status == OutboxStatus.PENDING.value,
            OutboxEvent.next_attempt_at <= current_time,
        )
        .order_by(OutboxEvent.next_attempt_at.asc(), OutboxEvent.created_at.asc())
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    if not rows:
        return OutboxDrainResult()

    processed = 0
    published = 0
    retried = 0
    dead_lettered = 0

    for row in rows:
        if processed > 0 and deadline is not None and time.monotonic() >= deadline:
            logger.warning(
                "outbox_drain_time_budget_reached",
                claimed=len(rows),
                processed=processed,
                max_duration_seconds=max_duration_seconds,
            )
            break

        processed += 1
        row.attempts += 1
        try:
            priority_enum = EventPriority(str(row.priority).upper())
        except ValueError:
            priority_enum = EventPriority.NORMAL

        try:
            # P0-2 (R2-59): Decrypt inside the per-row fault-isolation boundary so a
            # DecryptionError or corrupt/unreadable payload retries or dead-letters
            # this row without aborting the batch and rolling back published rows.
            envelope_payload = unprotect_outbox_payload(dict(row.payload or {}))
            # P1 (R0-18): Always stamp the authoritative outbox row id so a recycled
            # payload carrying a prior `_outbox_id` cannot collide in Redis dedup.
            envelope_payload["_outbox_id"] = str(row.id)
            if row.idempotency_key:
                envelope_payload.setdefault("_idempotency_key", row.idempotency_key)
            if row.tenant_id != SYSTEM_TENANT_UUID and not envelope_payload.get("tenant_id"):
                envelope_payload["tenant_id"] = str(row.tenant_id)

            with preserved_tenant():
                if row.tenant_id != SYSTEM_TENANT_UUID:
                    bind_tenant(fabricate_job_tenant(row.tenant_id))
                await publish_fn(row.event_name, envelope_payload, priority_enum)
            row.status = OutboxStatus.PUBLISHED.value
            row.published_at = current_time
            row.last_error = None
            row.payload = scrub_outbox_payload(row.payload or {})
            published += 1
        except Exception as exc:
            err_prefix = "payload_decrypt_failed: " if isinstance(exc, DecryptionError) else ""
            row.last_error = f"{err_prefix}{exc}"[:1000]
            if row.attempts >= row.max_attempts:
                row.status = OutboxStatus.DEAD_LETTERED.value
                row.payload = scrub_outbox_payload(row.payload or {})
                dead_lettered += 1
                logger.error(
                    "outbox_event_dead_lettered",
                    outbox_id=str(row.id),
                    event_name=row.event_name,
                    attempts=row.attempts,
                    error=row.last_error,
                )
            else:
                delay = _backoff_delay_seconds(row.attempts)
                row.next_attempt_at = current_time + timedelta(seconds=delay)
                retried += 1
                logger.warning(
                    "outbox_event_retry_scheduled",
                    outbox_id=str(row.id),
                    event_name=row.event_name,
                    attempts=row.attempts,
                    retry_in_seconds=delay,
                    error=row.last_error,
                )

    await db.commit()
    return OutboxDrainResult(
        claimed=processed,
        published=published,
        retried=retried,
        dead_lettered=dead_lettered,
    )


async def get_outbox_health_snapshot(
    db: AsyncSession,
    *,
    stale_after_seconds: int = OUTBOX_STALE_PENDING_THRESHOLD_SECONDS,
    now: datetime | None = None,
) -> OutboxHealthSnapshot:
    """Collect single-query aggregate backlog and dead-letter counts for ``outbox_events``."""
    if stale_after_seconds < 0:
        raise ValueError("stale_after_seconds must be >= 0")
    current_time = _ensure_utc(now) if now is not None else datetime.now(UTC)
    stale_cutoff = current_time - timedelta(seconds=stale_after_seconds)

    stmt = select(
        func.coalesce(func.sum(case((OutboxEvent.status == OutboxStatus.PENDING.value, 1), else_=0)), 0),
        func.coalesce(
            func.sum(
                case(
                    (
                        (OutboxEvent.status == OutboxStatus.PENDING.value)
                        & (OutboxEvent.next_attempt_at <= stale_cutoff),
                        1,
                    ),
                    else_=0,
                )
            ),
            0,
        ),
        func.coalesce(func.sum(case((OutboxEvent.status == OutboxStatus.DEAD_LETTERED.value, 1), else_=0)), 0),
        func.min(case((OutboxEvent.status == OutboxStatus.PENDING.value, OutboxEvent.created_at), else_=None)),
    ).where(OutboxEvent.status.in_((OutboxStatus.PENDING.value, OutboxStatus.DEAD_LETTERED.value)))
    row = (await db.execute(stmt)).one()
    pending_count = int(row[0] or 0)
    stale_pending_count = int(row[1] or 0)
    dead_lettered_count = int(row[2] or 0)
    oldest_created = row[3]

    oldest_pending_age_seconds: float | None = None
    if isinstance(oldest_created, str):
        oldest_created = datetime.fromisoformat(oldest_created)
    if isinstance(oldest_created, datetime):
        if oldest_created.tzinfo is None:
            oldest_created = oldest_created.replace(tzinfo=UTC)
        oldest_pending_age_seconds = round(max(0.0, (current_time - oldest_created).total_seconds()), 2)

    return OutboxHealthSnapshot(
        pending_count=pending_count,
        stale_pending_count=stale_pending_count,
        dead_lettered_count=dead_lettered_count,
        oldest_pending_age_seconds=oldest_pending_age_seconds,
    )


async def _purge_outbox_rows_by_cutoff(
    db: AsyncSession,
    *,
    status: OutboxStatus,
    cutoff: datetime,
    batch_size: int,
    max_duration_seconds: float,
    use_published_at: bool,
) -> int:
    """Delete terminal outbox rows matching ``status`` older than ``cutoff`` in bounded chunks."""
    effective_batch = max(1, int(batch_size))
    deadline = time.monotonic() + max_duration_seconds if max_duration_seconds > 0 else None

    total_removed = 0
    batches_run = 0
    while True:
        if batches_run > 0 and deadline is not None and time.monotonic() >= deadline:
            logger.warning(
                "outbox_purge_time_budget_reached",
                status=status.value,
                removed=total_removed,
                max_duration_seconds=max_duration_seconds,
            )
            break

        age_predicate = (
            or_(
                OutboxEvent.published_at < cutoff,
                (OutboxEvent.published_at.is_(None)) & (OutboxEvent.created_at < cutoff),
            )
            if use_published_at
            else (OutboxEvent.created_at < cutoff)
        )
        id_stmt = (
            select(OutboxEvent.id)
            .where(
                OutboxEvent.status == status.value,
                age_predicate,
            )
            .limit(effective_batch)
        )
        batch_ids = list((await db.execute(id_stmt)).scalars().all())
        if not batch_ids:
            break

        del_stmt = (
            delete(OutboxEvent)
            .where(
                OutboxEvent.id.in_(batch_ids),
                OutboxEvent.status == status.value,
            )
            .execution_options(synchronize_session=False)
        )
        result = await db.execute(del_stmt)
        await db.commit()
        batches_run += 1
        rowcount = getattr(result, "rowcount", None)
        removed = (
            int(rowcount)
            if isinstance(rowcount, int) and not isinstance(rowcount, bool) and rowcount >= 0
            else len(batch_ids)
        )
        total_removed += removed
        if removed == 0:
            logger.warning(
                "outbox_purge_zero_rowcount_stopping",
                status=status.value,
                batch_size=len(batch_ids),
                removed=total_removed,
            )
            break
        if len(batch_ids) < effective_batch:
            break
    return total_removed


async def purge_published_outbox_events(
    db: AsyncSession,
    *,
    retention_days: int = OUTBOX_PUBLISHED_RETENTION_DAYS,
    now: datetime | None = None,
    batch_size: int = 1000,
    max_duration_seconds: float = OUTBOX_DEFAULT_MAX_DURATION_SECONDS,
) -> int:
    """Delete published outbox rows older than ``retention_days`` in bounded chunks (P0-7 + Wave 2 P2-19)."""
    if retention_days < 1:
        raise ValueError("retention_days must be >= 1")
    current_time = _ensure_utc(now) if now is not None else datetime.now(UTC)
    cutoff = current_time - timedelta(days=retention_days)
    return await _purge_outbox_rows_by_cutoff(
        db,
        status=OutboxStatus.PUBLISHED,
        cutoff=cutoff,
        batch_size=batch_size,
        max_duration_seconds=max_duration_seconds,
        use_published_at=True,
    )


async def purge_dead_lettered_outbox_events(
    db: AsyncSession,
    *,
    retention_days: int = OUTBOX_DEAD_LETTER_RETENTION_DAYS,
    now: datetime | None = None,
    batch_size: int = 1000,
    max_duration_seconds: float = OUTBOX_DEFAULT_MAX_DURATION_SECONDS,
) -> int:
    """Delete dead-lettered outbox rows older than ``retention_days`` in bounded chunks.

    Payloads of dead-lettered rows are scrubbed on transition; bounding retention
    keeps ``outbox_events`` from growing indefinitely when consumer errors persist.
    """
    if retention_days < 1:
        raise ValueError("retention_days must be >= 1")
    current_time = _ensure_utc(now) if now is not None else datetime.now(UTC)
    cutoff = current_time - timedelta(days=retention_days)
    return await _purge_outbox_rows_by_cutoff(
        db,
        status=OutboxStatus.DEAD_LETTERED,
        cutoff=cutoff,
        batch_size=batch_size,
        max_duration_seconds=max_duration_seconds,
        use_published_at=False,
    )


__all__ = [
    "OUTBOX_BASE_RETRY_DELAY_SECONDS",
    "OUTBOX_DEAD_LETTER_RETENTION_DAYS",
    "OUTBOX_DEFAULT_BATCH_SIZE",
    "OUTBOX_DEFAULT_MAX_ATTEMPTS",
    "OUTBOX_DEFAULT_MAX_DURATION_SECONDS",
    "OUTBOX_MAX_RETRY_DELAY_SECONDS",
    "OUTBOX_PUBLISHED_RETENTION_DAYS",
    "OUTBOX_STALE_PENDING_THRESHOLD_SECONDS",
    "OutboxDrainResult",
    "OutboxEvent",
    "OutboxHealthSnapshot",
    "OutboxStatus",
    "OutboxPublisher",
    "SYSTEM_TENANT_UUID",
    "drain_outbox_batch",
    "enqueue_outbox_event",
    "get_outbox_health_snapshot",
    "protect_outbox_payload",
    "purge_dead_lettered_outbox_events",
    "purge_published_outbox_events",
    "scrub_outbox_payload",
    "unprotect_outbox_payload",
]
