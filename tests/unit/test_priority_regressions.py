"""Consolidated unit regression tests for P0-P3 priority fixes.

Consolidates:
- test_p0_critical_regressions.py (P0-1..P0-4)
- test_p0_deployment_blockers.py (P0-2a..P0-2c import & session-module checks)
- test_p1_high_priority_regressions.py (P1-1..P1-6)
- test_p2_medium_priority_regressions.py (P2-1..P2-5)
- test_p3_code_quality_regressions.py (P3-1..P3-3)
"""

from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from src.app.api.deps.auth import AuthenticatedUser
from src.app.core.config.environment import EnvironmentOption
from src.app.core.env_validator import EnvironmentValidator
from src.app.core.middleware_exempt import is_path_exempt as is_common_path_exempt
from src.app.core.utils.ip_utils import is_trusted_proxy
from src.app.middleware.tenant import is_path_exempt as is_tenant_path_exempt
from src.app.modules import feature_flags
from src.app.modules._base.service import BaseService
from src.app.modules.ai.router import chat_completion
from src.app.modules.ai.service import ChatCompletionError
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.audit_logs.models import AuditLog
from src.app.modules.audit_logs.service import AuditLogService
from src.app.modules.auth.crud import crud_passkey_credentials, crud_user_sso_connections
from src.app.modules.auth.models import MFAMethod
from src.app.modules.auth.schemas import MFAEnableRequest
from src.app.modules.auth.services.lockout import LoginLockoutPolicy
from src.app.modules.auth.services.mfa import MFAService
from src.app.modules.billing.service import PricingService
from src.app.modules.notifications.service import NotificationService
from src.app.modules.users.models import User
from src.app.modules.webhooks.signer import is_timestamp_fresh, sign_payload, verify_signature
from src.app.shared.exceptions import (
    ModelNotFoundError,
    ServiceUnavailableError,
    TenantContextError,
    ValidationError,
)

logger = logging.getLogger(__name__)


class TestP0CriticalRegressions:
    """Regression test suite for P0 Critical fixes."""

    @pytest.mark.asyncio
    async def test_p0_1_get_multi_missing_tenant_fails_closed(self) -> None:
        """P0-1: get_multi must raise TenantContextError when tenant context is missing."""
        mock_db = MagicMock()
        service = BaseService[User](model=User, db=mock_db)

        with pytest.raises(TenantContextError):
            await service.get_multi()

    def test_p0_2_sso_callback_is_tenant_exempt(self) -> None:
        """P0-2: SSO callback paths must be exempt in TenantMiddleware."""
        assert is_tenant_path_exempt("/api/v1/account/sso/google/callback") is True
        assert is_tenant_path_exempt("/api/v1/account/sso/github/callback") is True
        assert is_tenant_path_exempt("/api/v1/account/sso/apple/callback") is True
        assert is_tenant_path_exempt("/api/v1/account/sso/microsoft/callback") is True
        assert is_tenant_path_exempt("/api/v1/account/sso/google/authorize") is True

    def test_p0_3_webhook_rotation_header_prefix(self) -> None:
        """P0-3: Secondary signature must include v1= prefix and be accepted by verify_signature."""
        payload = {"event": "invoice.paid", "amount": 100}
        active_secret = "whsec_active_rotation_test_value_1"
        old_secret = "whsec_previous_rotation_test_value_2"
        timestamp = 1700000000

        active_header = sign_payload(payload, active_secret, timestamp)
        old_header = sign_payload(payload, old_secret, timestamp)
        old_v1 = old_header.split("v1=", 1)[1]

        rotation_header = f"{active_header},v1={old_v1}"

        assert rotation_header.count("v1=") == 2

        with patch("src.app.modules.webhooks.signer.time.time", return_value=timestamp):
            assert verify_signature(payload, active_secret, rotation_header) is True
            assert verify_signature(payload, old_secret, rotation_header) is True

    def test_p0_4_testclient_not_trusted_in_production(self) -> None:
        """P0-4: testclient IP must not be trusted in production environment."""
        from src.app.core.config import settings

        with patch.object(settings.env, "ENVIRONMENT", EnvironmentOption.PRODUCTION):
            assert is_trusted_proxy("testclient") is False

        with patch.object(settings.env, "ENVIRONMENT", EnvironmentOption.LOCAL):
            assert is_trusted_proxy("testclient") is True


class TestBrokenImportsFix:
    """P0 deployment-blocker import sanity checks."""

    def test_feature_flags_imports_successfully(self) -> None:
        """P0-2a: feature_flags module must import without error."""
        assert feature_flags is not None
        assert feature_flags.__name__ == "src.app.modules.feature_flags"

    def test_notification_template_engine_imports_successfully(self) -> None:
        """P0-2b: the live email-template engine must import without error."""
        from src.app.modules import notifications

        assert notifications is not None
        assert notifications.__name__ == "src.app.modules.notifications"

    def test_rls_imports_successfully(self) -> None:
        """P0-2c: rls.py must import without error."""
        from src.app.core.db import rls

        assert rls is not None
        assert rls.__name__ == "src.app.core.db.rls"

    def test_no_session_module_references(self) -> None:
        """Verify no code references non-existent session module."""
        src_path = Path("src/app")
        broken_import = "from src.app.core.db.session"

        found_files = []
        for py_file in src_path.rglob("*.py"):
            try:
                content = py_file.read_text(encoding="utf-8")
                if broken_import in content:
                    found_files.append(str(py_file))
            except Exception:
                continue

        assert not found_files, f"Found broken imports in: {found_files}"


class TestP1HighPriorityRegressions:
    """Regression test suite for P1 High Priority fixes."""

    @pytest.mark.asyncio
    async def test_p1_1_lockout_policy_is_locked_does_not_increment(self) -> None:
        """P1-1: is_locked check must be read-only and not increment attempt counters."""
        lockout = LoginLockoutPolicy()
        mock_redis = AsyncMock()
        mock_redis.get.return_value = None

        is_locked = await lockout.is_locked(mock_redis, "victim@example.com", user_id=42)
        assert is_locked is False
        mock_redis.get.assert_called_once_with("login_attempts:user:42")
        assert mock_redis.eval.call_count == 0

    def test_p1_2_mfa_methods_has_unique_constraint(self) -> None:
        """P1-2: MFAMethod model must define unique constraint on (user_id, type)."""
        table_args = getattr(MFAMethod, "__table_args__", ())
        constraint_found = False
        for arg in table_args:
            if hasattr(arg, "columns"):
                col_names = [col.name if hasattr(col, "name") else str(col) for col in arg.columns]
                if "user_id" in col_names and "type" in col_names:
                    constraint_found = True
                    break
        assert constraint_found is True

    @pytest.mark.asyncio
    async def test_p1_2_mfa_service_handles_integrity_error(self) -> None:
        """P1-2: enable_mfa must catch IntegrityError and raise ValidationError."""
        service = MFAService()
        mock_db = AsyncMock()
        mock_db.commit.side_effect = IntegrityError("duplicate key", params={}, orig=Exception("unique constraint"))

        with (
            patch("src.app.modules.auth.services.mfa.crud_mfa_methods.get", return_value=None),
            patch("src.app.modules.auth.services.mfa.get_redis") as mock_get_redis,
            patch("pyotp.TOTP.verify", return_value=True),
            patch.object(service, "_encrypt_secret", return_value="enc_secret"),
            patch.object(service, "_generate_backup_codes", return_value=["c1", "c2"]),
            patch.object(service, "_hash_backup_code", return_value="hashed_code"),
            patch("src.app.modules.users.UserDirectory.member", new_callable=AsyncMock) as mock_member,
        ):
            mock_member.return_value = MagicMock(tenant_id=uuid.uuid4())
            mock_redis = AsyncMock()
            mock_redis.get.return_value = b"1:JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
            mock_get_redis.return_value = mock_redis

            req = MFAEnableRequest(setup_token="setup_123", totp_token="123456", password="CurrentPassword123!")
            with pytest.raises(ValidationError) as exc_info:
                await service.enable_mfa(user_id=1, request=req, db=mock_db)

            assert "MFA is already enabled" in str(exc_info.value.detail)
            mock_db.rollback.assert_called_once()

    def test_p1_4_signer_asymmetric_freshness_window(self) -> None:
        """P1-4: Signer must reject future timestamps > 60s and stale timestamps > 300s."""
        now = int(time.time())

        assert is_timestamp_fresh(now, future_skew_seconds=60) is True
        assert is_timestamp_fresh(now - 100, future_skew_seconds=60) is True
        assert is_timestamp_fresh(now + 30, future_skew_seconds=60) is True
        assert is_timestamp_fresh(now + 90, future_skew_seconds=60) is False
        assert is_timestamp_fresh(now - 350, future_skew_seconds=60) is False

    @pytest.mark.asyncio
    async def test_p1_5_unban_ip_publishes_invalidation(self) -> None:
        """P1-5: unban_ip must publish invalidation to ban:l1_invalidate."""
        from src.app.core.security.auto_ban import unban_ip

        mock_redis = AsyncMock()
        mock_redis.delete.return_value = 1
        with (
            patch("src.app.core.security.auto_ban.get_redis", return_value=mock_redis),
            patch("src.app.core.security.auto_ban._publish_ban_l1_invalidation", new_callable=AsyncMock) as mock_pub,
        ):
            result = await unban_ip("198.51.100.1")
            assert result is True
            mock_pub.assert_called_once_with("198.51.100.1")

    @pytest.mark.asyncio
    async def test_p1_6_rotate_api_key_scopes_query_to_tenant(self) -> None:
        """P1-6: rotate_api_key returns 404 for keys belonging to another tenant."""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        service = APIKeyService(mock_db)
        tenant_a = uuid.uuid4()

        with pytest.raises(ModelNotFoundError):
            await service.rotate_api_key(
                key_id=999,
                user_id=1,
                tenant_id=tenant_a,
                grace_period_days=7,
            )


class TestP2MediumPriorityRegressions:
    """Regression test suite for P2 Medium Priority fixes."""

    def test_p2_1_audit_log_model_has_tenant_action_index(self) -> None:
        """P2-1: AuditLog must declare idx_audit_tenant_action composite index."""
        table_args = getattr(AuditLog, "__table_args__", ())
        index_found = False
        for arg in table_args:
            if hasattr(arg, "name") and arg.name == "idx_audit_tenant_action":
                index_found = True
                break
        assert index_found is True

    @pytest.mark.asyncio
    async def test_p2_2_event_bus_batch_job_ttl(self) -> None:
        """P2-2: _publish_async_batch must enqueue jobs with 24h (86400000 ms) TTL."""
        from src.app.core.events import EventPriority
        from src.app.core.events.bus import EventBus

        bus = EventBus()
        mock_queue = MagicMock()
        mock_pipe = AsyncMock()
        mock_queue.pipeline.return_value.__aenter__.return_value = mock_pipe
        bus._arq_queue = mock_queue

        async def sample_handler(data):
            pass

        with patch("src.app.core.events.bus._pkg.arq_circuit.record_success", new_callable=AsyncMock):
            await bus._publish_async_batch("test.event", {"k": "v"}, [sample_handler], EventPriority.NORMAL)

        mock_pipe.psetex.assert_called_once()
        call_args = mock_pipe.psetex.call_args
        assert call_args[0][1] == 86400000

    def test_p2_3_common_exempt_paths_include_health_not_metrics(self) -> None:
        """P2-3 (H-1 / Phase 2): shared exempt set includes health & Stripe webhooks, NOT /metrics."""
        assert is_common_path_exempt("/health") is True
        assert is_common_path_exempt("/health/live") is True
        assert is_common_path_exempt("/health/ready") is True
        assert is_common_path_exempt("/ready") is True
        assert is_common_path_exempt("/api/v1/health") is True
        assert is_common_path_exempt("/metrics") is False
        assert is_common_path_exempt("/api/v1/billing/webhook") is True
        assert is_common_path_exempt("/api/v1/webhooks/stripe") is True

    @pytest.mark.asyncio
    async def test_p2_4_get_product_pricing_returns_total_count(self) -> None:
        """P2-4: get_product_pricing must request total_count metadata via fetch_page_with_total."""
        mock_db = AsyncMock()
        service = PricingService(mock_db)
        mock_product = MagicMock(id=10)
        mock_tenant = MagicMock(id=1)

        with (
            patch("src.app.core.tenancy.context.get_current_tenant", return_value=mock_tenant),
            patch("src.app.modules.billing.service.crud_products.get", new_callable=AsyncMock) as mock_prod_get,
            patch("src.app.modules.billing.service.fetch_page_with_total", new_callable=AsyncMock) as mock_fetch,
        ):
            mock_prod_get.return_value = mock_product
            mock_fetch.return_value = {"data": [], "total_count": 0}
            res = await service.get_product_pricing(product_id=10)

            assert "total_count" in res
            mock_fetch.assert_called_once()

    def test_p2_5_env_validator_ai_check_bounded(self) -> None:
        """P2-5: EnvironmentValidator._check_ai_providers handles unreachable host cleanly."""
        with patch("src.app.core.config.settings.ai") as ai:
            ai.AI_ENABLED = True
            ai.AI_ACTIVE_PROVIDER = "ollama"
            ai.OLLAMA_BASE_URL = "http://127.0.0.1:9999"

            import httpx

            with patch("httpx.get", side_effect=httpx.ConnectError("Connection refused")):
                results = EnvironmentValidator._check_ai_providers()
                assert len(results) >= 1
                assert any("OLLAMA_BASE_URL" in r.key for r in results)


class TestP3CodeQualityRegressions:
    """Regression test suite for P3 Code Quality fixes."""

    @pytest.mark.asyncio
    async def test_p3_1_audit_log_service_get_log(self) -> None:
        """P3-1: AuditLogService.get_log executes tenant-scoped query."""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_log = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_log
        mock_db.execute.return_value = mock_result

        service = AuditLogService(mock_db)
        result = await service.get_log(log_id=uuid.uuid4(), tenant_id=uuid.uuid4())
        assert result is mock_log
        mock_db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_p3_1_notification_service_get_notification(self) -> None:
        """P3-1: NotificationService.get_notification executes tenant- and user-scoped query."""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_notification = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_notification
        mock_db.execute.return_value = mock_result

        service = NotificationService(mock_db)
        result = await service.get_notification(
            notification_id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            user_id=123,
        )
        assert result is mock_notification
        mock_db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_p3_2_passkey_crud_deletes_credential(self) -> None:
        """P3-2: CRUDPasskeyCredential.delete_credential executes deletion."""
        mock_db = AsyncMock()
        mock_cred = MagicMock()

        await crud_passkey_credentials.delete_credential(db=mock_db, db_object=mock_cred)
        mock_db.delete.assert_called_once_with(mock_cred)
        mock_db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_p3_2_sso_crud_deletes_connection(self) -> None:
        """P3-2: CRUDUserSSOConnection.delete_by_criteria executes deletion."""
        mock_db = AsyncMock()
        mock_conn = MagicMock()

        with patch.object(crud_user_sso_connections, "get_by_criteria", new_callable=AsyncMock, return_value=mock_conn):
            await crud_user_sso_connections.delete_by_criteria(db=mock_db, tenant_id=uuid.uuid4(), user_id=1)
            mock_db.delete.assert_called_once_with(mock_conn)
            mock_db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_p3_3_ai_router_error_envelope_format(self) -> None:
        """P3-3: chat_completion raises ServiceUnavailableError (central 503 mapping) on ChatCompletionError."""
        mock_db = AsyncMock()
        mock_service = AsyncMock()
        mock_service.complete.side_effect = ChatCompletionError(
            message="Provider service unavailable",
            model="test-model",
            error_code="SERVICE_UNAVAILABLE",
        )

        with patch("src.app.modules.ai.router.get_chat_completion_service", return_value=mock_service):
            with pytest.raises(ServiceUnavailableError) as exc_info:
                await chat_completion(
                    session_id=1,
                    request=MagicMock(),
                    current_user=AuthenticatedUser(id=1, email="u@e.com"),
                    db=mock_db,
                )
            assert exc_info.value.message == "Provider service unavailable"
