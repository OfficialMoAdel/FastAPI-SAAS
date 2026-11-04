# webhook

## Overview
Component package containing __init__.py, client.py, dispatch.py, idempotency.py, ingest.py, locks.py. Child subdirectories: handlers.

## Interface
- client.py:verify_webhook_signature
- dispatch.py:handle_webhook_event
- idempotency.py:EventLockResult
- idempotency.py:_is_event_processed
- idempotency.py:_try_acquire_event_lock
- idempotency.py:_db_idempotency_check
- idempotency.py:mark_event_processed
- idempotency.py:_release_webhook_event_lock
- idempotency.py:_release_if_owned
- idempotency.py:is_event_processed
- idempotency.py:try_acquire_event_lock
- idempotency.py:release_webhook_event_lock
- ingest.py:WebhookInFlight
- ingest.py:derive_and_attach_tenant
- ingest.py:ingest_webhook
- locks.py:SubscriptionRef
- locks.py:find_subscription_by_stripe_id
- locks.py:lock_subscription_by_id
- [handlers](./handlers/README.md)

## Invariants
- __init__.py:_WEBHOOK_EVENT_KEY_PREFIX = 'stripe:webhook:processed:'
- __init__.py:_WEBHOOK_PROCESSING_TTL_SECONDS = 300
- __init__.py:_WEBHOOK_ABANDONED_CLAIM_TTL_SECONDS = 900
- client.py: raise WebhookVerificationError("Invalid payload") from e
- client.py: raise WebhookVerificationError("Invalid signature") from e
- dispatch.py:EVENT_HANDLERS
- idempotency.py: raise RuntimeError(f"Failed to verify webhook event idempotency for {event_id}: {e}") from e
- idempotency.py: raise ServiceUnavailableError("Service unavailable for idempotency check. Please retry.")
- ingest.py: raise ValidationError("Missing Stripe-Signature header")
- ingest.py: raise WebhookNotConfiguredError("Webhook secret not configured")
- ingest.py: raise WebhookInFlight(event_id=event["id"])
- locks.py: raise ValueError(f"Subscription not found for {stripe_subscription_id}")

## Side Effects
- idempotency.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- client.py: imports stripe - Stripe API calls
- idempotency.py: uses .commit( - commits database transactions
- idempotency.py: uses enqueue - enqueues background jobs

## Verification
- Run: `uv run pytest`
