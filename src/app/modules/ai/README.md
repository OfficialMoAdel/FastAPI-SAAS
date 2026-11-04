# ai

## Overview
Component package containing __init__.py, anthropic_provider.py, crud.py, factory.py, models.py, ollama_provider.py, openai_provider.py, providers.py, router.py, schemas.py, service.py, token_usage.py, unified_errors.py.

## Interface
- __init__.py:__getattr__
- anthropic_provider.py:AnthropicProvider
- crud.py:CRUDChatSession
- crud.py:CRUDChatMessage
- crud.py:CRUDAISettings
- factory.py:AIProviderFactory
- factory.py:get_provider
- models.py:AIChatSession
- models.py:AIChatMessage
- models.py:AISettings
- models.py:AITokenUsage
- ollama_provider.py:OllamaProvider
- openai_provider.py:OpenAIProvider
- providers.py:_truncate_body_for_log
- providers.py:AIProviderError
- providers.py:AITokenUsage
- providers.py:ChatMessage
- providers.py:ChatCompletionResponse
- providers.py:EmbeddingResponse
- providers.py:AIProvider
- router.py:get_chat_session_service
- router.py:get_chat_message_service
- router.py:get_ai_settings_service
- router.py:create_chat_session
- router.py:list_chat_sessions
- router.py:get_chat_session
- router.py:update_chat_session
- router.py:delete_chat_session
- router.py:list_session_messages
- router.py:get_ai_settings
- router.py:update_ai_settings
- router.py:list_available_models
- router.py:chat_completion
- router.py:chat_completion_stream
- router.py:create_chat_session [router.post('/sessions', response_model=ChatSessionRead, status_code=status.HTTP]
- router.py:list_chat_sessions [router.get('/sessions', response_model=ChatSessionList)]
- router.py:get_chat_session [router.get('/sessions/{session_id}', response_model=ChatSessionReadWithMessages)]
- router.py:update_chat_session [router.patch('/sessions/{session_id}', response_model=ChatSessionRead)]
- router.py:delete_chat_session [router.delete('/sessions/{session_id}', response_model=dict)]
- router.py:list_session_messages [router.get('/sessions/{session_id}/messages', response_model=ChatMessageList)]

## Invariants
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- anthropic_provider.py: raise self._map_error(e) from e
- anthropic_provider.py: raise AIProviderError(
- factory.py:DEFAULT_PROVIDER = 'ollama'
- factory.py:SUPPORTED_PROVIDERS = {'openai': OpenAIProvider, 'anthropic': AnthropicProvider, '
- factory.py: raise AIServerError(
- ollama_provider.py: raise self._map_error(e) from e
- ollama_provider.py: raise AIProviderError(
- openai_provider.py: raise self._map_error(e) from e
- providers.py:MAX_LOGGED_BODY_CHARS
- providers.py: raise AIProviderError(
- router.py: raise ServiceUnavailableError(e.message) from e
- service.py:_PAGE_TOTAL_LABEL = '__page_total'
- service.py:DEFAULT_CONTEXT_WINDOW = 8192
- service.py:MAX_SESSIONS_PER_TENANT = 100
- service.py: raise ModelNotFoundError("Tenant", "current")
- service.py: raise SessionLimitExceededError(
- service.py: raise ModelNotFoundError("ChatSession", "new")
- service.py: raise ModelNotFoundError("ChatSession", session_id)

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- anthropic_provider.py: imports httpx - outbound HTTP via httpx
- models.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- service.py: uses .commit( - commits database transactions

## Verification
- Run: `uv run pytest`
