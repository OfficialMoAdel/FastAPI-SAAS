# security

## Overview
Component package containing __init__.py, api_key_identity.py, auth_prefetch.py, auto_ban.py, budgets.py, encryption.py, jwt_service.py, jwt_utils.py, logging.py, login_helpers.py, ownership.py, password.py, pending_token_store.py, policies.py, rate_limit_cache.py, rate_policy.py, request_admission.py, runtime_config.py, session_manager.py, token_blacklist_cache.py, tokens.py, url_validator.py.

## Interface
- api_key_identity.py:ApiKeyIdentity
- api_key_identity.py:CachedGrant
- api_key_identity.py:api_key_cache_key
- api_key_identity.py:read_cached_grant
- api_key_identity.py:resolve_api_key_identity
- auth_prefetch.py:execute_composite_auth_prefetch
- auto_ban.py:_new_request_nonce
- auto_ban.py:_nonce_key
- auto_ban.py:_nonce_was_claimed
- auto_ban.py:_ban_cache_key
- auto_ban.py:invalidate_ban_negative_cache
- auto_ban.py:get_violations_ttl
- auto_ban.py:BanInfo
- auto_ban.py:_duplicate_replay_result
- auto_ban.py:increment_violations
- auto_ban.py:reset_violations
- auto_ban.py:get_ban_info
- auto_ban.py:check_ban_and_rate_limit
- auto_ban.py:check_ban_blacklist_and_rate_limit
- auto_ban.py:ban_ip
- auto_ban.py:unban_ip
- auto_ban.py:is_ip_banned
- auto_ban.py:check_and_auto_ban
- auto_ban.py:get_all_banned_ips
- auto_ban.py:ViolationTotals
- auto_ban.py:IPViolationStats
- auto_ban.py:get_violation_stats
- budgets.py:SecurityAction
- budgets.py:KeyKind
- budgets.py:Identity
- budgets.py:Leg
- budgets.py:DurableLockout
- budgets.py:BudgetDef
- budgets.py:validate_budget_definitions
- budgets.py:_definition
- budgets.py:_render_leg
- budgets.py:_leg_key
- budgets.py:_evaluate
- budgets.py:check
- budgets.py:probe

## Invariants
- api_key_identity.py:API_KEY_CACHE_PREFIX = 'api_key'
- api_key_identity.py:API_KEY_CACHE_TTL = 300
- auto_ban.py:VIOLATIONS_KEY_PREFIX = 'security:violations:{ip}'
- auto_ban.py:BAN_KEY_PREFIX = 'security:ban:{ip}'
- auto_ban.py:BAN_COUNT_KEY_PREFIX = 'security:ban_count:{ip}'
- auto_ban.py:_BAN_NEGATIVE_TTL = 5
- auto_ban.py:_BAN_L1_INVALIDATION_CHANNEL = 'ban:l1_invalidate'
- auto_ban.py:_BAN_KEY_PREFIX = 'ban:'
- auto_ban.py:_NONCE_TTL_MS = 30000
- auto_ban.py:_DUPLICATE_SENTINELS
- budgets.py:_MFA_DURABLE_LOCKOUT = DurableLockout(owner='src.app.modules.auth.services.mfa', at
- budgets.py:BUDGETS
- budgets.py: raise RuntimeError(
- budgets.py: raise KeyError(
- budgets.py: raise ValueError(
- budgets.py: raise ValueError(f"security action {str(action)!r} has no legs")
- budgets.py: raise RateLimitExceededError(
- encryption.py:CURRENT_VERSION = 1
- encryption.py:VERSION_PREFIX = b'v1:'
- encryption.py: raise ValueError("ENCRYPTION_KEY must be set in the environment.")

## Side Effects
- jwt_service.py: imports fastapi - FastAPI routing/middleware/response handling
- auth_prefetch.py: imports redis - Redis access
- jwt_service.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- jwt_service.py: uses .commit( - commits database transactions
- auto_ban.py: uses open( - file I/O via open()
- rate_limit_cache.py: uses publish( - publishes events/messages

## Verification
- Run: `uv run pytest`
