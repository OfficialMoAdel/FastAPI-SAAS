# auth

## Overview
Component package containing __init__.py, crud.py, errors.py, http_client.py, models.py, rate_limit.py, router.py, schemas.py, service.py. Child subdirectories: providers, routers, services.

## Interface
- __init__.py:__getattr__
- crud.py:CRUDSSOSettings
- crud.py:CRUDUserSSOConnection
- crud.py:CRUDPasskeyCredential
- crud.py:_hash_token
- crud.py:create_magic_link
- crud.py:get_magic_link_by_token
- crud.py:mark_magic_link_used
- crud.py:is_token_expired
- crud.py:is_token_used
- errors.py:AuthError
- errors.py:SSOGatewayError
- errors.py:MagicLinkError
- errors.py:InvalidMagicLinkError
- errors.py:MagicLinkAlreadyUsedError
- errors.py:MagicLinkRateLimitError
- errors.py:MagicLinkUserInactiveError
- http_client.py:get_sso_http_client
- http_client.py:close_sso_http_client
- http_client.py:sso_http_post
- http_client.py:sso_http_get
- models.py:generate_reset_token
- models.py:generate_verification_token
- models.py:PasswordResetToken
- models.py:EmailVerificationToken
- models.py:SSOSettings
- models.py:UserSSOConnection
- models.py:PasskeyCredential
- models.py:MagicLink
- models.py:MFAMethod
- rate_limit.py:check_auth_rate_limit
- router.py:_get_auth_service
- router.py:_get_password_lifecycle_service
- router.py:_get_email_verification_service
- router.py:_get_session_manager
- router.py:login_for_access_token
- router.py:register
- router.py:refresh_access_token
- router.py:logout
- router.py:change_password
- [providers](./providers/README.md)
- [routers](./routers/README.md)
- [services](./services/README.md)

## Invariants
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- crud.py: raise MagicLinkAlreadyUsedError("Token already used")
- router.py: raise ForbiddenError(
- router.py: raise UnauthorizedError("Refresh token missing")
- schemas.py:PASSKEY_CREDENTIAL_MAX_ENTRIES = 32
- schemas.py:PASSKEY_CREDENTIAL_MAX_DEPTH = 6
- schemas.py:_TOTP_TOKEN_PATTERN = re.compile('^\\d{6}$')
- schemas.py:_BACKUP_CODE_PATTERN = re.compile('^(?:BC-)?(?:[A-Z0-9]{5}-[A-Z0-9]{5}|[A-Z0-9]{5}-
- schemas.py: raise DomainValidationError(
- schemas.py: raise ValueError("TOTP token must be exactly 6 digits")
- schemas.py: raise ValueError("Invalid backup code format")
- schemas.py: raise ValueError("Either totp_token or backup_code must be provided")
- schemas.py: raise ValueError("Only one of totp_token or backup_code should be provided, not both")
- service.py: raise ServiceUnavailableError("Authentication audit service unavailable") from exc
- service.py: raise ServiceUnavailableError("Database session is required")
- service.py: raise ServiceUnavailableError("Redis client is required")
- service.py: raise UnauthorizedError("Wrong username, email or password.")
- service.py: raise UnauthorizedError("User account is no longer active.")
- service.py: raise UnauthorizedError("Invalid refresh token.")
- service.py: raise UnauthorizedError("Refresh token missing.")

## Side Effects
- __init__.py: imports fastapi - FastAPI routing/middleware/response handling
- http_client.py: imports httpx - outbound HTTP via httpx
- router.py: imports redis - Redis access
- crud.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- crud.py: uses .commit( - commits database transactions

## Verification
- Run: `uv run pytest`
