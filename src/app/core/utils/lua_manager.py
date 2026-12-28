"""
Lua Script Manager for R1-UNIFIED Optimizations.

Provides centralized management of Redis Lua scripts with:
- Script registration with SHA1 tracking
- Preloading on startup (SCRIPT LOAD)
- Automatic EVALSHA with NOSCRIPT fallback
- Error handling and logging

Usage:
    lua_manager = get_lua_manager()
    await lua_manager.preload_scripts(redis_client)
    result = await lua_manager.execute(
        redis_client,
        "idempotency_check",
        keys=["key1"],
        args=["arg1", "arg2"]
    )
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from redis.exceptions import NoScriptError, RedisError

from src.app.core.logger import get_logger
from src.app.core.utils.retry import LuaScriptError

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = get_logger(__name__)


class ScriptNotFoundError(LuaScriptError):
    """Script not registered in manager."""

    pass


@dataclass
class LuaScript:
    """Registered Lua script with metadata."""

    name: str
    source: str
    sha1: str = field(default="", init=False)
    loaded: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        """Calculate SHA1 hash of script source."""
        self.sha1 = hashlib.sha1(self.source.encode(), usedforsecurity=False).hexdigest()


# GCRA theoretical-arrival-time core. Redis Lua scripts are self-contained --
# there is no include/require in the Redis sandbox, so the shared arithmetic is
# composed Python-side into each composite script rather than copy-pasted into
# three of them. Edit the arithmetic once, all three stay in step.
_GCRA_TAT_FRAGMENT = """
            local tat_ms = tonumber(redis.call('GET', __GCRA_KEY__)) or now_ms
            local new_tat_ms = math.max(now_ms, tat_ms) + emission_interval_ms
            local allow_at_ms = new_tat_ms - burst_tolerance_ms

            if allow_at_ms > now_ms then
                local retry_after_ms = allow_at_ms - now_ms
                return __LIMITED__
            else
                redis.call('SET', __GCRA_KEY__, new_tat_ms)
                redis.call('PEXPIRE', __GCRA_KEY__, math.ceil(period_ms + emission_interval_ms))
                local remaining = 0
                if emission_interval_ms > 0 then
                    remaining = math.floor((now_ms + burst_tolerance_ms - new_tat_ms) / emission_interval_ms)
                end
                remaining = math.max(0, math.min(remaining, limit - 1))
                return __ALLOWED__
            end
"""


def _gcra_tat(*, key: str, limited: str, allowed: str) -> str:
    """Compose the shared GCRA core for one script's return shape."""
    return (
        _GCRA_TAT_FRAGMENT
        .replace("__GCRA_KEY__", key)
        .replace("__LIMITED__", limited)
        .replace("__ALLOWED__", allowed)
    )


# F-11: Use Redis as the GCRA clock source.
#
# Stamping `now_ms` in Python introduces staleness and divergence:
# - Staleness: the stamp is taken before the awaited call, so by script
#   execution it is already one round-trip behind (negligible on LAN,
#   significant across regions).
# - Divergence: workers use local clocks, so drift causes inconsistent
#   verdicts and unequal budgets.
#
# Redis holds the authoritative clock and serializes all rate-limit
# decisions. Reading TIME inside the script gives every caller one
# timeline and removes the timestamp argument from the wire.
#
# GCRA is translation-invariant in time: the verdict depends only on
# emission interval and burst tolerance. Only within one tick of a
# boundary does behavior differ, and that behavior is already
# nondeterministic (it depends on the handling worker and call latency).
# No test asserts a verdict at an exact GCRA boundary; the suites mock
# `evalsha` or emulate a counter.
_REDIS_NOW_MS = """
            local __now = redis.call('TIME')
            local now_ms = tonumber(__now[1]) * 1000 + math.floor(tonumber(__now[2]) / 1000)
"""


# F-10: the same arithmetic again, for a bucket whose verdict must be RECORDED
# rather than RETURNED, so one script can decide on two buckets. Identical
# arithmetic to _GCRA_TAT_FRAGMENT -- it exists so the second bucket cannot
# drift from the first -- but the two bodies assign to caller-named variables
# instead of returning.
_GCRA_TAT_BRANCH_FRAGMENT = """
            local tat_ms = tonumber(redis.call('GET', __GCRA_KEY__)) or now_ms
            local new_tat_ms = math.max(now_ms, tat_ms) + emission_interval_ms
            local allow_at_ms = new_tat_ms - burst_tolerance_ms

            if allow_at_ms > now_ms then
                local retry_after_ms = allow_at_ms - now_ms
                __LIMITED_BODY__
            else
                redis.call('SET', __GCRA_KEY__, new_tat_ms)
                redis.call('PEXPIRE', __GCRA_KEY__, math.ceil(period_ms + emission_interval_ms))
                local remaining = 0
                if emission_interval_ms > 0 then
                    remaining = math.floor((now_ms + burst_tolerance_ms - new_tat_ms) / emission_interval_ms)
                end
                remaining = math.max(0, math.min(remaining, limit - 1))
                __ALLOWED_BODY__
            end
"""


def _gcra_tat_branch(*, key: str, limited_body: str, allowed_body: str) -> str:
    """Compose the shared GCRA core for a bucket whose verdict is recorded."""
    return (
        _GCRA_TAT_BRANCH_FRAGMENT
        .replace("__GCRA_KEY__", key)
        .replace("__LIMITED_BODY__", limited_body)
        .replace("__ALLOWED_BODY__", allowed_body)
    )


class LuaScriptManager:
    """Manages Redis Lua scripts with preloading and automatic fallback.

    This manager provides:
    1. Script registration with automatic SHA1 calculation
    2. Batch preloading on startup (SCRIPT LOAD)
    3. EVALSHA execution with automatic NOSCRIPT fallback
    4. Centralized error handling and logging
    """

    # Pre-defined scripts for R1-UNIFIED optimizations
    BUILTIN_SCRIPTS = {
        # P1-1: Event Bus Idempotency - Atomic check-and-set
        "idempotency_check": """
            -- KEYS[1]: idempotency key
            -- ARGV[1]: TTL in seconds
            -- ARGV[2]: value (usually "1")
            -- Returns: 1 if key was set (first time), 0 if already exists
            local result = redis.call('SETNX', KEYS[1], ARGV[2])
            if result == 1 then
                redis.call('EXPIRE', KEYS[1], ARGV[1])
            end
            return result
        """,
        # P2-2: XFetch - Atomic GET + TTL in single roundtrip
        "xfetch_get_with_ttl": """
            -- KEYS[1]: cache key
            -- Returns: [value, ttl] or [nil, -2] if not exists
            local value = redis.call('GET', KEYS[1])
            if value == false then
                return {'', -2}
            end
            local ttl = redis.call('TTL', KEYS[1])
            return {value, ttl}
        """,
        # Cache stampede single-flight: atomic "read, or become the one caller
        # allowed to fetch" in a single roundtrip. Claiming the lock inside the
        # same script as the read is what makes it single-flight: a caller that
        # read-and-then-locked in Python can be interleaved between its GET and
        # its SET NX, so N concurrent misses all read empty and all fetch.
        # ARGV[1] = lock TTL seconds, ARGV[2] = ownership token.
        # Returns: [value, ttl, claimed] where claimed=1 means "you own the
        # refresh, go fetch and publish"; claimed=0 means "someone else owns
        # it, wait and re-read".
        "xfetch_get_or_claim": """
            local value = redis.call('GET', KEYS[1])
            if value then
                return {value, redis.call('TTL', KEYS[1]), 0}
            end
            local set = redis.call('SET', KEYS[2], ARGV[2], 'NX', 'EX', tonumber(ARGV[1]))
            if not set then
                return {'', -2, 0}
            end
            return {'', -2, 1}
        """,
        # P3-1: DLQ Bounded Size - LPUSH with LTRIM
        "dlq_bounded_push": """
            -- KEYS[1]: DLQ list key
            -- ARGV[1]: max size
            -- ARGV[2]: JSON value to push
            -- Returns: new length after trim
            redis.call('LPUSH', KEYS[1], ARGV[2])
            redis.call('LTRIM', KEYS[1], 0, tonumber(ARGV[1]) - 1)
            return redis.call('LLEN', KEYS[1])
        """,
        # P5: RBAC Permission Cache - Get with metadata
        "rbac_cache_get": """
            -- KEYS[1]: permissions hash key
            -- ARGV[1]: user_id field
            -- Returns: [value, ttl] or [nil, -2]
            local value = redis.call('HGET', KEYS[1], ARGV[1])
            if value == false then
                return {false, -2}
            end
            local ttl = redis.call('TTL', KEYS[1])
            return {value, ttl}
        """,
        # Distributed lock release - compare-and-delete (ownership token)
        "lock_release_if_owned": """
            -- KEYS[1]: lock key
            -- ARGV[1]: ownership token
            -- Returns: 1 if lock was released, 0 if not owned
            if redis.call('GET', KEYS[1]) == ARGV[1] then
                return redis.call('DEL', KEYS[1])
            end
            return 0
        """,
        # MFA pending-token single-flight claim: prevents concurrent requests from racing
        # and burning backup codes. Redis `SET NX` provides atomic arbitration.
        # The claim key is separate from the token so a typo releases the lock
        # without invalidating the pending challenge.
        # KEYS[1]: claim key | ARGV[1]: TTL | ARGV[2]: ownership nonce
        # Returns: 1 if claimed, 0 if locked by another request.
        "mfa_pending_claim": """
            local set = redis.call('SET', KEYS[1], ARGV[2], 'NX', 'EX', tonumber(ARGV[1]))
            if not set then
                return 0
            end
            return 1
        """,
        # Fixed-window rate limit: atomic INCR with window-aligned TTL
        # (migrated from utils/rate_limit.RATE_LIMIT_LUA_SCRIPT)
        "rate_limit_fixed_window": """
            -- KEYS[1]: rate limit counter key PREFIX
            -- ARGV[1]: window period in seconds
            -- Returns: current count after increment
            -- R5 FIX: the window boundary is derived from the Redis clock
            -- (redis TIME) instead of the app clock, so app/Redis clock skew
            -- can no longer create a window key whose TTL belongs to a
            -- different window.
            local period = tonumber(ARGV[1])
            local now = redis.call('TIME')[1]
            local window_start = now - (now % period)
            local key = KEYS[1] .. ':' .. tostring(window_start)
            local current = redis.call('INCR', key)
            if current == 1 then
                redis.call('EXPIRE', key, period - (now % period))
            end
            return current
        """,
        # GCRA rate limit: atomic TAT update (migrated from gcra_rate_limit)
        "rate_limit_gcra": """
            -- KEYS[1]: GCRA TAT key
            -- ARGV[1]: emission_interval_ms, ARGV[2]: limit,
            -- ARGV[3]: burst_tolerance_ms, ARGV[4]: period_ms
            -- Returns: [is_allowed(0/1), remaining, retry_after_ms, reset_at_ms]
            -- F-11: the clock is Redis's, read inside the script, so every
            -- caller shares one timeline and the stamp cannot be stale by a
            -- round-trip. The now_ms argument is gone (see _REDIS_NOW_MS).
            local key = KEYS[1]
            """ + _REDIS_NOW_MS + """
            local emission_interval_ms = tonumber(ARGV[1])
            local limit = tonumber(ARGV[2])
            local period_ms = tonumber(ARGV[4])

            local burst_tolerance_ms = tonumber(ARGV[3])
            """ + _gcra_tat(
                key="key",
                limited="{0, 0, retry_after_ms, new_tat_ms}",
                allowed="{1, remaining, 0, new_tat_ms}",
            ) + """
        """,
        # Token blacklist check: atomic 4-op sequence
        # (migrated from token_blacklist_cache.BLACKLIST_CHECK_LUA_SCRIPT)
        "token_blacklist_check": """
            -- KEYS[1]: negative cache key, KEYS[2]: blacklist zset key
            -- ARGV[1]: member (jti:{jti} or token), ARGV[2]: now, ARGV[3]: neg-cache TTL
            if redis.call('EXISTS', KEYS[1]) == 1 then
                return 0
            end
            local score = redis.call('ZSCORE', KEYS[2], ARGV[1])
            if not score then
                redis.call('SETEX', KEYS[1], ARGV[3], '1')
                return 0
            end
            if tonumber(score) < tonumber(ARGV[2]) then
                redis.call('ZREM', KEYS[2], ARGV[1])
                redis.call('SETEX', KEYS[1], ARGV[3], '1')
                return 0
            end
            return 1
        """,
        "token_blacklist_and_version_check": """
            -- KEYS[1]: negative cache key, KEYS[2]: blacklist zset key,
            -- KEYS[3]: tenant-scoped token_version key
            -- ARGV[1]: member (jti:{jti} or token), ARGV[2]: now,
            -- ARGV[3]: neg-cache TTL
            -- Returns: {is_blacklisted, stored_version_or_empty}
            if redis.call('EXISTS', KEYS[1]) == 1 then
                return {0, redis.call('GET', KEYS[3]) or ''}
            end
            local score = redis.call('ZSCORE', KEYS[2], ARGV[1])
            if not score then
                redis.call('SETEX', KEYS[1], ARGV[3], '1')
                return {0, redis.call('GET', KEYS[3]) or ''}
            end
            if tonumber(score) < tonumber(ARGV[2]) then
                redis.call('ZREM', KEYS[2], ARGV[1])
                redis.call('SETEX', KEYS[1], ARGV[3], '1')
                return {0, redis.call('GET', KEYS[3]) or ''}
            end
            return {1, ''}
        """,
        "refresh_preflight_check": """
            -- KEYS[1]: negative cache key, KEYS[2]: blacklist zset key,
            -- KEYS[3]: tenant-scoped token_version key,
            -- KEYS[4]: refresh_rotated:{jti} marker key
            -- ARGV[1]: member (jti:{jti} or token), ARGV[2]: now,
            -- ARGV[3]: neg-cache TTL
            -- Returns: {is_blacklisted, stored_version_or_empty, marker_or_empty}
            local marker = redis.call('GET', KEYS[4]) or ''
            if redis.call('EXISTS', KEYS[1]) == 1 then
                return {0, redis.call('GET', KEYS[3]) or '', marker}
            end
            local score = redis.call('ZSCORE', KEYS[2], ARGV[1])
            if not score then
                redis.call('SETEX', KEYS[1], ARGV[3], '1')
                return {0, redis.call('GET', KEYS[3]) or '', marker}
            end
            if tonumber(score) < tonumber(ARGV[2]) then
                redis.call('ZREM', KEYS[2], ARGV[1])
                redis.call('SETEX', KEYS[1], ARGV[3], '1')
                return {0, redis.call('GET', KEYS[3]) or '', marker}
            end
            return {1, '', marker}
        """,
        # S-04: compare-and-delete for the webhook in-flight lock.
        # A blind DEL let a slow, later-failing delivery erase the terminal
        # "processed" marker a faster, already-successful delivery had written
        # to the SAME key, which re-opened double processing.
        "compare_and_delete": """
            -- KEYS[1]: the lock / marker key
            -- ARGV[1]: the lock token this caller owns
            -- Returns: 1 if deleted (we owned it), 0 if absent or owned by
            --          someone else (their value is left untouched).
            if redis.call('GET', KEYS[1]) == ARGV[1] then
                return redis.call('DEL', KEYS[1])
            end
            return 0
        """,
        # Session registration + max-session eviction
        # (migrated from session_manager register_session inline script)
        "session_register_with_eviction": """
            -- KEYS[1]: order zset, KEYS[2]: session hash
            -- ARGV[1]: max_sessions, ARGV[2]: session_id, ARGV[3]: session_data,
            -- ARGV[4]: timestamp, ARGV[5]: ttl, ARGV[6]: max_batch
            local zset_key = KEYS[1]
            local hash_key = KEYS[2]
            local max_sessions = tonumber(ARGV[1])
            local session_id = ARGV[2]
            local session_data = ARGV[3]
            local timestamp = ARGV[4]
            local ttl = tonumber(ARGV[5])
            local max_batch = tonumber(ARGV[6])

            if redis.call('HEXISTS', hash_key, session_id) == 1 or redis.call('ZSCORE', zset_key, session_id) then
                -- A9 FIX: re-registration of an existing session must still
                -- refresh the key TTLs; returning early without EXPIRE let
                -- actively-used session keys lapse.
                redis.call('EXPIRE', zset_key, ttl)
                redis.call('EXPIRE', hash_key, ttl)
                return {"already_exists"}
            end

            local zcard = redis.call('ZCARD', zset_key)
            local hlen = redis.call('HLEN', hash_key)
            local current_count = zcard
            if hlen > current_count then
                current_count = hlen
            end

            local evicted_data = {}

            -- A9 + P0-A (40.1): Evict repeatedly in bounded batches until there
            -- is room for the new session. When ZRANGE returns empty while HLEN
            -- still holds orphaned hash entries, reconcile them via HKEYS so
            -- ghost hash entries cannot bypass the max_sessions cap.
            while current_count >= max_sessions do
                local sessions_to_remove = current_count - max_sessions + 1
                if sessions_to_remove > max_batch then
                    sessions_to_remove = max_batch
                end
                local session_ids = redis.call('ZRANGE', zset_key, 0, sessions_to_remove - 1)
                if #session_ids > 0 then
                    for i, sid in ipairs(session_ids) do
                        local data = redis.call('HGET', hash_key, sid)
                        if data then
                            table.insert(evicted_data, data)
                        end
                        redis.call('HDEL', hash_key, sid)
                        redis.call('ZREM', zset_key, sid)
                    end
                else
                    local hash_keys = redis.call('HKEYS', hash_key)
                    if #hash_keys == 0 then break end
                    local removed = 0
                    for i = 1, #hash_keys do
                        if removed >= sessions_to_remove then break end
                        local sid = hash_keys[i]
                        local data = redis.call('HGET', hash_key, sid)
                        if data then
                            table.insert(evicted_data, data)
                        end
                        redis.call('HDEL', hash_key, sid)
                        redis.call('ZREM', zset_key, sid)
                        removed = removed + 1
                    end
                    if removed == 0 then break end
                end
                local next_zcard = redis.call('ZCARD', zset_key)
                local next_hlen = redis.call('HLEN', hash_key)
                current_count = next_zcard
                if next_hlen > current_count then
                    current_count = next_hlen
                end
            end

            redis.call('ZADD', zset_key, timestamp, session_id)
            redis.call('HSET', hash_key, session_id, session_data)
            redis.call('EXPIRE', zset_key, ttl)
            redis.call('EXPIRE', hash_key, ttl)

            local final_zcard = redis.call('ZCARD', zset_key)
            local final_hlen = redis.call('HLEN', hash_key)
            local final_count = final_zcard
            if final_hlen > final_count then
                final_count = final_hlen
            end

            local result = {"success", tostring(final_count)}
            for _, d in ipairs(evicted_data) do
                table.insert(result, d)
            end
            return result
        """,
        # P1-3 (14.1) + P1 (R1-43/R1-49) + P2 (R1-62): Atomic in-place session
        # refresh during token rotation. Refuses to resurrect an evicted/revoked
        # session (HGET check), preserves the original `created_at` timestamp
        # from the existing hash entry, and updates metadata, score, and key
        # TTLs in one atomic Lua operation without deleting the session.
        "session_refresh_in_place": """
            -- KEYS[1]: order zset, KEYS[2]: session hash
            -- ARGV[1]: session_id, ARGV[2]: session_data,
            -- ARGV[3]: timestamp, ARGV[4]: ttl
            local zset_key = KEYS[1]
            local hash_key = KEYS[2]
            local session_id = ARGV[1]
            local session_data = ARGV[2]
            local timestamp = ARGV[3]
            local ttl = tonumber(ARGV[4])

            local existing_raw = redis.call('HGET', hash_key, session_id)
            if not existing_raw then
                return {"missing", "0"}
            end
            local ok_old, old_obj = pcall(cjson.decode, existing_raw)
            local ok_new, new_obj = pcall(cjson.decode, session_data)
            if ok_old and ok_new and type(old_obj) == 'table' and type(new_obj) == 'table'
                and old_obj['created_at'] then
                new_obj['created_at'] = old_obj['created_at']
                session_data = cjson.encode(new_obj)
            end
            redis.call('HSET', hash_key, session_id, session_data)
            redis.call('ZADD', zset_key, timestamp, session_id)
            redis.call('EXPIRE', zset_key, ttl)
            redis.call('EXPIRE', hash_key, ttl)
            local count = redis.call('HLEN', hash_key)
            return {"refreshed", tostring(count)}
        """,
        # Session invalidate: unconditional HDEL + ZREM in a single atomic
        # operation (P0-A 40.1: removes ZSET-only ghost sessions even if the
        # hash entry was already gone). Returns 1 if either structure removed
        # the session, 0 when absent from both.
        "session_invalidate": """
            -- KEYS[1]: session hash key, KEYS[2]: session order zset key
            -- ARGV[1]: session_id
            local hdel_res = redis.call('HDEL', KEYS[1], ARGV[1])
            local zrem_res = redis.call('ZREM', KEYS[2], ARGV[1])
            if hdel_res > 0 or zrem_res > 0 then
                return 1
            end
            return 0
        """,
        # MFA lockout: atomic check + increment
        # (migrated from mfa/service._MFA_CHECK_LUA)
        "mfa_lockout_check": """
            -- KEYS[1]: attempts key, ARGV[1]: max_attempts, ARGV[2]: lockout_duration
            -- Returns: -1 if locked out, otherwise new attempt count
            local key = KEYS[1]
            local max_attempts = tonumber(ARGV[1])
            local lockout_duration = tonumber(ARGV[2])
            local current = redis.call('GET', key)
            if current and tonumber(current) >= max_attempts then
                local ttl = redis.call('TTL', key)
                if ttl > 0 then
                    return -1
                end
            end
            local new_count = redis.call('INCR', key)
            redis.call('EXPIRE', key, lockout_duration)
            return new_count
        """,
        # Atomic GETDEL (folded from utils/redis_utils._GETDEL_LUA)
        "get_delete": """
            -- KEYS[1]: key
            -- Returns: value before deletion, or nil
            local val = redis.call('GET', KEYS[1])
            if val then
                redis.call('DEL', KEYS[1])
            end
            return val
        """,
        # P1-1: Composite Auth Prefetch (Blacklist + Session + RBAC Bitmask in 1 RTT)
        "composite_auth_prefetch": """
            -- KEYS[1]: negative blacklist cache key (e.g. token:verified:{hash})
            -- KEYS[2]: blacklist zset key (e.g. token:blacklist)
            -- KEYS[3]: session hash key (e.g. session:data:{user_id})
            -- KEYS[4]: rbac bitmask key (e.g. perms:bitmask:{tenant}:{user}:{version})
            -- ARGV[1]: blacklist member (e.g. jti:{jti} or token)
            -- ARGV[2]: now (epoch timestamp in seconds)
            -- ARGV[3]: negative cache TTL (seconds)
            -- ARGV[4]: session_id (e.g. sid or jti)
            -- ARGV[5]: check_bitmask flag ("1" or "0")
            -- Returns: {err (0/1), is_blacklisted (0/1/-1), session_valid (0/1/-1), bitmask (string/false)}

            local err = 0
            local function safe_call(...)
                local ok, res = pcall(redis.call, ...)
                if not ok then
                    err = 1
                    return nil
                end
                return res
            end

            local is_blacklisted = -1
            if ARGV[1] ~= '' and KEYS[2] ~= '' then
                local exists_neg = (KEYS[1] ~= '') and safe_call('EXISTS', KEYS[1])
                if exists_neg == 1 then
                    is_blacklisted = 0
                elseif err == 0 then
                    local score = safe_call('ZSCORE', KEYS[2], ARGV[1])
                    if err == 0 then
                        if not score then
                            if KEYS[1] ~= '' then
                                safe_call('SETEX', KEYS[1], ARGV[3], '1')
                            end
                            is_blacklisted = 0
                        elseif tonumber(score) < tonumber(ARGV[2]) then
                            safe_call('ZREM', KEYS[2], ARGV[1])
                            if KEYS[1] ~= '' then
                                safe_call('SETEX', KEYS[1], ARGV[3], '1')
                            end
                            is_blacklisted = 0
                        else
                            is_blacklisted = 1
                        end
                    end
                end
            end

            local session_valid = -1
            if ARGV[4] ~= '' and KEYS[3] ~= '' and err == 0 then
                local s_res = safe_call('HEXISTS', KEYS[3], ARGV[4])
                if err == 0 and s_res ~= nil then
                    session_valid = s_res
                end
            end

            local bitmask = ''
            if ARGV[5] == '1' and KEYS[4] ~= '' and err == 0 then
                local b_res = safe_call('GET', KEYS[4])
                if err == 0 and b_res ~= nil and b_res ~= false then
                    bitmask = b_res
                end
            end

            return {err, is_blacklisted, session_valid, bitmask}
        """,
        # P3-1: Auto-Ban IP (Atomic SETNX + INCR + EXPIRE + DEL + ZADD ban_index in 1 RTT)
        "auto_ban_ip": """
            -- KEYS[1]: ban_key (security:ban:{ip})
            -- KEYS[2]: count_key (security:ban_count:{ip})
            -- KEYS[3]: violations_key (security:violations:{ip})
            -- KEYS[4]: optional ban_index ZSET key (security:ban_index, outside security:ban:*)
            -- ARGV[1]: reason
            -- ARGV[2]: ban_duration (seconds)
            -- ARGV[3]: count_ttl (seconds)
            -- ARGV[4]: optional canonical client_ip member for ban_index ZSET
            -- Returns: {is_new_ban (0/1), new_ban_count}

            local set_res = redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]), 'NX')
            if not set_res then
                -- Self-heal pre-upgrade bans into ban_index without resetting TTL or clobbering score.
                if KEYS[4] and KEYS[4] ~= '' and ARGV[4] and ARGV[4] ~= '' then
                    local rem_ttl = redis.call('TTL', KEYS[1])
                    if rem_ttl and rem_ttl > 0 then
                        local __now = redis.call('TIME')
                        local expires_at = tonumber(__now[1]) + rem_ttl
                        redis.call('ZADD', KEYS[4], 'NX', expires_at, ARGV[4])
                    end
                end
                return {0, 0}
            end

            local ban_count = redis.call('INCR', KEYS[2])
            if ban_count == 1 then
                redis.call('EXPIRE', KEYS[2], tonumber(ARGV[3]))
            end

            if KEYS[3] and KEYS[3] ~= '' then
                redis.call('DEL', KEYS[3])
            end

            if KEYS[4] and KEYS[4] ~= '' and ARGV[4] and ARGV[4] ~= '' then
                local __now = redis.call('TIME')
                local expires_at = tonumber(__now[1]) + tonumber(ARGV[2])
                redis.call('ZADD', KEYS[4], expires_at, ARGV[4])
            end

            return {1, ban_count}
        """,
        # H-3 / F-10: ban check + per-path GCRA + (optional) anonymous-aggregate
        # GCRA in ONE round-trip. Combines the "rate_limit_gcra" TAT logic with
        # the ban-key GET + TTL so the middleware makes 1 Redis RTT instead of 2
        # for banned-or-limited, and F-10 folds the anonymous per-IP aggregate
        # ceiling in as a SECOND bucket so anonymous traffic makes 1 RTT
        # instead of 2.
        #
        # ADR-0015 invariants, each mechanical:
        #   * the aggregate is consumed ONLY when the per-path leg allowed it
        #     (the in-script `if per_limited == 1 ... return` is the
        #     conditional-consume, not a post-hoc check);
        #   * NOTHING is consumed when ARGV[7] == '0' (ceiling disabled) or
        #     when the ban leg rejects;
        #   * there is no sequential fallback INSIDE the script.
        "ban_and_gcra_check": """
            -- KEYS[1]: per-path GCRA TAT key (e.g. gcra:tenant:{tid}:{uid}:{path})
            -- KEYS[2]: ban key (e.g. security:ban:{ip})
            -- KEYS[3]: anonymous-aggregate GCRA TAT key (read only when ARGV[6]=='1')
            -- ARGV[1]: emission_interval_ms, ARGV[2]: limit,
            -- ARGV[3]: burst_tolerance_ms, ARGV[4]: period_ms,
            -- ARGV[5]: check_gcra ("1"/"0"), ARGV[6]: aggregate_enabled ("1"/"0"),
            -- ARGV[7..10]: aggregate emission_interval_ms, limit,
            --   burst_tolerance_ms, period_ms,
            -- ARGV[11]: check_ban ("1"/"0") -- "0" when the caller's ban
            --   negative cache is warm, so the GET is skipped INSIDE the same
            --   round-trip rather than being paid as a second call.
            -- KEYS[4]: idempotency nonce key (one per REQUEST, TTL-bounded)
            -- ARGV[12]: nonce TTL in ms
            -- Returns: {is_allowed, remaining, retry_after_ms, is_banned,
            --   ban_reason, ban_ttl, aggregate_limited, aggregate_remaining,
            --   aggregate_retry_after_ms}
            -- F-11: now_ms is read from Redis below, not passed in.
            --
            -- ADR-0015 IDEMPOTENCY GUARD (§8.3): the script records the
            -- request's own nonce BEFORE it touches a budget. If a merged
            -- EVALSHA times out AFTER the server executed it, the Python
            -- fallback asks whether this nonce already ran; if it did, the
            -- fallback returns the merged verdict instead of re-consuming.
            -- The guard is IN THE SCRIPT because the ambiguity it resolves is
            -- "did the server execute it?", which only Redis can answer.
            local __nonce_key = KEYS[4]
            if redis.call('SET', __nonce_key, '1', 'NX', 'PX', ARGV[12]) then
                -- first execution of this request: proceed
            else
                -- a previous execution of the SAME request already ran; it
                -- consumed the budget, so this replay must not consume again.
                return {'duplicate'}
            end
            local ban_key = KEYS[2]
            local ban_reason = false
            local is_banned = 0
            local ban_ttl = 0
            if ARGV[11] ~= '0' then
                ban_reason = redis.call('GET', ban_key)
                if ban_reason then
                    is_banned = 1
                    ban_ttl = redis.call('TTL', ban_key)
                end
            end

            if is_banned == 1 or ARGV[5] == '0' then
                -- Rejected by ban (skip GCRA -- the request dies here), or GCRA
                -- not requested: return neutral GCRA values with ban status.
                return {0, 0, 0, is_banned, ban_reason or '', ban_ttl, 0, 0, 0}
            end

            """ + _REDIS_NOW_MS + """
            local emission_interval_ms = tonumber(ARGV[1])
            local limit = tonumber(ARGV[2])
            local period_ms = tonumber(ARGV[4])
            local burst_tolerance_ms = tonumber(ARGV[3])
            local key = KEYS[1]

            local per_limited = 0
            local per_remaining = 0
            local per_retry_after_ms = 0
            """ + _gcra_tat_branch(
                key="key",
                limited_body="per_limited = 1\n                per_retry_after_ms = retry_after_ms",
                allowed_body="per_remaining = remaining",
            ) + """
            if per_limited == 1 then
                -- Per-path leg rejected: the aggregate ceiling is NOT consumed
                -- (ADR-0015's invariant, stated verbatim in the decision).
                return {0, 0, per_retry_after_ms, is_banned, ban_reason or '', ban_ttl, 0, 0, 0}
            end

            local agg_limited = 0
            local agg_remaining = 0
            local agg_retry_after_ms = 0
            if ARGV[6] == '1' then
                -- Shadow the per-path parameter names with the aggregate's, so
                -- the shared arithmetic runs unchanged against the second
                -- bucket.
                local agg_key = KEYS[3]
                local emission_interval_ms = tonumber(ARGV[7])
                local limit = tonumber(ARGV[8])
                local burst_tolerance_ms = tonumber(ARGV[9])
                local period_ms = tonumber(ARGV[10])
                """ + _gcra_tat_branch(
                    key="agg_key",
                    limited_body="agg_limited = 1\n                agg_retry_after_ms = retry_after_ms",
                    allowed_body="agg_remaining = remaining",
                ) + """
            end

            if agg_limited == 1 then
                return {0, 0, agg_retry_after_ms, is_banned, ban_reason or '', ban_ttl, 1, 0, agg_retry_after_ms}
            end
            return {1, per_remaining, 0, is_banned, ban_reason or '', ban_ttl, 0, agg_remaining, 0}
        """,
        # P0-2: Combines blacklist, ban check, and GCRA into 1 Redis RTT on the authed hot path (down from 2).
        # Since the GCRA key depends on the blacklist verdict, the caller passes both candidate keys/limits,
        # and the script conditionally consumes the correct one. Logic mirrors the standalone
        # `token_blacklist_check` and `ban_and_gcra_check` scripts.
        "ban_blacklist_gcra_check": """
            -- KEYS[1]: negative blacklist cache key (e.g. token:verified:{hash})
            -- KEYS[2]: blacklist zset key (e.g. token:blacklist)
            -- KEYS[3]: authed GCRA TAT key (e.g. gcra:rate_limit:user:{uid}:{path})
            -- KEYS[4]: ban key (e.g. security:ban:{ip})
            -- KEYS[5]: anonymous GCRA TAT key (e.g. gcra:rate_limit:anonymous:ip:{ip}:{path})
            -- ARGV[1]: blacklist member (jti:{jti} or token), ARGV[2]: now (sec),
            -- ARGV[3]: negative-cache TTL (sec),
            -- ARGV[4..7]: authed emission_interval_ms, limit, burst_tolerance_ms, period_ms
            -- ARGV[8..11]: anonymous emission_interval_ms, limit, burst_tolerance_ms, period_ms
            -- KEYS[6]: idempotency nonce key (one per REQUEST, TTL-bounded)
            -- ARGV[12]: nonce TTL in ms
            -- Returns: {is_blacklisted, is_allowed, remaining, retry_after_ms, is_banned, ban_reason, ban_ttl}
            --          or {'duplicate'} when this request's nonce already ran.
            -- F-11: now_ms is read from Redis below, not passed in.
            --
            -- ADR-0015 IDEMPOTENCY GUARD (§8.3): identical shape to
            -- `ban_and_gcra_check` -- record the request nonce BEFORE any
            -- budget moves, so a timeout that fired after execution cannot
            -- lead the Python fallback to consume the same budget twice.
            local __nonce_key = KEYS[6]
            if redis.call('SET', __nonce_key, '1', 'NX', 'PX', ARGV[12]) then
                -- first execution of this request: proceed
            else
                return {'duplicate'}
            end
            local is_blacklisted = 0
            if redis.call('EXISTS', KEYS[1]) == 0 then
                local score = redis.call('ZSCORE', KEYS[2], ARGV[1])
                if not score then
                    redis.call('SETEX', KEYS[1], ARGV[3], '1')
                elseif tonumber(score) < tonumber(ARGV[2]) then
                    redis.call('ZREM', KEYS[2], ARGV[1])
                    redis.call('SETEX', KEYS[1], ARGV[3], '1')
                else
                    is_blacklisted = 1
                end
            end

            local ban_reason = redis.call('GET', KEYS[4])
            local is_banned = 0
            local ban_ttl = 0
            if ban_reason then
                is_banned = 1
                ban_ttl = redis.call('TTL', KEYS[4])
            end

            if is_banned == 1 then
                return {is_blacklisted, 0, 0, 0, 1, ban_reason, ban_ttl}
            end

            local base = 4
            local gcra_key = KEYS[3]
            if is_blacklisted == 1 then
                base = 8
                gcra_key = KEYS[5]
            end
            local emission_interval_ms = tonumber(ARGV[base])
            local limit = tonumber(ARGV[base + 1])
            local burst_tolerance_ms = tonumber(ARGV[base + 2])
            local period_ms = tonumber(ARGV[base + 3])
            """ + _REDIS_NOW_MS + """
            """ + _gcra_tat(
                key="gcra_key",
                limited="{is_blacklisted, 0, 0, retry_after_ms, 0, '', 0}",
                allowed="{is_blacklisted, 1, remaining, 0, 0, '', 0}",
            ) + """
        """,
        # P2 + P0-A (40.1): DLQ source-filtered pop - bounded tail-first slice
        # scan + targeted LSET/LREM(-1) removal so matches near the tail never
        # load or decode the entire list.
        "dlq_pop_filtered": """
            -- KEYS[1]: DLQ list key (tail = oldest; LPUSH adds at head)
            -- ARGV[1]: wanted source ("event_bus" or "arq"; missing field counts as "arq")
            -- ARGV[2]: optional slice size (default 200)
            -- Returns: matched serialized element, or false when none matches.
            local key = KEYS[1]
            local wanted = ARGV[1]
            local chunk_size = tonumber(ARGV[2]) or 200
            if chunk_size < 1 then chunk_size = 200 end
            local len = redis.call('LLEN', key)
            if len == 0 then
                return false
            end
            local end_idx = len - 1
            while end_idx >= 0 do
                local start_idx = end_idx - chunk_size + 1
                if start_idx < 0 then start_idx = 0 end
                local entries = redis.call('LRANGE', key, start_idx, end_idx)
                for i = #entries, 1, -1 do
                    local raw = entries[i]
                    if string.match(raw, '^%s*{') then
                        local ok, obj = pcall(cjson.decode, raw)
                        if ok and type(obj) == 'table' then
                            local src = obj['source']
                            if src == nil then src = 'arq' end
                            if src == wanted then
                                local abs_idx = start_idx + (i - 1)
                                local sentinel = '__DLQ_POP_SENTINEL__' .. tostring(abs_idx)
                                redis.call('LSET', key, abs_idx, sentinel)
                                redis.call('LREM', key, -1, sentinel)
                                return raw
                            end
                        end
                    end
                end
                end_idx = start_idx - 1
            end
            return false
        """,
        # P2 + P0-A (40.1): DLQ source-filtered clear - single O(N) partition
        # and chunked RPUSH rebuild, replacing the O(N^2) per-match LREM loop.
        "dlq_clear_filtered": """
            -- KEYS[1]: DLQ list key
            -- ARGV[1]: wanted source ("event_bus" or "arq"; missing field counts as "arq")
            -- Returns: number of entries removed.
            local key = KEYS[1]
            local wanted = ARGV[1]
            local entries = redis.call('LRANGE', key, 0, -1)
            local kept = {}
            local cleared = 0
            for i = 1, #entries do
                local raw = entries[i]
                local is_match = false
                if string.match(raw, '^%s*{') then
                    local ok, obj = pcall(cjson.decode, raw)
                    if ok and type(obj) == 'table' then
                        local src = obj['source']
                        if src == nil then src = 'arq' end
                        if src == wanted then
                            is_match = true
                        end
                    end
                end
                if is_match then
                    cleared = cleared + 1
                else
                    table.insert(kept, raw)
                end
            end
            if cleared > 0 then
                redis.call('DEL', key)
                local _unpack = table.unpack or unpack
                local chunk = 500
                for start_i = 1, #kept, chunk do
                    local end_i = start_i + chunk - 1
                    if end_i > #kept then end_i = #kept end
                    redis.call('RPUSH', key, _unpack(kept, start_i, end_i))
                end
            end
            return cleared
        """,
        # Cache invalidation: atomic pattern-index drain.
        #
        # The previous Python implementation did SMEMBERS -> DEL index -> DEL
        # members. A writer that SADDed a key after the SMEMBERS snapshot but
        # before the index DEL left that cache key without an index entry, so a
        # later invalidation could not reach it. Keeping the snapshot, index
        # deletion, and member deletion in one script removes that window.
        "cache_pattern_drain": """
            -- KEYS[1]: pattern index set (idx_pattern:*)
            -- Returns: number of cache keys deleted
            local index_key = KEYS[1]
            local members = redis.call('SMEMBERS', index_key)
            if #members == 0 then
                redis.call('DEL', index_key)
                return 0
            end
            redis.call('DEL', index_key)
            local deleted = 0
            for i = 1, #members do
                deleted = deleted + redis.call('DEL', members[i])
            end
            return deleted
        """,
        # Cache invalidation: atomic tenant prefix-shard drain.
        #
        # Preserves the S-14 fallback: when the requested shard is empty, match
        # the business prefix against the global index at colon boundaries.
        # The shard index is deleted and its captured members are removed from
        # the global index in the same atomic step as the data-key deletion.
        "cache_tenant_prefix_drain": """
            -- KEYS[1]: tenant prefix shard (tenant_index:{tid}:{prefix})
            -- KEYS[2]: tenant global index (tenant_index:{tid})
            -- ARGV[1]: business prefix
            -- Returns: number of cache keys deleted
            local shard_key = KEYS[1]
            local global_key = KEYS[2]
            local prefix = ARGV[1]
            local members = redis.call('SMEMBERS', shard_key)
            local from_shard = #members > 0
            if not from_shard then
                members = redis.call('SMEMBERS', global_key)
                local matches = {}
                local needle = ':' .. prefix .. ':'
                for i = 1, #members do
                    local member = members[i]
                    if string.find(':' .. member .. ':', needle, 1, true) then
                        table.insert(matches, member)
                    end
                end
                members = matches
            end
            if #members == 0 then
                redis.call('DEL', shard_key)
                return 0
            end
            redis.call('DEL', shard_key)
            local deleted = 0
            for i = 1, #members do
                local member = members[i]
                redis.call('SREM', global_key, member)
                deleted = deleted + redis.call('DEL', member)
            end
            return deleted
        """,
    }

    def __init__(self) -> None:
        """Initialize the Lua script manager."""
        self._scripts: dict[str, LuaScript] = {}
        self._preloaded: bool = False

        # Register built-in scripts
        for name, source in self.BUILTIN_SCRIPTS.items():
            self.register(name, source)

    def register(self, name: str, source: str) -> LuaScript:
        """Register a Lua script.

        Args:
            name: Unique script identifier
            source: Lua script source code

        Returns:
            LuaScript: Registered script object
        """
        # Normalize whitespace for consistent SHA1
        normalized_source = "\n".join(line.strip() for line in source.strip().splitlines())
        script = LuaScript(name=name, source=normalized_source)
        self._scripts[name] = script
        logger.debug("Registered Lua script", name=name, sha1=script.sha1[:8])
        return script

    def get_script(self, name: str) -> LuaScript:
        """Get a registered script by name.

        Args:
            name: Script identifier

        Returns:
            LuaScript: The registered script

        Raises:
            ScriptNotFoundError: If script is not registered
        """
        if name not in self._scripts:
            raise ScriptNotFoundError(f"Script '{name}' not registered")
        return self._scripts[name]

    async def preload_scripts(self, redis: Redis) -> dict[str, bool]:
        """Preload all registered scripts into Redis.

        This uses SCRIPT LOAD to cache scripts server-side,
        enabling faster EVALSHA execution.

        Args:
            redis: Redis client

        Returns:
            dict[str, bool]: Script name -> success status
        """
        import asyncio

        results: dict[str, bool] = {}

        async def _load_one(name: str, script: LuaScript) -> tuple[str, bool]:
            try:
                # SCRIPT LOAD returns the server's SHA1 hash (bytes or str)
                loaded_sha = await redis.script_load(script.source)
                if isinstance(loaded_sha, bytes):
                    loaded_sha = loaded_sha.decode("ascii", errors="replace")

                # Verify SHA1 matches. A mismatch usually means the mock/test
                # double returned a fake SHA — never overwrite the local hash,
                # because execute() sends `script.source` verbatim in its EVAL
                # fallback and Redis computes the same digest locally.
                if loaded_sha != script.sha1:
                    logger.warning(
                        "Script SHA1 mismatch; keeping locally computed SHA",
                        name=name,
                        expected=script.sha1[:8],
                        got=str(loaded_sha)[:8],
                    )

                script.loaded = True
                logger.debug("Preloaded script", name=name)
                return name, True

            except Exception as e:
                logger.error("Failed to preload script", name=name, error=e)
                return name, False

        # K10: concurrent SCRIPT LOAD — one startup latency, not N sequential RTTs.
        outcomes = await asyncio.gather(*(_load_one(name, script) for name, script in self._scripts.items()))
        results = dict(outcomes)

        self._preloaded = True
        loaded_count = sum(results.values())
        logger.info("Preloaded / Lua scripts", loaded_count=loaded_count, val=len(self._scripts))

        return results

    async def execute(
        self,
        redis: Redis,
        script_name: str,
        keys: list[str] | None = None,
        args: list[str] | None = None,
    ) -> Any:
        """Execute a registered Lua script.

        Uses EVALSHA for efficiency, with a safe NOSCRIPT fallback.

        The fallback distinguishes "the script definitely did not run" from
        "the call failed after the server may have executed it". Only the
        former is retried. A transport error on the EVALSHA retry is raised
        instead of falling back to EVAL, because re-executing a script that
        already ran is unsafe for non-idempotent scripts.

        Args:
            redis: Redis client
            script_name: Name of registered script
            keys: KEYS arguments for the script
            args: ARGV arguments for the script

        Returns:
            Script execution result

        Raises:
            ScriptNotFoundError: If script is not registered
            LuaScriptError: If script execution fails
        """
        script = self.get_script(script_name)
        keys = keys or []
        args = args or []

        try:
            # Try EVALSHA first (faster if script is cached)
            result = await redis.evalsha(  # type: ignore[misc]
                script.sha1,
                len(keys),
                *keys,
                *args,
            )
            script.loaded = True
            return result

        except Exception as e:
            # redis-py strips the "NOSCRIPT" error code prefix, raising
            # NoScriptError("No matching script. Please use EVAL.") — so match
            # both the exception type and the message text (covers mocks).
            is_noscript = (
                isinstance(e, NoScriptError) or "NOSCRIPT" in str(e).upper() or "NO MATCHING SCRIPT" in str(e).upper()
            )

            if not is_noscript:
                raise LuaScriptError(f"Script '{script_name}' execution failed: {e}") from e

            # NOSCRIPT means the script was not executed. Reloading it is
            # therefore safe. A load failure is NOT safe to paper over with
            # EVAL: the script still is not cached, so propagate instead.
            logger.debug("Script not cached in Redis, reloading via SCRIPT LOAD", script_name=script_name)
            try:
                loaded_sha = await redis.script_load(script.source)  # type: ignore[misc]
            except RedisError as load_err:
                raise LuaScriptError(f"Failed to load script '{script_name}' after NOSCRIPT: {load_err}") from load_err

            if isinstance(loaded_sha, bytes):
                loaded_sha = loaded_sha.decode("ascii", errors="replace")
            if loaded_sha != script.sha1:
                logger.warning(
                    "Script SHA1 mismatch on reload; keeping locally computed SHA",
                    name=script_name,
                    expected=script.sha1[:8],
                    got=str(loaded_sha)[:8],
                )
            script.loaded = True

            try:
                return await redis.evalsha(  # type: ignore[misc]
                    script.sha1,
                    len(keys),
                    *keys,
                    *args,
                )
            except Exception as retry_err:
                retry_is_noscript = (
                    isinstance(retry_err, NoScriptError)
                    or "NOSCRIPT" in str(retry_err).upper()
                    or "NO MATCHING SCRIPT" in str(retry_err).upper()
                )
                if not retry_is_noscript:
                    # Timeout/connection failures may have executed the script
                    # on the server. Re-running via EVAL would duplicate side
                    # effects, so surface the failure instead.
                    raise LuaScriptError(
                        f"Script '{script_name}' execution failed after reload: {retry_err}"
                    ) from retry_err

                # The script was evicted again before running, so EVAL is safe.
                logger.warning(
                    "Script evicted again after reload, falling back to EVAL",
                    script_name=script_name,
                )
                try:
                    result = await redis.eval(  # type: ignore[misc]
                        script.source,
                        len(keys),
                        *keys,
                        *args,
                    )
                    script.loaded = False
                    return result
                except Exception as eval_error:
                    raise LuaScriptError(f"EVAL fallback failed for '{script_name}': {eval_error}") from eval_error

    async def execute_or_fallback(
        self,
        redis: Redis,
        script_name: str,
        keys: list[str] | None = None,
        args: list[str] | None = None,
        fallback_fn: Any | None = None,
    ) -> Any:
        """Execute script with optional Python fallback.

        Args:
            redis: Redis client
            script_name: Name of registered script
            keys: KEYS arguments
            args: ARGV arguments
            fallback_fn: Async function to call if script fails

        Returns:
            Script result or fallback result
        """
        try:
            return await self.execute(redis, script_name, keys, args)
        except LuaScriptError as e:
            if fallback_fn is not None:
                logger.warning("Script failed, using fallback", script_name=script_name, error=e)
                return await fallback_fn()
            raise

    def is_preloaded(self) -> bool:
        """Check if scripts have been preloaded."""
        return self._preloaded

    def get_script_names(self) -> list[str]:
        """Get list of registered script names."""
        return list(self._scripts.keys())

    def get_stats(self) -> dict[str, Any]:
        """Get manager statistics."""
        return {
            "total_scripts": len(self._scripts),
            "preloaded": self._preloaded,
            "scripts": {
                name: {
                    "sha1": script.sha1[:8],
                    "loaded": script.loaded,
                    "source_lines": len(script.source.splitlines()),
                }
                for name, script in self._scripts.items()
            },
        }


# Singleton instance
_lua_manager: LuaScriptManager | None = None


def get_lua_manager() -> LuaScriptManager:
    """Get the singleton Lua script manager.

    Returns:
        LuaScriptManager: The shared manager instance
    """
    global _lua_manager
    if _lua_manager is None:
        _lua_manager = LuaScriptManager()
    return _lua_manager


def reset_lua_manager() -> None:
    """Reset the singleton manager (for testing)."""
    global _lua_manager
    _lua_manager = None
