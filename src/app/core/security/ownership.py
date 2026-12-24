"""Framework-independent resource ownership policy."""

from src.app.shared.exceptions import ForbiddenError


def owns_resource(actor_user_id: object, owner_user_id: object) -> bool:
    """Return whether the actor owns the resource.

    IDs are compared as stripped strings so an int/str representation difference
    cannot bypass the check, while ``None`` and empty/whitespace values fail
    closed.
    """
    if actor_user_id is None or owner_user_id is None:
        return False
    actor = str(actor_user_id).strip()
    owner = str(owner_user_id).strip()
    return bool(actor and owner and actor == owner)


def require_resource_ownership(
    owner_user_id: object,
    actor_user_id: object,
    is_superuser: bool = False,
) -> None:
    """Raise when a non-superuser actor does not own the resource."""
    if not is_superuser and not owns_resource(actor_user_id, owner_user_id):
        raise ForbiddenError("You do not have permission to access this resource.")
