"""Notification module for managing email and system notifications."""

from src.app.clients.notifications import (
    EmailAttachment,
    EmailMessage,
    EmailProvider,
    InMemoryEmailProvider,
    SMTPProvider,
    get_email_provider,
    reset_email_provider,
    set_email_provider,
)
from src.app.modules.notifications.models import (
    EmailTemplateOverride,
    Notification,
    NotificationStatus,
)
from src.app.modules.notifications.service import (
    NotificationService,
    validate_required_email_templates,
)

__all__ = [
    "EmailAttachment",
    "EmailMessage",
    "EmailProvider",
    "EmailTemplateOverride",
    "InMemoryEmailProvider",
    "Notification",
    "NotificationService",
    "NotificationStatus",
    "SMTPProvider",
    "get_email_provider",
    "reset_email_provider",
    "set_email_provider",
    "validate_required_email_templates",
]
