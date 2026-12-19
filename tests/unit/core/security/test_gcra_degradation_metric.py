"""GCRA degradation must be countable, not just logged.

When the GCRA limiter raises, the check silently degrades to the
fixed-window engine. The log line existed and the verdict carried a
``degraded`` flag, but nothing counted it — so operators had no signal
while every auth/MFA budget quietly changed algorithm during a GCRA
outage.

The fixed-window path already calls ``record_fail_open`` on its own
failure (``core/utils/rate_limit.py:75,79``); this closes the gap on the
GCRA side.
"""

from unittest.mock import AsyncMock, patch

import pytest

from src.app.core.security import rate_policy


class TestGcraDegradationIsCounted:
    @pytest.mark.asyncio
    async def test_gcra_error_emits_a_fail_open_counter(self) -> None:
        """P3.1.2: GCRA failure is counted and degrades via fail-open/fail-closed policy (no fixed-window)."""
        gcra = AsyncMock()
        gcra.check_rate_limit = AsyncMock(side_effect=RuntimeError("gcra down"))

        with (
            patch("src.app.core.utils.gcra_rate_limit.get_gcra_rate_limiter", return_value=gcra),
            patch("src.app.core.monitoring.r1_unified_metrics.record_fail_open") as mock_record,
        ):
            is_limited, remaining, retry_after, degraded = await rate_policy.consume(
                "rate_limit:user:42:budget:auth", 5, 60
            )

        assert degraded is True
        mock_record.assert_called_once_with("rate_limit:gcra_degraded")

    @pytest.mark.asyncio
    async def test_degraded_flag_is_still_returned(self) -> None:
        gcra = AsyncMock()
        gcra.check_rate_limit = AsyncMock(side_effect=RuntimeError("gcra down"))

        with (
            patch("src.app.core.utils.gcra_rate_limit.get_gcra_rate_limiter", return_value=gcra),
            patch("src.app.core.monitoring.r1_unified_metrics.record_fail_open"),
        ):
            _, _, _, degraded = await rate_policy.consume("k", 5, 60)

        assert degraded is True, "the response must still be able to see the degradation"

    @pytest.mark.asyncio
    async def test_healthy_gcra_does_not_count_a_degradation(self) -> None:
        """The counter must mean something: zero on the happy path."""
        result = AsyncMock()
        result.is_limited = False
        result.remaining = 4
        result.retry_after = 0
        gcra = AsyncMock()
        gcra.check_rate_limit = AsyncMock(return_value=result)

        with (
            patch("src.app.core.utils.gcra_rate_limit.get_gcra_rate_limiter", return_value=gcra),
            patch("src.app.core.monitoring.r1_unified_metrics.record_fail_open") as mock_record,
        ):
            _, _, _, degraded = await rate_policy.consume("k", 5, 60)

        assert degraded is False
        mock_record.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_uninitialised_gcra_limiter_is_a_degradation(self) -> None:
        """GCRA uninitialised IS a degradation and respects fail_closed."""
        with (
            patch("src.app.core.utils.gcra_rate_limit.get_gcra_rate_limiter", return_value=None),
            patch("src.app.core.monitoring.r1_unified_metrics.record_fail_open") as mock_record,
        ):
            is_limited, remaining, _, degraded = await rate_policy.consume("k", 5, 60, fail_closed=True)

        assert degraded is True
        assert is_limited is True
        assert remaining == 0
        mock_record.assert_called_once_with("rate_limit:gcra_uninitialized")
