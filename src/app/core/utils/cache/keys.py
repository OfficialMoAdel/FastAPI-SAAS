"""Backward-compatibility re-export of canonical ``src.app.core.cache.keys`` (P3.2.1)."""

from src.app.core.cache.keys import (
    build_tenant_key,
    tenant_cache_key,
    tenant_cache_pattern,
)

__all__ = [
    "build_tenant_key",
    "tenant_cache_key",
    "tenant_cache_pattern",
]
