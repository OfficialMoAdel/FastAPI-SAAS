"""Auth module - unified authentication, identity, and authorization.

Consolidated deep module providing:
- Core login/logout, token refresh, blacklisting
- Password lifecycle and email verification
- OAuth/OIDC Single Sign-On (SSO) and tenant provider settings
- WebAuthn passkey registration and assertion
- Magic link passwordless authentication
- Multi-factor authentication (TOTP and backup codes)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

__all__ = [
    # Routers
    "auth_router",
    "sso_router",
    "sso_settings_router",
    "passkey_router",
    "magic_link_router",
    "mfa_router",
    # Services
    "AuthService",
    "get_auth_service",
    "SSOService",
    "get_sso_service",
    "EnterpriseSSOService",
    "get_enterprise_sso_service",
    "SSOSettingsService",
    "sso_settings_service",
    "PasskeyService",
    "get_passkey_service",
    "passkey_service",
    "MagicLinkService",
    "get_magic_link_service",
    "MFAService",
    "get_mfa_service",
    "try_verify_step_up_password",
    # Models
    "PasswordResetToken",
    "EmailVerificationToken",
    "SSOSettings",
    "TenantSSOProvider",
    "UserSSOConnection",
    "PasskeyCredential",
    "MagicLink",
    "MFAMethod",
]

if TYPE_CHECKING:
    # Static-only re-exports: gives mypy real classes for the lazy
    # __getattr__ facade below (P1-20). Never executed at runtime.
    from fastapi import APIRouter

    from src.app.modules.auth import models as _models
    from src.app.modules.auth import service as _service
    from src.app.modules.auth.routers.magic_link import get_magic_link_service as get_magic_link_service
    from src.app.modules.auth.services.enterprise_sso import (
        EnterpriseSSOService as EnterpriseSSOService,
    )
    from src.app.modules.auth.services.enterprise_sso import (
        get_enterprise_sso_service as get_enterprise_sso_service,
    )
    from src.app.modules.auth.services.magic_link import MagicLinkService as MagicLinkService
    from src.app.modules.auth.services.mfa import MFAService as MFAService
    from src.app.modules.auth.services.mfa import get_mfa_service as get_mfa_service
    from src.app.modules.auth.services.passkey import PasskeyService as PasskeyService
    from src.app.modules.auth.services.passkey import get_passkey_service as get_passkey_service
    from src.app.modules.auth.services.passkey import passkey_service as passkey_service
    from src.app.modules.auth.services.sso import SSOService as SSOService
    from src.app.modules.auth.services.sso import get_sso_service as get_sso_service
    from src.app.modules.auth.services.sso_settings import SSOSettingsService as SSOSettingsService
    from src.app.modules.auth.services.sso_settings import sso_settings_service as sso_settings_service
    from src.app.modules.auth.services.step_up import (
        try_verify_step_up_password as try_verify_step_up_password,
    )

    AuthService = _service.AuthService
    get_auth_service = _service.get_auth_service
    # Bare declarations (no attribute resolution): auth/router.py imports
    # this package at runtime, so resolving its globals from here would be
    # cyclic for mypy. The lazy __getattr__ below returns the real objects.
    auth_router: APIRouter
    sso_router: APIRouter
    sso_settings_router: APIRouter
    passkey_router: APIRouter
    magic_link_router: APIRouter
    mfa_router: APIRouter
    PasswordResetToken = _models.PasswordResetToken
    EmailVerificationToken = _models.EmailVerificationToken
    SSOSettings = _models.SSOSettings
    TenantSSOProvider = _models.TenantSSOProvider
    UserSSOConnection = _models.UserSSOConnection
    PasskeyCredential = _models.PasskeyCredential
    MagicLink = _models.MagicLink
    MFAMethod = _models.MFAMethod


def __getattr__(name: str) -> Any:
    """Lazy import to avoid circular imports."""
    if name in (
        "auth_router",
        "sso_router",
        "sso_settings_router",
        "passkey_router",
        "magic_link_router",
        "mfa_router",
    ):
        from src.app.modules.auth import router as r

        return getattr(r, name)

    if name in ("AuthService", "get_auth_service"):
        from src.app.modules.auth import service as s

        return getattr(s, name)

    if name in ("SSOService", "get_sso_service"):
        from src.app.modules.auth.services.sso import SSOService, get_sso_service

        return SSOService if name == "SSOService" else get_sso_service

    if name in ("SSOSettingsService", "sso_settings_service"):
        from src.app.modules.auth.services.sso_settings import SSOSettingsService, sso_settings_service

        return SSOSettingsService if name == "SSOSettingsService" else sso_settings_service

    if name in ("PasskeyService", "get_passkey_service", "passkey_service"):
        from src.app.modules.auth.services.passkey import PasskeyService, get_passkey_service, passkey_service

        return (
            PasskeyService
            if name == "PasskeyService"
            else get_passkey_service
            if name == "get_passkey_service"
            else passkey_service
        )

    if name == "MagicLinkService":
        from src.app.modules.auth.services.magic_link import MagicLinkService

        return MagicLinkService

    if name == "get_magic_link_service":
        from src.app.modules.auth.routers.magic_link import get_magic_link_service

        return get_magic_link_service

    if name in ("MFAService", "get_mfa_service"):
        from src.app.modules.auth.services.mfa import MFAService, get_mfa_service

        return MFAService if name == "MFAService" else get_mfa_service

    if name == "try_verify_step_up_password":
        from src.app.modules.auth.services.step_up import try_verify_step_up_password

        return try_verify_step_up_password

    if name in ("EnterpriseSSOService", "get_enterprise_sso_service"):
        from src.app.modules.auth.services.enterprise_sso import (
            EnterpriseSSOService,
            get_enterprise_sso_service,
        )

        return EnterpriseSSOService if name == "EnterpriseSSOService" else get_enterprise_sso_service

    if name in (
        "PasswordResetToken",
        "EmailVerificationToken",
        "SSOSettings",
        "TenantSSOProvider",
        "UserSSOConnection",
        "PasskeyCredential",
        "MagicLink",
        "MFAMethod",
    ):
        from src.app.modules.auth import models as m

        return getattr(m, name)

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
