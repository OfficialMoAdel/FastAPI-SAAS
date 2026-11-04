# routers

## Overview
Component package containing __init__.py, magic_link.py, mfa.py, passkey.py, sso.py, sso_settings.py.

## Interface
- magic_link.py:get_magic_link_service
- magic_link.py:send_magic_link
- magic_link.py:verify_magic_link
- magic_link.py:send_magic_link [router.post('/send', response_model=MagicLinkSendResponse, summary='Send magic l]
- magic_link.py:verify_magic_link [router.post('/verify', response_model=LoginTokenResponse | LoginMFAResponse, sum]
- mfa.py:check_mfa_mutate_rate_limit
- mfa.py:setup_mfa
- mfa.py:enable_mfa
- mfa.py:verify_mfa
- mfa.py:disable_mfa
- mfa.py:get_mfa_status
- mfa.py:regenerate_backup_codes
- mfa.py:complete_mfa_login
- mfa.py:setup_mfa [router.post('/setup', response_model=MFASetupResponse)]
- mfa.py:enable_mfa [router.post('/enable', response_model=MFAEnableResponse)]
- mfa.py:verify_mfa [router.post('/verify', response_model=MFAVerifyResponse)]
- mfa.py:disable_mfa [router.post('/disable', response_model=MFADisableResponse)]
- mfa.py:get_mfa_status [router.get('/status', response_model=MFAStatusResponse)]
- mfa.py:regenerate_backup_codes [router.post('/backup-codes', response_model=MFABackupCodesResponse)]
- mfa.py:complete_mfa_login [router.post('/complete-login', response_model=MFACompleteLoginResponse)]
- passkey.py:passkey_login_rate_limit
- passkey.py:register_begin
- passkey.py:register_complete
- passkey.py:list_credentials
- passkey.py:delete_credential
- passkey.py:login_begin
- passkey.py:login_complete
- passkey.py:register_begin [router.post('/register', response_model=PasskeyRegistrationOptionsResponse)]
- passkey.py:register_complete [router.post('/register/verify', response_model=PasskeyCredentialResponse)]
- passkey.py:list_credentials [router.get('/credentials', response_model=PasskeyCredentialList)]
- passkey.py:delete_credential [router.delete('/credentials/{credential_id}', status_code=204)]
- passkey.py:login_begin [router.post('/login', response_model=PasskeyAuthenticationOptionsResponse, depen]
- passkey.py:login_complete [router.post('/login/verify', response_model=LoginTokenResponse | LoginMFARespons]
- sso.py:_states_match
- sso.py:_with_cleared_cookie
- sso.py:_gateway_error
- sso.py:_get_state_cookie_kwargs
- sso.py:_get_clear_cookie_str
- sso.py:_access_only_response
- sso.py:_validate_redirect_uri

## Invariants
- sso.py: raise _DomainValidationError("Invalid redirect URI.")
- sso.py: raise _DomainValidationError("Frontend URL misconfigured for redirect validation.")
- sso.py: raise _DomainValidationError("Redirect URI must use http(s).")
- sso.py: raise _DomainValidationError(
- sso.py: raise _DomainValidationError("Relative redirect URI must start with a single '/'.")
- sso.py: raise _DomainValidationError("Relative redirect URI must not carry an authority component.")
- sso.py: raise _with_cleared_cookie(
- sso.py: raise _with_cleared_cookie(e)
- sso.py: raise _gateway_error("Provider timeout.", 504)
- sso.py: raise _gateway_error("Provider returned an error response.", 502)
- sso.py: raise _gateway_error("Provider connection failed.", 502)
- sso.py: raise _DomainValidationError("Tenant context not set")
- sso.py: raise _DomainDuplicateError(
- sso_settings.py: raise ValidationError(f"SSO settings for provider {settings.provider} already exist")
- sso_settings.py: raise ModelNotFoundError("SSO settings", provider, message=f"SSO settings for provider {provider} not found")

## Side Effects
- magic_link.py: imports fastapi - FastAPI routing/middleware/response handling
- sso.py: imports httpx - outbound HTTP via httpx
- magic_link.py: imports redis - Redis access
- magic_link.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
