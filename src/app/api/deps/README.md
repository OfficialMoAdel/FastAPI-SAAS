# deps

## Overview
Component package containing __init__.py, ai_rate_limit.py, auth.py, core.py, request_context.py, tenant.py.

## Interface
- ai_rate_limit.py:check_rate_limit_dependency
- auth.py:_create_auth_context
- auth.py:_is_token_blacklisted_with_fallback
- auth.py:_resolve_bearer_token
- auth.py:_enforce_token_length
- auth.py:_BlacklistProbe
- auth.py:_enforce_token_not_revoked
- auth.py:_enforce_session_valid
- auth.py:_resolve_token_data
- auth.py:_load_and_validate_user
- auth.py:_enforce_user_tenant_match
- auth.py:_resolve_optional_bearer_flow
- auth.py:_required_api_key_scope
- auth.py:api_key_scope_allows
- auth.py:enforce_api_key_scope
- auth.py:_resolve_api_key_auth_context
- auth.py:resolve_principal
- auth.py:_resolve_strict_bearer_flow
- auth.py:get_current_user
- auth.py:get_user_by_api_key
- auth.py:get_optional_auth_context
- auth.py:get_optional_user
- auth.py:get_current_superuser
- auth.py:_principal_provider
- request_context.py:RequestContext
- request_context.py:get_request_context
- tenant.py:tenant_dependency

## Invariants
- ai_rate_limit.py: raise HTTPException(
- auth.py:API_KEY_SCOPE_WILDCARD = 'admin'
- auth.py:_API_KEY_READ_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})
- auth.py: raise denial(DenialReason.NO_CREDENTIAL)
- auth.py: raise HTTPException(status_code=431, detail="Request header field too large")
- auth.py: raise denial(DenialReason.REVOKED_TOKEN)
- auth.py: raise denial(DenialReason.REVOKED_SESSION)
- auth.py: raise denial(DenialReason.INACTIVE_USER)
- auth.py: raise denial(DenialReason.DELETED_USER)
- auth.py: raise denial(DenialReason.STALE_TOKEN_VERSION)
- auth.py: raise denial(DenialReason.TENANT_CONTEXT_MISSING)
- auth.py: raise denial(DenialReason.TENANT_MISMATCH)
- auth.py: raise denial(DenialReason.NO_CREDENTIAL) from e
- auth.py: raise denial(DenialReason.SCOPE_UNVERIFIABLE)
- auth.py: raise denial(DenialReason.SCOPE_MISSING, scope=_required_api_key_scope(method))
- auth.py: raise denial(DenialReason.INVALID_API_KEY)
- auth.py: raise denial(DenialReason.API_KEY_TENANT_MISMATCH)
- auth.py: raise denial(DenialReason.INACTIVE_SUPERUSER)
- auth.py: raise denial(DenialReason.NOT_SUPERUSER)
- request_context.py: raise TenantContextError("Tenant context is required for this operation.")

## Side Effects
- ai_rate_limit.py: imports fastapi - FastAPI routing/middleware/response handling
- auth.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
