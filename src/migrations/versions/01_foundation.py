"""Layer 1: Foundation - Core entities that everything else depends on

Revision ID: 01_foundation
Revises: None
Create Date: 2026-01-30

Tables: tenants, tier, users
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "01_foundation"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ===== TENANTS =====
    op.create_table(
        "tenants",
        sa.Column("id", sa.UUID(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("storage_usage_bytes", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("file_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenants")),
    )
    op.create_index("ix_tenants_slug", "tenants", ["slug"], unique=True)
    # P1-E (37.3): Enforce case-insensitive slug uniqueness at the DB level
    # (replaces the superseded non-unique idx_tenants_slug_lower).
    op.create_index("uq_tenants_lower_slug", "tenants", [sa.text("lower(slug)")], unique=True)

    # Seed system tenant (id: 00000000-0000-0000-0000-000000000000) for system-level audit logs and RLS bypass.
    # P0.2: is_active=false so it can never be routed as a live HTTP tenant while
    # preserving FK referential integrity for system-level audit_logs rows.
    op.execute(
        """
        INSERT INTO tenants (id, name, slug, is_active, created_at, updated_at)
        VALUES (
            '00000000-0000-0000-0000-000000000000'::UUID,
            'System',
            'system',
            false,
            now(),
            now()
        )
        ON CONFLICT (id) DO NOTHING;
        """
    )
    # ===== TIER =====
    op.create_table(
        "tier",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tier")),
        sa.UniqueConstraint("name", name=op.f("uq_tier_name")),
    )

    # ===== USER =====
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("tier_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("username", sa.String(length=50), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("hashed_password", sa.String(length=255), nullable=False),
        sa.Column("uuid", sa.UUID(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("profile_image_url", sa.String(length=500), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("token_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_superuser", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_email_verified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("uuid", name=op.f("uq_users_uuid")),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name=op.f("fk_user_tenant_id"), ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tier_id"], ["tier.id"], name=op.f("fk_user_tier_id"), ondelete="SET NULL"),
    )
    # Tenant-scoped case-insensitive partial unique indexes matching `users/models.py __table_args__`.
    # The `WHERE is_deleted = false` clause lets soft-deleted users re-register
    # with the same email or username.
    op.create_index(
        "uq_user_email_tenant",
        "users",
        [sa.text("lower(email)"), "tenant_id"],
        unique=True,
        postgresql_where=sa.text("is_deleted = false"),
    )
    op.create_index(
        "uq_user_username_tenant",
        "users",
        [sa.text("lower(username)"), "tenant_id"],
        unique=True,
        postgresql_where=sa.text("is_deleted = false"),
    )
    op.create_index("ix_users_tenant_id", "users", ["tenant_id"])
    op.create_index("ix_users_tier_id", "users", ["tier_id"])
    op.create_index("ix_users_email", "users", ["email"])
    op.create_index("ix_users_username", "users", ["username"])
    op.create_index("ix_users_is_deleted", "users", ["is_deleted"])
    op.create_index("idx_users_tenant_email", "users", ["tenant_id", "email"])
    op.create_index("idx_users_tenant_username", "users", ["tenant_id", "username"])
    op.create_index("idx_users_tenant_deleted", "users", ["tenant_id", "is_deleted"])
    # Functional indexes for case-insensitive lookups (auth queries use lower(col) = param)
    op.create_index("idx_users_tenant_lower_email", "users", ["tenant_id", sa.text("lower(email)")])
    op.create_index("idx_users_lower_username", "users", [sa.text("lower(username)")])


def downgrade() -> None:
    op.drop_table("users")
    op.drop_table("tier")
    op.drop_table("tenants")
