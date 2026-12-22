import asyncio
from unittest.mock import AsyncMock

import pytest

from src.app.core.config import settings
from src.app.core.events import EventBus, EventPriority


def _acm(pipe):
    """Make pipeline mock support 'async with' returning itself on __aenter__."""

    async def __aenter__(*a):
        return pipe

    async def __aexit__(*a):
        return False

    pipe.__aenter__ = __aenter__
    pipe.__aexit__ = __aexit__
    return pipe


@pytest.mark.asyncio
async def test_batch_enqueue():
    # Setup
    bus = EventBus()
    mock_arq = AsyncMock()
    # Mock pipeline to return a mock object that is also an async CM
    mock_pipe = AsyncMock()
    _acm(mock_pipe)
    mock_arq.pipeline = lambda: mock_pipe
    mock_pipe.execute = AsyncMock(return_value=[])

    bus.set_arq_queue(mock_arq)

    # Mock handlers
    async def handler1(data):
        pass

    async def handler2(data):
        pass

    bus.register_handler("test.event", handler1)
    bus.register_handler("test.event", handler2)

    # Enable batch enqueue
    settings.r1_unified.EVENT_BUS_USE_BATCH_ENQUEUE = True

    # Execute
    await bus.publish("test.event", {"id": 1}, priority=EventPriority.NORMAL)

    # Verify pipeline was used
    # We replaced pipeline with a lambda, so we check mock_pipe usage directly
    # or assert mock_pipe.psetex called
    assert mock_pipe.psetex.called
    assert mock_pipe.zadd.called
    mock_pipe.execute.assert_called_once()


@pytest.mark.asyncio
async def test_concurrency_semaphore():
    # Setup
    bus = EventBus()

    # Reduce semaphore to 1 for testing
    bus._concurrency_semaphore = asyncio.Semaphore(1)

    # Track execution
    active_handlers = 0
    max_active = 0

    async def slow_handler(data):
        nonlocal active_handlers, max_active
        active_handlers += 1
        max_active = max(max_active, active_handlers)
        await asyncio.sleep(0.1)
        active_handlers -= 1

    bus.register_handler("test.sync", slow_handler)
    bus.register_handler("test.sync", slow_handler)

    # Execute sync. `_publish_sync` ends in `await asyncio.gather(*tasks)`
    # (src/app/core/events/bus.py:562-563) and this call is awaited, so both
    # handlers have completed by the time control returns here — no sleep and
    # no task juggling is needed to read the final counter.
    await bus._publish_sync("test.sync", {}, bus.get_handlers("test.sync"))

    # The whole point of the test: with the semaphore at 1, `_call_handler`
    # (bus.py:524) must never admit a second handler at a time. Two handlers
    # were registered, so an unbounded dispatch would report max_active == 2.
    assert max_active == 1, (
        f"concurrency bound breached: max_active={max_active}, expected 1 with "
        "EventBus._concurrency_semaphore = Semaphore(1) and two registered handlers"
    )


# =============================================================================
# E2E Tests: Event Pipeline
# =============================================================================


class TestEventPipeline:
    """E2E tests for event pipeline."""

    @pytest.mark.asyncio
    async def test_event_publish_uses_parallel_enqueue(self):
        """Verify that multiple handlers are enqueued in parallel via asyncio.gather."""

        # Setup Event Bus
        bus = EventBus()

        # Create dummy handlers
        async def handler1(data):
            pass

        async def handler2(data):
            pass

        async def handler3(data):
            pass

        event_name = "test.pipeline.event"
        bus.subscribe(event_name)(handler1)
        bus.subscribe(event_name)(handler2)
        bus.subscribe(event_name)(handler3)

        # Mock ARQ Queue
        mock_queue = AsyncMock()

        # Set the queue on the bus
        bus._arq_queue = mock_queue

        # Publish event
        data = {"foo": "bar"}
        await bus.publish(event_name, data)

        # Verifications

        # 1. enqueue_job should be called 3 times (once per handler)
        assert mock_queue.enqueue_job.call_count == 3

        # 2. Verify each call is for "process_event_handler"
        for call in mock_queue.enqueue_job.call_args_list:
            args, kwargs = call
            assert args[0] == "process_event_handler"
            assert args[1] == event_name

        # 3. Verify handler names are in the calls
        handler_names = [call[0][3] for call in mock_queue.enqueue_job.call_args_list]
        assert "handler1" in handler_names
        assert "handler2" in handler_names
        assert "handler3" in handler_names

    @pytest.mark.asyncio
    async def test_event_publish_fallback_on_queue_failure(self, caplog):
        """Verify fallback to sync execution if ARQ enqueue fails."""
        import logging

        caplog.set_level(logging.ERROR)

        bus = EventBus()

        handler_called = False

        async def handler1(data):
            nonlocal handler_called
            handler_called = True

        bus.subscribe("test.fail")(handler1)

        mock_queue = AsyncMock()
        # Make enqueue_job fail
        mock_queue.enqueue_job.side_effect = Exception("ARQ connection failed")

        bus._arq_queue = mock_queue

        # Should not raise, but should log the error and fall back to sync
        await bus.publish("test.fail", {})

        # Handler should have been executed synchronously as fallback
        assert handler_called, "Handler should have been executed synchronously as fallback"


# =============================================================================
# Phase 3 Advanced Features (consolidated from test_p3_adv_features.py)
# =============================================================================


@pytest.mark.asyncio
async def test_batch_enqueue_pipeline():
    """Verify batch enqueue uses single pipeline."""
    from unittest.mock import MagicMock, patch

    bus = EventBus()
    mock_queue = MagicMock()
    mock_pipeline = MagicMock()
    _acm(mock_pipeline)
    mock_pipeline.execute = AsyncMock(return_value=[True, True])
    mock_queue.pipeline.return_value = mock_pipeline
    mock_queue.enqueue_job = AsyncMock(return_value=True)
    bus._arq_queue = mock_queue

    with patch.object(settings.r1_unified, "EVENT_BUS_USE_BATCH_ENQUEUE", True):
        h1 = AsyncMock()
        h2 = AsyncMock()
        bus.subscribe("TestEvent")(h1)
        bus.subscribe("TestEvent")(h2)

        await bus.publish("TestEvent", {"data": 1})

        mock_queue.pipeline.assert_called_once()
        mock_pipeline.execute.assert_called_once()
        assert mock_pipeline.psetex.call_count >= 2


@pytest.mark.asyncio
async def test_event_semaphore_concurrency():
    """Verify max concurrent handlers and semaphore release on exception."""
    from unittest.mock import MagicMock, patch

    with patch.object(settings.events, "EVENT_BUS_CONCURRENCY", 10):
        bus = EventBus()
        assert bus._concurrency_semaphore._value == 10

    bus = EventBus()
    bus._arq_queue = None

    mock_sem = MagicMock()
    mock_enter = AsyncMock()
    mock_exit = AsyncMock()
    mock_sem.__aenter__ = mock_enter
    mock_sem.__aexit__ = mock_exit
    bus._concurrency_semaphore = mock_sem

    handler = AsyncMock(side_effect=ValueError("Boom"))
    bus.subscribe("TestEvent")(handler)

    try:
        await bus.publish("TestEvent", {"data": 1})
        await asyncio.sleep(0.1)
    except ValueError:
        pass

    mock_enter.assert_called()
    mock_exit.assert_called()


@pytest.mark.asyncio
async def test_event_semaphore_no_deadlock():
    """Verify semaphore releases even if handler fails."""
    bus = EventBus()
    bus._concurrency_semaphore = asyncio.Semaphore(1)

    async def failing_handler(event):
        raise ValueError("Fail")

    bus.subscribe("TestEvent")(failing_handler)

    try:
        await bus.publish("TestEvent", {"data": 1})
        await asyncio.sleep(0.1)
    except ValueError:
        pass

    assert not bus._concurrency_semaphore.locked()


if __name__ == "__main__":
    asyncio.run(test_batch_enqueue())
    asyncio.run(test_concurrency_semaphore())
    print("Tests passed!")
