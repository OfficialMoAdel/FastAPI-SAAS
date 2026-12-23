"""Add partial unique index for pending tenant invitations (P1-5 11.3)

Revision ID: 09_pending_invitation_unique_index
Revises: 08_enable_rls_policies
Create Date: 2026-12-23

Prevents concurrent duplicate pending invitations for the same
``(tenant_id, lower(email))`` pair at the database level.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "09_pending_invitation_unique_index"
down_revision: str | None = "08_enable_rls_policies"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "uq_tenant_invitations_pending_tenant_email",
        "tenant_invitations",
        ["tenant_id", sa.text("lower(email)")],
        unique=True,
        postgresql_where=sa.text("accepted_at IS NULL AND revoked_at IS NULL"),
        sqlite_where=sa.text("accepted_at IS NULL AND revoked_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_tenant_invitations_pending_tenant_email", table_name="tenant_invitations")
