# Security Layer - Agent Guidance

## Package identity

Core security services: JWT issuing/verification (PyJWT), async bcrypt password hashing, token blacklisting (Redis L1 + DB fallback), IP auto-ban, credential encryption, session management, SSRF protection, and rate-limit policy resolution.

JWT library is PyJWT (`pyjwt>=2.8.0`) — not python-jose.

## Module structure

```
src/app/core/security/
├── __init__.py                # Facade exports
├── password.py                # async get_password_hash / verify_password (bcrypt via executor)
├── jwt_service.py             # create_access_token, create_refresh_token, verify_token,
│                              # is_token_revoked, blacklist_tokens (authoritative)
├── jwt_utils.py               # decode helpers, cached JWT claims on request.state
├── tokens.py                  # TokenGenerator, hash_token, SSO/magic-link pending stores
├── token_blacklist_cache.py   # Redis L1 blacklist cache (+ Lua), warm_cache_from_db
├── auth_prefetch.py           # execute_composite_auth_prefetch (user+tenant in 1 RTT)
├── session_manager.py         # SessionManager (login session registry)
├── login_helpers.py           # refresh-cookie helpers (set/get/clear, cookie names)
├── pending_token_store.py     # PendingTokenStore (MFA/SSO/magic-link pending tokens)
├── auto_ban.py                # IP auto-ban: violations, ban/unban, L1 invalidation, security:ban_index ZSET paging
├── rate_policy.py             # resolve_rate_limits, build_rate_limit_key, RateLimitVerdict
├── api_key_identity.py        # ADR-0023: API-key cache-key format + grant validation
├── budgets.py                 # Security budget seam: check/probe, BUDGETS, validate_budget_definitions
├── request_admission.py       # RequestAdmissionService: full admission decision (skips, identity, ban, limits)
├── rate_limit_cache.py        # Tier rate-policy cache warm/invalidate
├── encryption.py              # CredentialEncryption (Fernet/MultiFernet key rotation)
├── url_validator.py           # SSRF protection for webhook URLs
├── logging.py                 # SecurityEvent types + log_security_event
```

RBAC checks live in `src/app/core/rbac/` (moved from `rbac.py`).

## Setup & run

```bash
uv run pytest tests/unit/ -k "security or jwt or token" -v
uv run mypy src/app/core/security/
```

## Passwords

Use async password operations — bcrypt runs in a thread executor:

```python
from src.app.core.security import get_password_hash, verify_password

hashed = await get_password_hash(password)
ok = await verify_password(plain, hashed)
```

Never call synchronous bcrypt in an async context — it blocks the event loop.

## JWT tokens

Use the JWT service for token lifecycle:

```python
from src.app.core.security.jwt_service import (
    create_access_token, create_refresh_token, verify_token, blacklist_tokens, TokenType,
)

token = await create_access_token({"sub": user.username, "type": TokenType.ACCESS})
await verify_token(token, expected_token_type=TokenType.ACCESS, db=db)
await blacklist_tokens(access_token, refresh_token, db)   # logout: blacklist BOTH
```

Token verification checks: signature → type → revocation (Redis L1 → DB fallback) → token-version bump.

Set proper cookie attributes (see `login_helpers.py`):

```python
response.set_cookie(key="refresh_token", value=..., httponly=True, secure=True, samesite="lax")
```

## Rate-limit engine — degradation contract

`rate_policy.uses_gcra()` is the ONE place that answers which engine is in use. A degradation is never silent:

- GCRA configured but the call failed — the fixed window takes over.
- GCRA configured but the limiter was never initialised (Redis absent at boot) — the fixed window enforces from the start.

Both are counted (`record_fail_open(...)`) and the flag travels with the result: `consume()` returns `(is_limited, remaining, retry_after, degraded)`. The verdict turns the flag into `X-RateLimit-Algorithm: fixed-window (degraded)`.

Header contract: `build_verdict` owns the canonical `X-RateLimit-*` set (`Limit`, `Remaining`, `Period`, `Retry-After`). `X-RateLimit-Reset` is the window reset, never the retry-after.

Tier policy resolution (`resolve_rate_limits`): tier-policy cache → DB → `settings.rate_limit.TIER_RATE_LIMITS` → generic default. A NAMED tier that is not configured is a configuration mistake and is logged. The period is floored at 1s, so a 429 always carries a `Retry-After`.

Invalidation: `rate_limit_cache.invalidate_tier_policy` goes through the L1 seam, which owns both the policy list and the compiled per-path map.

Adding a budget is a two-file act: a new `SecurityAction` in `budgets.py::BUDGETS` must also appear in `settings.rate_limit.SECURITY_BUDGETS` and — when `fail_closed=True` — in `SECURITY_BUDGETS_FAIL_CLOSED`. `validate_budget_definitions()` runs at web and worker boot and refuses to start otherwise, in both directions.

## Touch points

- Password hashing: `password.py::get_password_hash` / `verify_password` / `needs_rehash`
- Token issue/verify: `jwt_service.py::create_access_token`, `verify_token`
- Revocation: `jwt_service.py::is_token_blacklisted` + `token_blacklist_cache.py`
- Admission: `request_admission.py::RequestAdmissionService` (skips → identity → ban → limits)
- Auto-ban index & paging: `auto_ban.py::get_banned_ips_page` reads `security:ban_index` (kept outside `security:ban:*` to avoid `SCAN` `WRONGTYPE` collisions), updated atomically by `src/app/core/utils/lua_manager.py::auto_ban_ip` with Redis `TIME` (`expires_at` score) and pruned via `ZREMRANGEBYSCORE` before `ZCARD`/`ZREVRANGE` (empty-ZSET rollout fallback is bounded by both `MAX_PER_PAGE` keys and `_FALLBACK_PAGE_MAX_SCAN_ITERATIONS = 250`). Legacy backfill (`auto_ban.py::backfill_ban_index`) is scheduled non-blocking at startup via `create_safe_task` in `src/app/lifecycle.py::_init_rate_limiting_and_security`, coordinates across workers via leader lock (`security:ban_index:backfill_lock`) + completion marker (`security:ban_index:backfilled`), re-samples Redis `TIME` per non-empty batch (`_index_ban_batch`), bounds both `max_keys` and `max_scan_iterations` (logging `auto_ban_index_backfill_truncated` without setting the completion marker if cut short), and catches `(RedisError, OSError)` returning partial `indexed` progress
- API-key budget: keyed by the owner's tier bucket when identity resolves; by source IP otherwise (ADR-0023)
- API-key identity: resolved at the EDGE once via `api_key_identity.resolve_api_key_identity`; do not add a second resolution path
- Request-state seam: `src/app/core/middleware_state.py` — admission and rate-policy read state through it, never `getattr(request.state, …)` directly
- SSO/magic-link pending state: `tokens.py::get_sso_state_manager`, `get_magic_link_manager`
- FastAPI auth deps: `src/app/api/deps/auth.py`
- Token blacklist DB side: `src/app/core/db/crud_token_blacklist.py`

## JIT index hints

```bash
rg -n "create_access_token|create_refresh_token" src/app/
rg -n "get_password_hash|verify_password" src/app/
rg -n "blacklist" src/app/core/security/
rg -n "log_security_event|SecurityEventType" src/app/
```

## Common gotchas

- Always `await` the async password wrappers — never call bcrypt inline in request paths
- Short access tokens, longer refresh tokens; claims include token `type` and `jti`
- Logout must blacklist both access and refresh tokens
- Token-version bump (password change / global logout) invalidates all issued tokens — do not bypass
- Blacklist cache is warmed at startup (`composition.py::_warm_token_blacklist_cache`), capped by `settings.app.TOKEN_BLACKLIST_WARMUP_LIMIT` (0 disables); warmup failure is fail-closed in production
- All outbound webhook URLs pass `url_validator.validate_webhook_url`
- `validate_webhook_url` wraps the whole `OSError` family around `getaddrinfo` as `SSRFProtectionError` — catching only `gaierror` lets a transient timeout escape as a 500 instead of a 4xx
- Whitelist ≠ trust: a whitelisted IP skips the blacklist and (optionally) rate limiting, but is still authenticated and authorized like any other caller

## Pre-PR checks

```bash
uv run pytest tests/unit/ -k "security or jwt or token" -v && uv run mypy src/app/core/security/ && uv run ruff check src/app/core/security/
```
