"""Framework-free PostgreSQL/SQLite store for HTTP Idempotency-Key claims."""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

import orjson
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.config import EnvironmentOption, settings
from src.app.core.db.pk import new_uuid7
from src.app.core.idempotency.models import IdempotencyKey, IdempotencyStatus
from src.app.core.logger import get_logger
from src.app.core.resilience.db_circuit_breaker import db_circuit_guard
from src.app.core.security.encryption import DecryptionError, EncryptionError
from src.app.shared.exceptions import (
    IdempotencyConflictError,
    IdempotencyPayloadMismatchError,
    ServiceUnavailableError,
)

if TYPE_CHECKING:
    from src.app.core.security.encryption import CredentialEncryption

logger = get_logger(__name__)

_ENCRYPTED_ENVELOPE_KEY = "__idem_enc__"
_OVERFLOW_SENTINEL_KEY = "__idem_overflow__"
_SCOPE_INDEX_ELEMENTS = (
    "tenant_id",
    "user_id",
    "http_method",
    "route_path",
    "idempotency_key",
)


class ClaimState(StrEnum):
    """Result state returned by :meth:`IdempotencyStore.acquire`."""

    ACQUIRED = "acquired"
    REPLAY = "replay"


@dataclass(frozen=True, slots=True)
class IdempotencyScope:
    """Unique tenant-, actor-, method-, and route-scoped idempotency key coordinates."""

    tenant_id: UUID
    user_id: int
    http_method: str
    route_path: str
    key: str


@dataclass(frozen=True, slots=True)
class ClaimOutcome:
    """Outcome of an idempotency acquisition attempt."""

    state: ClaimState
    record_id: UUID
    lock_token: str | None = None
    response_status: int | None = None
    response_body: Any = None
    response_media_type: str | None = None
    has_response_body: bool | None = None


def _ensure_utc(dt: datetime) -> datetime:
    """Normalize DB timestamps to timezone-aware UTC (SQLite strips tzinfo on read)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _resolve_idempotency_encryptor() -> CredentialEncryption | None:
    """Resolve Fernet encryptor for secret-bearing responses; fail-closed outside LOCAL."""
    from src.app.core.security.encryption import get_encryption

    try:
        return get_encryption()
    except (ValueError, EncryptionError) as exc:
        if settings.env.ENVIRONMENT == EnvironmentOption.LOCAL:
            logger.warning("idempotency_encryption_skipped_local_no_key", error=str(exc))
            return None
        raise ServiceUnavailableError(
            "Idempotency response encryption is unavailable; check ENCRYPTION_KEY configuration."
        ) from exc


async def _is_sqlite_session(db: AsyncSession) -> bool:
    """Detect whether ``db`` targets the SQLite dialect."""
    bind = db.bind
    if bind is not None:
        return bind.dialect.name == "sqlite"
    sync_bind = getattr(db.sync_session, "bind", None)
    if sync_bind is not None:
        dialect = getattr(sync_bind, "dialect", None)
        if dialect is not None:
            return bool(dialect.name == "sqlite")
    conn = await db.connection()
    return conn.dialect.name == "sqlite"


class IdempotencyStore:
    """Atomic acquire/complete/release/purge operations for ``idempotency_keys``."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def _try_insert_in_progress(
        self,
        *,
        scope: IdempotencyScope,
        request_hash: str,
        lock_token: str,
        now: datetime,
        expires_at: datetime,
    ) -> UUID | None:
        is_sqlite = await _is_sqlite_session(self.db)
        row_id = new_uuid7()
        values = {
            "id": row_id,
            "tenant_id": scope.tenant_id,
            "user_id": scope.user_id,
            "http_method": scope.http_method,
            "route_path": scope.route_path,
            "idempotency_key": scope.key,
            "request_hash": request_hash,
            "status": IdempotencyStatus.IN_PROGRESS.value,
            "lock_token": lock_token,
            "locked_at": now,
            "expires_at": expires_at,
            "response_status": None,
            "response_body": None,
            "response_media_type": None,
            "has_response_body": None,
            "is_encrypted": False,
            "created_at": now,
            "updated_at": now,
        }
        if is_sqlite:
            stmt = (
                sqlite_insert(IdempotencyKey)
                .values(**values)
                .on_conflict_do_nothing(index_elements=list(_SCOPE_INDEX_ELEMENTS))
                .returning(IdempotencyKey.id)
            )
        else:
            stmt = (
                pg_insert(IdempotencyKey)
                .values(**values)
                .on_conflict_do_nothing(index_elements=list(_SCOPE_INDEX_ELEMENTS))
                .returning(IdempotencyKey.id)
            )
        result = await self.db.execute(stmt)
        inserted = result.scalar_one_or_none()
        return cast(UUID | None, inserted)

    async def _select_existing(self, scope: IdempotencyScope) -> IdempotencyKey | None:
        stmt = select(IdempotencyKey).where(
            IdempotencyKey.tenant_id == scope.tenant_id,
            IdempotencyKey.user_id == scope.user_id,
            IdempotencyKey.http_method == scope.http_method,
            IdempotencyKey.route_path == scope.route_path,
            IdempotencyKey.idempotency_key == scope.key,
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def _cas_reset_expired(
        self,
        *,
        record_id: UUID,
        observed_token: str,
        request_hash: str,
        new_token: str,
        now: datetime,
        new_expires_at: datetime,
    ) -> bool:
        stmt = (
            update(IdempotencyKey)
            .where(
                IdempotencyKey.id == record_id,
                IdempotencyKey.lock_token == observed_token,
                IdempotencyKey.expires_at <= now,
            )
            .values(
                status=IdempotencyStatus.IN_PROGRESS.value,
                request_hash=request_hash,
                lock_token=new_token,
                locked_at=now,
                expires_at=new_expires_at,
                response_status=None,
                response_body=None,
                response_media_type=None,
                has_response_body=None,
                is_encrypted=False,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        result = cast(CursorResult[Any], await self.db.execute(stmt))
        return result.rowcount == 1

    async def _cas_stale_takeover(
        self,
        *,
        record_id: UUID,
        observed_token: str,
        new_token: str,
        now: datetime,
        new_expires_at: datetime,
        cutoff: datetime,
    ) -> bool:
        stmt = (
            update(IdempotencyKey)
            .where(
                IdempotencyKey.id == record_id,
                IdempotencyKey.lock_token == observed_token,
                IdempotencyKey.status == IdempotencyStatus.IN_PROGRESS.value,
                IdempotencyKey.locked_at <= cutoff,
            )
            .values(
                lock_token=new_token,
                locked_at=now,
                expires_at=new_expires_at,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        result = cast(CursorResult[Any], await self.db.execute(stmt))
        return result.rowcount == 1

    def _decode_stored_body(
        self,
        *,
        stored: Any,
        is_encrypted: bool,
        row_status: str,
        scope: IdempotencyScope,
    ) -> Any:
        if isinstance(stored, dict) and stored == {_OVERFLOW_SENTINEL_KEY: True}:
            logger.error(
                "idempotency_overflow_sentinel_hit",
                tenant_id=str(scope.tenant_id),
                route_path=scope.route_path,
                status=row_status,
            )
            raise ServiceUnavailableError(
                "Cached response exceeded storage limit and cannot be replayed safely."
            )

        if not is_encrypted:
            return stored

        from src.app.core.security.encryption import get_encryption

        try:
            if not isinstance(stored, dict):
                raise ValueError("Encrypted idempotency payload must be a JSON object.")
            ciphertext = stored[_ENCRYPTED_ENVELOPE_KEY]
            if not isinstance(ciphertext, str):
                raise ValueError("Encrypted idempotency ciphertext must be a string.")
            encryption = get_encryption()
            plaintext = encryption.decrypt_column(ciphertext)
            return orjson.loads(plaintext)
        except (ValueError, DecryptionError, KeyError, TypeError, orjson.JSONDecodeError) as exc:
            logger.warning(
                "idempotency_decryption_failed",
                tenant_id=str(scope.tenant_id),
                route_path=scope.route_path,
                error_type=type(exc).__name__,
            )
            raise ServiceUnavailableError(
                "Cached idempotency response cannot be decrypted; check encryption key configuration."
            ) from exc

    async def acquire(
        self,
        scope: IdempotencyScope,
        *,
        request_hash: str,
        ttl_seconds: int,
        lock_timeout_seconds: int,
        now: datetime | None = None,
    ) -> ClaimOutcome:
        """Atomically claim key (IN_PROGRESS), return cached REPLAY, or raise 409/422/503."""
        async with db_circuit_guard():
            for _attempt in range(2):
                current_time = _ensure_utc(now) if now is not None else datetime.now(UTC)
                new_token = secrets.token_hex(32)
                # Never let an in-progress claim expire before its lock timeout window.
                new_expires_at = current_time + timedelta(seconds=max(ttl_seconds, lock_timeout_seconds))

                inserted_id = await self._try_insert_in_progress(
                    scope=scope,
                    request_hash=request_hash,
                    lock_token=new_token,
                    now=current_time,
                    expires_at=new_expires_at,
                )
                if inserted_id is not None:
                    await self.db.commit()
                    logger.debug(
                        "idempotency_acquired",
                        tenant_id=str(scope.tenant_id),
                        route_path=scope.route_path,
                        status=IdempotencyStatus.IN_PROGRESS.value,
                    )
                    return ClaimOutcome(
                        state=ClaimState.ACQUIRED,
                        record_id=inserted_id,
                        lock_token=new_token,
                    )

                row = await self._select_existing(scope)
                if row is None:
                    continue

                # Materialize ORM columns into plain locals before any rollback()
                # (SQLAlchemy rollback expires persistent instances regardless of expire_on_commit=False).
                row_id = row.id
                row_lock_token = row.lock_token
                row_request_hash = row.request_hash
                row_status = row.status
                row_expires = _ensure_utc(row.expires_at)
                row_locked = _ensure_utc(row.locked_at)
                row_response_status = row.response_status
                row_response_body = row.response_body
                row_response_media_type = row.response_media_type
                row_has_response_body = row.has_response_body
                row_is_encrypted = row.is_encrypted

                if row_expires <= current_time:
                    reset_ok = await self._cas_reset_expired(
                        record_id=row_id,
                        observed_token=row_lock_token,
                        request_hash=request_hash,
                        new_token=new_token,
                        now=current_time,
                        new_expires_at=new_expires_at,
                    )
                    if reset_ok:
                        await self.db.commit()
                        logger.debug(
                            "idempotency_acquired",
                            tenant_id=str(scope.tenant_id),
                            route_path=scope.route_path,
                            status=IdempotencyStatus.IN_PROGRESS.value,
                        )
                        return ClaimOutcome(
                            state=ClaimState.ACQUIRED,
                            record_id=row_id,
                            lock_token=new_token,
                        )
                    await self.db.rollback()
                    logger.warning(
                        "idempotency_conflict",
                        tenant_id=str(scope.tenant_id),
                        route_path=scope.route_path,
                        status=row_status,
                        retry_after=2,
                    )
                    raise IdempotencyConflictError(idempotency_key=scope.key, retry_after=2)

                if row_request_hash != request_hash:
                    await self.db.rollback()
                    logger.warning(
                        "idempotency_payload_mismatch",
                        tenant_id=str(scope.tenant_id),
                        route_path=scope.route_path,
                        status=row_status,
                    )
                    raise IdempotencyPayloadMismatchError(idempotency_key=scope.key)

                if row_status == IdempotencyStatus.COMPLETED.value:
                    await self.db.rollback()
                    decoded_body = self._decode_stored_body(
                        stored=row_response_body,
                        is_encrypted=row_is_encrypted,
                        row_status=row_status,
                        scope=scope,
                    )
                    logger.info(
                        "idempotency_replayed",
                        tenant_id=str(scope.tenant_id),
                        route_path=scope.route_path,
                        status=row_status,
                    )
                    return ClaimOutcome(
                        state=ClaimState.REPLAY,
                        record_id=row_id,
                        response_status=row_response_status,
                        response_body=decoded_body,
                        response_media_type=row_response_media_type,
                        has_response_body=row_has_response_body,
                    )

                if (current_time - row_locked).total_seconds() < lock_timeout_seconds:
                    await self.db.rollback()
                    logger.warning(
                        "idempotency_conflict",
                        tenant_id=str(scope.tenant_id),
                        route_path=scope.route_path,
                        status=row_status,
                        retry_after=2,
                    )
                    raise IdempotencyConflictError(idempotency_key=scope.key, retry_after=2)

                cutoff = current_time - timedelta(seconds=lock_timeout_seconds)
                takeover_ok = await self._cas_stale_takeover(
                    record_id=row_id,
                    observed_token=row_lock_token,
                    new_token=new_token,
                    now=current_time,
                    new_expires_at=new_expires_at,
                    cutoff=cutoff,
                )
                if takeover_ok:
                    await self.db.commit()
                    logger.warning(
                        "idempotency_stale_takeover",
                        tenant_id=str(scope.tenant_id),
                        route_path=scope.route_path,
                        status=IdempotencyStatus.IN_PROGRESS.value,
                    )
                    return ClaimOutcome(
                        state=ClaimState.ACQUIRED,
                        record_id=row_id,
                        lock_token=new_token,
                    )
                await self.db.rollback()
                logger.warning(
                    "idempotency_conflict",
                    tenant_id=str(scope.tenant_id),
                    route_path=scope.route_path,
                    status=row_status,
                    retry_after=2,
                )
                raise IdempotencyConflictError(idempotency_key=scope.key, retry_after=2)

            await self.db.rollback()
            logger.warning(
                "idempotency_conflict",
                tenant_id=str(scope.tenant_id),
                route_path=scope.route_path,
                status=IdempotencyStatus.IN_PROGRESS.value,
                retry_after=2,
            )
            raise IdempotencyConflictError(idempotency_key=scope.key, retry_after=2)

    async def complete(
        self,
        *,
        record_id: UUID,
        lock_token: str,
        status_code: int,
        body: Any,
        response_media_type: str | None = None,
        has_response_body: bool = True,
        encrypt_response: bool = False,
        commit: bool = True,
        allow_external_overflow_sentinel: bool = False,
        now: datetime | None = None,
    ) -> bool:
        """Finalize IN_PROGRESS -> COMPLETED gated on ``lock_token``.

        Checks ``rowcount == 1`` BEFORE committing. If ``rowcount != 1`` (lock lost to
        stale takeover), rolls back when ``commit=True`` and returns ``False`` so staged
        Pattern A domain writes are never committed after losing the fencing token.
        """
        raw_bytes = orjson.dumps(body)
        max_bytes = settings.idempotency.IDEMPOTENCY_MAX_RESPONSE_BYTES
        stored_body: Any
        stored_encrypted = False

        if len(raw_bytes) > max_bytes:
            if not allow_external_overflow_sentinel:
                raise RuntimeError(
                    f"Idempotent response size ({len(raw_bytes)} bytes) exceeded "
                    f"IDEMPOTENCY_MAX_RESPONSE_BYTES ({max_bytes})."
                )
            logger.error(
                "idempotency_response_overflow_sentinel_stored",
                record_id=str(record_id),
                response_bytes=len(raw_bytes),
                max_bytes=max_bytes,
            )
            stored_body = {_OVERFLOW_SENTINEL_KEY: True}
            stored_encrypted = False
        elif encrypt_response:
            encryptor = _resolve_idempotency_encryptor()
            if encryptor is None:
                stored_body = body
                stored_encrypted = False
            else:
                try:
                    ciphertext = encryptor.encrypt_column(raw_bytes.decode("utf-8"))
                except EncryptionError as exc:
                    raise ServiceUnavailableError("Failed to encrypt idempotent response payload.") from exc
                stored_body = {_ENCRYPTED_ENVELOPE_KEY: ciphertext}
                stored_encrypted = True
        else:
            stored_body = body
            stored_encrypted = False

        current_time = _ensure_utc(now) if now is not None else datetime.now(UTC)

        async with db_circuit_guard():
            stmt = (
                update(IdempotencyKey)
                .where(
                    IdempotencyKey.id == record_id,
                    IdempotencyKey.lock_token == lock_token,
                    IdempotencyKey.status == IdempotencyStatus.IN_PROGRESS.value,
                )
                .values(
                    status=IdempotencyStatus.COMPLETED.value,
                    response_status=status_code,
                    response_body=stored_body,
                    response_media_type=response_media_type,
                    has_response_body=has_response_body,
                    is_encrypted=stored_encrypted,
                    updated_at=current_time,
                )
                .execution_options(synchronize_session=False)
            )
            result = cast(CursorResult[Any], await self.db.execute(stmt))
            if result.rowcount != 1:
                if commit:
                    await self.db.rollback()
                return False
            if commit:
                await self.db.commit()
            return True

    async def release(self, *, record_id: UUID, lock_token: str, commit: bool = True) -> None:
        """Conditionally delete an uncompleted IN_PROGRESS claim on handler error/cancellation.

        Commits by default (mirroring :meth:`complete`); pass ``commit=False`` when the
        caller manages the enclosing transaction.
        """
        async with db_circuit_guard():
            stmt = (
                delete(IdempotencyKey)
                .where(
                    IdempotencyKey.id == record_id,
                    IdempotencyKey.lock_token == lock_token,
                    IdempotencyKey.status == IdempotencyStatus.IN_PROGRESS.value,
                )
                .execution_options(synchronize_session=False)
            )
            await self.db.execute(stmt)
            if commit:
                await self.db.commit()

    @staticmethod
    async def purge_expired(
        db: AsyncSession,
        *,
        batch_size: int = 1000,
        max_batches: int | None = None,
        max_duration_seconds: float = 40.0,
        now: datetime | None = None,
    ) -> int:
        """Delete expired rows (both completed and abandoned in_progress) in bounded chunks.

        Bounded by ``max_duration_seconds`` (default 40s for the 60s ARQ cron timeout) and
        an optional ``max_batches`` cap. Emits structured warnings when either budget is
        exhausted while expired rows still remain.
        """
        effective_batch = max(1, int(batch_size))
        effective_max_batches = max(1, int(max_batches)) if max_batches is not None else None
        current_time = _ensure_utc(now) if now is not None else datetime.now(UTC)
        deadline = time.monotonic() + max_duration_seconds if max_duration_seconds > 0 else None
        if effective_max_batches is None and deadline is None:
            raise ValueError("purge_expired requires either max_batches or positive max_duration_seconds")

        total_removed = 0
        batches_run = 0
        last_batch_full = False

        async with db_circuit_guard():
            while effective_max_batches is None or batches_run < effective_max_batches:
                if batches_run > 0 and deadline is not None and time.monotonic() >= deadline:
                    logger.warning(
                        "idempotency_purge_time_budget_reached",
                        removed=total_removed,
                        max_duration_seconds=max_duration_seconds,
                    )
                    break

                id_stmt = (
                    select(IdempotencyKey.id)
                    .where(IdempotencyKey.expires_at < current_time)
                    .limit(effective_batch)
                )
                batch_ids = list((await db.execute(id_stmt)).scalars().all())
                if not batch_ids:
                    last_batch_full = False
                    break

                del_stmt = (
                    delete(IdempotencyKey)
                    .where(
                        IdempotencyKey.id.in_(batch_ids),
                        IdempotencyKey.expires_at < current_time,
                    )
                    .execution_options(synchronize_session=False)
                )
                result = cast(CursorResult[Any], await db.execute(del_stmt))
                await db.commit()
                batches_run += 1

                rowcount = result.rowcount
                removed = int(rowcount) if isinstance(rowcount, int) and rowcount >= 0 else len(batch_ids)
                total_removed += removed
                last_batch_full = len(batch_ids) == effective_batch and removed > 0
                if not last_batch_full:
                    break

            if (
                effective_max_batches is not None
                and batches_run >= effective_max_batches
                and last_batch_full
            ):
                remaining_stmt = (
                    select(IdempotencyKey.id)
                    .where(IdempotencyKey.expires_at < current_time)
                    .limit(1)
                )
                if (await db.execute(remaining_stmt)).scalar_one_or_none() is not None:
                    logger.warning(
                        "idempotency_purge_batch_cap_reached",
                        removed=total_removed,
                        max_batches=effective_max_batches,
                    )

        return total_removed


__all__ = [
    "ClaimOutcome",
    "ClaimState",
    "IdempotencyScope",
    "IdempotencyStore",
]
