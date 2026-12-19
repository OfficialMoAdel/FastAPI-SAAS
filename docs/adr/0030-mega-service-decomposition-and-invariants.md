# ADR-0030: Mega-Service Decomposition & Archived Incident Invariants (Phase 4.2)

- **Status:** Accepted
- **Date:** 2026-12-20
- **Scope:** `modules/notifications/`, `modules/ai/`, `core/security/jwt_service.py`

## Context

Three core services accumulated > 900–1,400 LOC each along with multi-paragraph historical incident diaries (`S-*`, `D*`, `F*`, `muse *`, `bead *`) inside hot-path control flow. Reading or editing one concern (e.g., Jinja template validation or JWT signing) required traversing unrelated persistence, retry, and recovery logic.

## Decision

1. **Notifications (`modules/notifications/`)** — split into:
   - `templates.py`: Sandboxed Jinja2 environment, boot template gate, content-hash compiled cache, tenant override validation & CRUD.
   - `sender.py`: Dual-bucket rate limiting (general vs. auth-critical), user preferences/quiet-hours gate, outbox enqueue (`_job_id=str(notification.id)`), SMTP delivery task, and event-bus handler.
   - `recovery.py`: Pipelined Redis ARQ job-liveness checks and stuck-PENDING recovery sweep (re-enqueuing persisted HTML `body` up to `NOTIFICATION_MAX_RECOVERY_RETRIES` before terminal `FAILED`).
   - `service.py`: Thin coordinator and backward-compatible public facade.

2. **AI (`modules/ai/`)** — split into:
   - `quotas.py`: `tiktoken` (`cl100k_base`) token estimation, FIFO context truncation, default model resolution, and tier session limits.
   - `sessions.py`: Owner- and tenant-scoped `ChatSessionService`, `ChatMessageService` (deterministic ordering via `created_at, id`), and `AISettingsService`.
   - `completion.py`: `PreparedChatTurn`, `ChatCompletionService` (release DB connection before inference, preflight stream turn, pre-first-chunk fallback guard, background assistant + token-usage persistence).
   - `service.py`: Thin compatibility facade.

3. **JWT Lifecycle (`core/security/`)** — split into:
   - `encoding.py`: Parsed signing-key cache (`_get_signing_key`), thread-offloaded asymmetric signing, `create_access_token`, `create_refresh_token`, `get_mfa_pending_token_manager`.
   - `verification.py`: HMAC-peppered `subject_log_ref`, positive-only singleflight DB blacklist fallback, singleflight `token_version` lookup, `is_token_revoked` fail-closed oracle, `verify_token` / `verify_refresh_token_preflighted`.
   - `revocation.py`: Dialect-portable duplicate unique-index predicate (Postgres `23505` / SQLite `UNIQUE constraint failed`), single-row `blacklist_token`, and unconditional hot-path Redis revocation writes in `blacklist_tokens` / `blacklist_token`.
   - `jwt_service.py`: DIP lookup seams, FastAPI security schemes (`oauth2_scheme`, `api_key_scheme`), and compatibility re-exports.

## Preserved Active Invariants (Archived from Inline Diaries)

- **Notifications (`S-05`, `S-40`, `S-48`, `D1–D4`, `P1.6`):**
  - `.html` fallback fires **only** on `TemplateNotFound`, never on template syntax/compile errors.
  - Auth-critical templates (`email_verification`, `magic_link`, `password_reset`) bypass quiet hours and draw from an isolated `auth` rate-limit bucket.
  - Rate-limit refusals on the event door commit a `FAILED` audit row (`error_kind="rate_limited"`) and return without re-raising so ARQ does not burn retries.
  - `mark_sent` scrubs `Notification.body` to `None` immediately after delivery.
- **AI (`C2`, `S-28`, `S-29`, `SEC-07`, `P1.2`):**
  - `_prepare_turn` commits the user message and releases the DB connection before any LLM call; streaming preflight runs before `StreamingResponse`.
  - Streaming fallback is strictly forbidden once any chunk has been yielded to the client.
  - Ownership (`user_id`) is enforced inside `SELECT`/`UPDATE`/`DELETE` `WHERE` clauses, returning 404 on mismatch (no existence oracle).
- **JWT (`H3`, `A2–A4`, `S-24`, `S-25`, `P6`, `PERF-R1-B`):**
  - `_db_fallback_cache` caches positive (`True`) revocations only; singleflight `finally` blocks pop only the task this coroutine registered (`in_flight.get(key) is task`).
  - `blacklist_token` writes a single `jti:{jti}` row (or raw token for legacy tokens) and always executes the Redis revocation write even if the DB commit fails.
  - `IntegrityError` is treated as idempotent only for unique-index violations (`23505` / `UNIQUE constraint failed`); FK/NOT NULL violations re-raise after writing Redis.
