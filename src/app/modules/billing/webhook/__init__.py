"""Stripe webhook processing for the billing module.

Decomposes the former single-module ``webhook.py`` into one submodule per
concern:

- :mod:`.client` — Stripe trust boundary: signature verification
- :mod:`.idempotency` — at-least-once delivery handling (Redis + DB locks)
- :mod:`.handlers` — business handlers for each Stripe event type
- :mod:`.dispatch` — event-type registry and the ``handle_webhook_event`` entry point

Shared seam
-----------
Names that tests patch or ``core.setup`` mutates at runtime (RLS job
contexts, CRUD singletons, handlers) live in this package namespace.
Submodules resolve them through the package object (``_pkg.<name>``), which
preserves the exact late-binding lookup semantics of the original single
module — ``mock.patch("...billing.webhook.<name>")`` keeps working. The
Redis client is read at call time through
:func:`src.app.core.redis_provider.get_redis`.
"""

from src.app.core.config import settings
from src.app.core.db.database import local_session as local_session
from src.app.core.logger import get_logger
from src.app.core.worker.rls_context import job_bypass_context, job_tenant_context
from src.app.modules.billing.crud import (
    crud_billing_records,
    crud_subscription_plans,
    crud_user_subscriptions,
)

logger = get_logger(__name__)

# Redis key prefix for webhook idempotency tracking
# Stripe events have at-least-once delivery guarantee, so we must track processed events
_WEBHOOK_EVENT_KEY_PREFIX = "stripe:webhook:processed:"
# Short-lived lock held ONLY while a handler is actively running. If the process
# crashes mid-handling, this key auto-expires and Stripe can safely retry,
# instead of the event being permanently marked "processed" and lost.
_WEBHOOK_PROCESSING_TTL_SECONDS = 300  # 5 minutes max handler time

# How long an UNCONFIRMED DB claim may sit before another delivery is allowed
# to steal it. This is the DB path's equivalent of the Redis processing TTL,
# and it must be LONGER than it: the Redis TTL bounds a live handler by clock,
# but a claim row survives a process crash, and a handler that is merely slow
# must not be robbed mid-flight. Exceeding it means the previous holder died
# without releasing — the case reclaim exists for.
_WEBHOOK_ABANDONED_CLAIM_TTL_SECONDS = 900  # 15 min > 5 min processing TTL

from .client import verify_webhook_signature  # noqa: E402,F401
from .dispatch import EVENT_HANDLERS, handle_webhook_event  # noqa: E402,F401
from .handlers import (  # noqa: E402,F401
    handle_charge_refunded,
    handle_checkout_session_completed,
    handle_invoice_payment_failed,
    handle_invoice_payment_succeeded,
    handle_refund_updated,
    handle_subscription_deleted,
    handle_subscription_updated,
)
from .idempotency import (  # noqa: E402,F401
    EventLockResult,
    _db_idempotency_check,
    _is_event_processed,
    _release_webhook_event_lock,
    _try_acquire_event_lock,
    is_event_processed,
    mark_event_processed,
    release_webhook_event_lock,
    try_acquire_event_lock,
)
from .ingest import derive_and_attach_tenant, ingest_webhook  # noqa: E402,F401
from .locks import (  # noqa: E402,F401
    SubscriptionRef,
    find_subscription_by_stripe_id,
    lock_subscription_by_id,
)
