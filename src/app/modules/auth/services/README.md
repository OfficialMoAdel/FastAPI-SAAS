# services

## Overview
Component package containing __init__.py, email_verification.py, lockout.py, magic_link.py, mfa.py, passkey.py, passwords.py, registration_gate.py, sso.py, sso_settings.py, step_up.py, tokens.py.

## Interface
- email_verification.py:EmailVerificationService
- email_verification.py:make_email_verifier
- lockout.py:LoginLockoutPolicy
- magic_link.py:MagicLinkService
- mfa.py:_render_totp_qr_data_uri_sync
- mfa.py:_totp_qr_data_uri
- mfa.py:MFAService
- mfa.py:get_mfa_service
- passkey.py:_get_rp_id
- passkey.py:PasskeyService
- passkey.py:get_passkey_service
- passwords.py:PasswordLifecycleService
- registration_gate.py:is_self_registration_allowed
- sso.py:SSOService
- sso.py:get_sso_service
- sso_settings.py:SSOSettingsService
- step_up.py:verify_step_up_password
- step_up.py:revoke_user_passkeys
- tokens.py:IssuedSession
- tokens.py:TokenIssuer

## Invariants
- email_verification.py: raise UnauthorizedError("Invalid verification token.")
- email_verification.py: raise UnauthorizedError("Verification token has expired.")
- email_verification.py: raise UnauthorizedError("User not found.")
- email_verification.py: raise UnauthorizedError("This account is inactive. Please contact support.")
- magic_link.py:_MAY_BE_DELAYED = True
- magic_link.py:_TRANSIENT_DB_ERRORS = (SQLAlchemyTimeoutError, OperationalError, InterfaceError)
- magic_link.py: raise ServiceUnavailableError("Magic link setup is currently unavailable.")
- magic_link.py: raise ServiceUnavailableError("Magic link setup is currently unavailable.") from e
- magic_link.py: raise MagicLinkAlreadyUsedError("Token already used")
- magic_link.py: raise InvalidMagicLinkError("Token expired or invalid")
- magic_link.py: raise InvalidMagicLinkError("Token expired")
- magic_link.py: raise ServiceUnavailableError(
- magic_link.py: raise MagicLinkAlreadyUsedError("Token already used or expired")
- magic_link.py: raise InvalidMagicLinkError("Invalid token data")
- magic_link.py: raise InvalidMagicLinkError("Invalid token data") from exc
- magic_link.py: raise InvalidMagicLinkError("User not found")
- magic_link.py: raise MagicLinkUserInactiveError("User account is inactive")
- mfa.py:MFA_MAX_ATTEMPTS
- mfa.py:MFA_LOCKOUT_DURATION_SECONDS
- mfa.py:TOTP_INTERVAL = 30

## Side Effects
- magic_link.py: imports fastapi - FastAPI routing/middleware/response handling
- sso.py: imports httpx - outbound HTTP via httpx
- lockout.py: imports redis - Redis access
- email_verification.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- email_verification.py: uses .commit( - commits database transactions
- tokens.py: uses publish( - publishes events/messages

## Verification
- Run: `uv run pytest`
