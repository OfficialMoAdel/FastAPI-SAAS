# Auth Module - Agent Guidance

## Package Identity

Consolidated "deep" authentication & identity module: login/logout, token refresh and blacklisting, password lifecycle, email verification, OAuth/OIDC SSO (+ tenant SSO settings), WebAuthn passkeys, magic links, and MFA (TOTP + backup codes). Routers stay thin; all logic lives in services.

## Module Structure

```
src/app/modules/auth/
├── __init__.py       # Public facade — lazy exports (routers, services, models)
├── router.py         # Root router assembling auth, sso, sso_settings, passkey, magic_link, mfa
├── service.py        # AuthService (login/register/logout/refresh, constant-time auth)
├── crud.py           # DB CRUD for auth entities
├── models.py         # PasswordResetToken, EmailVerificationToken, SSOSettings,
│                     # UserSSOConnection, PasskeyCredential, MagicLink, MFAMethod
├── schemas.py        # Consolidated DTOs (LoginTokenResponse, LoginMFAResponse, ...)
├── errors.py         # Domain exceptions: AuthError(AppException) → MagicLinkError tree
├── rate_limit.py     # check_auth_rate_limit dependency
├── http_client.py    # Shared async HTTP client (SSO provider calls)
├── tasks.py          # ARQ background tasks (auth cleanup/emails)
├── routers/          # sso.py, sso_settings.py, passkey.py, magic_link.py, mfa.py
├── services/         # passwords.py, tokens.py (TokenIssuer), lockout.py, email_verification.py,
│                     # sso.py, sso_settings.py, passkey.py, magic_link.py, mfa.py
└── providers/        # OAuth adapters: base.py, google.py, github.py, microsoft.py, apple.py
```

## Setup & Run

```bash
# Auth tests (unit + integration)
uv run pytest tests/unit/modules/auth/ tests/integration/modules/auth/test_auth_lockout.py -v

# Type check
uv run mypy src/app/modules/auth/
```

## Patterns & Conventions

### DO: Use the public facade for cross-module access

```python
from src.app.modules.auth import AuthService, get_auth_service  # lazy import via __getattr__
```
❌ DON'T: Import `auth/service.py` or `auth/router.py` internals from other modules (ruff banned-api enforces this for `service`/`router`).

### DO: Keep auth logic in services — never in routers

Password (login), MFA, passkey, magic-link, and SSO doors verify credentials,
then hand off to `services/tokens.py::TokenIssuer.issue_session` — the one
choreography for claims → token pair → refresh cookie (when a response is
threaded through) → session registration → `auth.login_issued` audit event.
`IssuedSession.access_response()` is the only router-facing projection; it
contains access metadata and never a refresh-token field. Routers only wire
request/response; `service.py::AuthService` owns login, refresh, and logout
orchestration. SSO may transport `Set-Cookie` headers from the Issuance
response, but it must not recreate a refresh token from a response body. Password reset/change and email
verification belong to their subservices
(`services/passwords.py::PasswordLifecycleService`,
`services/email_verification.py::EmailVerificationService`) — call them
directly; `AuthService` carries no pass-throughs.

### DO: Route MFA challenges and completion through `MFAService`

- **Challenge** (`challenge_if_required`): all four login doors (password,
  magic link, passkey, SSO) call this single method instead of hand-rolling
  `is_mfa_enabled` + `TokenIssuer.issue_mfa_pending`. It returns a typed
  `LoginMFAResponse` when MFA is enabled, `None` otherwise.
- **Completion** (`complete_login`): the entire
  `POST /auth/mfa/complete-login` workflow — `mfa_verify` security budget →
  Redis availability → pending-token peek/scope → remaining TTL / IP grace →
  factor verify (`prevent_replay=True`) → consume → account lookup — lives in
  `services/mfa.py::MFAService.complete_login`, which returns `IssuedSession`
  from `TokenIssuer`. `routers/mfa.py::complete_mfa_login` is a thin mapping
  to `MFACompleteLoginResponse` (access token only; refresh stays in the
  cookie set by `TokenIssuer`).
- Per-endpoint rate-limit tests patch
  the security budget seam `core/security/budgets.py::check` (not the
  router's `check_mfa_mutate_rate_limit`, which guards the MFA
  state-mutation endpoints); the
  orchestration contract lives in
  `tests/unit/modules/auth/test_mfa_login_completion.py`.

### DO: Use the subservices for each identity mechanism

- `services/tokens.py::TokenIssuer` — token issuance/refresh
- `services/passwords.py::PasswordLifecycleService` — reset/change + `needs_rehash`
- `services/lockout.py::LoginLockoutPolicy` — brute-force lockout (injected into `AuthService.__init__`)
- `services/mfa.py::MFAService`, `services/passkey.py::PasskeyService`, `services/magic_link.py::MagicLinkService`, `services/sso.py::SSOService` (+ `sso_settings.py`)
- `services/email_verification.py::EmailVerificationService`

### DO: Raise domain errors, not HTTP exceptions

```python
# errors.py — AppException tree, translated centrally in core/errors.py
from src.app.modules.auth.errors import InvalidMagicLinkError
raise InvalidMagicLinkError()          # → 400 via the EXCEPTION_HANDLERS table
```
❌ DON'T: Raise raw `HTTPException` from auth services or add `@router` exception handlers.

### DO: Invalidate the Redis session on logout

Logout resolves the session id from the access token (`sid` claim → `jti` fallback) and calls `session_manager.invalidate_session`; revocation failures are logged, not masked. Tokens themselves are blacklisted via `core.security.blacklist_tokens` (both access + refresh).

### Magic link: response honesty and failure cleanup

- `MagicLinkSendResponse.may_be_delayed` is `True` on EVERY path, including the
  anti-enumeration padding returns for a non-existent or inactive user. The mail
  is dispatched through the notification/outbox seam
  (`core/events/notifications.py::request_notification`), never sent inline. The
  field must not differ between paths: a `True` on the success path and `False`
  on the "no such user" path would BE the enumeration oracle the 0.15s
  constant-time pad exists to prevent.
- The tenant guard runs BEFORE the Redis token is minted, and any failure after
  creation deletes the token (`_discard_magic_link_token`). A missing tenant used
  to leave a live 15-minute credential behind on every attempt.
- A transient DB failure while claiming the link is a **503**
  (`ServiceUnavailableError`), not a bad token. `InvalidMagicLinkError` maps to
  400 and tells the client to stop retrying; `SQLAlchemyTimeoutError` already has
  a global 503 handler that the old broad `except Exception` was masking. Only a
  genuinely unexpected exception still becomes a 500.

### Security seams to respect

- Rate limiting: `rate_limit.py::check_auth_rate_limit` dependency on auth endpoints
- Security budgets: `/auth/magic-link/send` charges `MAGIC_LINK_SEND` (email-hash
  keyed) and `/auth/magic-link/verify` charges `MAGIC_LINK_VERIFY` (IP keyed,
  30/60). The verify door was previously un-metered. It is keyed on the IP, not
  the token: a per-token counter gives an attacker a fresh budget per guess, and
  the email is only known after the token is peeked. Adding a budget means
  adding it to `settings.rate_limit.SECURITY_BUDGETS` (and
  `SECURITY_BUDGETS_FAIL_CLOSED`) as well as `budgets.py` — the boot gate
  refuses to start otherwise, and `src/.env.example` carries the canonical set.
- Lockout: `LoginLockoutPolicy` (ban-before-refresh semantics enforced)
- Client IP: always via `core.utils.ip_utils.get_client_ip` (proxy-aware)
- Request state: read guard-set values (`client_ip`, `ip_whitelisted`,
  `request_id`, `is_token_blacklisted`) via the `core.middleware_state` helpers
  (`get_client_ip_state`, `is_whitelisted`, `get_request_id`,
  `get_token_blacklisted`) — never direct `request.state.*` / `getattr` reads;
  wire names on `request.state` stay unchanged
- Events: emit via `core.events` (`EventPriority`) — e.g. security notifications — not direct cross-module service calls (only `users.service.UserService` is a sanctioned in-module dependency for auth-info lookup)

## Touch Points
- Core service: `service.py::AuthService` (login, refresh, logout; + `get_auth_service` factory)
- Session seam: `services/tokens.py::TokenIssuer.issue_session` (claims, token pair, refresh cookie, session registration, login audit); JWT machinery: `core/security/jwt_service.py`
- Errors: `errors.py` (`AuthError`, magic-link tree)
- SSO origin guard: `services/sso.py::SSOService._configured_public_origin` rejects backslashes, all C0/C1 control characters, and any whitespace in `FRONTEND_URL` before constructing IdP `redirect_uri` values
- OAuth providers: `providers/base.py` + google/github/microsoft/apple (use `http_client.py`)
- Auth deps (JWT verification): `src/app/api/deps/auth.py`
- Models registered for Alembic via `src/app/models/__init__.py`

## JIT Index Hints

```bash
# Auth endpoints
rg -n "router\.(post|get)" src/app/modules/auth/

# Find a mechanism's service
rg -n "class (SSO|Passkey|MagicLink|MFA|Password|Lockout|EmailVerification|Token)" src/app/modules/auth/services/

# Cookie handling
rg -n "refresh_token|set_cookie|clear_refresh" src/app/modules/auth/

# OAuth providers
rg -n "class .*Provider" src/app/modules/auth/providers/
```

## Common Gotchas

- **Cookie vs header**: access token in `Authorization: Bearer`, refresh token in an HTTP-only cookie (`login_helpers` in core/security names/sets it)
- **Issuance**: `TokenIssuer` is the sole refresh-cookie writer; auth routers consume only `IssuedSession.access_response()`
- **Logout**: must blacklist BOTH tokens and invalidate the Redis session — loud on failure (no silent swallow)
- **MFA**: login may return a challenge (`LoginMFAResponse`), not tokens — handle both response shapes
- **Secrets**: never log or return tokens; log sanitization strips JWTs automatically
- **SSO state**: pending OAuth/SSO state lives in `core/security/tokens.py::PendingTokenStore`, not in the session
- **The provider-settings cache holds the PUBLIC read model, dumped.** `services/sso_settings.py::SSOSettingsService.get_settings_by_provider` writes through `SSOSettingsRead.model_dump(mode="json")` — never a hand-assembled dict. A hand-built payload that omits a required field (it omitted `created_at`) still passes "no secrets" while every later cache hit fails `SSOSettingsRead.model_validate` and silently falls back to the DB, so the write-through pays for a write nobody can read. `client_id`/`client_secret` are not on the public model, so they cannot reach the payload. Listing every provider goes through the batch form `get_settings_by_providers` (one `cache_client.get_json_many` `MGET`, DB only for the providers that missed, `ModelNotFoundError` = provider omitted and therefore disabled, other DB errors NOT swallowed), and `SSOService.get_enabled_providers` uses it instead of a per-provider loop.
- **SSO email verification is TRI-STATE** (`True` asserted verified / `False` asserted unverified / `None` unknown). A missing claim is NOT "unverified" — the SSO gate resolves `None` through the provider's two policy hooks on `BaseOAuthProvider`: `requires_verified_email()` (an explicit `False` rejects) and `trusts_identity_without_claim()` (a directory authority — Microsoft Entra, Apple — vouches for the mailbox namespace structurally, so `None` is accepted). Google/GitHub inherit `trusts_identity_without_claim() == False` and therefore fail closed on a missing claim. **Do not** collapse this back to a single boolean: that is what made every Microsoft signup fail, because Microsoft never sends the Google-shaped `email_verified` claim (it uses `xms_edov`).
- **Microsoft calls the OIDC UserInfo endpoint** (`graph.microsoft.com/oidc/userinfo`), NOT Graph `/v1.0/me`. The requested scopes must authorise the endpoint being called: OIDC scopes (`openid email profile offline_access`) authorise UserInfo; Graph `/me` needs the separate `User.Read` delegated consent, and calling it with an OIDC-scoped token 401s on every callback. `sub` (not Graph `id`) is the provider user id.
- **Microsoft tenant pinning is optional**: set `additional_config.tenant_id` on the provider's SSO settings to pin every URL and the id_token `iss` check to one tenant. Unset means multi-tenant. The `iss` check is a shape match in multi-tenant mode (a concrete tenant GUID under `login.microsoftonline.com`), NOT the old prefix+suffix test — which accepted any path segment, letting a token from an unrelated Azure AD tenant through. Note the `common`/`organizations` values are AUTHORITY segments (what you request), never what an id_token carries as `iss`; that is always the concrete tenant GUID.
- **Step-up password verification is metered at the choke point.** `services/step_up.py::verify_step_up_password` charges the `MFA_MUTATE` budget (5/60 per user, fail-closed) before bcrypt. Every step-up door funnels through that one function, so the budget cannot be bypassed by adding a route — a stolen bearer token must not be an unthrottled password oracle. Do not move the charge to a router decorator.
- **`token_version` writes belong to the seam.** `session_invalidation.invalidate_user_sessions` performs the atomic SQL bump, reads the fresh version back, and writes it to Redis. `passwords.py::delete_user_token_cache` must NOT write a `token_version` key: guessing `old + 1` from a stale payload diverges Redis from the DB under concurrent bumps. That method only does the global session sweep now.
- **Core raises domain errors**: `core/security/login_helpers.py` raises `ServiceUnavailableError` (503 via the central handler), never `fastapi.HTTPException` — an HTTP response object must not escape below the transport layer into ARQ/worker contexts (P1-10, same precedent as `core/resilience/db_circuit_breaker.py`).
- **`login` resolves the account snapshot ONCE.** `AuthService.login` resolves the auth payload before the lockout check (the counter is keyed on the resolved user id, SEC-08) and hands that dict to `authenticate_user(..., auth_info=...)`, which uses it instead of re-resolving. One row version serves the lockout decision, the password check and the `tier`/`token_version` claims; a successful login performs ONE directory read, not two. `auth_info=None` means "not provided" and resolves normally, so every other caller is unchanged and the unknown-account path still pays the dummy bcrypt. Do not make the snapshot authoritative for liveness — `is_active` / `is_deleted` are still re-checked after the password verifies.
- **`passkey_credentials` nullability: the ORM moved for `credential_id_hash`, the DATABASE moved for `device_type` — and NULLABILITY is still the one column kind no gate compares.** Both were MEASURED (`perf-results/RESULT-20261018-9cmn/`, bead `FastAPI_saas-9cmn`) and settled in `FastAPI_saas-nqk6`, on the rule that the side which can refuse a legitimate write must be the one that moves:
  - `credential_id_hash` — **the ORM moved.** It was nullable in the model (`models.py:318`) and `NOT NULL` + unique-indexed in `migrations/versions/02_authentication.py:65,88`, and a row omitting it failed with `NotNullViolationError`. It is now `Mapped[str]` with `nullable=False`, and `PasskeyCredentialCreate.credential_id_hash` is a required `str`. Loosening the database was rejected: a unique index permits unlimited NULLs, so the hash would stop being a lookup key, and `services/passkey.py` reads credentials back BY it. The only writer (`services/passkey.py:206-221`) always computes the digest, so nothing had to change there.
  - `device_type` — **the database moved.** It was NOT NULL in the ORM and nullable in the migration — the loose direction, which can only admit a bad row, never refuse a good one. The fix is in the layer that creates the table: `src/migrations/versions/02_authentication.py` now declares it `nullable=False`. Its **width** (50 in the migration vs 100 in the ORM) is deliberately NOT touched — MEASURED benign in `FastAPI_saas-9cmn` (the column accepts anything this application writes) and still allowlisted in `scripts/checks/schema_parity.py`. Its sibling on `audit_logs` was NOT benign and was widened by `FastAPI_saas-auz2`; the two rows look identical and are not, which is why the allowlist names the bead that measured each one.
  - `scripts/checks/schema_parity.py` still compares names and types only; it has no nullability column. That hole is recorded, not fixed.

## Pre-PR Checks

```bash
uv run pytest tests/unit/modules/auth/ -v && uv run ruff check src/app/modules/auth/ && uv run mypy src/app/modules/auth/
```
