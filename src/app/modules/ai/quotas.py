"""AI token estimation, context window truncation, and tier session quota resolution (P4.2.2)."""

from __future__ import annotations

import sys
from typing import Any

import tiktoken

from src.app.core.config import settings as app_settings

DEFAULT_CONTEXT_WINDOW = 8192
MAX_SESSIONS_PER_TENANT = 100

# cl100k_base approximates GPT/Claude BPE tokenizers; lazily loaded once per process.
_token_encoding: tiktoken.Encoding | None = None


def _ai_svc_attr(name: str, default: Any) -> Any:
    """Resolve seam via ai.service when loaded so existing test patches stay transparent."""
    mod = sys.modules.get("src.app.modules.ai.service")
    return getattr(mod, name, default) if mod is not None else default


def _default_ai_model() -> str:
    """Resolve the configured default AI model."""
    return str(getattr(app_settings.ai, "OLLAMA_DEFAULT_MODEL", None) or "gemma3")


def resolve_session_limit(tier_name: str | None) -> int:
    """Resolve the maximum concurrent AI chat sessions permitted for ``tier_name``."""
    from src.app.modules.tiers import resolve_entitlement

    default_cap: int = _ai_svc_attr("MAX_SESSIONS_PER_TENANT", MAX_SESSIONS_PER_TENANT)
    return resolve_entitlement(tier_name).ai_max_sessions if tier_name is not None else default_cap


def _get_token_encoding() -> tiktoken.Encoding:
    global _token_encoding
    if _token_encoding is None:
        _token_encoding = tiktoken.get_encoding("cl100k_base")
    return _token_encoding


def estimate_tokens(text: str | None) -> int:
    """Estimate token count with tiktoken, falling back to ``len(text) // 4``."""
    if not text:
        return 0
    try:
        return len(_get_token_encoding().encode(text))
    except Exception:
        return len(text) // 4


def estimate_messages_tokens(messages: list[dict[str, str]]) -> int:
    """Estimate total tokens for a list of chat messages (role + content + 4-token framing)."""
    total = 0
    for msg in messages:
        total += estimate_tokens(msg.get("role", ""))
        total += estimate_tokens(msg.get("content", ""))
        total += 4
    return total


def truncate_context(
    messages: list[dict[str, str]],
    max_tokens: int = DEFAULT_CONTEXT_WINDOW,
    system_prompt: str | None = None,
    reserve_for_response: int = 1024,
) -> list[dict[str, str]]:
    """Truncate message history (FIFO, keeping newest turns) to fit within ``max_tokens``."""
    if not messages:
        return []

    available_tokens = max_tokens - reserve_for_response
    if system_prompt:
        available_tokens -= estimate_tokens(system_prompt)
        available_tokens -= 4

    if available_tokens <= 0:
        return messages[-1:] if messages else []

    truncated: list[dict[str, str]] = []
    current_tokens = 0

    for msg in reversed(messages):
        msg_tokens = estimate_tokens(msg.get("content", "")) + estimate_tokens(msg.get("role", "")) + 4
        if current_tokens + msg_tokens <= available_tokens:
            truncated.append(msg)
            current_tokens += msg_tokens
        else:
            break

    truncated.reverse()
    if not truncated:
        # P1-7 (9.2): Never return [] when messages is non-empty; keep the
        # newest turn so LLM providers do not reject an empty conversation.
        return messages[-1:]
    return truncated


__all__ = [
    "DEFAULT_CONTEXT_WINDOW",
    "MAX_SESSIONS_PER_TENANT",
    "_default_ai_model",
    "_get_token_encoding",
    "estimate_messages_tokens",
    "estimate_tokens",
    "resolve_session_limit",
    "truncate_context",
]
