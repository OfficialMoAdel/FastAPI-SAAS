"""Event priority levels."""

from enum import StrEnum


class EventPriority(StrEnum):
    """Event priority levels."""

    CRITICAL = "CRITICAL"
    NORMAL = "NORMAL"
    LOW = "LOW"
