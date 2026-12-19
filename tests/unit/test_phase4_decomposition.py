"""Behavioral & structural verification suite for Phase 4.2 (mega-service decomposition)."""

from __future__ import annotations

import inspect
from pathlib import Path

from src.app.core.security import encoding, jwt_service, revocation, verification
from src.app.modules.ai import completion, quotas, sessions
from src.app.modules.ai import service as ai_service
from src.app.modules.notifications import recovery, sender, templates
from src.app.modules.notifications import service as notifications_service

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestP42NotificationsDecomposition:
    def test_notifications_facade_delegates_and_stays_slim(self) -> None:
        assert notifications_service.validate_required_email_templates is templates.validate_required_email_templates
        assert notifications_service.send_email_task is sender.send_email_task
        assert notifications_service.handle_notification_request_event is sender.handle_notification_request_event
        assert notifications_service.recover_stuck_notifications is recovery.recover_stuck_notifications
        assert notifications_service._notifications_jobs_live is recovery._notifications_jobs_live

        # Exercise template rendering behavior directly through the split module.
        rendered = templates.render_template_source("Hello {{ name }}", {"name": "World"})
        assert rendered == "Hello World"

        facade_lines = len(inspect.getsourcelines(notifications_service)[0])
        assert facade_lines < 260, f"notifications/service.py should stay a slim coordinator, got {facade_lines} lines"


class TestP42AIDecomposition:
    def test_ai_facade_delegates_and_stays_slim(self) -> None:
        assert ai_service.estimate_tokens is quotas.estimate_tokens
        assert ai_service.truncate_context is quotas.truncate_context
        assert ai_service.ChatSessionService is sessions.ChatSessionService
        assert ai_service.ChatMessageService is sessions.ChatMessageService
        assert ai_service.AISettingsService is sessions.AISettingsService
        assert ai_service.ChatCompletionService is completion.ChatCompletionService
        assert ai_service.PreparedChatTurn is completion.PreparedChatTurn
        assert ai_service.ChatCompletionError is completion.ChatCompletionError

        # Exercise quota/truncation behavior directly through the split module.
        assert quotas.estimate_tokens("hello world") >= 2
        assert quotas.truncate_context([{"role": "user", "content": "hi"}], max_tokens=2048) == [
            {"role": "user", "content": "hi"}
        ]

        facade_lines = len(inspect.getsourcelines(ai_service)[0])
        assert facade_lines < 100, f"ai/service.py should be a slim facade, got {facade_lines} lines"


class TestP42JWTDecomposition:
    def test_jwt_facade_delegates_and_stays_slim(self) -> None:
        assert jwt_service.TokenType is encoding.TokenType
        assert jwt_service.create_access_token is encoding.create_access_token
        assert jwt_service.create_refresh_token is encoding.create_refresh_token
        assert jwt_service.verify_token is verification.verify_token
        assert jwt_service.is_token_revoked is verification.is_token_revoked
        assert jwt_service.subject_log_ref is verification.subject_log_ref
        assert jwt_service.blacklist_token is revocation.blacklist_token
        assert jwt_service.blacklist_tokens is revocation.blacklist_tokens

        # Exercise subject hashing behavior directly through the split module.
        ref1 = verification.subject_log_ref("alice@example.com")
        ref2 = verification.subject_log_ref("alice@example.com")
        assert ref1 == ref2 and len(ref1) == 16
        assert verification.subject_log_ref(None) == "anonymous"

        facade_lines = len(inspect.getsourcelines(jwt_service)[0])
        assert facade_lines < 160, f"jwt_service.py should be a slim facade, got {facade_lines} lines"


class TestP42ADRArchived:
    def test_decomposition_adr_exists(self) -> None:
        adr = REPO_ROOT / "docs" / "adr" / "0030-mega-service-decomposition-and-invariants.md"
        assert adr.is_file()
        assert adr.stat().st_size > 1000
