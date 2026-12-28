"""Dependency-free constants for the billing module."""

from typing import Final

# Shared legacy description suffix for pre-migration partially consumed refund delta rows.
# Kept in a dependency-free module so billing/schemas.py (read stripping) and
# billing/webhook/handlers/refunds.py (reconciliation) stay decoupled from SQLAlchemy ORM models.
LEGACY_DELTA_RESIDUAL_MARKER: Final[str] = " [partial-delta-residual]"

__all__ = ["LEGACY_DELTA_RESIDUAL_MARKER"]
