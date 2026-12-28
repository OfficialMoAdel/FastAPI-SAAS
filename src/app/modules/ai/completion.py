"""AI chat completion, streaming, fallback orchestration, and background persistence (P4.2.2)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.db.database import local_session
from src.app.core.logger import get_logger
from src.app.core.shutdown import get_shutdown_event, is_draining
from src.app.core.tenancy.context import get_current_tenant
from src.app.modules.ai.crud import crud_chat_messages, crud_chat_sessions
from src.app.modules.ai.providers import AIProvider, AIProviderError
from src.app.modules.ai.quotas import (
    DEFAULT_CONTEXT_WINDOW,
    _ai_svc_attr,
    _default_ai_model,
    estimate_messages_tokens,
    estimate_tokens,
    truncate_context,
)
from src.app.modules.ai.schemas import ChatCompletionRequest, ChatMessageCreate
from src.app.modules.ai.sessions import AISettingsService, ChatMessageService, ChatSessionService

logger = get_logger(__name__)


def _shutdown_interrupted_chunk() -> dict[str, Any]:
    """Terminal SSE chunk emitted when graceful shutdown interrupts an active stream."""
    return {
        "content": "",
        "done": True,
        "interrupted": True,
        "reason": "server_shutdown",
    }


async def _iter_until_draining(
    stream_iter: AsyncIterator[dict[str, Any]],
) -> AsyncGenerator[dict[str, Any]]:
    """Yield upstream chunks until completion or process drain signal."""
    shutdown_event = get_shutdown_event()

    async def _next_chunk() -> dict[str, Any]:
        return await anext(stream_iter)

    shutdown_task: asyncio.Task[bool] = asyncio.create_task(shutdown_event.wait())
    try:
        while True:
            if shutdown_event.is_set():
                yield _shutdown_interrupted_chunk()
                return

            next_chunk_task: asyncio.Task[dict[str, Any]] = asyncio.create_task(_next_chunk())
            try:
                done, _ = await asyncio.wait(
                    {next_chunk_task, shutdown_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not next_chunk_task.done():
                    next_chunk_task.cancel()
                    results = await asyncio.gather(next_chunk_task, return_exceptions=True)
                    cancel_outcome = results[0]
                    if (
                        isinstance(cancel_outcome, Exception)
                        and not isinstance(cancel_outcome, StopAsyncIteration)
                    ):
                        logger.debug(
                            "ai_stream_chunk_cancelled_with_error",
                            error_type=type(cancel_outcome).__name__,
                            error=str(cancel_outcome),
                        )

            if shutdown_task in done and next_chunk_task not in done:
                yield _shutdown_interrupted_chunk()
                return

            try:
                chunk = next_chunk_task.result()
            except StopAsyncIteration:
                return
            yield chunk
            if chunk.get("done"):
                return
    finally:
        if not shutdown_task.done():
            shutdown_task.cancel()
            await asyncio.gather(shutdown_task, return_exceptions=True)
        aclose = getattr(stream_iter, "aclose", None)
        if callable(aclose):
            await aclose()


@dataclass(frozen=True)
class PreparedChatTurn:
    """Chat turn resolved, persisted, and ready for provider inference (DB connection released)."""

    model: str
    temperature: float
    max_tokens: int | None
    system_prompt: str | None
    history: list[dict[str, str]] = field(default_factory=list)
    user_message_id: int | None = None


class ChatCompletionError(Exception):
    """Exception raised for chat completion errors."""

    def __init__(self, message: str, error_code: str, model: str | None = None):
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.model = model


class ChatCompletionService:
    """Service for AI chat completions and SSE streaming via ``AIProvider``."""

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
        session_cls = _ai_svc_attr("ChatSessionService", ChatSessionService)
        msg_cls = _ai_svc_attr("ChatMessageService", ChatMessageService)
        settings_cls = _ai_svc_attr("AISettingsService", AISettingsService)
        self._session_service = session_cls(db)
        self._message_service = msg_cls(db)
        self._settings_service = settings_cls(db)

    async def _get_fallback_provider(self) -> Any | None:
        """Resolve fallback provider by constructing and health-probing candidates in parallel."""
        if self._fallback_provider is not None:
            return self._fallback_provider
        if self._injected_provider:
            return None
        from src.app.modules.ai.factory import SUPPORTED_PROVIDERS, AIProviderFactory

        current_name = getattr(self.provider, "provider_name", None)
        candidates = [name for name in SUPPORTED_PROVIDERS if name != current_name]
        if not candidates:
            return None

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
        """Invoke non-streaming completion on the ``AIProvider`` seam."""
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
        """Stream completion chunks from the ``AIProvider`` seam."""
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
        *,
        persist_message: bool = True,
    ) -> None:
        """Persist assistant reply and bump ``updated_at`` in a fresh DB session."""
        session_factory = _ai_svc_attr("local_session", local_session)
        msg_cls = _ai_svc_attr("ChatMessageService", ChatMessageService)
        sessions_crud = _ai_svc_attr("crud_chat_sessions", crud_chat_sessions)

        async with session_factory() as fresh_db:
            # P2 (R1-64): Stage assistant message and session updated_at in ONE
            # atomic transaction (commit=False) so a failure bumping updated_at
            # rolls back both writes and retries can never duplicate assistant rows.
            if persist_message:
                message_service = msg_cls(fresh_db)
                await message_service.add_message(
                    session_id=session_id,
                    data=ChatMessageCreate(role="assistant", content=content),
                    token_count=token_count,
                    commit=False,
                )
            await sessions_crud.update(
                db=fresh_db,
                object={"updated_at": datetime.now(UTC)},
                id=session_id,
                commit=False,
            )
            await fresh_db.commit()

    async def _prepare_turn(
        self,
        session_id: int,
        user_id: int,
        request: ChatCompletionRequest,
    ) -> PreparedChatTurn:
        """Load session/settings/history, persist user turn, and commit BEFORE LLM inference."""
        session_cls = _ai_svc_attr("ChatSessionService", ChatSessionService)
        settings_cls = _ai_svc_attr("AISettingsService", AISettingsService)
        msg_cls = _ai_svc_attr("ChatMessageService", ChatMessageService)
        truncate_fn = _ai_svc_attr("truncate_context", truncate_context)

        session = await session_cls(self.db).get_session(session_id, user_id)
        user_settings = await settings_cls(self.db).get_or_create_settings(user_id)
        messages_result = await msg_cls(self.db).get_session_messages(
            session_id, user_id, limit=50, descending=True
        )

        model = request.model or session.get("model") or user_settings.get("model", _default_ai_model())
        temperature = request.temperature if request.temperature is not None else user_settings.get("temperature", 0.7)
        max_tokens = request.max_tokens if request.max_tokens is not None else user_settings.get("max_tokens", 2048)
        system_prompt = user_settings.get("system_prompt")

        # Reverse newest-first DB window back to chronological order before appending the user turn.
        history = [{"role": m["role"], "content": m["content"]} for m in reversed(messages_result.get("data", []))]
        history.append({"role": "user", "content": request.message.strip()})
        history = truncate_fn(
            messages=history,
            max_tokens=DEFAULT_CONTEXT_WINDOW,
            system_prompt=system_prompt,
            reserve_for_response=max_tokens,
        )

        user_msg = await self._message_service.add_message(
            session_id=session_id,
            data=ChatMessageCreate(role="user", content=request.message),
        )
        user_msg_id = user_msg.get("id") if isinstance(user_msg, dict) else getattr(user_msg, "id", None)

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
        fallback = await self._get_fallback_provider()
        if fallback is None:
            return None
        return fallback

    @staticmethod
    def _resolve_fallback_model(fallback: Any, primary_model: str) -> str:
        """Resolve a compatible model name for a fallback AI provider (P1-7 9.1)."""
        default_model = getattr(fallback, "default_model", None)
        if isinstance(default_model, str) and default_model.strip():
            return default_model.strip()
        provider_name = str(getattr(fallback, "provider_name", "") or "").lower()
        defaults = {
            "openai": "gpt-4o-mini",
            "anthropic": "claude-3-5-haiku-latest",
            "ollama": "gemma3",
        }
        return defaults.get(provider_name, primary_model)

    async def complete(
        self,
        session_id: int,
        user_id: int,
        request: ChatCompletionRequest,
    ) -> dict[str, Any]:
        """Generate a chat completion while keeping the DB connection released during inference."""
        from src.app.core.utils.retry import with_fallback, with_retry

        session_factory = _ai_svc_attr("local_session", local_session)
        messages_crud = _ai_svc_attr("crud_chat_messages", crud_chat_messages)
        get_tenant = _ai_svc_attr("get_current_tenant", get_current_tenant)
        log = _ai_svc_attr("logger", logger)

        turn = await self._prepare_turn(session_id, user_id, request)
        model = turn.model
        _last_err: list[Exception] = []

        async def _primary_call() -> dict[str, Any]:
            try:
                return await with_retry(
                    lambda: self._invoke_chat(
                        self.provider, model, turn.history, turn.temperature, turn.max_tokens, turn.system_prompt
                    ),
                    max_attempts=4,
                    delay_seconds=0.5,
                    max_elapsed=15.0,
                    exceptions=(AIProviderError,),
                    retry_after_attr="retry_after",
                )
            except Exception as e:
                _last_err.append(e)
                raise

        failed_model = model

        async def _fallback_call() -> dict[str, Any]:
            nonlocal failed_model
            fb = await self._fallback_candidate()
            if fb is not None:
                fb_model = self._resolve_fallback_model(fb, model)
                failed_model = fb_model
                log.warning(
                    "Primary AI provider failed after retries, attempting fallback provider",
                    fallback_model=fb_model,
                )
                return await with_retry(
                    lambda: self._invoke_chat(
                        fb, fb_model, turn.history, turn.temperature, turn.max_tokens, turn.system_prompt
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
            log.debug("ai_provider_call", model=model, temperature=turn.temperature)
            result = await with_fallback(_primary_call, _fallback_call, error_msg="Primary AI completion failed")
            log.info("ai_chat_completion_succeeded", token_count=result.get("token_count"))
        except (AIProviderError, ChatCompletionError) as e:
            if turn.user_message_id is not None:
                try:
                    async with session_factory() as fresh_db:
                        await messages_crud.delete(db=fresh_db, id=turn.user_message_id)
                        await fresh_db.commit()
                except Exception as cleanup_err:  # noqa: BLE001
                    log.warning(
                        "Failed to clean up orphaned chat user message",
                        id=turn.user_message_id,
                        error=cleanup_err,
                    )
            err_code = getattr(e, "error_code", "completion_error")
            err_msg = getattr(e, "message", str(e))
            log.error("Chat completion failed: ()", message=err_msg, error_code=err_code)
            if isinstance(e, ChatCompletionError):
                raise
            raise ChatCompletionError(err_msg, err_code, failed_model) from e

        await self._persist_assistant_message(
            session_id=session_id,
            content=result["message"],
            token_count=result.get("token_count"),
        )

        if isinstance(result.get("prompt_tokens"), int) or isinstance(result.get("completion_tokens"), int):
            from src.app.modules.ai.token_usage import AITokenUsageService, log_token_usage

            current_tenant = get_tenant()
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
        """Preflight ownership checks and commit the user message before opening ``StreamingResponse``."""
        return await self._prepare_turn(session_id, user_id, request)

    def _schedule_orphan_user_message_cleanup(
        self,
        *,
        user_message_id: int,
        tenant_ctx: Any,
        session_factory: Any,
        log: Any,
    ) -> None:
        """Delete a pre-committed user turn when streaming fails or drains before yielding content."""
        from contextlib import nullcontext

        from sqlalchemy.exc import SQLAlchemyError

        from src.app.core.tenancy.lifecycle import bound_tenant
        from src.app.core.utils.background_task import create_safe_task
        from src.app.shared.exceptions import AppException

        messages_crud = _ai_svc_attr("crud_chat_messages", crud_chat_messages)

        async def _cleanup() -> None:
            try:
                scope = bound_tenant(tenant_ctx) if tenant_ctx else nullcontext()
                with scope:
                    async with session_factory() as fresh_db:
                        await messages_crud.delete(db=fresh_db, id=user_message_id)
                        await fresh_db.commit()
            except (
                AppException,
                SQLAlchemyError,
                OSError,
                RuntimeError,
                TimeoutError,
                LookupError,
                ValueError,
                TypeError,
            ) as err:
                log.warning(
                    "Failed to clean up orphaned streamed chat user message",
                    id=user_message_id,
                    error=str(err),
                )

        create_safe_task(_cleanup(), name="ai_stream_orphan_user_msg_cleanup")

    async def complete_stream(
        self,
        session_id: int,
        user_id: int,
        request: ChatCompletionRequest,
        *,
        prepared_turn: PreparedChatTurn | None = None,
    ) -> AsyncGenerator[dict[str, Any]]:
        """Stream a chat completion with pre-first-chunk fallback guard and async token metering."""
        session_factory = _ai_svc_attr("local_session", local_session)
        get_tenant = _ai_svc_attr("get_current_tenant", get_current_tenant)
        log = _ai_svc_attr("logger", logger)

        turn = prepared_turn if prepared_turn is not None else await self._prepare_turn(session_id, user_id, request)
        model = turn.model

        response_chunks: list[str] = []
        token_count = None
        active_provider_name = str(getattr(self.provider, "provider_name", "unknown"))
        active_model = model
        current_tenant = get_tenant()
        completed_normally = False

        try:
            if is_draining():
                yield _shutdown_interrupted_chunk()
                return
            interrupted = False
            try:
                async for chunk in _iter_until_draining(
                    self._invoke_chat_stream(
                        self.provider, model, turn.history, turn.temperature, turn.max_tokens, turn.system_prompt
                    )
                ):
                    if chunk.get("interrupted"):
                        interrupted = True
                    content = chunk.get("content", "")
                    if content:
                        response_chunks.append(content)
                    if chunk.get("done"):
                        token_count = chunk.get("token_count")
                    yield chunk
            except (AIProviderError, ChatCompletionError) as primary_err:
                # Never trigger fallback after partial chunks were already yielded or during shutdown drain.
                fb = await self._fallback_candidate() if not response_chunks and not is_draining() else None
                if fb is not None:
                    fb_model = self._resolve_fallback_model(fb, model)
                    log.warning(
                        "Primary provider streaming failed before first chunk, attempting fallback",
                        error=str(primary_err),
                        fallback_model=fb_model,
                    )
                    active_provider_name = str(getattr(fb, "provider_name", active_provider_name))
                    active_model = fb_model
                    try:
                        async for chunk in _iter_until_draining(
                            self._invoke_chat_stream(
                                fb, fb_model, turn.history, turn.temperature, turn.max_tokens, turn.system_prompt
                            )
                        ):
                            if chunk.get("interrupted"):
                                interrupted = True
                            content = chunk.get("content", "")
                            if content:
                                response_chunks.append(content)
                            if chunk.get("done"):
                                token_count = chunk.get("token_count")
                            yield chunk
                    except Exception as fallback_err:
                        log.error("Fallback streaming also failed", error=str(fallback_err))
                        err_code = getattr(fallback_err, "error_code", "streaming_error")
                        err_msg = getattr(fallback_err, "message", str(fallback_err))
                        raise ChatCompletionError(err_msg, err_code, fb_model) from fallback_err
                else:
                    err_code = getattr(primary_err, "error_code", "streaming_error")
                    err_msg = getattr(primary_err, "message", str(primary_err))
                    if isinstance(primary_err, ChatCompletionError):
                        raise primary_err
                    raise ChatCompletionError(err_msg, err_code, model) from primary_err
            completed_normally = not interrupted
        finally:
            full_response = "".join(response_chunks)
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
                    import random
                    from contextlib import nullcontext

                    from src.app.core.tenancy.lifecycle import bound_tenant
                    from src.app.modules.ai.token_usage import AITokenUsageService, log_token_usage

                    tenant_id_val = getattr(tenant_ctx, "id", None)
                    log_token_usage(
                        provider=provider_label,
                        model=active_model,
                        prompt_tokens=prompt_toks,
                        completion_tokens=completion_toks,
                        user_id=user_id,
                        tenant_id=tenant_id_val,
                        session_id=session_id,
                        metadata={"streamed": True, "estimated": token_count is None},
                    )

                    max_retries = 2 if is_draining() else 3
                    message_saved = False
                    for attempt in range(max_retries):
                        try:
                            scope = bound_tenant(tenant_ctx) if tenant_ctx else nullcontext()
                            with scope:
                                # P1-7 (9.3): Only persist the assistant message
                                # once; retries after a usage/session failure
                                # must not duplicate assistant rows.
                                await self._persist_assistant_message(
                                    session_id,
                                    resp_content,
                                    resp_tokens,
                                    persist_message=not message_saved,
                                )
                                message_saved = True
                                async with session_factory() as usage_db:
                                    await AITokenUsageService.save_token_usage(
                                        usage_db,
                                        provider=provider_label,
                                        model=active_model,
                                        prompt_tokens=prompt_toks,
                                        completion_tokens=completion_toks,
                                        user_id=user_id,
                                        tenant_id=tenant_id_val,
                                        session_id=session_id,
                                        metadata={"streamed": True, "estimated": token_count is None},
                                    )
                            break
                        except Exception as e:
                            draining_now = is_draining()
                            effective_max = 2 if draining_now else max_retries
                            if attempt < effective_max - 1:
                                log.warning(
                                    "Failed to save AI chat response in background task, retrying",
                                    attempt=attempt + 1,
                                    max_retries=effective_max,
                                    error=str(e),
                                )
                                delay = 0.5 if draining_now else (2 * (2**attempt) + random.uniform(0, 1))
                                await asyncio.sleep(delay)
                            else:
                                log.error(
                                    "Failed to save AI chat response in background task after all retries",
                                    error=str(e),
                                )
                                break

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
            elif not completed_normally and turn.user_message_id is not None:
                self._schedule_orphan_user_message_cleanup(
                    user_message_id=turn.user_message_id,
                    tenant_ctx=current_tenant,
                    session_factory=session_factory,
                    log=log,
                )


def get_chat_completion_service(
    db: AsyncSession,
    provider: AIProvider | None = None,
    fallback_provider: AIProvider | None = None,
) -> ChatCompletionService:
    """Construct a ``ChatCompletionService`` instance."""
    return ChatCompletionService(db, provider=provider, fallback_provider=fallback_provider)


__all__ = [
    "ChatCompletionError",
    "ChatCompletionService",
    "PreparedChatTurn",
    "get_chat_completion_service",
]
