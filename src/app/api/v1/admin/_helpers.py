"""Shared helpers for admin API endpoints."""

from typing import Any


def extract_actor_user_id(current_user: Any) -> int | None:
    """Extract an integer actor user ID from a dict or ORM user object."""
    raw_id = current_user.get("id") if isinstance(current_user, dict) else getattr(current_user, "id", None)
    return raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
