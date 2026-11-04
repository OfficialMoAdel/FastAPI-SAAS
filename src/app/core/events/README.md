# events

## Overview
Component package containing __init__.py, arq_adapter.py, bus.py, notifications.py, priority.py, worker.py.

## Interface
- arq_adapter.py:serialize_job
- arq_adapter.py:deserialize_job
- arq_adapter.py:get_queue_name
- arq_adapter.py:get_arq_pool_kwargs
- arq_adapter.py:enqueue_batch_jobs
- bus.py:_concurrency_limit
- bus.py:EventBus
- bus.py:reset_event_bus
- notifications.py:request_notification
- priority.py:EventPriority
- worker.py:process_event_handler

## Invariants
- arq_adapter.py:JOB_EXPIRES_MS = 86400000
- bus.py:_UNSET = object()
- bus.py:DEFAULT_EVENT_BUS_CONCURRENCY = 50
- bus.py: raise result
- bus.py: raise RuntimeError("ARQ queue not configured")
- bus.py: raise  # Re-raise to trigger fallback
- worker.py: raise TimeoutError(f"Handler timed out after {timeout_val}s")
- worker.py: raise Retry(defer=delay) from e

## Side Effects
- __init__.py: imports arq - ARQ job queue publish/enqueue
- bus.py: uses publish( - publishes events/messages
- __init__.py: uses enqueue - enqueues background jobs

## Verification
- Run: `uv run pytest`
