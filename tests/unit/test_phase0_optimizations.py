"""Behavioral verification suite for Phase 0 (P0.1 - P0.8) hardening fixes."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from pydantic import ValidationError as PydanticValidationError

from src.app.api.deps.auth import get_current_superuser
from src.app.core.principal import AuthContext, AuthenticatedUser
from src.app.core.tenancy.context import TenantContext
from src.app.core.tenancy.resolver import is_reserved_tenant, resolve_tenant_by_slug
from src.app.modules.api_keys.schemas import APIKeyCreate
from src.app.modules.api_keys.service import APIKeyService
from src.app.modules.auth.schemas import SSOProvider, SSOSettingsCreate, SSOSettingsUpdate
from src.app.modules.auth.services.mfa import MFAService
from src.app.modules.auth.services.sso import SSOService
from src.app.modules.billing.models import BillingRecord, UserSubscription
from src.app.modules.feature_flags.models import FeatureFlag
from src.app.modules.feature_flags.service import FeatureFlagService, _hydrate_feature_flag
from src.app.modules.notifications.service import (
    REQUIRED_EMAIL_TEMPLATES,
    NotificationService,
    validate_required_email_templates,
)
from src.app.modules.users.cache_keys import _auth_info_key, _require_tenant_id
from src.app.modules.users.models import User
from src.app.modules.users.schemas import UserCreate, UserUpdate
from src.app.shared.exceptions import ForbiddenError, ValidationError


class TestP01ApiKeyPrivilegeEscalation:
    @pytest.mark.asyncio
    async def test_non_superuser_cannot_mint_key_for_superuser(self) -> None:
        tenant_id = uuid4()
        target_res = MagicMock()
        target_res.first.return_value = (99, True, True)
        caller_res = MagicMock()
        caller_res.first.return_value = (False,)

        db = MagicMock()
        db.execute = AsyncMock(side_effect=[target_res, caller_res])
        db.add = MagicMock()
        service = APIKeyService(db)

        with pytest.raises(ForbiddenError, match="superuser"):
            await service.create_api_key(
                api_key_data=APIKeyCreate(name="escalate", user_id=99, scopes=["read"]),
                user_id=7,
                tenant_id=tenant_id,
            )
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_superuser_cannot_mint_admin_wildcard_scope(self) -> None:
        tenant_id = uuid4()
        caller_res = MagicMock()
        caller_res.first.return_value = (False,)

        db = MagicMock()
        db.execute = AsyncMock(return_value=caller_res)
        db.add = MagicMock()
        service = APIKeyService(db)

        with pytest.raises(ForbiddenError, match="admin"):
            await service.create_api_key(
                api_key_data=APIKeyCreate(name="wildcard", scopes=["admin"]),
                user_id=7,
                tenant_id=tenant_id,
            )
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_superuser_cannot_mint_key_for_higher_privileged_peer(self) -> None:
        tenant_id = uuid4()
        target_res = MagicMock()
        target_res.first.return_value = (55, True, False)
        caller_res = MagicMock()
        caller_res.first.return_value = (False,)

        db = MagicMock()
        db.execute = AsyncMock(side_effect=[target_res, caller_res])
        db.add = MagicMock()
        service = APIKeyService(db)

        async def _fake_perms(uid: int, _tid: UUID, _db: object) -> set[str]:
            if uid == 7:
                return {"users:manage"}
            return {"users:manage", "billing:manage", "audit_logs:download"}

        with (
            patch("src.app.core.rbac.dependencies.get_user_permissions", side_effect=_fake_perms),
            pytest.raises(ForbiddenError, match="permissions exceed"),
        ):
            await service.create_api_key(
                api_key_data=APIKeyCreate(name="peer-escalate", user_id=55),
                user_id=7,
                tenant_id=tenant_id,
            )
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_api_key_principal_rejected_by_superuser_gate(self) -> None:
        tenant_id = uuid4()
        api_key_superuser = AuthenticatedUser(
            id=1,
            email="root@localhost.test",
            username="root",
            is_active=True,
            is_superuser=True,
            tenant_id=tenant_id,
            api_key_id=123,
            api_key_scopes=["admin"],
        )
        ctx = AuthContext(
            user=api_key_superuser,
            token_data=None,
            tenant=TenantContext(
                tenant_id=tenant_id,
                tenant_slug="acme",
                tenant_name="Acme",
                is_active=True,
            ),
        )
        with pytest.raises(ForbiddenError):
            await get_current_superuser(api_key_superuser, ctx)


class TestP02ReservedSystemTenantBlocked:
    def test_reserved_slug_and_uuid_zero_detected(self) -> None:
        assert is_reserved_tenant(slug="system") is True
        assert is_reserved_tenant(slug="  SYSTEM  ") is True
        assert is_reserved_tenant(tenant_id=UUID(int=0)) is True
        assert is_reserved_tenant(tenant_id="00000000-0000-0000-0000-000000000000") is True
        assert is_reserved_tenant(slug="acme", tenant_id=uuid4()) is False

    @pytest.mark.asyncio
    async def test_resolver_refuses_system_slug_without_touching_db(self) -> None:
        factory = MagicMock()
        result = await resolve_tenant_by_slug("system", session_factory=factory, redis_client=None)
        assert result is None
        factory.assert_not_called()

    def test_user_cache_keys_never_namespace_under_uuid_zero(self) -> None:
        assert _require_tenant_id(str(UUID(int=0))) is None
        assert _auth_info_key("alice", _require_tenant_id(str(UUID(int=0)))) == "user:auth:global:alice"


class TestP03AuditEngineAndRlsModel:
    def test_audit_engine_is_separate_from_main_engine(self) -> None:
        from sqlalchemy import event

        from src.app.core.db.database import get_async_engine, get_audit_engine
        from src.app.core.db.rls import restore_rls_context

        main_engine = get_async_engine()
        audit_engine = get_audit_engine()
        assert audit_engine is not main_engine
        assert not event.contains(audit_engine.sync_engine, "checkout", restore_rls_context)

    def test_rls_audit_log_timestamps_are_timezone_aware(self) -> None:
        from src.app.core.db.models import RLSAuditLog

        assert RLSAuditLog.__table__.c.timestamp.type.timezone is True
        assert RLSAuditLog.__table__.c.created_at.type.timezone is True


class TestP04MfaKeyRotation:
    @pytest.mark.asyncio
    async def test_totp_secret_decrypts_after_key_rotation(self) -> None:
        from src.app.core.config import settings

        key_a = SecretStr(Fernet.generate_key().decode())
        key_b = SecretStr(Fernet.generate_key().decode())
        service = MFAService()

        MFAService.reset_fernet_cache()
        try:
            with (
                patch.object(settings.crypt, "ENCRYPTION_KEY", key_a),
                patch.object(settings.crypt, "ENCRYPTION_KEY_OLD", None),
            ):
                ciphertext = await service._encrypt_secret("JBSWY3DPEHPK3PXP")

            MFAService.reset_fernet_cache()
            with (
                patch.object(settings.crypt, "ENCRYPTION_KEY", key_b),
                patch.object(settings.crypt, "ENCRYPTION_KEY_OLD", key_a),
            ):
                plaintext = await service._decrypt_secret(ciphertext)
                assert plaintext == "JBSWY3DPEHPK3PXP"
                fresh = await service._encrypt_secret("NEWSECRET1234567")

            MFAService.reset_fernet_cache()
            with (
                patch.object(settings.crypt, "ENCRYPTION_KEY", key_b),
                patch.object(settings.crypt, "ENCRYPTION_KEY_OLD", None),
            ):
                assert await service._decrypt_secret(fresh) == "NEWSECRET1234567"
        finally:
            MFAService.reset_fernet_cache()

    @pytest.mark.asyncio
    async def test_backup_code_verifies_after_key_rotation(self) -> None:
        from src.app.core.config import settings

        key_a = SecretStr(Fernet.generate_key().decode())
        key_b = SecretStr(Fernet.generate_key().decode())
        service = MFAService()
        raw_code = "BC-ABCDE-12345-FGHIJ-67890"

        with patch.object(settings.crypt, "ENCRYPTION_KEY", key_a):
            stored_hash = await service._hash_backup_code(raw_code, user_id=7)

        mfa_row = SimpleNamespace(
            id=1,
            user_id=7,
            type="totp",
            backup_codes=[stored_hash],
            last_used_at=None,
        )
        res = MagicMock()
        res.scalar_one_or_none.return_value = mfa_row
        db = AsyncMock()
        db.execute = AsyncMock(return_value=res)
        db.commit = AsyncMock()

        with (
            patch.object(settings.crypt, "ENCRYPTION_KEY", key_b),
            patch.object(settings.crypt, "ENCRYPTION_KEY_OLD", key_a),
            patch("src.app.modules.auth.services.mfa.get_redis", return_value=None),
            patch("src.app.modules.auth.services.mfa.audit", AsyncMock()),
        ):
            outcome = await service._verify_backup_code(7, raw_code, db)

        assert outcome["valid"] is True
        assert outcome["backup_codes_remaining"] == 0


class TestP05FeatureFlagHydration:
    def test_hydrate_accepts_full_row_dict_including_init_false_fields(self) -> None:
        now = datetime.now(UTC)
        row = {
            "id": 10,
            "uuid": uuid4(),
            "key": "new_dashboard",
            "description": "Beta UI",
            "default_value": True,
            "value_type": "boolean",
            "flag_metadata": {"tier": "pro"},
            "is_system": False,
            "created_at": now,
            "updated_at": now,
        }
        flag = _hydrate_feature_flag(row)
        assert isinstance(flag, FeatureFlag)
        assert flag.id == 10
        assert flag.uuid == row["uuid"]
        assert flag.key == "new_dashboard"
        assert flag.created_at == now

    @pytest.mark.asyncio
    async def test_create_and_update_flag_handle_full_fastcrud_dict(self) -> None:
        from src.app.modules.feature_flags.schemas import FeatureFlagCreate, FeatureFlagUpdate

        now = datetime.now(UTC)
        full_row = {
            "id": 1,
            "uuid": uuid4(),
            "key": "beta_ai",
            "description": "AI feature",
            "default_value": False,
            "value_type": "boolean",
            "flag_metadata": {},
            "is_system": False,
            "created_at": now,
            "updated_at": None,
        }
        service = FeatureFlagService(AsyncMock())
        with (
            patch.object(service, "create", AsyncMock()),
            patch.object(service.crud, "get", AsyncMock(return_value=full_row)),
            patch.object(service.crud, "update", AsyncMock()),
            patch.object(service, "_purge_registry_caches", AsyncMock()),
            patch("src.app.modules.feature_flags.service.cache_client.delete", AsyncMock()),
        ):
            created = await service.create_flag(
                FeatureFlagCreate(key="beta_ai", description="AI feature", default_value=False)
            )
            assert created.key == "beta_ai"
            assert created.uuid == full_row["uuid"]

            updated = await service.update_flag(1, FeatureFlagUpdate(description="Updated"))
            assert updated.id == 1


class TestP06AppleSsoConfig:
    def test_apple_provider_reads_additional_config_and_encrypted_client_secret(self) -> None:
        svc = SSOService()
        decrypted_settings = {
            "id": 1,
            "provider": "apple",
            "client_id": "com.acme.web",
            "client_secret": "-----BEGIN PRIVATE KEY-----\nTEST\n-----END PRIVATE KEY-----",
            "additional_config": {"team_id": "TEAM123456", "key_id": "KEY1234567"},
            "is_enabled": True,
        }
        provider = svc._get_provider_instance(SSOProvider.APPLE, decrypted_settings, "http://localhost/cb")
        assert provider.team_id == "TEAM123456"
        assert provider.key_id == "KEY1234567"
        assert "BEGIN PRIVATE KEY" in provider.private_key

    def test_apple_provider_raises_validation_error_when_missing_fields(self) -> None:
        svc = SSOService()
        with pytest.raises(ValidationError, match="Apple SSO is misconfigured"):
            svc._get_provider_instance(
                SSOProvider.APPLE,
                {"client_id": "com.acme.web", "client_secret": "", "additional_config": {}},
                "http://localhost/cb",
            )

    def test_sso_settings_schemas_reject_plaintext_private_key(self) -> None:
        with pytest.raises(PydanticValidationError, match="private_key"):
            SSOSettingsCreate(
                provider="apple",
                client_id="com.acme.web",
                client_secret="pem-data",
                additional_config={"team_id": "T1", "key_id": "K1", "private_key": "LEAKED"},
            )
        with pytest.raises(PydanticValidationError, match="private_key"):
            SSOSettingsUpdate(additional_config={"private_key": "LEAKED"})


class TestP07EmailTemplates:
    def test_all_required_email_templates_compile(self) -> None:
        validated = validate_required_email_templates()
        assert len(validated) == len(REQUIRED_EMAIL_TEMPLATES)
        assert "magic_link.html.jinja2" in validated
        assert "email_changed.html.jinja2" in validated

    @pytest.mark.asyncio
    async def test_magic_link_and_email_changed_render_without_overrides(self) -> None:
        res = MagicMock()
        res.scalar_one_or_none.return_value = None
        db = AsyncMock()
        db.execute = AsyncMock(return_value=res)
        svc = NotificationService(db)
        link = "http://localhost/auth/magic-link?token=abc"

        with (
            patch("src.app.modules.notifications.service.get_cached_template", AsyncMock(return_value=None)),
            patch("src.app.modules.notifications.service.store_cached_template", AsyncMock()),
        ):
            subj, html = await svc.render_template(
                tenant_id=None,
                template_name="magic_link",
                context={"magic_link_url": link},
            )
            assert subj == "Magic Link"
            assert link in html

            subj2, html2 = await svc.render_template(
                tenant_id=None,
                template_name="email_changed",
                context={
                    "subject": "Email Changed",
                    "user_name": "Alice",
                    "old_email": "alice@old.test",
                    "new_email": "alice@new.test",
                    "app_name": "Acme",
                },
            )
            assert subj2 == "Email Changed"
            assert "alice@new.test" in html2


class TestP08UserParityAndSafeDeletes:
    def test_user_orm_and_schemas_match_foundation_column_widths(self) -> None:
        assert User.__table__.c.name.type.length == 100
        assert User.__table__.c.username.type.length == 50
        assert User.__table__.c.email.type.length == 255

        long_name = "A" * 80
        long_username = "a" * 35
        long_email = f"{'u' * 40}@sub.enterprise-corp.org"
        created = UserCreate(
            name=long_name,
            username=long_username,
            email=long_email,
            password="Str0ng!Password123",
        )
        assert created.name == long_name
        assert created.username == long_username
        updated = UserUpdate(name=long_name, username=long_username, email=long_email)
        assert updated.username == long_username

    def test_financial_and_audit_fks_use_set_null_not_cascade(self) -> None:
        sub_fk = next(iter(UserSubscription.__table__.c.user_id.foreign_keys))
        rec_fk = next(iter(BillingRecord.__table__.c.user_id.foreign_keys))
        assert sub_fk.ondelete == "SET NULL"
        assert rec_fk.ondelete == "SET NULL"
        assert UserSubscription.__table__.c.user_id.nullable is True
        assert BillingRecord.__table__.c.user_id.nullable is True

        for rel_name in ("audit_logs", "billing_records", "user_subscriptions"):
            rel = User.__mapper__.relationships[rel_name]
            assert "delete" not in rel.cascade
            assert "delete-orphan" not in rel.cascade
            assert rel.passive_deletes is True
