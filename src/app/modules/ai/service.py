"""AI service compatibility facade (P4.2.2).

Focused implementations live in sibling modules:
- :mod:`src.app.modules.ai.quotas` — token estimation, context truncation, tier session limits
- :mod:`src.app.modules.ai.sessions` — ``ChatSessionService``, ``ChatMessageService``, ``AISettingsService``
- :mod:`src.app.modules.ai.completion` — ``ChatCompletionService``, streaming, fallback, persistence
"""

from __future__ import annotations

from src.app.core.config import settings as app_settings  # noqa: F401
from src.app.core.db.database import local_session  # noqa: F401
from src.app.core.db.scoped import execute_scoped  # noqa: F401
from src.app.core.logger import get_logger
from src.app.core.security.ownership import require_resource_ownership  # noqa: F401
from src.app.core.tenancy.context import get_current_tenant  # noqa: F401
from src.app.modules._base.service import fetch_page_with_total  # noqa: F401
from src.app.modules.ai.completion import (
    ChatCompletionError,
    ChatCompletionService,
    PreparedChatTurn,
    get_chat_completion_service,
)
from src.app.modules.ai.crud import crud_ai_settings, crud_chat_messages, crud_chat_sessions  # noqa: F401
from src.app.modules.ai.quotas import (
    DEFAULT_CONTEXT_WINDOW,
    MAX_SESSIONS_PER_TENANT,
    _default_ai_model,
    _get_token_encoding,
    estimate_messages_tokens,
    estimate_tokens,
    resolve_session_limit,
    truncate_context,
)
from src.app.modules.ai.sessions import (
    AISettingsService,
    ChatMessageInternal,
    ChatMessageService,
    ChatSessionService,
)

logger = get_logger(__name__)

__all__ = [
    "AISettingsService",
    "ChatCompletionError",
    "ChatCompletionService",
    "ChatMessageInternal",
    "ChatMessageService",
    "ChatSessionService",
    "DEFAULT_CONTEXT_WINDOW",
    "MAX_SESSIONS_PER_TENANT",
    "PreparedChatTurn",
    "_default_ai_model",
    "_get_token_encoding",
    "estimate_messages_tokens",
    "estimate_tokens",
    "get_chat_completion_service",
    "resolve_session_limit",
    "truncate_context",
]
