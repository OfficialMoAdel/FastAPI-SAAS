"""Canonical cache-key construction with optional tenant scoping (P3.2.1)."""

from __future__ import annotations

from uuid import UUID


def build_tenant_key(key: str, tenant_id: int | str | UUID | None = None) -> str:
    """Build a cache key, optionally prepending tenant isolation if present."""
    if tenant_id is not None:
        if key.startswith(f"tenant:{tenant_id}:"):
            return key
        return f"tenant:{tenant_id}:{key}"
    return key


def tenant_cache_key(tenant_id: int | str, prefix: str, *key_parts: str | int) -> str:
    """Build a tenant-scoped cache key like ``tenant:123:user:456``."""
    parts = [f"tenant:{tenant_id}", prefix]
    parts.extend(str(p).replace(":", "_") for p in key_parts)
    return ":".join(parts)


def tenant_cache_pattern(tenant_id: int | str, prefix: str = "*") -> str:
    """Build a pattern for tenant-scoped cache keys like ``tenant:123:user:*``."""
    return f"tenant:{tenant_id}:{prefix}:*" if prefix != "*" else f"tenant:{tenant_id}:*"


__all__ = [
    "build_tenant_key",
    "tenant_cache_key",
    "tenant_cache_pattern",
]
