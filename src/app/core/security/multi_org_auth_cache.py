"""Process-local TTL cache with cross-worker Pub/Sub invalidation for external multi-org member API-key auth."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from cachetools import TTLCache

from src.app.core.cache.invalidation_channel import InvalidationChannel
from src.app.core.cache.l1 import BROADCAST_TOKEN, register_l1_channel

# P2 (R1-44) + Wave 2 P2-3 (R1-48): Short-TTL process-local cache for external
# multi-org member API-key auth resolution, fenced by cross-worker Redis Pub/Sub
# so revoked memberships, deactivated users, and GDPR erasures drop across all
# workers immediately instead of serving stale grants for up to 30s.
_MULTI_ORG_MEMBER_AUTH_CACHE: TTLCache[tuple[int, str], dict[str, Any]] = TTLCache(
    maxsize=2048,
    ttl=30.0,
)
_MULTI_ORG_MEMBER_AUTH_CHANNEL = "multi_org_member_auth:l1_invalidate"


def _drop_local_entries(
    user_id: int | None = None,
    tenant_id: Any = None,
    *,
    user_ids: Sequence[int] | set[int] | None = None,
) -> None:
    if user_ids is not None:
        uid_set = user_ids if isinstance(user_ids, set) else {int(uid) for uid in user_ids}
        if not uid_set:
            return
        tid_str = str(tenant_id) if tenant_id is not None else None
        keys_to_drop = [
            k
            for k in _MULTI_ORG_MEMBER_AUTH_CACHE
            if k[0] in uid_set and (tid_str is None or k[1] == tid_str)
        ]
        for k in keys_to_drop:
            _MULTI_ORG_MEMBER_AUTH_CACHE.pop(k, None)
        return
    if user_id is None and tenant_id is None:
        _MULTI_ORG_MEMBER_AUTH_CACHE.clear()
        return
    tid_str = str(tenant_id) if tenant_id is not None else None
    if user_id is not None and tid_str is not None:
        _MULTI_ORG_MEMBER_AUTH_CACHE.pop((int(user_id), tid_str), None)
        return
    keys_to_drop = [
        k
        for k in _MULTI_ORG_MEMBER_AUTH_CACHE
        if (user_id is None or k[0] == int(user_id)) and (tid_str is None or k[1] == tid_str)
    ]
    for k in keys_to_drop:
        _MULTI_ORG_MEMBER_AUTH_CACHE.pop(k, None)


def _encode_invalidation_payload(user_id: int | None = None, tenant_id: Any = None) -> str:
    if user_id is None and tenant_id is None:
        return BROADCAST_TOKEN
    tid_str = str(tenant_id) if tenant_id is not None else None
    if user_id is not None and tid_str is not None:
        return f"p:{int(user_id)}:{tid_str}"
    if user_id is not None:
        return f"u:{int(user_id)}"
    return f"t:{tid_str}"


def _on_multi_org_member_auth_invalidation(payload: str) -> None:
    """Apply cross-worker invalidation payload (fail-safe: malformed clears all)."""
    if not payload or payload == BROADCAST_TOKEN:
        _MULTI_ORG_MEMBER_AUTH_CACHE.clear()
        return
    if payload.startswith("u:"):
        raw_uid = payload[2:]
        try:
            _drop_local_entries(user_id=int(raw_uid))
        except ValueError:
            _MULTI_ORG_MEMBER_AUTH_CACHE.clear()
        return
    if payload.startswith("t:"):
        tid = payload[2:]
        if tid:
            _drop_local_entries(tenant_id=tid)
        else:
            _MULTI_ORG_MEMBER_AUTH_CACHE.clear()
        return
    if payload.startswith("p:"):
        rest = payload[2:]
        if ":" not in rest:
            _MULTI_ORG_MEMBER_AUTH_CACHE.clear()
            return
        raw_uid, _, tid = rest.partition(":")
        if not raw_uid or not tid:
            _MULTI_ORG_MEMBER_AUTH_CACHE.clear()
            return
        try:
            _drop_local_entries(user_id=int(raw_uid), tenant_id=tid)
        except ValueError:
            _MULTI_ORG_MEMBER_AUTH_CACHE.clear()
        return
    _MULTI_ORG_MEMBER_AUTH_CACHE.clear()


_multi_org_member_auth_channel = register_l1_channel(
    "multi_org_member_auth_l1",
    InvalidationChannel(
        channel=_MULTI_ORG_MEMBER_AUTH_CHANNEL,
        on_message=_on_multi_org_member_auth_invalidation,
        logger_name="multi_org_member_auth_l1",
    ),
)


def get_cached_multi_org_member_auth(user_id: int, tenant_id: Any) -> dict[str, Any] | None:
    """Read a cached external multi-org member auth payload (Wave 3 P3-3)."""
    return _MULTI_ORG_MEMBER_AUTH_CACHE.get((int(user_id), str(tenant_id)))


def set_cached_multi_org_member_auth(user_id: int, tenant_id: Any, payload: dict[str, Any]) -> None:
    """Store a cached external multi-org member auth payload (Wave 3 P3-3)."""
    _MULTI_ORG_MEMBER_AUTH_CACHE[(int(user_id), str(tenant_id))] = payload


def invalidate_multi_org_member_auth_cache(
    user_id: int | None = None,
    tenant_id: Any = None,
) -> None:
    """Drop cached external multi-org member auth entries locally (P2 R1-44)."""
    _drop_local_entries(user_id=user_id, tenant_id=tenant_id)


async def publish_multi_org_member_auth_invalidation(
    user_id: int | None = None,
    tenant_id: Any = None,
) -> None:
    """Drop locally and broadcast invalidation to sibling workers via Pub/Sub (Wave 2 P2-3 / R1-48)."""
    _drop_local_entries(user_id=user_id, tenant_id=tenant_id)
    await _multi_org_member_auth_channel.publish(
        _encode_invalidation_payload(user_id=user_id, tenant_id=tenant_id)
    )


async def publish_multi_org_member_auth_invalidation_batch(
    user_ids: Sequence[int],
) -> None:
    """Drop locally and broadcast multi-user invalidations in one pipelined Pub/Sub RTT (P1-13)."""
    unique_ids: list[int] = list(dict.fromkeys(int(uid) for uid in user_ids))
    if not unique_ids:
        return
    _drop_local_entries(user_ids=set(unique_ids))
    payloads = [_encode_invalidation_payload(user_id=uid) for uid in unique_ids]
    await _multi_org_member_auth_channel.publish_many(payloads)
