# Webhooks Module - Agent Guidance

## Package identity

Tenant-scoped webhook subscriptions and their delivery pipeline: endpoints, per-endpoint signing secrets, an ARQ-backed delivery queue with an exponential retry ladder, a per-endpoint circuit breaker, and a stuck-delivery recovery cron.

The module is split into three layers that must not be confused:

- `service.py` — endpoint CRUD, cache, triggering, secret rotation. Delegates every delivery operation to `delivery.py`.
- `delivery.py` — the three delivery lifecycles (`enqueue`, `deliver`, `recover_stuck_deliveries`) and the canonical retry ladder.
- `signer.py` — the wire signing contract (`t=<unix>,v1=<hmac>`), owned in one place.

## Setup & run

```bash
uv run pytest tests/unit/modules/webhooks/ -v
uv run pytest tests/integration/modules/webhooks/ -v
uv run mypy src/app/modules/webhooks/
uv run ruff check src/app/modules/webhooks/
uv run python -m src.scripts.recover_webhooks
```

## Endpoints

Router prefix is `/webhooks`; mounted under `/api` + `/v1`, so every path is `/api/v1/webhooks/...`. Permissions come from `src/app/core/rbac/permissions.py`: `Permission.WEBHOOKS_READ`, `Permission.WEBHOOKS_CREATE`, `Permission.WEBHOOKS_MANAGE`.

- `GET /api/v1/webhooks` — `WEBHOOKS_READ`. Query: `is_active`, `event_type`, `page`, `per_page` (via `pagination_dependency(default_per_page=100)`, deterministic `created_at DESC, id DESC`). Response: `WebhookEndpointList`.
- `POST /api/v1/webhooks` — `WEBHOOKS_CREATE`, `201 Created`. Request `WebhookEndpointCreate` (`url` HTTPS-only `HttpUrl`, `event_type`, `is_active`, optional `secret`, optional `signing_secret`, optional `tenant_id`). Response returns plaintext `secret` and `signing_secret` — the only read path that does. Opt-in `Idempotency-Key` replay caches the response Fernet-encrypted at rest via `idempotent_guard(encrypt_response=True)` (TTL driven by `settings.idempotency.IDEMPOTENCY_SECRET_TTL_SECONDS`, default `900`s), flushing inside TX2 (`commit=False, invalidate_cache=False`, gated via `idem.manages_commit()`) and running `invalidate_endpoints_cache(ctx.tenant_id)` via `on_committed` only after commit.
- `GET /api/v1/webhooks/{endpoint_id}` — `WEBHOOKS_READ` → `WebhookEndpointResponse` (no secret).
- `PATCH /api/v1/webhooks/{endpoint_id}` — `WEBHOOKS_MANAGE`, `200 OK` → `WebhookEndpointResponse`. Request `WebhookEndpointUpdate` (`extra="forbid"`). Applies an allowlist (`url`, `event_type`, `is_active`, `secret`, `signing_secret`); `tenant_id` re-parenting can never reach the row.
- `DELETE /api/v1/webhooks/{endpoint_id}` — `WEBHOOKS_MANAGE`, `204 No Content`.
- `GET /api/v1/webhooks/deliveries` — `WEBHOOKS_READ`. Query: `endpoint_id`, `delivery_status`, `event_type`, `start_date`, `end_date`, `page`, `per_page` (via `pagination_dependency(default_per_page=100)`, deterministic `created_at DESC, id DESC`). Response: `WebhookDeliveryList`.
- `GET /api/v1/webhooks/deliveries/keyset` — `WEBHOOKS_READ` (declared before `/{endpoint_id}` and `/deliveries/{delivery_id}`). Same filter params + `cursor`/`limit` via `cursor_pagination_dependency(id_type=UUID)`. Response: `WebhookDeliveryKeysetPage(BaseKeysetPage[WebhookDeliveryRead])`.
- `GET /api/v1/webhooks/deliveries/{delivery_id}` — `WEBHOOKS_READ` → `WebhookDeliveryResponse`.
- `POST /api/v1/webhooks/deliveries/{delivery_id}/retry` — `WEBHOOKS_MANAGE` → `WebhookDeliveryResponse`. Only a `failed` delivery is retryable.
- `POST /api/v1/webhooks/{endpoint_id}/test` — `WEBHOOKS_MANAGE`. Request `WebhookTestRequest` (`event_type`, `payload` default `{}`). Rate limited per tier before the endpoint lookup.
- `GET /api/v1/webhooks/{endpoint_id}/signing-secret` — `WEBHOOKS_MANAGE` → masked preview (plaintext never returned). The response retains `created_at` as a deprecated v1 compatibility alias of `endpoint_created_at`; keep both in sync when the schema changes.
- `POST /api/v1/webhooks/{endpoint_id}/signing-secret/rotate` — `WEBHOOKS_MANAGE`. Request `SigningSecretRotateRequest` (`grace_period_seconds` 0–86400, default 300). Response returns plaintext `new_signing_secret`.

## Module structure

```
src/app/modules/webhooks/
├── __init__.py        # docstring only, no re-exports
├── router.py          # APIRouter(prefix="/webhooks", tags=["webhooks"])
├── service.py         # WebhookService: endpoints, cache, triggering, rotation
├── delivery.py        # enqueue / deliver / recover_stuck_deliveries + retry ladder
├── signer.py          # canonical bytes + t=,v1= signature scheme
├── utils.py           # SSRF validation, consumer-side verify, secret generation
├── http_client.py     # shared httpx client with SSRF-safe pinned-IP transport
├── exceptions.py      # WebhookSecretUnavailableError (declares its own HTTP mapping)
├── models.py          # WebhookEndpoint, WebhookDelivery
└── schemas.py         # Pydantic request/response schemas
```

There is no `crud.py` — the service issues its own SQLAlchemy statements through `execute_scoped`.

`exceptions.py` follows the `billing/exceptions.py` pattern: each class declares `http_status`/`response_code`/`log_message` beside itself, so `core/errors.py` needs no row for this family.

## Delivery & retry behaviour

`delivery.py` owns the whole delivery lifecycle and is the only place that decides "dead vs still pending".

### Retry ladder

`WEBHOOK_RETRY_DELAYS` (default `[60, 300, 900, 1800, 3600]` = 1m, 5m, 15m, 30m, 1h) and named constants `RETRY_DELAY_1_MINUTE` through `RETRY_DELAY_1_HOUR` live here. `service.py` re-exports those names for backward compatibility.

Scheduling decisions go through `get_retry_delays()` (reads live settings — the module constant is frozen at import time). `_handle_failure` picks `delays[attempt_count - 1]`, applies ±10% jitter (`random.uniform(0.9, 1.1)`), rounds up (`math.ceil`, minimum 1 s), sets `next_retry_at`, keeps the row `pending`. When the ladder is exhausted the row becomes `failed` and no retry is scheduled.

### Per-endpoint circuit breaker

`deliver` obtains `get_webhook_breaker(str(endpoint.id))` — a breaker scoped per endpoint, so one dead receiver cannot stall other tenants' endpoints:

- `CLOSED` → admitted immediately, no probe.
- `HALF_OPEN` → exactly one delivery admitted via `allow_single_flight_with_claim`; others deferred.
- `OPEN` → delivery deferred by the breaker recovery window; attempt budget not consumed.

### Send-time signing and idempotency

The signature is computed at send time, per attempt, from the stored payload. The transmitted bytes are exactly the signed bytes (`content=payload_bytes`, never `json=`). The active secret is `signing_secret` when present, otherwise the legacy `secret`. A delivery lock (`webhook:deliver_lock:{delivery_id}`, 60 s TTL, ownership token) serializes concurrent attempts; a delivery already in a terminal state is never POSTed again. A non-2xx response records a breaker failure. A `4xx` other than `408`, `421`, and `429` is permanent failure with no retry; every other outcome goes through `_handle_failure`. The retry enqueue happens after the commit that persists `attempt_count`/`next_retry_at`/`status`. `deliver` delegates request serialization/signing to `_build_delivery_request` and HTTP outcome bookkeeping to `_record_delivery_outcome`; `_handle_failure` returns the enqueue tuple and never spawns it.

### Stuck-delivery recovery

`recover_stuck_deliveries(ctx)` is the safety net for a lost enqueue: a `pending` row whose `coalesce(next_retry_at, created_at)` is older than `WEBHOOK_RECOVERY_BUFFER_MINUTES` and for which no job is running. It runs under `bypass_rls`, selects at most `WEBHOOK_RECOVERY_BATCH_SIZE` rows `FOR UPDATE SKIP LOCKED`, claims delivery locks with one pipelined `set_nx_many`, releases each claim before enqueuing its row, and enqueues `deliver_webhook_task` with `_job_id=f"recover_webhook_{id}"` so two ticks cannot double-enqueue the same row.

Snapshot `(id, tenant_id)` before the loop — a per-row rollback expires every instance in the identity map, so reading `delivery.id` on the next iteration raises `MissingGreenlet`. The loop uses the snapshot for the lock key, claim lookup, enqueue, and log. Exactly one release per claimed row — never zero, never two — the `finally` is a safety net that runs only when the `released` flag is false.

## Signing

The wire contract lives in `signer.py`:

- `canonical_payload_bytes(payload)` → `json.dumps(payload, sort_keys=True).encode("utf-8")`. This exact byte sequence is what gets signed and transmitted.
- `sign_canonical_bytes(canonical, secret, timestamp)` → `t={timestamp},v1={hex}`, where the signed message is `f"{timestamp}.".encode() + canonical`.
- `verify_signature(payload, secret, header, max_age_seconds)` — a header carrying several `v1=` segments verifies if any matches.
- `is_timestamp_fresh(timestamp, max_age_seconds, future_skew_seconds)` enforces the replay window; `DEFAULT_SIGNATURE_MAX_AGE_SECONDS` is 300.

Rotation headers use the Stripe format: `t=<ts>,v1=<active>,v1=<old>` while `old_secret_expires_at` is still in the future. Do not emit a second `t=` segment.

## Configuration

`WebhookSettings` in `src/app/core/config/services.py`, exposed as `settings.webhooks`:

| Key | Default | Meaning |
|-----|---------|---------|
| `WEBHOOK_RETRY_DELAYS` | `[60, 300, 900, 1800, 3600]` | retry ladder, in seconds |
| `WEBHOOK_HTTP_TIMEOUT_SECONDS` | `30.0` | total HTTP timeout |
| `WEBHOOK_HTTP_CONNECT_TIMEOUT_SECONDS` | `10.0` | connect timeout |
| `WEBHOOK_RECOVERY_BATCH_SIZE` | `100` | rows per recovery sweep |
| `WEBHOOK_RECOVERY_BUFFER_MINUTES` | `5` | age before a pending row counts as stuck |

Plus `settings.app.WEBHOOK_ALLOW_INTERNAL_URLS` (default `False`) — relaxes private-IP/hostname checks only; HTTPS is always enforced and SSRF validation stays active.

`WEBHOOK_SIGNATURE_HEADER`, `WEBHOOK_SIGNATURE_MAX_AGE_SECONDS`, `WEBHOOK_SIGNATURE_ALGORITHM` are declared in settings but not read anywhere in `src/app` — the module hard-codes header names and uses `DEFAULT_SIGNATURE_MAX_AGE_SECONDS` from `signer.py`.

## Background jobs

- `deliver_webhook_task` (`src/app/core/worker/functions.py`) — the ARQ job enqueued by `delivery.enqueue`. Coerces `delivery_id` back to UUID and runs delivery inside the tenant RLS context.
- `recover_stuck_deliveries` — registered as a periodic ARQ cron in `src/app/worker.py` (every five minutes). Can be run manually with `uv run python -m src.scripts.recover_webhooks`.
- `handle_webhook_trigger_event` and `webhook_event_adapter` in `service.py` — event-bus entry points, registered in `src/app/events.py` for `"webhook.trigger"` and business events (`user.created`, `user.updated`, `user.deleted`, `sso.login`, `auth.login`, `auth.logout`, `auth.mfa.enabled`, `auth.mfa.disabled`). `webhook_event_adapter` must stay a module-level function — the worker re-imports it dynamically by `module` + `name`.

## Patterns & conventions

Trigger through the service, never by hand-inserting deliveries:

```python
from src.app.modules.webhooks.service import WebhookService

service = WebhookService(db)
deliveries = await service.trigger_webhooks(tenant_id, "user.created", payload)
```

Sign and send through `signer.py`. Do not add a second HMAC implementation. Do not compute a signature at trigger time — it is computed at send time in `delivery.py`, per attempt, from the stored payload. Keep the SSRF path intact — endpoint URLs are validated with `validate_url_ssrf` (create/update) and `validate_webhook_url` at send time.

## Common gotchas

- `trigger_webhooks` re-checks `is_active` and locks the surviving endpoint rows `FOR UPDATE` in the same transaction as the bulk delivery insert. A cache entry can be 300 s stale; the lock closes the delete/deactivate window between preflight and insert.
- One endpoint subscribes to a single `event_type` string, which may be a glob (`user.*`, `user.?reated`, `user[0-9]`). Matching happens in `get_active_endpoints` via `_glob_match`, whose compiled-regex cache (`_FN_REGEX_CACHE`) is bounded at 1024.
- The endpoint cache is invalidated on write (`create_endpoint`, `update_endpoint`, `delete_endpoint`, `rotate_signing_secret` call `_invalidate_endpoints_cache`). `create_endpoint` gates cache invalidation on `invalidate_cache and commit` so calling with `commit=False` can never evict cached endpoints pre-commit; under active `Idempotency-Key` creation (`defer_commit = idem.manages_commit()`), invalidation is deferred to the public post-commit hook `invalidate_endpoints_cache(tenant_id)`. Entries are cached for 300 s under `webhook:active_endpoints:{tenant_id}:{event_type}`.
- `_serialize_endpoint` / `_deserialize_endpoint` are one contract in two halves — a cache HIT must be behaviourally identical to a MISS. Every key the serializer writes must be restored, including `id` and `description`.
- The plaintext secret exists exactly once — returned by create and rotate responses. `WebhookEndpointRead` has no secret field.
- Rotation keeps the old secret alive for the grace window. `grace_period_seconds=0` invalidates the previous secret immediately.
- A decryption failure must not leak the ciphertext — `get_signing_secret` raises instead of returning the encrypted blob.
- A circuit-open skip is not an attempt — `attempt_count` is not incremented.
- A `4xx` other than `408`/`421`/`429` is permanent — marked `failed` immediately, not retried.
- Manual retry only applies to `failed` deliveries — `retry_delivery` raises `ValidationError` for any other status.
- Column name: the endpoint JSONB column is `endpoint_metadata`, not `metadata` — `metadata` is reserved by SQLAlchemy.

## Touch points / key files

- Service: `src/app/modules/webhooks/service.py` — `WebhookService`
- Delivery pipeline: `src/app/modules/webhooks/delivery.py` — `enqueue`, `deliver`, `recover_stuck_deliveries`, `get_retry_delays`
- Signing contract: `src/app/modules/webhooks/signer.py`
- SSRF + consumer verification: `src/app/modules/webhooks/utils.py`
- HTTP client: `src/app/modules/webhooks/http_client.py` — `get_webhook_http_client`, `SSRFSafePoolTransport`
- Models: `src/app/modules/webhooks/models.py` — `WebhookEndpoint`, `WebhookDelivery`, `WebhookDeliveryStatus`
- Permissions: `src/app/core/rbac/permissions.py` — `Permission.WEBHOOKS_*`
- Breaker registry: `src/app/core/resilience/registry.py` — `get_webhook_breaker`
- Worker wiring: `src/app/worker.py`, `src/app/core/worker/functions.py`
- Event wiring: `src/app/events.py`
- Settings: `src/app/core/config/services.py` (`WebhookSettings`), `src/app/core/config/app.py` (`WEBHOOK_ALLOW_INTERNAL_URLS`)

## JIT index hints

```bash
rg -n "router\.(get|post|patch|delete)|requires_permission" src/app/modules/webhooks/router.py
rg -n "WEBHOOK_RETRY_DELAYS|get_retry_delays|_handle_failure" src/app/modules/webhooks/
rg -n "get_webhook_breaker|allow_single_flight_with_claim|release_probe" src/app/modules/webhooks/
rg -n "canonical_payload_bytes|sign_canonical_bytes|verify_signature" src/app/modules/webhooks/
rg -n "recover_stuck_deliveries" src/app/ src/scripts/
rg -n "trigger_webhooks|handle_webhook_trigger_event|webhook_event_adapter" src/app/
```

## Pre-PR checks

```bash
uv run pytest tests/unit/modules/webhooks/ tests/integration/modules/webhooks/ -v && \
uv run mypy src/app/modules/webhooks/ && \
uv run ruff check src/app/modules/webhooks/
```
