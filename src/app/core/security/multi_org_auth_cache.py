"""Process-local TTL cache for external multi-org member API-key auth resolution (P2 R1-44)."""

from typing import Any

from cachetools import TTLCache

# P2 (R1-44): Short-TTL process-local cache for external multi-org member
# API-key auth resolution. Avoids executing an audited ``bypass_rls`` INSERT
# into ``rls_audit_log`` + WARNING log on every single API-key request for
# external workspace members. Invalidated immediately on membership or user
# session mutations.
_MULTI_ORG_MEMBER_AUTH_CACHE: TTLCache[tuple[int, str], dict[str, Any]] = TTLCache(
    maxsize=2048,
    ttl=30.0,
)


def invalidate_multi_org_member_auth_cache(
    user_id: int | None = None,
    tenant_id: Any = None,
) -> None:
    """Drop cached external multi-org member auth entries (P2 R1-44)."""
    if user_id is None and tenant_id is None:
        _MULTI_ORG_MEMBER_AUTH_CACHE.clear()
        return
    tid_str = str(tenant_id) if tenant_id is not None else None
    if user_id is not None and tid_str is not None:
        _MULTI_ORG_MEMBER_AUTH_CACHE.pop((int(user_id), tid_str), None)
        return
    keys_to_drop = [
        k
        for k in list(_MULTI_ORG_MEMBER_AUTH_CACHE.keys())
        if (user_id is None or k[0] == int(user_id)) and (tid_str is None or k[1] == tid_str)
    ]
    for k in keys_to_drop:
        _MULTI_ORG_MEMBER_AUTH_CACHE.pop(k, None)
