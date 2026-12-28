# AI Module - Agent Guidance

## Package identity

AI chat service with Ollama integration for LLM interactions. Manages chat sessions, messages, user AI settings, and provides both standard and streaming completions. Includes rate limiting and context window management.

## Setup & run

```bash
uv run pytest tests/unit/modules/ai/ -v
uv run pytest tests/integration/modules/ai/ -v
```

## Patterns & conventions

Use services for AI operations — never call Ollama directly from routers:

```python
from src.app.modules.ai.service import (
    get_chat_session_service,
    get_chat_completion_service,
    get_ai_settings_service,
)

session_service = get_chat_session_service(db)
session = await session_service.create_session(user_id, ChatSessionCreate(title="New Chat"))

completion_service = get_chat_completion_service(db)
response = await completion_service.complete(session_id, user_id, request)
```

Handle streaming responses properly:

```python
from fastapi.responses import StreamingResponse

@router.post("/chat/stream")
async def chat_stream(...) -> StreamingResponse:
    async def generate():
        async for chunk in service.complete_stream(session_id, user_id, request):
            yield f"data: {json.dumps(chunk)}\n\n"
    return StreamingResponse(generate(), media_type="text/event-stream")
```

Use rate limiting middleware:

```python
from src.app.api.deps.ai_rate_limit import RateLimitedUser

@router.post("/chat")
async def chat_completion(current_user: RateLimitedUser, ...):
    ...
```

Handle AI exceptions properly — domain errors map through the central `EXCEPTION_HANDLERS` table:

```python
from src.app.modules.ai.unified_errors import ChatCompletionError
from src.app.shared.exceptions import ServiceUnavailableError

try:
    response = await completion_service.complete(session_id, user_id, request)
except ChatCompletionError as e:
    raise ServiceUnavailableError(e.message) from e
```

Use user settings for defaults:

```python
settings_service = get_ai_settings_service(db)
user_settings = await settings_service.get_or_create_settings(user_id)
model = request.model or user_settings.get("model", "gemma3")
```

## Module structure

```
src/app/modules/ai/
├── __init__.py              # Module facade (lazy __getattr__ re-exports)
├── router.py                # /ai endpoints
├── service.py               # Service classes
├── crud.py                  # CRUD operations
├── models.py                # SQLAlchemy models
├── schemas.py               # Pydantic schemas
├── providers.py             # AIProvider protocol + domain DTOs + errors
├── openai_provider.py       # OpenAI adapter (raw httpx)
├── anthropic_provider.py    # Anthropic adapter (raw httpx)
├── ollama_provider.py       # Ollama adapter (raw httpx)
├── factory.py               # AIProviderFactory (name -> adapter)
├── token_usage.py           # Token accounting
└── unified_errors.py        # AI-specific exceptions
```

`middleware.py` and `ollama_client.py` no longer exist here. The rate-limit adapter moved to `src/app/api/deps/ai_rate_limit.py`; `OllamaClient` became `ollama_provider.py`.

Provider placement: `providers.py` and the three `*_provider.py` adapters stay inside this module rather than moving to `src/app/clients/`. They speak plain `httpx`, not a vendor SDK, and `providers.py` is domain vocabulary the service layer constructs (`ChatMessage`) and consumes — relocating it would invert the dependency (see ADR-0007).

## Touch points

- Session service: `modules/ai/service.py::ChatSessionService`
- Completion service: `modules/ai/service.py::ChatCompletionService`
- Settings service: `modules/ai/service.py::AISettingsService`
- Provider protocol/DTOs: `modules/ai/providers.py::AIProvider`, `ChatMessage`, `ChatCompletionResponse`
- Provider factory: `modules/ai/factory.py::AIProviderFactory`
- Ollama adapter: `modules/ai/ollama_provider.py::OllamaProvider`
- Rate limiting: `core/security/budgets.py::probe` (`ai_chat` budget), adapted by `src/app/api/deps/ai_rate_limit.py`

## JIT index hints

```bash
rg -n "router\.(post|get|patch|delete)" src/app/modules/ai/router.py
rg -n "OllamaClient|ollama" src/app/modules/ai/
rg -n "async def (complete|create_session|get_settings)" src/app/modules/ai/
rg -n "RateLimiter|rate_limit" src/app/modules/ai/
```

## Common gotchas

- **Token estimation**: use 4 chars per token for rough estimation
- **Context window**: manage context size to avoid truncation
- **Rate limiting**: 60 requests per minute per user by default
- **Streaming & drain guards**: SSE format with proper `Content-Type` header. During graceful shutdown (`src/app/core/shutdown.py::is_draining()`), both `POST /api/v1/ai/sessions/{session_id}/chat` and `POST /api/v1/ai/sessions/{session_id}/chat/stream` short-circuit pre-flight with `503` + `Retry-After: 5` via the async `reject_when_draining` dependency (sharing `_assert_not_draining()` with handler-entry guards) before rate-limit accounting, DB checkout, or persisting user messages; active streams race upstream chunks against `get_shutdown_event()` (`src/app/modules/ai/completion.py::_iter_until_draining`), close the upstream iterator cleanly on shutdown or `CancelledError`, emit a single terminal `{"content": "", "done": true, "interrupted": true, "reason": "server_shutdown"}` frame, skip fallback providers, and cap partial-response persistence retries to `0.5s` (max 2 attempts).
- **Default model**: `gemma3`
- **Default temperature**: 0.7 (range: 0.0–2.0)
- **Default max tokens**: 2048 (range: 1–32000)

## Environment variables

```bash
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_TIMEOUT=120
```

Both are read from `settings.ai` (`AISettings` in `src/app/core/config/integrations.py`). `OllamaProvider` resolves both its default `base_url` and `timeout` from that setting — the constructor's default is `None`, meaning "use the configured one", not a hardcoded literal.

## Pre-PR checks

```bash
uv run pytest tests/unit/modules/ai/ -v && \
uv run ruff check src/app/modules/ai/ && \
uv run mypy src/app/modules/ai/
```
