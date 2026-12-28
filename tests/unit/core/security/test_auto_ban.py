"""Unit tests for auto-ban service.

Tests cover:
- Violation tracking and incrementing
- Ban info retrieval
- Ban/unban operations
- Escalation logic
- Threshold checking
- Statistics gathering
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app.core.security.auto_ban import (
    BAN_INDEX_KEY,
    BanInfo,
    ban_ip,
    check_and_auto_ban,
    check_ban_and_rate_limit,
    get_all_banned_ips,
    get_ban_info,
    get_banned_ips_page,
    get_violation_stats,
    increment_violations,
    is_ip_banned,
    reset_violations,
    unban_ip,
)
from tests.conftest import patch_setting


@pytest.fixture(autouse=True)
def _clear_ban_negative_cache():
    """R1-01: the module-level negative cache persists across tests using the
    same sample_ip, so a not-banned lookup in one test would mask a banned
    lookup in the next. Clear it before each test."""
    from src.app.core.security import auto_ban

    auto_ban._ban_negative_cache.clear()
    yield
    auto_ban._ban_negative_cache.clear()


@pytest.fixture
def mock_redis():
    """Create mock Redis client."""
    redis = AsyncMock()

    # Setup pipeline to support async with
    pipeline_mock = AsyncMock()
    pipeline_mock.__aenter__.return_value = pipeline_mock
    # By default, mock execute to return what incr would return
    pipeline_mock.execute.return_value = [1]
    redis.pipeline = MagicMock(return_value=pipeline_mock)
    redis.evalsha = AsyncMock(return_value=[1, 1])
    # increment_violations prefers the atomic EVAL (Lua) path. Force the
    # pipeline fallback branch so pipeline-based assertions are deterministic.
    redis.eval = AsyncMock(side_effect=NotImplementedError("EVAL not supported by test mock"))

    return redis


@pytest.fixture
def sample_ip():
    """Sample IP address for tests."""
    return "192.168.1.100"


class TestIncrementViolations:
    """Test violation counter incrementing."""

    @pytest.mark.asyncio
    async def test_increment_violations_first_time(self, mock_redis, sample_ip):
        """Test incrementing violations for new IP."""
        mock_redis.pipeline.return_value.__aenter__.return_value.execute.return_value = [1]
        mock_redis.expire = __import__('unittest.mock', fromlist=['AsyncMock']).AsyncMock(return_value=True)

        with patch("src.app.core.utils.cache.client", mock_redis):
            count = await increment_violations(sample_ip)

        assert count == 1
        pipe_mock = mock_redis.pipeline.return_value.__aenter__.return_value
        pipe_mock.incr.assert_called_once_with(f"security:violations:{sample_ip}")
        mock_redis.expire.assert_called_once()

    @pytest.mark.asyncio
    async def test_increment_violations_multiple(self, mock_redis, sample_ip):
        """Test incrementing violations multiple times."""
        mock_redis.pipeline.return_value.__aenter__.return_value.execute.return_value = [5]
        mock_redis.expire = __import__('unittest.mock', fromlist=['AsyncMock']).AsyncMock(return_value=True)

        with patch("src.app.core.utils.cache.client", mock_redis):
            count = await increment_violations(sample_ip)

        assert count == 5
        mock_redis.expire.assert_not_called()

    @pytest.mark.asyncio
    async def test_increment_violations_uses_atomic_eval(self, mock_redis, sample_ip):
        """Test that the atomic EVAL (Lua INCR + conditional EXPIRE) path is preferred."""
        mock_redis.eval = AsyncMock(return_value=1)

        with patch("src.app.core.utils.cache.client", mock_redis):
            count = await increment_violations(sample_ip)

        assert count == 1
        args = mock_redis.eval.call_args.args
        assert "INCR" in args[0]
        assert args[1] == 1
        assert args[2] == f"security:violations:{sample_ip}"

    @pytest.mark.asyncio
    async def test_increment_violations_redis_unavailable(self, sample_ip):
        """Test handling when Redis is unavailable."""
        with patch("src.app.core.utils.cache.client", None):
            count = await increment_violations(sample_ip)

        assert count == 0

    @pytest.mark.asyncio
    async def test_increment_violations_redis_error(self, mock_redis, sample_ip):
        """Test handling Redis errors gracefully."""
        mock_redis.pipeline.return_value.__aenter__.return_value.execute.side_effect = Exception("Redis error")

        with patch("src.app.core.utils.cache.client", mock_redis):
            count = await increment_violations(sample_ip)

        assert count == 0


class TestResetViolations:
    """Test violation counter reset."""

    @pytest.mark.asyncio
    async def test_reset_violations_success(self, mock_redis, sample_ip):
        """Test successful violation reset."""
        mock_redis.delete.return_value = 1

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await reset_violations(sample_ip)

        assert result is True
        mock_redis.delete.assert_called_once_with(f"security:violations:{sample_ip}")

    @pytest.mark.asyncio
    async def test_reset_violations_redis_unavailable(self, sample_ip):
        """Test reset when Redis unavailable."""
        with patch("src.app.core.utils.cache.client", None):
            result = await reset_violations(sample_ip)

        assert result is False


class TestGetBanInfo:
    """Test ban information retrieval."""

    @pytest.mark.asyncio
    async def test_get_ban_info_not_banned(self, mock_redis, sample_ip):
        """Test getting info for non-banned IP."""
        mock_redis.get.return_value = None

        with patch("src.app.core.utils.cache.client", mock_redis):
            info = await get_ban_info(sample_ip)

        assert info.is_banned is False
        assert info.ban_count == 0

    @pytest.mark.asyncio
    async def test_get_ban_info_banned(self, mock_redis, sample_ip):
        """Test getting info for banned IP."""
        mock_redis.get.side_effect = [
            b"Rate limit exceeded",  # ban data
            None,  # ban count
        ]
        mock_redis.ttl.return_value = 3600  # 1 hour remaining

        with patch("src.app.core.utils.cache.client", mock_redis):
            info = await get_ban_info(sample_ip)

        assert info.is_banned is True
        assert info.reason == "Rate limit exceeded"
        assert info.expires_at is not None
        assert info.ban_count == 1

    @pytest.mark.asyncio
    async def test_get_ban_info_with_historical_count(self, mock_redis, sample_ip):
        """Test getting ban info with historical ban count."""
        mock_redis.get.side_effect = [
            b"Rate limit exceeded",
            b"3",  # Has been banned 3 times before
        ]
        mock_redis.ttl.return_value = 3600

        with patch("src.app.core.utils.cache.client", mock_redis):
            info = await get_ban_info(sample_ip)

        assert info.is_banned is True
        assert info.ban_count == 3

    @pytest.mark.asyncio
    async def test_get_ban_info_redis_unavailable(self, sample_ip):
        """Test ban info when Redis unavailable."""
        with patch("src.app.core.utils.cache.client", None):
            info = await get_ban_info(sample_ip)

        assert info.is_banned is False
        assert info.ban_count == 0


class TestBanIP:
    """Test IP banning functionality."""

    @pytest.mark.asyncio
    async def test_ban_ip_success(self, mock_redis, sample_ip):
        """Test successful IP ban."""
        # get is called twice in get_ban_info: once for ban_key, once for count_key
        mock_redis.get.side_effect = [None, None]  # Not banned, no historical count

        with (
            patch("src.app.core.utils.cache.client", mock_redis),
            patch_setting("AUTO_BAN_ENABLED", True, "AUTO_BAN_DURATION", 3600, "AUTO_BAN_ESCALATION", False),
            patch("src.app.core.security.auto_ban.log_security_event"),
        ):
            result = await ban_ip(sample_ip)
        assert result is True
        mock_redis.evalsha.assert_called_once()
    @pytest.mark.asyncio
    async def test_ban_ip_disabled(self, mock_redis, sample_ip):
        """Test ban when auto-ban is disabled."""
        with (
            patch("src.app.core.utils.cache.client", mock_redis),
            patch_setting("AUTO_BAN_ENABLED", False),
        ):
            result = await ban_ip(sample_ip)

        assert result is False

    @pytest.mark.asyncio
    async def test_ban_ip_redis_unavailable(self, sample_ip):
        """Test ban when Redis unavailable."""
        with (
            patch("src.app.core.utils.cache.client", None),
            patch_setting("AUTO_BAN_ENABLED", True),
        ):
            result = await ban_ip(sample_ip)

        assert result is False

    @pytest.mark.asyncio
    async def test_ban_ip_with_escalation(self, mock_redis, sample_ip):
        """Test ban duration escalation for repeat offenders."""
        # get is called twice in get_ban_info:
        # 1. ban_key -> None (not currently banned)
        # 2. count_key -> b"2" (2 previous bans)
        mock_redis.get.side_effect = [None, b"2"]

        with (
            patch("src.app.core.utils.cache.client", mock_redis),
            patch_setting("AUTO_BAN_ENABLED", True),
            patch_setting("AUTO_BAN_DURATION", 3600),
            patch_setting("AUTO_BAN_ESCALATION", True),
        ):
            result = await ban_ip(sample_ip)

        assert result is True
        # KEYS[1..4] occupy indices 2..5 (ban_key, count_key, violations_key, ban_index)
        # ARGV[1..4] occupy indices 6..9 (reason, duration, count_ttl, client_ip)
        assert mock_redis.evalsha.call_args[0][5] == BAN_INDEX_KEY
        assert mock_redis.evalsha.call_args[0][7] == "14400"
        assert mock_redis.evalsha.call_args[0][9] == sample_ip
    @pytest.mark.asyncio
    async def test_ban_ip_custom_duration(self, mock_redis, sample_ip):
        """Test ban with custom duration."""
        mock_redis.get.side_effect = [None, None]  # Not banned, no historical count

        with (
            patch("src.app.core.utils.cache.client", mock_redis),
            patch_setting("AUTO_BAN_ENABLED", True),
            patch_setting("AUTO_BAN_ESCALATION", False),
        ):
            result = await ban_ip(sample_ip, duration=7200, reason="Custom reason")
        assert result is True
        assert mock_redis.evalsha.call_args[0][7] == "7200"
        assert mock_redis.evalsha.call_args[0][6] == "Custom reason"
    @pytest.mark.asyncio
    async def test_ban_ip_escalation_disabled(self, mock_redis, sample_ip):
        """Test that escalation respects settings."""
        mock_redis.get.side_effect = [None, b"5"]  # Not banned, 5 previous bans

        with (
            patch("src.app.core.utils.cache.client", mock_redis),
            patch_setting("AUTO_BAN_ENABLED", True),
            patch_setting("AUTO_BAN_DURATION", 3600),
            patch_setting("AUTO_BAN_ESCALATION", False),
        ):
            result = await ban_ip(sample_ip)

        assert result is True
        # Duration should remain 3600 (no escalation)
        assert mock_redis.evalsha.call_args[0][7] == "3600"

class TestUnbanIP:
    """Test IP unbanning functionality."""

    @pytest.mark.asyncio
    async def test_unban_ip_success(self, mock_redis, sample_ip):
        """Test successful unban."""
        mock_redis.delete.return_value = 1

        with (
            patch("src.app.core.utils.cache.client", mock_redis),
            patch("src.app.core.security.auto_ban.log_security_event"),
        ):
            result = await unban_ip(sample_ip)

        assert result is True
        mock_redis.delete.assert_called_once_with(f"security:ban:{sample_ip}")

    @pytest.mark.asyncio
    async def test_unban_ip_not_banned(self, mock_redis, sample_ip):
        """Test unban when IP wasn't banned."""
        mock_redis.delete.return_value = 0

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await unban_ip(sample_ip)

        assert result is True

    @pytest.mark.asyncio
    async def test_unban_ip_redis_unavailable(self, sample_ip):
        """Test unban when Redis unavailable."""
        with patch("src.app.core.utils.cache.client", None):
            result = await unban_ip(sample_ip)

        assert result is False


class TestIsIPBanned:
    """Test IP banned status check."""

    @pytest.mark.asyncio
    async def test_is_ip_banned_true(self, mock_redis, sample_ip):
        """Test checking banned IP."""
        # get called for ban_key, then count_key
        mock_redis.get.side_effect = [b"Banned", b"1"]
        mock_redis.ttl.return_value = 1800

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await is_ip_banned(sample_ip)

        assert result is True

    @pytest.mark.asyncio
    async def test_is_ip_banned_false(self, mock_redis, sample_ip):
        """Test checking non-banned IP."""
        mock_redis.get.return_value = None  # Not banned

        with patch("src.app.core.utils.cache.client", mock_redis):
            result = await is_ip_banned(sample_ip)

        assert result is False


class TestCheckAndAutoBan:
    """Test automatic ban checking."""

    @pytest.mark.asyncio
    async def test_check_and_auto_ban_threshold_not_met(self, mock_redis, sample_ip):
        """Test no ban when threshold not met."""
        mock_pipeline = mock_redis.pipeline.return_value.__aenter__.return_value
        mock_pipeline.execute.return_value = [3]  # Below threshold of 5

        with (
            patch("src.app.core.utils.cache.client", mock_redis),
            patch_setting("AUTO_BAN_ENABLED", True),
            patch_setting("AUTO_BAN_THRESHOLD", 5),
        ):
            banned, count = await check_and_auto_ban(sample_ip)

        assert banned is False
        assert count == 3

    @pytest.mark.asyncio
    async def test_check_and_auto_ban_threshold_exceeded(self, mock_redis, sample_ip):
        """Test ban when threshold exceeded."""
        mock_redis.pipeline.return_value.__aenter__.return_value.execute.return_value = [5]  # At threshold
        mock_redis.get.return_value = None

        with (
            patch("src.app.core.utils.cache.client", mock_redis),
            patch_setting("AUTO_BAN_ENABLED", True),
            patch_setting("AUTO_BAN_THRESHOLD", 5),
            patch_setting("AUTO_BAN_DURATION", 3600),
        ):
            banned, count = await check_and_auto_ban(sample_ip)

        assert banned is True
        assert count == 5

    @pytest.mark.asyncio
    async def test_check_and_auto_ban_disabled(self, sample_ip):
        """Test no action when auto-ban disabled."""
        with patch_setting("AUTO_BAN_ENABLED", False):
            banned, count = await check_and_auto_ban(sample_ip)

        assert banned is False
        assert count == 0


class TestGetAllBannedIPs:
    """Test retrieving all banned IPs."""

    @pytest.mark.asyncio
    async def test_get_all_banned_ips(self, mock_redis):
        """Test getting list of banned IPs."""

        mock_redis.scan.side_effect = [
            (0, [b"security:ban:192.168.1.1", b"security:ban:192.168.1.2"]),
        ]

        # We queue calls for get(ban), ttl(ban), get(count) for each IP
        mock_redis.get.side_effect = [
            b"Rate limit exceeded",  # ban data for IP 1
            b"1",  # count for IP 1
            b"Too many requests",  # ban data for IP 2
            b"2",  # count for IP 2
        ]

        mock_redis.ttl.return_value = 1800

        with patch("src.app.core.utils.cache.client", mock_redis):
            banned = await get_all_banned_ips()

        assert len(banned) == 2
        assert banned[0]["ip"] == "192.168.1.1"
        assert banned[1]["ip"] == "192.168.1.2"

    @pytest.mark.asyncio
    async def test_get_all_banned_ips_empty(self, mock_redis):
        """Test getting banned IPs when none exist."""
        mock_redis.scan.return_value = (0, [])

        with patch("src.app.core.utils.cache.client", mock_redis):
            banned = await get_all_banned_ips()

        assert banned == []

    @pytest.mark.asyncio
    async def test_get_all_banned_ips_deduplicates_scan_pages(self, mock_redis):
        """SCAN can return the same key on more than one page."""
        mock_redis.scan.side_effect = [
            (1, [b"security:ban:192.168.1.1"]),
            (0, [b"security:ban:192.168.1.1", b"security:ban:192.168.1.1", b"security:ban:192.168.1.2"]),
        ]
        mock_redis.get.side_effect = [
            b"Rate limit exceeded",
            b"1",
            b"Too many requests",
            b"2",
        ]
        mock_redis.ttl.return_value = 1800

        with patch("src.app.core.utils.cache.client", mock_redis):
            banned = await get_all_banned_ips()

        assert [entry["ip"] for entry in banned] == ["192.168.1.1", "192.168.1.2"]
        assert len(banned) == 2

    @pytest.mark.asyncio
    async def test_get_all_banned_ips_redis_unavailable(self):
        """Test when Redis unavailable."""
        with patch("src.app.core.utils.cache.client", None):
            banned = await get_all_banned_ips()

        assert banned == []


class TestGetBannedIPsPage:
    """Test ZSET-indexed bounded pagination for banned IPs."""

    @pytest.mark.asyncio
    async def test_zset_page_prunes_expired_and_returns_total(self, mock_redis):
        mock_redis.time = AsyncMock(return_value=(1_700_000_000, 0))
        mock_redis.zremrangebyscore = AsyncMock(return_value=3)
        mock_redis.zcard = AsyncMock(return_value=2)
        mock_redis.zrevrange = AsyncMock(return_value=[b"10.0.0.2", b"10.0.0.1"])
        mock_redis.get.side_effect = [b"Escalated", b"2", b"Flood", b"1"]
        mock_redis.ttl.return_value = 900

        with patch("src.app.core.utils.cache.client", mock_redis):
            entries, total = await get_banned_ips_page(limit=2, offset=0)

        mock_redis.zremrangebyscore.assert_awaited_once_with(BAN_INDEX_KEY, "-inf", 1_700_000_000)
        mock_redis.zrevrange.assert_awaited_once_with(BAN_INDEX_KEY, 0, 1)
        assert total == 2
        assert [e["ip"] for e in entries] == ["10.0.0.2", "10.0.0.1"]
        assert not BAN_INDEX_KEY.startswith("security:ban:")

    @pytest.mark.asyncio
    async def test_rejects_offset_above_max(self):
        from src.app.core.pagination import MAX_OFFSET
        from src.app.shared.exceptions import UnprocessableRequestError

        with pytest.raises(UnprocessableRequestError):
            await get_banned_ips_page(limit=10, offset=MAX_OFFSET + 1)

    @pytest.mark.asyncio
    async def test_empty_zset_falls_back_to_bounded_scan(self, mock_redis):
        mock_redis.time = AsyncMock(return_value=(1_700_000_000, 0))
        mock_redis.zremrangebyscore = AsyncMock(return_value=0)
        mock_redis.zcard = AsyncMock(return_value=0)
        mock_redis.scan.return_value = (0, [b"security:ban:192.168.1.9", b"security:ban_count:192.168.1.9"])
        mock_redis.get.side_effect = [b"Legacy ban", b"1"]
        mock_redis.ttl.return_value = 300

        with patch("src.app.core.utils.cache.client", mock_redis):
            entries, total = await get_banned_ips_page(limit=10, offset=0)

        assert total == 1
        assert len(entries) == 1
        assert entries[0]["ip"] == "192.168.1.9"

    @pytest.mark.asyncio
    async def test_non_numeric_ttl_does_not_discard_page(self, mock_redis):
        mock_redis.time = AsyncMock(return_value=(1_700_000_000, 0))
        mock_redis.zremrangebyscore = AsyncMock(return_value=0)
        mock_redis.zcard = AsyncMock(return_value=2)
        mock_redis.zrevrange = AsyncMock(return_value=[b"10.0.0.2", b"10.0.0.1"])
        mock_redis.get.side_effect = [b"Escalated", b"2", b"Flood", b"1"]
        mock_redis.ttl.side_effect = [None, "not-a-number"]

        with patch("src.app.core.utils.cache.client", mock_redis):
            entries, total = await get_banned_ips_page(limit=10, offset=0)

        assert total == 2
        assert len(entries) == 2
        assert all(entry["ttl_seconds"] == 0 for entry in entries)

    @pytest.mark.asyncio
    async def test_backfill_ban_index_indexes_legacy_bans_with_nx(self, mock_redis):
        from src.app.core.security.auto_ban import backfill_ban_index

        mock_redis.time = AsyncMock(return_value=(1_700_000_000, 0))
        mock_redis.scan = AsyncMock(
            return_value=(
                0,
                [
                    b"security:ban:10.0.0.9",
                    b"security:ban_count:10.0.0.9",
                    b"security:ban:10.0.0.8",
                ],
            )
        )
        mock_redis.ttl.side_effect = [600, -2]
        mock_redis.zadd = AsyncMock(return_value=1)

        indexed = await backfill_ban_index(mock_redis)

        assert indexed == 1
        mock_redis.zadd.assert_awaited_once_with(
            BAN_INDEX_KEY,
            {"10.0.0.9": 1_700_000_600},
            nx=True,
        )

    @pytest.mark.asyncio
    async def test_backfill_ban_index_releases_lock_via_ownership_token_never_blind_del(self, mock_redis):
        """F-19 regression: leader lock is released via lock_release_if_owned Lua with the acquired token."""
        from src.app.core.security.auto_ban import BAN_INDEX_BACKFILL_LOCK_KEY, backfill_ban_index

        mock_redis.get = AsyncMock(return_value=None)
        mock_redis.set = AsyncMock(return_value=True)
        mock_redis.scan = AsyncMock(return_value=(0, []))
        mock_redis.delete = AsyncMock(return_value=1)
        mock_redis.evalsha = AsyncMock(return_value=1)

        await backfill_ban_index(mock_redis)

        acquired_token = mock_redis.set.await_args_list[0].args[1]
        mock_redis.delete.assert_not_awaited()
        mock_redis.evalsha.assert_awaited_once()
        assert mock_redis.evalsha.await_args.args[2] == BAN_INDEX_BACKFILL_LOCK_KEY
        assert mock_redis.evalsha.await_args.args[3] == acquired_token

    @pytest.mark.asyncio
    async def test_zset_page_refills_after_pruning_stale_entries(self, mock_redis):
        """F-20 regression: stale ZSET members are pruned and the page refills up to limit."""
        mock_redis.time = AsyncMock(return_value=(1_700_000_000, 0))
        mock_redis.zremrangebyscore = AsyncMock(return_value=0)
        mock_redis.zcard = AsyncMock(return_value=3)
        mock_redis.zrevrange = AsyncMock(
            side_effect=[
                [b"10.0.0.1", b"10.0.0.2"],  # 10.0.0.1 is stale
                [b"10.0.0.3"],  # refill slot after pruning 10.0.0.1
            ]
        )
        mock_redis.get.side_effect = [
            None,  # 10.0.0.1 ban_key (stale)
            None,  # 10.0.0.1 count_key
            b"Live 2",  # 10.0.0.2 ban_key
            b"2",  # 10.0.0.2 count_key
            b"Live 3",  # 10.0.0.3 ban_key
            b"1",  # 10.0.0.3 count_key
        ]
        mock_redis.ttl.return_value = 600
        mock_redis.zrem = AsyncMock(return_value=1)

        with patch("src.app.core.utils.cache.client", mock_redis):
            entries, total = await get_banned_ips_page(limit=2, offset=0)

        assert total == 2
        assert [e["ip"] for e in entries] == ["10.0.0.2", "10.0.0.3"]
        mock_redis.zrem.assert_awaited_once_with(BAN_INDEX_KEY, "10.0.0.1")
        assert mock_redis.zrevrange.await_count == 2

    @pytest.mark.asyncio
    async def test_fallback_scan_subtracts_stale_entries_from_total(self, mock_redis):
        """F-20 regression: rollout SCAN fallback excludes expired keys from total count."""
        mock_redis.time = AsyncMock(return_value=(1_700_000_000, 0))
        mock_redis.zremrangebyscore = AsyncMock(return_value=0)
        mock_redis.zcard = AsyncMock(return_value=0)
        mock_redis.scan.return_value = (
            0,
            [b"security:ban:192.168.1.1", b"security:ban:192.168.1.2"],
        )
        # 192.168.1.1 expired before GET; 192.168.1.2 is live.
        mock_redis.get.side_effect = [None, None, b"Active ban", b"1"]
        mock_redis.ttl.return_value = 300

        with patch("src.app.core.utils.cache.client", mock_redis):
            entries, total = await get_banned_ips_page(limit=10, offset=0)

        assert total == 1
        assert [e["ip"] for e in entries] == ["192.168.1.2"]


class TestGetViolationStats:
    """Test violation statistics."""

    @pytest.mark.asyncio
    async def test_get_violation_stats_specific_ip(self, mock_redis, sample_ip):
        """Test getting stats for specific IP."""
        mock_redis.get.return_value = b"10"

        with patch("src.app.core.utils.cache.client", mock_redis):
            stats = await get_violation_stats(sample_ip)

        assert stats["ip"] == sample_ip
        assert stats["violations"] == 10

    @pytest.mark.asyncio
    async def test_get_violation_stats_all(self, mock_redis):
        """Test getting stats for all IPs."""
        mock_redis.scan.side_effect = [
            (0, [b"security:violations:1.1.1.1", b"security:violations:2.2.2.2"]),
        ]
        # F-12: the page is read with ONE mget, not one GET per key.
        mock_redis.mget = AsyncMock(return_value=[b"5", b"3"])

        with patch("src.app.core.utils.cache.client", mock_redis):
            stats = await get_violation_stats()

        assert stats["total_ips"] == 2
        assert stats["total_violations"] == 8

    @pytest.mark.asyncio
    async def test_get_violation_stats_normalizes_and_deduplicates_keys(self, mock_redis):
        """Bytes and str forms of the same key count once."""
        mock_redis.scan.side_effect = [
            (1, [b"security:violations:1.1.1.1"]),
            (0, ["security:violations:1.1.1.1", b"security:violations:2.2.2.2"]),
        ]
        mock_redis.mget = AsyncMock(side_effect=[[b"5"], [b"3"]])

        with patch("src.app.core.utils.cache.client", mock_redis):
            stats = await get_violation_stats()

        assert stats["total_ips"] == 2
        assert stats["total_violations"] == 8
        assert mock_redis.mget.await_count == 2

    @pytest.mark.asyncio
    async def test_get_violation_stats_redis_unavailable(self):
        """Test stats when Redis unavailable."""
        with patch("src.app.core.utils.cache.client", None):
            stats = await get_violation_stats()

        assert stats == {"total_ips": 0, "total_violations": 0}


class TestBanInfoDataclass:
    """Test BanInfo dataclass."""

    def test_ban_info_defaults(self):
        """Test BanInfo default values."""
        info = BanInfo(is_banned=False)

        assert info.is_banned is False
        assert info.reason is None
        assert info.expires_at is None
        assert info.ban_count == 0

    def test_ban_info_full(self):
        """Test BanInfo with all values."""
        info = BanInfo(is_banned=True, reason="Test ban", expires_at=1234567890.0, ban_count=3)

        assert info.is_banned is True
        assert info.reason == "Test ban"
        assert info.expires_at == 1234567890.0
        assert info.ban_count == 3


class TestIntegrationScenarios:
    """Test complete ban/unban workflows."""

    @pytest.mark.asyncio
    async def test_full_ban_workflow(self, mock_redis, sample_ip):
        """Test complete ban workflow from violation to ban."""
        with (
            patch("src.app.core.utils.cache.client", mock_redis),
            patch_setting(
                "AUTO_BAN_ENABLED",
                True,
                "AUTO_BAN_THRESHOLD",
                3,
                "AUTO_BAN_DURATION",
                3600,
                "AUTO_BAN_ESCALATION",
                False,
            ),
        ):
            # Violation 1 - no ban
            mock_redis.pipeline.return_value.__aenter__.return_value.execute.return_value = [1]
            banned, count = await check_and_auto_ban(sample_ip)
            assert banned is False
            assert count == 1

            # Violation 2 - no ban
            mock_redis.pipeline.return_value.__aenter__.return_value.execute.return_value = [2]
            banned, count = await check_and_auto_ban(sample_ip)
            assert banned is False
            assert count == 2

            # Violation 3 - triggers ban (execute returns [3, True])
            mock_redis.pipeline.return_value.__aenter__.return_value.execute.return_value = [3]
            # When ban_ip is called, it increments historical count
            mock_redis.incr = AsyncMock(return_value=1)  # [ban_count]
            mock_redis.get.side_effect = [None, None]  # Not banned, no count
            mock_redis.setex = AsyncMock(return_value=True)
            banned, count = await check_and_auto_ban(sample_ip)
            assert banned is True
            assert count == 3

    @pytest.mark.asyncio
    async def test_escalating_bans(self, mock_redis, sample_ip):
        """Test that repeated bans escalate duration."""
        with (
            patch("src.app.core.utils.cache.client", mock_redis),
            patch_setting("AUTO_BAN_ENABLED", True),
            patch_setting("AUTO_BAN_DURATION", 3600),
            patch_setting("AUTO_BAN_ESCALATION", True),
        ):
            # First ban - no escalation (ban_count = 0)
            mock_redis.get.side_effect = [None, None]  # Not banned, no count
            mock_redis.set = AsyncMock(return_value=True)
            mock_redis.incr = AsyncMock(return_value=1)  # ban_count
            await ban_ip(sample_ip)
            # args passed to evalsha: sha, numkeys, key1..key4, reason, duration, count_ttl, client_ip
            assert mock_redis.evalsha.call_args[0][7] == "3600"

            # Second ban - 2x escalation (7200 seconds) - ban_count = 1
            mock_redis.get.side_effect = [None, b"1"]  # Not banned, count = 1
            mock_redis.evalsha = AsyncMock(return_value=[1, 2])
            await ban_ip(sample_ip)
            assert mock_redis.evalsha.call_args[0][7] == "7200"

            # Third ban - 4x escalation (14400 seconds) - ban_count = 2
            mock_redis.get.side_effect = [None, b"2"]  # Not banned, count = 2
            mock_redis.evalsha = AsyncMock(return_value=[1, 3])
            await ban_ip(sample_ip)
            assert mock_redis.evalsha.call_args[0][7] == "14400"


class TestCheckBanAndRateLimit:
    """P1-1 regression: limit <= 0 must block, not allow-unlimited.

    The combined ban+GCRA Lua script has no limit<=0 guard — with
    emission_interval_ms=0 its TAT math allows every request (fail-open).
    The Python-side guard mirrors the standalone limiter's explicit block
    (gcra_rate_limit.py:124-130): a tier policy with limit=0 means
    "block this path for this tier", not "unlimited access".
    """

    @pytest.mark.asyncio
    @patch("src.app.core.security.auto_ban.get_ban_info", new_callable=AsyncMock)
    @patch("src.app.core.security.auto_ban.get_redis")
    async def test_limit_zero_blocks(self, mock_get_redis, mock_get_ban_info, mock_redis, sample_ip):
        """limit=0 must return is_limited=True without invoking the Lua script."""
        mock_get_redis.return_value = mock_redis
        mock_get_ban_info.return_value = BanInfo(is_banned=False)

        ban_info, (is_limited, remaining, retry_after, _degraded), _aggregate = await check_ban_and_rate_limit(
            sample_ip, "rate_limit:test:path", 0, 60
        )

        assert ban_info.is_banned is False
        assert is_limited is True
        assert remaining == 0
        assert retry_after == 60
        mock_get_ban_info.assert_awaited_once_with(sample_ip)
        # The guard must fire before the combined Lua script — no EVALSHA call.
        mock_redis.evalsha.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("src.app.core.security.auto_ban.get_ban_info", new_callable=AsyncMock)
    @patch("src.app.core.security.auto_ban.get_redis")
    async def test_negative_limit_blocks(self, mock_get_redis, mock_get_ban_info, mock_redis, sample_ip):
        """limit=-1 (misconfigured policy) must also block, not allow-unlimited."""
        mock_get_redis.return_value = mock_redis
        mock_get_ban_info.return_value = BanInfo(is_banned=False)

        ban_info, (is_limited, remaining, retry_after, _degraded), _aggregate = await check_ban_and_rate_limit(
            sample_ip, "rate_limit:test:path", -1, 120
        )

        assert ban_info.is_banned is False
        assert is_limited is True
        assert remaining == 0
        assert retry_after == 120
        mock_redis.evalsha.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("src.app.core.security.auto_ban.get_ban_info", new_callable=AsyncMock)
    @patch("src.app.core.security.auto_ban.get_redis")
    async def test_limit_zero_banned_ip_still_reports_ban(
        self, mock_get_redis, mock_get_ban_info, mock_redis, sample_ip
    ):
        """limit=0 with a banned IP must surface the ban info from get_ban_info."""
        mock_get_redis.return_value = mock_redis
        mock_get_ban_info.return_value = BanInfo(is_banned=True, reason="banned for test")

        ban_info, (is_limited, remaining, retry_after, _degraded), _aggregate = await check_ban_and_rate_limit(
            sample_ip, "rate_limit:test:path", 0, 60
        )

        assert ban_info.is_banned is True
        assert ban_info.reason == "banned for test"
        assert is_limited is True
        assert remaining == 0
        assert retry_after == 60


class TestP24NoClientPolicy:
    """P2-4: no-Redis path of check_ban_and_rate_limit honors RATE_LIMIT_FAIL_OPEN."""

    @pytest.mark.asyncio
    @patch("src.app.core.security.auto_ban.get_redis", return_value=None)
    async def test_no_client_fails_closed_by_default(self, _mock_get_redis, sample_ip):
        from src.app.core.config import settings as real_settings

        assert real_settings.rate_limit.RATE_LIMIT_FAIL_OPEN is False
        ban_info, (is_limited, _remaining, _retry_after, _degraded), _aggregate = await check_ban_and_rate_limit(
            sample_ip, "rate_limit:p24", 10, 60
        )
        assert ban_info.is_banned is False
        assert is_limited is True

    @pytest.mark.asyncio
    @patch("src.app.core.security.auto_ban.get_redis", return_value=None)
    async def test_no_client_fail_open_override(self, _mock_get_redis, sample_ip):
        from src.app.core.config import settings as real_settings

        with patch.object(real_settings.rate_limit, "RATE_LIMIT_FAIL_OPEN", True):
            ban_info, (is_limited, _remaining, _retry_after, _degraded), _aggregate = await check_ban_and_rate_limit(
                sample_ip, "rate_limit:p24", 10, 60
            )
        assert ban_info.is_banned is False
        assert is_limited is False
