"""CLI script to manually recover stuck webhook deliveries.

Run with: python -m src.scripts.recover_webhooks
"""

import asyncio
import sys
from typing import Any, cast

from arq import create_pool
from arq.connections import RedisSettings

from src.app.core.config import settings
from src.app.core.events.arq_adapter import get_arq_pool_kwargs
from src.app.core.logger import get_logger
from src.app.core.worker.functions import shutdown as worker_shutdown
from src.app.core.worker.functions import startup as worker_startup
from src.app.modules.webhooks.delivery import recover_stuck_deliveries

logger = get_logger("recover_webhooks")


async def main() -> int:
    """Run the recovery job manually with full WorkerContainer & orjson ARQ wiring (P0-D 36.2)."""
    # Register ORM models & worker collaborators (bypass_recorder, tenant_model, permission_graph)
    import src.app.models
    import src.app.worker

    _ = (src.app.models, src.app.worker)

    redis_queue = settings.redis_queue

    if not redis_queue.REDIS_QUEUE_HOST:
        logger.error("REDIS_QUEUE_HOST is not configured")
        return 1

    redis_settings = RedisSettings(
        host=redis_queue.REDIS_QUEUE_HOST,
        port=redis_queue.REDIS_QUEUE_PORT,
        password=redis_queue.REDIS_QUEUE_PASSWORD.get_secret_value()
        if redis_queue.REDIS_QUEUE_PASSWORD
        else None,
    )

    try:
        # P0-D (36.2): Pass get_arq_pool_kwargs() so enqueued recovery jobs use
        # orjson serialization matching ARQ workers instead of rejected pickle bytes.
        redis = await create_pool(redis_settings, **get_arq_pool_kwargs())
    except Exception as e:
        logger.error("Failed to connect to Redis queue", error=str(e))
        return 1

    ctx: dict[str, Any] = {"redis": redis}

    logger.info("Starting manual webhook delivery recovery")
    exit_code = 0
    started_worker = False
    try:
        await worker_startup(cast(Any, ctx))
        started_worker = True
        recovered = await recover_stuck_deliveries(ctx)
        logger.info("Manual webhook recovery completed", recovered=recovered)
    except Exception as e:
        logger.error("Error running webhook recovery", error=str(e))
        exit_code = 1
    finally:
        if started_worker:
            try:
                await worker_shutdown(cast(Any, ctx))
            except (OSError, RuntimeError, TimeoutError) as shutdown_err:
                logger.warning("Worker container shutdown failed", error=str(shutdown_err))
        await redis.close()

    return exit_code


if __name__ == "__main__":
    from src.app.core.logger import shutdown_logging

    exit_code = 1
    try:
        exit_code = asyncio.run(main())
    finally:
        shutdown_logging()
    sys.exit(exit_code)
