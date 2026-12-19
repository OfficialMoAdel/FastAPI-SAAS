"""AI Features service layer.

Business logic for AI chat sessions, messages, and user settings.
"""

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import tiktoken
from fastcrud.crud.validation import validate_pagination_params
from sqlalchemy import func, select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.config import settings as app_settings
from src.app.core.db.database import local_session
from src.app.core.db.scoped import execute_scoped
from src.app.core.logger import get_logger
from src.app.core.security.ownership import require_resource_ownership
from src.app.core.tenancy.context import get_current_tenant
from src.app.modules._base.service import BaseService, fetch_page_with_total
from src.app.modules.ai.crud import crud_ai_settings, crud_chat_messages, crud_chat_sessions
from src.app.modules.ai.models import AIChatMessage, AIChatSession, AISettings
from src.app.modules.ai.providers import AIProvider, AIProviderError
from src.app.modules.ai.schemas import (
    AISettingsRead,
    AISettingsUpdate,
    ChatCompletionRequest,
    ChatMessageCreate,
    ChatMessageRead,
    ChatSessionCreate,
    ChatSessionRead,
    ChatSessionUpdate,
)
from src.app.modules.ai.unified_errors import SessionLimitExceededError
from src.app.shared.exceptions import ForbiddenError, ModelNotFoundError

logger = get_logger(__name__)

# P0-5 window-function label, same contract as ``_base.service``'s: the total is
# evaluated over the scoped set before LIMIT/OFFSET, in one round trip.
_PAGE_TOTAL_LABEL = "__page_total"

# T096: Token estimation (4 chars per token)
DEFAULT_CONTEXT_WINDOW = 8192  # Default context window size in tokens

# T134: Maximum concurrent sessions per tenant
MAX_SESSIONS_PER_TENANT = 100


def _default_ai_model() -> str:
    """Resolve the configured default AI model (P1.2.7: no hardcoded 'gemma3')."""
    return str(getattr(app_settings.ai, "OLLAMA_DEFAULT_MODEL", None) or "gemma3")


# P2-6: cl100k_base is a good approximation for GPT/Claude-style BPE
# tokenizers and far closer than len//4 for CJK/code. Lazily loaded once.
_token_encoding: tiktoken.Encoding | None = None


def _get_token_encoding() -> tiktoken.Encoding:
    global _token_encoding
    if _token_encoding is None:
        _token_encoding = tiktoken.get_encoding("cl100k_base")
    return _token_encoding


def estimate_tokens(text: str | None) -> int:
    """Estimate token count with tiktoken, len//4 fallback.

    Args:
        text: The text to estimate tokens for (None/empty → 0)

    Returns:
        Estimated token count
    """
    if not text:
        return 0
    try:
        return len(_get_token_encoding().encode(text))
    except Exception:
        return len(text) // 4


def estimate_messages_tokens(messages: list[dict[str, str]]) -> int:
    """Estimate total tokens for a list of messages.

    Args:
        messages: List of message dicts with 'role' and 'content'

    Returns:
        Estimated total token count
    """
    total = 0
    for msg in messages:
        # Count role and content
        total += estimate_tokens(msg.get("role", ""))
        total += estimate_tokens(msg.get("content", ""))
        # Add overhead for message structure (approx 4 tokens per message)
        total += 4
    return total


# T097: Context window truncation (FIFO, preserve system prompt)
def truncate_context(
    messages: list[dict[str, str]],
    max_tokens: int = DEFAULT_CONTEXT_WINDOW,
    system_prompt: str | None = None,
    reserve_for_response: int = 1024,
) -> list[dict[str, str]]:
    """Truncate message history to fit within context window.

    T097: Implement context window truncation (FIFO, preserve system prompt).

    Uses FIFO strategy: removes oldest messages first while preserving
    the system prompt and most recent messages.

    Args:
        messages: List of message dicts with 'role' and 'content'
        max_tokens: Maximum context window size in tokens
        system_prompt: Optional system prompt to preserve (not counted in messages)
        reserve_for_response: Tokens to reserve for model response

    Returns:
        Truncated list of messages that fits within token limit
    """
    if not messages:
        return []

    # Calculate available tokens (subtract system prompt and response reserve)
    available_tokens = max_tokens - reserve_for_response
    if system_prompt:
        available_tokens -= estimate_tokens(system_prompt)
        available_tokens -= 4  # Overhead for system message structure

    if available_tokens <= 0:
        # Not enough room, return only the last message
        return messages[-1:] if messages else []

    # Start from the most recent messages (FIFO removes oldest first)
    truncated: list[dict[str, str]] = []
    current_tokens = 0

    # Iterate from newest to oldest, append and reverse at end (O(n) vs O(n²) insert(0))
    for msg in reversed(messages):
        msg_tokens = estimate_tokens(msg.get("content", ""))
        msg_tokens += estimate_tokens(msg.get("role", ""))
        msg_tokens += 4  # Message structure overhead

        if current_tokens + msg_tokens <= available_tokens:
            truncated.append(msg)
            current_tokens += msg_tokens
        else:
            # No more room, stop adding older messages
            break

    truncated.reverse()
    return truncated


class ChatSessionService(BaseService[AIChatSession]):
    """Service for managing AI chat sessions."""

    def __init__(self, db: AsyncSession):
        super().__init__(AIChatSession, db, select_schema=ChatSessionRead)

    async def create_session(
        self,
        user_id: int,
        data: ChatSessionCreate,
        *,
        tier_name: str | None = None,
    ) -> dict[str, Any]:
        """Create a new chat session.

        T134 / P1.2.6: Enforces the tier's ``ai_max_sessions`` entitlement
        (defaulting to ``MAX_SESSIONS_PER_TENANT`` for Free/unassigned tiers).
        """
        from src.app.modules.tiers import resolve_entitlement

        tenant = get_current_tenant()
        if tenant is None:
            raise ModelNotFoundError("Tenant", "current")

        session_limit = (
            resolve_entitlement(tier_name).ai_max_sessions
            if tier_name is not None
            else MAX_SESSIONS_PER_TENANT
        )

        # T134: Check session limit before creating
        current_count = await crud_chat_sessions.count(db=self.db, tenant_id=tenant.id)
        if current_count >= session_limit:
            raise SessionLimitExceededError(
                tenant_id=tenant.id,
                limit=session_limit,
                current_count=current_count,
            )

        session_data = data.model_dump()
        session_data["tenant_id"] = tenant.id
        session_data["user_id"] = user_id
        created = await crud_chat_sessions.create(db=self.db, object=session_data)
        await self.db.commit()

        # create() hands back only the new primary key, but ChatSessionRead
        # also needs created_at/tenant_id/user_id/title/model. Returning that
        # bare {"id": N} made POST /ai/sessions answer 500, so re-read the
        # committed row to build the full response model.
        session_id = created["id"] if isinstance(created, dict) else getattr(created, "id", None)
        if session_id is None:
            raise ModelNotFoundError("ChatSession", "new")

        session = await crud_chat_sessions.get(db=self.db, id=session_id)
        if session is None:
            raise ModelNotFoundError("ChatSession", session_id)
        return dict(session)

    async def get_session(self, session_id: int, user_id: int) -> dict[str, Any]:
        """Get a chat session by ID, scoped to its owner.

        SEC-07: the owner predicate is part of the SELECT, so a row the actor
        does not own is never loaded. The previous shape loaded by id and
        compared ``user_id`` afterwards — the same TOCTOU trust shape the
        posts/billing paths moved away from, and one a later refactor could
        silently drop. The seam call stays as the assertion layer over the
        already-scoped row; a mismatch is still a 404, not a 403, so it is
        not an existence oracle (F29 convention, see billing).
        """
        session = await crud_chat_sessions.get(db=self.db, id=session_id, user_id=user_id)
        if session is None:
            raise ModelNotFoundError("ChatSession", session_id)
        try:
            require_resource_ownership(session["user_id"], user_id)
        except ForbiddenError:
            raise ModelNotFoundError("ChatSession", session_id) from None
        return session

    async def get_user_sessions(self, user_id: int, page: int = 1, limit: int = 20) -> dict[str, Any]:
        """Get paginated chat sessions for a user."""
        from src.app.modules.ai.schemas import ChatSessionRead

        offset = (page - 1) * limit
        return await fetch_page_with_total(
            crud_chat_sessions,
            self.db,
            user_id=user_id,
            offset=offset,
            limit=limit,
            schema_to_select=ChatSessionRead,
        )

    async def update_session(self, session_id: int, user_id: int, data: ChatSessionUpdate) -> dict[str, Any]:
        """Update a chat session, scoped to its owner.

        SEC-07: the owner predicate is in the UPDATE's WHERE, not only in the
        preceding read, so a row the actor does not own cannot be written even
        if the read guard above is reordered or dropped. A write that matches
        no row is the same 404 the read produced (billing F29 convention), not
        a new status.
        """
        await self.get_session(session_id, user_id)

        update_data = data.model_dump(exclude_unset=True)
        update_data["updated_at"] = datetime.now(UTC)
        try:
            await crud_chat_sessions.update(
                db=self.db,
                object=update_data,
                id=session_id,
                user_id=user_id,
            )
        except NoResultFound as exc:
            raise ModelNotFoundError("ChatSession", session_id) from exc
        await self.db.commit()
        result = await crud_chat_sessions.get(db=self.db, id=session_id, user_id=user_id)
        if result is None:
            raise ModelNotFoundError("ChatSession", session_id)
        return result

    async def delete_session(self, session_id: int, user_id: int) -> dict[str, str]:
        """Delete a chat session, scoped to its owner.

        The OWNER SCOPE is the `user_id=` filter in the DELETE's own WHERE
        clause, not a pre-read. ``FastCRUD.db_delete`` does NOT raise
        ``NoResultFound`` for a zero-row match (only for an ambiguous
        ``>1`` match), so a missing row deletes nothing and returns normally —
        the filter is what prevents deleting someone else's session.

        The ``get_session`` call above is the 404 leg: a session that is not
        the actor's is refused with the same ``ModelNotFoundError`` the read
        path gives, rather than a silent 200. A row deleted concurrently
        between that read and this DELETE yields a 200 that deleted zero rows,
        which is the correct outcome for a delete that raced.
        """
        await self.get_session(session_id, user_id)
        await crud_chat_sessions.db_delete(db=self.db, id=session_id, user_id=user_id)
        await self.db.commit()
        return {"message": "Chat session deleted"}


from pydantic import BaseModel


class ChatMessageInternal(BaseModel):
    session_id: int
    role: str
    content: str
    token_count: int | None = None


class ChatMessageService(BaseService[AIChatMessage]):
    """Service for managing chat messages."""

    def __init__(self, db: AsyncSession):
        super().__init__(AIChatMessage, db, select_schema=ChatMessageRead)

    async def add_message(
        self, session_id: int, data: ChatMessageCreate, token_count: int | None = None
    ) -> dict[str, Any]:
        """Add a message to a chat session."""

        # Role is already a string (Literal type)
        internal_data = ChatMessageInternal(
            session_id=session_id,
            role=str(data.role),
            content=data.content,
            token_count=token_count,
        )
        result = await crud_chat_messages.create(db=self.db, object=internal_data.model_dump())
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
        """Get paginated messages for a session, scoped to the session's owner.

        SEC-07: ``AIChatMessage`` carries no ``user_id``, so the owner lives one
        hop up. A correlated EXISTS against the parent session keeps that
        predicate in the WHERE — a message whose session is not the actor's can
        never enter the result set — without the row multiplication an explicit
        JOIN would introduce. Tenant scoping rides the same seam every other
        operation here uses (``execute_scoped``), so this module keeps one
        tenant-filter spelling rather than two.

        The session's own row must be readable by this actor; otherwise the
        answer is the same 404 ``ChatSessionService.get_session`` gives, rather
        than a bare empty page that reads as "this session has no messages".
        """
        await ChatSessionService(self.db).get_session(session_id, user_id)

        offset = (page - 1) * limit
        validate_pagination_params(offset, limit)
        owned = select(AIChatSession.id).where(
            AIChatSession.id == AIChatMessage.session_id,
            AIChatSession.user_id == user_id,
        )
        # Explicit table columns, not the ORM entity: the entity form yields one
        # opaque positional column, while every other message read in this
        # module hands back named dicts that the router indexes by name.
        # S-29 FIX: there was NO ORDER BY, so Postgres returned rows in
        # arbitrary order and `offset().limit()` paged over that arbitrary
        # order. The chat builder asks for page=1, limit=50 intending "the most
        # recent 50 turns", but was actually getting whichever 50 came first -
        # the OLDEST, contradicting `truncate_context`'s own docstring.
        #
        # Ordering is now explicit and deterministic. It stays ASCENDING by
        # default because that is the natural contract for a history API (and
        # the order a chat model expects), while `descending=True` gives the
        # caller the newest window - which the builder reverses back to
        # chronological before appending the new turn.
        order = (
            (AIChatMessage.created_at.desc(), AIChatMessage.id.desc())
            if descending
            else (AIChatMessage.created_at.asc(), AIChatMessage.id.asc())
        )
        base = (
            select(*AIChatMessage.__table__.c)
            .where(
                AIChatMessage.session_id == session_id,
                owned.exists(),
            )
            .order_by(*order)
        )
        paged = base.add_columns(func.count().over().label(_PAGE_TOTAL_LABEL)).offset(offset)
        if limit is not None:
            paged = paged.limit(limit)

        rows = (await execute_scoped(paged, db=self.db, model=AIChatMessage)).mappings().all()
        if rows:
            return {
                "data": [{k: v for k, v in dict(row).items() if k != _PAGE_TOTAL_LABEL} for row in rows],
                "total_count": int(rows[0][_PAGE_TOTAL_LABEL]),
            }
        if offset == 0:
            return {"data": [], "total_count": 0}
        # Out-of-range page: the window yields no rows, so the total is
        # unknowable from it. COUNT the same set directly (the P0-5
        # windowed-pagination shape from _base.service) — counting ``base``
        # rather than a subquery wrapper keeps ``ai_chat_messages`` in the
        # FROM, so the tenant predicate execute_scoped appends still binds to
        # the right table instead of adding a cross join that would count the
        # whole tenant.
        count_stmt = select(func.count()).select_from(AIChatMessage.__table__).where(
            AIChatMessage.session_id == session_id,
            owned.exists(),
        )
        total = (await execute_scoped(count_stmt, db=self.db, model=AIChatMessage)).scalar()
        return {"data": [], "total_count": int(total or 0)}


class AISettingsService(BaseService[AISettings]):
    """Service for managing user AI settings."""

    def __init__(self, db: AsyncSession):
        super().__init__(AISettings, db, select_schema=AISettingsRead)

    async def get_settings(self, user_id: int) -> dict[str, Any] | None:
        """Get AI settings for a user within current tenant."""
        tenant = get_current_tenant()
        tenant_id = tenant.id if tenant else None
        return await crud_ai_settings.get(db=self.db, user_id=user_id, tenant_id=tenant_id)

    async def get_or_create_settings(self, user_id: int) -> dict[str, Any]:
        """Get AI settings for a user, creating defaults if needed."""
        tenant = get_current_tenant()
        if tenant is None:
            raise ModelNotFoundError("Tenant", "current")
        tenant_id = tenant.id

        settings = await crud_ai_settings.get(db=self.db, user_id=user_id, tenant_id=tenant_id)
        if settings is None:
            # Create default settings - convert to dict and add user_id
            default_settings = AISettingsUpdate(
                model=_default_ai_model(),
                temperature=0.7,
                max_tokens=2048,
                system_prompt=None,
            )
            create_data = default_settings.model_dump()
            create_data["user_id"] = user_id
            create_data["tenant_id"] = tenant_id
            result = await crud_ai_settings.create(db=self.db, object=create_data)
            await self.db.commit()

            # S-28 FIX: create() hands back only the primary key, but
            # `AISettingsRead` also requires model / temperature / max_tokens /
            # system_prompt. Handing the router a 3-key dict produced a
            # ResponseValidationError, so the FIRST GET/PATCH /ai/settings for
            # any user answered 500 - and the row was already committed, so
            # every subsequent call succeeded. This is the same bug
            # `ChatSessionService` documents and fixes at :188-191 in this very
            # file; only the sibling was repaired.
            settings_id = result.get("id") if isinstance(result, dict) else getattr(result, "id", None)
            if settings_id is None:
                raise ModelNotFoundError("AISettings", "new")
            settings = await crud_ai_settings.get(db=self.db, id=settings_id)
            if settings is None:
                raise ModelNotFoundError("AISettings", settings_id)
        return settings

    async def update_settings(self, user_id: int, data: AISettingsUpdate) -> dict[str, Any]:
        """Update AI settings for a user."""
        tenant = get_current_tenant()
        if tenant is None:
            raise ModelNotFoundError("Tenant", "current")
        tenant_id = tenant.id

        settings = await crud_ai_settings.get(db=self.db, user_id=user_id, tenant_id=tenant_id)

        update_data = data.model_dump(exclude_unset=True)
        update_data["updated_at"] = datetime.now(UTC)

        if settings is None:
            # Create with provided values - convert to dict and add user_id
            create_data_dict = {
                "model": update_data.get("model", _default_ai_model()),
                "temperature": update_data.get("temperature", 0.7),
                "max_tokens": update_data.get("max_tokens", 2048),
                "system_prompt": update_data.get("system_prompt"),
                "user_id": user_id,
                "tenant_id": tenant_id,
            }
            result = await crud_ai_settings.create(db=self.db, object=create_data_dict)
            await self.db.commit()

            # S-28 FIX (second site): the create path built a 3-key dict
            # ({id, user_id, tenant_id}) for a response model that also
            # requires model / temperature / max_tokens / system_prompt - the
            # same defect fixed in get_or_create_settings and already
            # documented for ChatSessionService at :188-191. Re-read the
            # committed row rather than assembling a partial dict.
            settings_id = result.get("id") if isinstance(result, dict) else getattr(result, "id", None)
            if settings_id is None:
                raise ModelNotFoundError("AISettings", "new")
            created_row = await crud_ai_settings.get(db=self.db, id=settings_id)
            if created_row is None:
                raise ModelNotFoundError("AISettings", settings_id)
            return created_row
        else:
            await crud_ai_settings.update(db=self.db, object=update_data, id=settings["id"])
            await self.db.commit()

            # Update the dictionary locally instead of fetching again
            settings.update(update_data)
            return settings


@dataclass(frozen=True)
class PreparedChatTurn:
    """One chat turn resolved, persisted and ready for the provider.

    This is the state half of the turn lifecycle, shared by complete() and
    complete_stream(): the generation parameters, the truncated history the
    provider will see, and the id of the user message already committed by
    the time either entry point calls out. The DB connection is released
    before this object exists (C2) — nothing here may hold it.
    """

    model: str
    temperature: float
    max_tokens: int | None
    system_prompt: str | None
    history: list[dict[str, str]] = field(default_factory=list)
    user_message_id: int | None = None


class ChatCompletionService:
    """Service for AI chat completions via AIProvider."""

    def __init__(
        self,
        db: AsyncSession,
        provider: AIProvider | None = None,
        fallback_provider: AIProvider | None = None,
    ):
        self.db = db
        if provider is not None:
            self.provider = provider
            self._injected_provider = True
        else:
            from src.app.modules.ai.factory import AIProviderFactory

            self.provider = AIProviderFactory.get_provider()
            self._injected_provider = False
        self._fallback_provider = fallback_provider
        self._session_service = ChatSessionService(db)
        self._message_service = ChatMessageService(db)
        self._settings_service = AISettingsService(db)

    async def _get_fallback_provider(self) -> Any | None:
        """Resolve the fallback provider, probing candidates in parallel (P-M10).

        Previously each candidate was constructed sequentially with
        try/except-continue, so a misconfigured provider list paid every
        failure serially before finding a working one. Now:

        1. All non-primary candidates are CONSTRUCTED concurrently —
           construction is a sync factory call, so each runs in a worker
           thread via ``asyncio.to_thread``; it fails fast for missing
           credentials, which makes it the probe.
        2. Constructed providers are HEALTH-CHECKED concurrently; the
           results are used only for ordering: healthy candidates come
           first, preserving factory registration order within each group.
        3. First-success wins: the first healthy provider is returned; if
           none pass their health check, the first constructed provider is
           returned (health is an ordering hint, not a gate — an at-the-moment
           failed probe may still serve the next request).
        """
        if self._fallback_provider is not None:
            return self._fallback_provider
        if self._injected_provider:
            return None
        from src.app.modules.ai.factory import SUPPORTED_PROVIDERS, AIProviderFactory

        current_name = getattr(self.provider, "provider_name", None)
        candidates = [name for name in SUPPORTED_PROVIDERS if name != current_name]
        if not candidates:
            return None

        # 1. Parallel construction probes (sync factory calls in threads;
        #    failures — e.g. missing API keys — surface as exceptions).
        constructed: list[Any] = []
        try:
            results = await asyncio.gather(
                *(asyncio.to_thread(AIProviderFactory.get_provider, provider_name=name) for name in candidates),
                return_exceptions=True,
            )
            constructed = [p for p in results if not isinstance(p, BaseException)]
        except Exception:
            return None
        if not constructed:
            return None

        # 2. Health-aware ordering: probe all constructed providers'
        #    reachability concurrently, healthy ones first. Providers expose
        #    an async health_check(); anything else is treated as unhealthy.
        async def _probe(p: Any) -> bool:
            check = getattr(p, "health_check", None)
            if check is None:
                return False
            try:
                return bool(await check())
            except Exception:
                return False

        health = await asyncio.gather(*(_probe(p) for p in constructed))

        ordered = [p for p, h in zip(constructed, health, strict=True) if h]
        ordered += [p for p, h in zip(constructed, health, strict=True) if not h]

        # 3. First-success wins.
        return ordered[0] if ordered else None

    async def _invoke_chat(
        self,
        provider: AIProvider,
        model: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int | None,
        system_prompt: str | None,
    ) -> dict[str, Any]:
        """Invoke chat on the AIProvider seam (single dialect).

        P2-11: the provider boundary takes typed ChatMessage objects —
        the vestigial prompt/messages-in-kwargs seam is gone.
        """
        from src.app.modules.ai.providers import ChatMessage

        chat_messages = [ChatMessage(**m) for m in messages]
        res = await provider.generate_text(
            messages=chat_messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            system_prompt=system_prompt,
        )
        return {
            "message": res.content,
            "role": "assistant",
            "token_count": res.token_usage.total_tokens if res.token_usage else None,
            # P2-6: keep the provider breakdown so cost logging doesn't
            # have to re-derive it (stream chunks never carry usage).
            "prompt_tokens": res.token_usage.prompt_tokens if res.token_usage else None,
            "completion_tokens": res.token_usage.completion_tokens if res.token_usage else None,
            "model": res.model or model,
            "finish_reason": res.finish_reason,
            "provider": provider.provider_name,
        }

    async def _invoke_chat_stream(
        self,
        provider: AIProvider,
        model: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int | None,
        system_prompt: str | None,
    ) -> AsyncGenerator[dict[str, Any]]:
        """Stream chat from the AIProvider seam (single dialect).

        P2-11: the provider boundary takes typed ChatMessage objects.
        """
        from src.app.modules.ai.providers import ChatMessage

        chat_messages = [ChatMessage(**m) for m in messages]
        async for chunk_str in provider.generate_text_stream(
            messages=chat_messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            system_prompt=system_prompt,
        ):
            if chunk_str:
                yield {"content": chunk_str, "done": False, "token_count": None}
        yield {"content": "", "done": True, "token_count": None}

    async def _persist_assistant_message(
        self,
        session_id: int,
        content: str,
        token_count: int | None,
    ) -> None:
        """Single-write assistant message persist.

        P2-6: shared by complete() Phase 3 and the stream retry loop —
        one implementation, no duplicated write logic.
        """
        async with local_session() as fresh_db:
            message_service = ChatMessageService(fresh_db)
            await message_service.add_message(
                session_id=session_id,
                data=ChatMessageCreate(role="assistant", content=content),
                token_count=token_count,
            )
            await crud_chat_sessions.update(
                db=fresh_db,
                object={"updated_at": datetime.now(UTC)},
                id=session_id,
            )
            await fresh_db.commit()

    async def _prepare_turn(
        self,
        session_id: int,
        user_id: int,
        request: ChatCompletionRequest,
    ) -> PreparedChatTurn:
        """Resolve, persist and RELEASE the connection for one chat turn.

        The single owner of the turn's state rules. complete() and
        complete_stream() both enter the provider through this method, so they
        cannot disagree about which session/settings/history they read, which
        parameters win, what the provider sees, or — critically (C2) — that
        the user message is committed and the request-scoped connection is
        released BEFORE any provider call holds it. Inference is the long
        pole; the pool must be free for the duration.

        Returns:
            PreparedChatTurn with the generation parameters, the truncated
            history, and the id of the persisted user message (None when the
            create call returned no id).
        """
        # M3: Removed verbose per-request logger.info to reduce logging overhead on hot path

        # P1-13: Sequential pre-LLM reads on the request-scoped session.
        # One checkout instead of 3 parallel short-lived sessions. These are
        # fast indexed lookups; serial latency is negligible next to the LLM call.
        session = await ChatSessionService(self.db).get_session(session_id, user_id)
        user_settings = await AISettingsService(self.db).get_or_create_settings(user_id)
        messages_result = await ChatMessageService(self.db).get_session_messages(
        session_id, user_id, limit=50, descending=True
    )

        model = request.model or session.get("model") or user_settings.get("model", _default_ai_model())
        temperature = request.temperature if request.temperature is not None else user_settings.get("temperature", 0.7)
        max_tokens = request.max_tokens if request.max_tokens is not None else user_settings.get("max_tokens", 2048)
        system_prompt = user_settings.get("system_prompt")

        history = []
        # S-29: the query returns the NEWEST window (descending), but a chat
        # model needs the conversation chronologically - oldest turn first.
        # Reverse back before appending the new user message.
        for m in reversed(messages_result.get("data", [])):
            history.append({"role": m["role"], "content": m["content"]})

        sanitized_message = request.message.strip()
        history.append({"role": "user", "content": sanitized_message})

        history = truncate_context(
            messages=history,
            max_tokens=DEFAULT_CONTEXT_WINDOW,
            system_prompt=system_prompt,
            reserve_for_response=max_tokens,
        )

        # Save user message before releasing connection
        user_msg = await self._message_service.add_message(
            session_id=session_id,
            data=ChatMessageCreate(role="user", content=request.message),
        )
        user_msg_id = user_msg.get("id") if isinstance(user_msg, dict) else getattr(user_msg, "id", None)

        # C2: Commit and release DB connection before the provider call
        await self.db.commit()

        return PreparedChatTurn(
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            system_prompt=system_prompt,
            history=history,
            user_message_id=user_msg_id,
        )

    async def _fallback_candidate(self) -> Any | None:
        """The provider to retry against after the primary fails, if any.

        One rule for both entry points: no configured fallback, or one that
        IS the primary, means there is nothing to fall back to.
        """
        fallback = await self._get_fallback_provider()
        if fallback is not None and fallback is not self.provider:
            return fallback
        return None

    async def complete(
        self,
        session_id: int,
        user_id: int,
        request: ChatCompletionRequest,
    ) -> dict[str, Any]:
        """Generate a chat completion for a session.

        C2: Releases DB connection during LLM call to prevent pool exhaustion.
        Pattern: prepare (fetch→persist→commit)→LLM→fresh_session→write

        Args:
            session_id: The chat session ID
            user_id: The user making the request (for ownership check)
            request: The completion request with message and optional overrides

        Returns:
            Dict with assistant response, model, token_count
        """
        turn = await self._prepare_turn(session_id, user_id, request)
        model = turn.model

        # Phase2: Call LLM (connection released, no DB hold during inference)
        from src.app.core.utils.retry import with_fallback, with_retry

        _last_err: list[Exception] = []

        async def _primary_call() -> dict[str, Any]:
            try:
                return await with_retry(
                    lambda: self._invoke_chat(
                        self.provider, model, turn.history, turn.temperature, turn.max_tokens, turn.system_prompt
                    ),
                    # P2-6: real backoff (was one 50ms retry) + honor
                    # provider-parsed Retry-After via AIProviderError.retry_after.
                    # S-05a: 3 attempts x 0.5s gave 1.0s of wait for a tier
                    # whose OLLAMA_TIMEOUT is 120s. 4 attempts gives 0.5+1.0+2.0
                    # = 3.5s, with max_elapsed bounding the TOTAL (AI calls are
                    # slow, so the wall-clock guard matters more here than the
                    # sleep ladder). Comfortably inside ARQ_JOB_TIMEOUT (300)
                    # for the worker path.
                    max_attempts=4,
                    delay_seconds=0.5,
                    max_elapsed=15.0,
                    exceptions=(AIProviderError,),
                    retry_after_attr="retry_after",
                )
            except Exception as e:
                _last_err.append(e)
                raise

        async def _fallback_call() -> dict[str, Any]:
            fb = await self._fallback_candidate()
            if fb is not None:
                logger.warning("Primary AI provider failed after retries, attempting fallback provider")
                # Same treatment as the primary tier: the backup is retried.
                # Without this the fallback was single-shot, so one transient 500
                # from the BACKUP provider discarded the request entirely - after
                # we had already paid to construct candidates in parallel and
                # health-probe them. The primary tier's work is wasted and the
                # user gets an error for a failure one retry would absorb.
                return await with_retry(
                    lambda: self._invoke_chat(
                        fb, model, turn.history, turn.temperature, turn.max_tokens, turn.system_prompt
                    ),
                    max_attempts=3,
                    delay_seconds=0.5,
                    exceptions=(AIProviderError,),
                    retry_after_attr="retry_after",
                )
            if _last_err:
                raise _last_err[0]
            raise ChatCompletionError("No fallback provider available", "no_fallback", model)

        try:
            logger.debug("ai_provider_call", model=model, temperature=turn.temperature)
            result = await with_fallback(_primary_call, _fallback_call, error_msg="Primary AI completion failed")
            logger.info("ai_chat_completion_succeeded", token_count=result.get("token_count"))
        except (AIProviderError, ChatCompletionError) as e:
            # P2.20 FIX: the user message was already committed above. On LLM
            # failure it would be left as a dangling turn with no assistant reply,
            # so remove it to keep the conversation consistent.
            if turn.user_message_id is not None:
                try:
                    async with local_session() as fresh_db:
                        await crud_chat_messages.delete(db=fresh_db, id=turn.user_message_id)
                        await fresh_db.commit()
                except Exception as cleanup_err:  # noqa: BLE001
                    logger.warning(
                        "Failed to clean up orphaned chat user message",
                        id=turn.user_message_id,
                        error=cleanup_err,
                    )
            err_code = getattr(e, "error_code", "completion_error")
            err_msg = getattr(e, "message", str(e))
            logger.error("Chat completion failed: ()", message=err_msg, error_code=err_code)
            if isinstance(e, ChatCompletionError):
                raise
            raise ChatCompletionError(err_msg, err_code, model) from e

        # Phase 3: Get fresh session for writing response
        await self._persist_assistant_message(
            session_id=session_id,
            content=result["message"],
            token_count=result.get("token_count"),
        )

        # P2-6: cost controls are no longer decorative — log the provider
        # breakdown on every successful completion (sync, no DB). Streaming
        # cannot log: stream chunks never carry token usage. isinstance gate
        # (not None-check) so mock/partial shapes never reach the logger.
        if isinstance(result.get("prompt_tokens"), int) or isinstance(result.get("completion_tokens"), int):
            from src.app.modules.ai.token_usage import AITokenUsageService, log_token_usage

            current_tenant = get_current_tenant()
            # P1.2.4: Attribute usage/cost to the provider that actually served
            # the completion (fallback provider on failover, not always primary).
            provider_name = str(result.get("provider") or self.provider.provider_name)
            log_token_usage(
                provider=provider_name,
                model=result.get("model", model),
                prompt_tokens=result.get("prompt_tokens") or 0,
                completion_tokens=result.get("completion_tokens") or 0,
                user_id=user_id,
                tenant_id=getattr(current_tenant, "id", None),
                session_id=session_id,
            )
            # P2-11: attach the persistence hook to the Completion return
            # path — save_token_usage writes the AITokenUsage analytics row
            # wherever the token breakdown exists (swallows its own errors).
            await AITokenUsageService.save_token_usage(
                self.db,
                provider=provider_name,
                model=result.get("model", model),
                prompt_tokens=result.get("prompt_tokens") or 0,
                completion_tokens=result.get("completion_tokens") or 0,
                user_id=user_id,
                tenant_id=getattr(current_tenant, "id", None),
                session_id=session_id,
            )

        return {
            "message": result["message"],
            "role": "assistant",
            "token_count": result.get("token_count"),
            "model": result.get("model", model),
            "finish_reason": result.get("finish_reason"),
        }

    async def prepare_stream_turn(
        self,
        session_id: int,
        user_id: int,
        request: ChatCompletionRequest,
    ) -> PreparedChatTurn:
        """Prepare and commit the user turn BEFORE returning a StreamingResponse (P1.2.2).

        Running preflight reads, ownership checks, and user-message persistence
        prior to StreamingResponse guarantees 404/403/429 responses carry real
        HTTP error statuses instead of HTTP 200 SSE followed by a mid-stream crash.
        """
        return await self._prepare_turn(session_id, user_id, request)

    async def complete_stream(
        self,
        session_id: int,
        user_id: int,
        request: ChatCompletionRequest,
        *,
        prepared_turn: PreparedChatTurn | None = None,
    ) -> AsyncGenerator[dict[str, Any]]:
        """Stream a chat completion for a session.

        C2: Releases DB connection during LLM streaming to prevent pool exhaustion.
        Same turn rules as complete() — both go through _prepare_turn.

        Yields dicts with 'content', 'done', and optionally 'token_count'.
        """
        turn = prepared_turn if prepared_turn is not None else await self._prepare_turn(session_id, user_id, request)
        model = turn.model

        # Phase 2: Stream from the provider (connection released)
        # Use list accumulation to avoid O(n²) string concatenation
        response_chunks: list[str] = []
        token_count = None
        active_provider_name = str(getattr(self.provider, "provider_name", "unknown"))

        current_tenant = get_current_tenant()

        try:
            _last_err: list[Exception] = []
            try:
                async for chunk in self._invoke_chat_stream(
                    self.provider, model, turn.history, turn.temperature, turn.max_tokens, turn.system_prompt
                ):
                    content = chunk.get("content", "")
                    if content:
                        response_chunks.append(content)
                    if chunk.get("done"):
                        token_count = chunk.get("token_count")
                    yield chunk
            except (AIProviderError, ChatCompletionError) as primary_err:
                _last_err.append(primary_err)
                # P1.2.5: Never trigger fallback after partial chunks were already
                # streamed to the client — doing so concatenates a second full
                # answer directly onto a truncated first answer.
                fb = await self._fallback_candidate() if not response_chunks else None
                if fb is not None:
                    logger.warning(
                        "Primary provider streaming failed before first chunk, attempting fallback",
                        error=str(primary_err),
                    )
                    active_provider_name = str(getattr(fb, "provider_name", active_provider_name))
                    try:
                        async for chunk in self._invoke_chat_stream(
                            fb, model, turn.history, turn.temperature, turn.max_tokens, turn.system_prompt
                        ):
                            content = chunk.get("content", "")
                            if content:
                                response_chunks.append(content)
                            if chunk.get("done"):
                                token_count = chunk.get("token_count")
                            yield chunk
                    except Exception as fallback_err:
                        logger.error("Fallback streaming also failed", error=str(fallback_err))
                        err_code = getattr(fallback_err, "error_code", "streaming_error")
                        err_msg = getattr(fallback_err, "message", str(fallback_err))
                        raise ChatCompletionError(err_msg, err_code, model) from fallback_err
                else:
                    err_code = getattr(primary_err, "error_code", "streaming_error")
                    err_msg = getattr(primary_err, "message", str(primary_err))
                    if isinstance(primary_err, ChatCompletionError):
                        raise primary_err
                    raise ChatCompletionError(err_msg, err_code, model) from primary_err

        finally:
            # Phase 3: Get fresh session for writing response + token metering in background
            full_response = "".join(response_chunks)
            # P2.21 FIX: persist even if the client disconnected before the final
            # 'done' chunk arrived, so a partial assistant turn isn't lost.
            if full_response:
                est_prompt_tokens = estimate_messages_tokens(turn.history)
                est_completion_tokens = estimate_tokens(full_response)
                effective_token_count = (
                    token_count if isinstance(token_count, int) else (est_prompt_tokens + est_completion_tokens)
                )

                async def _save_response(
                    resp_content: str,
                    resp_tokens: int | None,
                    tenant_ctx: Any,
                    provider_label: str,
                    prompt_toks: int,
                    completion_toks: int,
                ) -> None:
                    import asyncio
                    from contextlib import nullcontext

                    from src.app.core.tenancy.lifecycle import bound_tenant
                    from src.app.modules.ai.token_usage import AITokenUsageService, log_token_usage

                    tenant_id_val = getattr(tenant_ctx, "id", None)
                    log_token_usage(
                        provider=provider_label,
                        model=model,
                        prompt_tokens=prompt_toks,
                        completion_tokens=completion_toks,
                        user_id=user_id,
                        tenant_id=tenant_id_val,
                        session_id=session_id,
                        metadata={"streamed": True, "estimated": token_count is None},
                    )

                    max_retries = 3
                    for attempt in range(max_retries):
                        try:
                            # A6: re-bind the stream-time context for the retry
                            # span (the lifecycle seam owns set/clear); a None
                            # context keeps the task-inherited one via nullcontext.
                            scope = bound_tenant(tenant_ctx) if tenant_ctx else nullcontext()
                            with scope:
                                # P2-6: shared single-write helper (same as complete()).
                                await self._persist_assistant_message(session_id, resp_content, resp_tokens)
                                # P1.2.3: Persist streaming token usage analytics.
                                async with local_session() as usage_db:
                                    await AITokenUsageService.save_token_usage(
                                        usage_db,
                                        provider=provider_label,
                                        model=model,
                                        prompt_tokens=prompt_toks,
                                        completion_tokens=completion_toks,
                                        user_id=user_id,
                                        tenant_id=tenant_id_val,
                                        session_id=session_id,
                                        metadata={"streamed": True, "estimated": token_count is None},
                                    )
                            break
                        except Exception as e:
                            if attempt < max_retries - 1:
                                logger.warning(
                                    "Failed to save AI chat response in background task, retrying",
                                    attempt=attempt + 1,
                                    max_retries=max_retries,
                                    error=str(e),
                                )
                                import random

                                base_delay = 2 * (2**attempt)  # 2, 4, 8 seconds
                                jitter = random.uniform(0, 1)
                                await asyncio.sleep(base_delay + jitter)
                            else:
                                logger.error(
                                    "Failed to save AI chat response in background task after all retries", error=str(e)
                                )

                from src.app.core.utils.background_task import create_safe_task

                create_safe_task(
                    _save_response(
                        full_response,
                        effective_token_count,
                        current_tenant,
                        active_provider_name,
                        est_prompt_tokens,
                        est_completion_tokens,
                    )
                )


class ChatCompletionError(Exception):
    """Exception raised for chat completion errors."""

    def __init__(self, message: str, error_code: str, model: str | None = None):
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.model = model


def get_chat_completion_service(
    db: AsyncSession,
    provider: AIProvider | None = None,
    fallback_provider: AIProvider | None = None,
) -> ChatCompletionService:
    """Get ChatCompletionService instance."""
    return ChatCompletionService(db, provider=provider, fallback_provider=fallback_provider)
