"""AI chat session, message history, and user preference services (P4.2.2)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from fastcrud.crud.validation import validate_pagination_params
from pydantic import BaseModel
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.cache import client as _cache_client_mod
from src.app.core.db.scoped import execute_scoped
from src.app.core.logger import get_logger
from src.app.core.pagination import validate_offset_limit
from src.app.core.security.ownership import require_resource_ownership
from src.app.core.tenancy.context import get_current_tenant
from src.app.modules._base.service import BaseService, fetch_page_with_total
from src.app.modules.ai.crud import crud_ai_settings, crud_chat_messages, crud_chat_sessions
from src.app.modules.ai.models import AIChatMessage, AIChatSession, AISettings
from src.app.modules.ai.quotas import _ai_svc_attr, _default_ai_model, resolve_session_limit
from src.app.modules.ai.schemas import (
    AISettingsRead,
    AISettingsUpdate,
    ChatMessageCreate,
    ChatMessageRead,
    ChatSessionCreate,
    ChatSessionRead,
    ChatSessionUpdate,
)
from src.app.modules.ai.unified_errors import SessionLimitExceededError
from src.app.shared.exceptions import ForbiddenError, ModelNotFoundError, ServiceUnavailableError

logger = get_logger(__name__)

_PAGE_TOTAL_LABEL = "__page_total"


@dataclass(slots=True)
class _SessionLockEntry:
    """Typed ref-counted in-process session creation lock entry (Wave 3 P3-9 / R1-24)."""

    lock: asyncio.Lock
    loop: asyncio.AbstractEventLoop
    waiters: int = 0


# P2-4 (9.4) + P2 (R1-51/R1-65) + Wave 3 P3-9: Per-(tenant, user) ref-counted,
# loop-aware in-process lock paired with a short-lived Redis NX lock across workers
# to prevent concurrent create_session requests from racing past the tier quota.
_SESSION_CREATE_LOCKS: dict[tuple[str, int], _SessionLockEntry] = {}
_SESSION_LOCK_TTL_SECONDS = 10
# 9 inter-attempt sleep delays for 10 total lock-acquisition attempts (~2.0s total wait budget).
_SESSION_LOCK_RETRY_DELAYS: tuple[float, ...] = (
    0.05, 0.05, 0.1, 0.1, 0.15, 0.25, 0.35, 0.45, 0.5,
)  # 2.0s total wait budget across 10 attempts


def _record_quota_lock_fail_open() -> None:
    """Emit fail-open telemetry whenever the AI session quota lock degrades off Redis."""
    from src.app.core.observability.metrics import record_fail_open

    record_fail_open("ai:session_quota_lock")


@asynccontextmanager
async def _session_quota_lock(tenant_id: Any, user_id: int) -> AsyncIterator[None]:
    """Serialize session quota checks locally and across workers.

    Policy note (Wave 3 P3-9 / R1-40): Lock contention (another worker holds the
    lock past the ~2s wait budget) fails closed with 503 so concurrent bursts do
    not overshoot quotas; a Redis outage degrades intentionally to the in-process
    lock (fail-open with ``record_fail_open`` telemetry) to preserve availability.
    """
    loop = asyncio.get_running_loop()
    local_key = (str(tenant_id), int(user_id))
    lock_info = _SESSION_CREATE_LOCKS.get(local_key)
    if lock_info is None or lock_info.loop is not loop:
        lock_info = _SessionLockEntry(lock=asyncio.Lock(), loop=loop, waiters=0)
        _SESSION_CREATE_LOCKS[local_key] = lock_info
    lock_info.waiters += 1
    local_lock = lock_info.lock

    try:
        async with local_lock:
            redis_lock_key = f"ai:session_create_lock:{tenant_id}:{user_id}"
            token: str | None = None
            active_cache = _cache_client_mod.cache_client
            if active_cache.client is not None:
                candidate = uuid4().hex
                redis_error = False
                redis_degraded = False
                delays = _SESSION_LOCK_RETRY_DELAYS
                for idx in range(len(delays) + 1):
                    if active_cache.client is None:
                        redis_error = True
                        redis_degraded = True
                        break
                    try:
                        acquired = await active_cache.set_nx(redis_lock_key, candidate, _SESSION_LOCK_TTL_SECONDS)
                    except (RedisError, OSError, RuntimeError, TimeoutError) as exc:
                        _record_quota_lock_fail_open()
                        logger.warning(
                            "ai_session_quota_lock_redis_unavailable",
                            tenant_id=str(tenant_id),
                            user_id=user_id,
                            error=str(exc),
                        )
                        redis_error = True
                        break
                    if acquired:
                        token = candidate
                        break
                    if idx < len(delays):
                        await asyncio.sleep(delays[idx])
                if token is None and not redis_error and active_cache.client is None:
                    redis_degraded = True
                if redis_degraded:
                    _record_quota_lock_fail_open()
                # P2 (R1-65) + Wave 3 P3-9 (R1-39): Re-verify client availability so
                # a disappearing Redis client is not misclassified as contention 503.
                if token is None and not redis_error and active_cache.client is not None:
                    logger.warning(
                        "ai_session_quota_lock_contention_timeout",
                        tenant_id=str(tenant_id),
                        user_id=user_id,
                    )
                    raise ServiceUnavailableError("Session creation is temporarily busy; please retry.")
            else:
                _record_quota_lock_fail_open()

            async def _safe_release() -> None:
                if token is None:
                    return
                try:
                    await active_cache.release_lock_if_owned(redis_lock_key, token)
                except (RedisError, OSError, TimeoutError, RuntimeError) as rel_err:
                    logger.warning("ai_session_quota_lock_release_failed", key=redis_lock_key, error=str(rel_err))

            try:
                yield
            finally:
                if token is not None:
                    await asyncio.shield(_safe_release())
    finally:
        lock_info.waiters -= 1
        if lock_info.waiters <= 0 and _SESSION_CREATE_LOCKS.get(local_key) is lock_info:
            _SESSION_CREATE_LOCKS.pop(local_key, None)


class ChatSessionService(BaseService[AIChatSession]):
    """Service for managing owner- and tenant-scoped AI chat sessions."""

    def __init__(self, db: AsyncSession):
        super().__init__(AIChatSession, db, select_schema=ChatSessionRead)

    async def create_session(
        self,
        user_id: int,
        data: ChatSessionCreate,
        *,
        tier_name: str | None = None,
    ) -> dict[str, Any]:
        """Create a new chat session enforcing the tier's ``ai_max_sessions`` entitlement."""
        get_tenant = _ai_svc_attr("get_current_tenant", get_current_tenant)
        sessions_crud = _ai_svc_attr("crud_chat_sessions", crud_chat_sessions)

        tenant = get_tenant()
        if tenant is None:
            raise ModelNotFoundError("Tenant", "current")

        session_limit = resolve_session_limit(tier_name)
        async with _session_quota_lock(tenant.id, user_id):
            # P2-4 (9.4): Count sessions scoped to (tenant_id, user_id) to match
            # the user's tier entitlement under concurrency protection.
            current_count = await sessions_crud.count(db=self.db, tenant_id=tenant.id, user_id=user_id)
            if current_count >= session_limit:
                raise SessionLimitExceededError(
                    tenant_id=tenant.id,
                    limit=session_limit,
                    current_count=current_count,
                )

            session_data = data.model_dump()
            session_data["tenant_id"] = tenant.id
            session_data["user_id"] = user_id
            created = await sessions_crud.create(db=self.db, object=session_data)
            await self.db.commit()

        session_id = created["id"] if isinstance(created, dict) else getattr(created, "id", None)
        if session_id is None:
            raise ModelNotFoundError("ChatSession", "new")

        session = await sessions_crud.get(db=self.db, id=session_id)
        if session is None:
            raise ModelNotFoundError("ChatSession", session_id)
        return dict(session)

    async def get_session(self, session_id: int, user_id: int) -> dict[str, Any]:
        """Get a chat session by ID, scoped to its owner (returns 404 on mismatch)."""
        sessions_crud = _ai_svc_attr("crud_chat_sessions", crud_chat_sessions)
        ownership_check = _ai_svc_attr("require_resource_ownership", require_resource_ownership)
        session = await sessions_crud.get(db=self.db, id=session_id, user_id=user_id)
        if session is None:
            raise ModelNotFoundError("ChatSession", session_id)
        try:
            ownership_check(session["user_id"], user_id)
        except ForbiddenError:
            raise ModelNotFoundError("ChatSession", session_id) from None
        return dict(session)

    async def get_user_sessions(self, user_id: int, page: int = 1, limit: int = 20) -> dict[str, Any]:
        """Get paginated chat sessions for a user."""
        sessions_crud = _ai_svc_attr("crud_chat_sessions", crud_chat_sessions)
        fetch_page = _ai_svc_attr("fetch_page_with_total", fetch_page_with_total)
        offset = (page - 1) * limit
        result: dict[str, Any] = await fetch_page(
            sessions_crud,
            self.db,
            user_id=user_id,
            offset=offset,
            limit=limit,
            sort_columns=["created_at", "id"],
            sort_orders=["desc", "desc"],
            schema_to_select=ChatSessionRead,
        )
        return result

    async def update_session(self, session_id: int, user_id: int, data: ChatSessionUpdate) -> dict[str, Any]:
        """Update a chat session, enforcing ownership in both read and UPDATE WHERE."""
        sessions_crud = _ai_svc_attr("crud_chat_sessions", crud_chat_sessions)
        await self.get_session(session_id, user_id)

        update_data = data.model_dump(exclude_unset=True)
        update_data["updated_at"] = datetime.now(UTC)
        try:
            await sessions_crud.update(db=self.db, object=update_data, id=session_id, user_id=user_id)
        except NoResultFound as exc:
            raise ModelNotFoundError("ChatSession", session_id) from exc
        await self.db.commit()
        result = await sessions_crud.get(db=self.db, id=session_id, user_id=user_id)
        if result is None:
            raise ModelNotFoundError("ChatSession", session_id)
        return dict(result)

    async def delete_session(self, session_id: int, user_id: int) -> dict[str, str]:
        """Delete a chat session, enforcing ownership in the DELETE WHERE clause."""
        sessions_crud = _ai_svc_attr("crud_chat_sessions", crud_chat_sessions)
        await self.get_session(session_id, user_id)
        await sessions_crud.db_delete(db=self.db, id=session_id, user_id=user_id)
        await self.db.commit()
        return {"message": "Chat session deleted"}


class ChatMessageInternal(BaseModel):
    session_id: int
    role: str
    content: str
    token_count: int | None = None


class ChatMessageService(BaseService[AIChatMessage]):
    """Service for managing owner- and tenant-scoped chat messages."""

    def __init__(self, db: AsyncSession):
        super().__init__(AIChatMessage, db, select_schema=ChatMessageRead)

    async def add_message(
        self,
        session_id: int,
        data: ChatMessageCreate,
        token_count: int | None = None,
        *,
        commit: bool = True,
    ) -> dict[str, Any]:
        """Append a message to a chat session.

        When ``commit=False``, the row is staged without committing/refreshing so
        the returned ``{"id": ...}`` may be ``None`` until the caller commits.
        """
        messages_crud = _ai_svc_attr("crud_chat_messages", crud_chat_messages)
        internal_data = ChatMessageInternal(
            session_id=session_id,
            role=str(data.role),
            content=data.content,
            token_count=token_count,
        )
        result = await messages_crud.create(db=self.db, object=internal_data.model_dump(), commit=commit)
        if commit:
            await self.db.commit()
        return result if isinstance(result, dict) else {"id": getattr(result, "id", None)}

    async def get_session_messages(
        self,
        session_id: int,
        user_id: int,
        page: int = 1,
        limit: int = 50,
        descending: bool = False,
    ) -> dict[str, Any]:
        """Get deterministically ordered, paginated messages scoped to the session's owner."""
        session_svc_cls = _ai_svc_attr("ChatSessionService", ChatSessionService)
        await session_svc_cls(self.db).get_session(session_id, user_id)

        offset = (page - 1) * limit
        validate_pagination_params(offset, limit)
        validate_offset_limit(offset, limit)
        owned = select(AIChatSession.id).where(
            AIChatSession.id == AIChatMessage.session_id,
            AIChatSession.user_id == user_id,
        )
        order = (
            (AIChatMessage.created_at.desc(), AIChatMessage.id.desc())
            if descending
            else (AIChatMessage.created_at.asc(), AIChatMessage.id.asc())
        )
        base = (
            select(*AIChatMessage.__table__.c)
            .where(AIChatMessage.session_id == session_id, owned.exists())
            .order_by(*order)
        )
        paged = base.add_columns(func.count().over().label(_PAGE_TOTAL_LABEL)).offset(offset)
        if limit is not None:
            paged = paged.limit(limit)

        exec_scoped = _ai_svc_attr("execute_scoped", execute_scoped)
        rows = (await exec_scoped(paged, db=self.db, model=AIChatMessage)).mappings().all()
        if rows:
            return {
                "data": [{k: v for k, v in dict(row).items() if k != _PAGE_TOTAL_LABEL} for row in rows],
                "total_count": int(rows[0][_PAGE_TOTAL_LABEL]),
            }
        if offset == 0:
            return {"data": [], "total_count": 0}

        count_stmt = select(func.count()).select_from(AIChatMessage.__table__).where(
            AIChatMessage.session_id == session_id,
            owned.exists(),
        )
        total = (await exec_scoped(count_stmt, db=self.db, model=AIChatMessage)).scalar()
        return {"data": [], "total_count": int(total or 0)}


class AISettingsService(BaseService[AISettings]):
    """Service for managing per-user AI model/temperature preferences."""

    def __init__(self, db: AsyncSession):
        super().__init__(AISettings, db, select_schema=AISettingsRead)

    async def get_settings(self, user_id: int) -> dict[str, Any] | None:
        get_tenant = _ai_svc_attr("get_current_tenant", get_current_tenant)
        settings_crud = _ai_svc_attr("crud_ai_settings", crud_ai_settings)
        tenant = get_tenant()
        # P1-14: AISettings is unique per (tenant_id, user_id). Refuse unscoped
        # multi-row lookups when no tenant context is active.
        if tenant is None:
            return None
        row = await settings_crud.get(db=self.db, user_id=user_id, tenant_id=tenant.id)
        return dict(row) if row is not None else None

    async def get_or_create_settings(self, user_id: int) -> dict[str, Any]:
        get_tenant = _ai_svc_attr("get_current_tenant", get_current_tenant)
        settings_crud = _ai_svc_attr("crud_ai_settings", crud_ai_settings)
        tenant = get_tenant()
        if tenant is None:
            raise ModelNotFoundError("Tenant", "current")
        tenant_id = tenant.id

        settings_row = await settings_crud.get(db=self.db, user_id=user_id, tenant_id=tenant_id)
        if settings_row is None:
            default_settings = AISettingsUpdate(
                model=_default_ai_model(),
                temperature=0.7,
                max_tokens=2048,
                system_prompt=None,
            )
            create_data = default_settings.model_dump()
            create_data["user_id"] = user_id
            create_data["tenant_id"] = tenant_id
            result = await settings_crud.create(db=self.db, object=create_data)
            await self.db.commit()

            settings_id = result.get("id") if isinstance(result, dict) else getattr(result, "id", None)
            if settings_id is None:
                raise ModelNotFoundError("AISettings", "new")
            settings_row = await settings_crud.get(db=self.db, id=settings_id)
            if settings_row is None:
                raise ModelNotFoundError("AISettings", settings_id)
        return dict(settings_row)

    async def update_settings(self, user_id: int, data: AISettingsUpdate) -> dict[str, Any]:
        get_tenant = _ai_svc_attr("get_current_tenant", get_current_tenant)
        settings_crud = _ai_svc_attr("crud_ai_settings", crud_ai_settings)
        tenant = get_tenant()
        if tenant is None:
            raise ModelNotFoundError("Tenant", "current")
        tenant_id = tenant.id

        settings_row = await settings_crud.get(db=self.db, user_id=user_id, tenant_id=tenant_id)
        update_data = data.model_dump(exclude_unset=True)
        update_data["updated_at"] = datetime.now(UTC)

        if settings_row is None:
            create_data_dict = {
                "model": update_data.get("model", _default_ai_model()),
                "temperature": update_data.get("temperature", 0.7),
                "max_tokens": update_data.get("max_tokens", 2048),
                "system_prompt": update_data.get("system_prompt"),
                "user_id": user_id,
                "tenant_id": tenant_id,
            }
            result = await settings_crud.create(db=self.db, object=create_data_dict)
            await self.db.commit()

            settings_id = result.get("id") if isinstance(result, dict) else getattr(result, "id", None)
            if settings_id is None:
                raise ModelNotFoundError("AISettings", "new")
            created_row = await settings_crud.get(db=self.db, id=settings_id)
            if created_row is None:
                raise ModelNotFoundError("AISettings", settings_id)
            return dict(created_row)

        await settings_crud.update(db=self.db, object=update_data, id=settings_row["id"])
        await self.db.commit()
        settings_row.update(update_data)
        return dict(settings_row)


__all__ = [
    "AISettingsService",
    "ChatMessageInternal",
    "ChatMessageService",
    "ChatSessionService",
]
