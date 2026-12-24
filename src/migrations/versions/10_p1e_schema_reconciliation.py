"""Reconcile multi-org constraints, case-insensitive uniques, defaults, and RLS search_path (P1-E 37.3 & 37.4).

Revision ID: 10_p1e_schema_reconciliation
Revises: 09_pending_invitation_unique_index
Create Date: 2026-12-24

Changes:
- Replace global unique index on ``ai_settings.user_id`` with per-tenant
  ``UniqueConstraint("tenant_id", "user_id", name="uq_ai_settings_tenant_user")``.
- Replace case-sensitive ``uq_user_email_tenant`` and ``uq_user_username_tenant``
  with case-insensitive partial unique indexes on ``lower(email)`` / ``lower(username)``.
- Add case-insensitive unique index ``uq_tenants_lower_slug`` on ``tenants(lower(slug))``.
- Add partial unique index ``uq_tenant_memberships_user_default`` on
  ``tenant_memberships(user_id) WHERE is_default = true``.
- Align server defaults with ORM models: ``users.is_active=false``,
  ``sso_settings.is_enabled=true``, ``ai_settings.model='gemma3'``, ``ai_settings.max_tokens=2048``.
- Pin ``SET search_path = pg_catalog, auth`` on ``SECURITY DEFINER`` RLS helper functions.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "10_p1e_schema_reconciliation"
down_revision: str | None = "09_pending_invitation_unique_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. ai_settings: (tenant_id, user_id) instead of global unique user_id
    op.drop_index("ix_ai_settings_user_id", table_name="ai_settings")
    op.create_index("ix_ai_settings_user_id", "ai_settings", ["user_id"], unique=False)
    op.create_unique_constraint("uq_ai_settings_tenant_user", "ai_settings", ["tenant_id", "user_id"])

    # 2. users: case-insensitive partial unique indexes on lower(email) and lower(username)
    op.drop_index("uq_user_email_tenant", table_name="users")
    op.create_index(
        "uq_user_email_tenant",
        "users",
        [sa.text("lower(email)"), "tenant_id"],
        unique=True,
        postgresql_where=sa.text("is_deleted = false"),
    )
    op.drop_index("uq_user_username_tenant", table_name="users")
    op.create_index(
        "uq_user_username_tenant",
        "users",
        [sa.text("lower(username)"), "tenant_id"],
        unique=True,
        postgresql_where=sa.text("is_deleted = false"),
    )

    # 3. tenants: case-insensitive unique slug
    op.create_index("uq_tenants_lower_slug", "tenants", [sa.text("lower(slug)")], unique=True)

    # 4. tenant_memberships: at most one default workspace per user
    op.create_index(
        "uq_tenant_memberships_user_default",
        "tenant_memberships",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("is_default = true"),
        sqlite_where=sa.text("is_default = 1"),
    )

    # 5. Reconcile ORM vs migration server defaults
    op.alter_column("users", "is_active", existing_type=sa.Boolean(), server_default=sa.text("false"))
    op.alter_column("sso_settings", "is_enabled", existing_type=sa.Boolean(), server_default=sa.text("true"))
    op.alter_column("ai_settings", "model", existing_type=sa.String(length=128), server_default=sa.text("'gemma3'"))
    op.alter_column("ai_settings", "max_tokens", existing_type=sa.Integer(), server_default=sa.text("2048"))

    # 6. Pin search_path on SECURITY DEFINER RLS helper functions
    op.execute(
        """
        CREATE OR REPLACE FUNCTION auth.current_tenant_id()
        RETURNS UUID
        LANGUAGE plpgsql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, auth
        AS $$
        BEGIN
            RETURN NULLIF(current_setting('app.current_tenant_id', true), '')::UUID;
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION auth.bypass_rls()
        RETURNS BOOLEAN
        LANGUAGE plpgsql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, auth
        AS $$
        BEGIN
            RETURN current_setting('app.bypass_rls', true) = 'true';
        EXCEPTION WHEN OTHERS THEN
            RETURN false;
        END;
        $$;
        """
    )


def downgrade() -> None:
    op.alter_column("ai_settings", "max_tokens", existing_type=sa.Integer(), server_default=sa.text("4096"))
    op.alter_column("ai_settings", "model", existing_type=sa.String(length=128), server_default=sa.text("'gpt-4'"))
    op.alter_column("sso_settings", "is_enabled", existing_type=sa.Boolean(), server_default=sa.text("false"))
    op.alter_column("users", "is_active", existing_type=sa.Boolean(), server_default=sa.text("true"))

    op.drop_index("uq_tenant_memberships_user_default", table_name="tenant_memberships")
    op.drop_index("uq_tenants_lower_slug", table_name="tenants")

    op.drop_index("uq_user_username_tenant", table_name="users")
    op.create_index(
        "uq_user_username_tenant",
        "users",
        ["username", "tenant_id"],
        unique=True,
        postgresql_where=sa.text("is_deleted = false"),
    )
    op.drop_index("uq_user_email_tenant", table_name="users")
    op.create_index(
        "uq_user_email_tenant",
        "users",
        ["email", "tenant_id"],
        unique=True,
        postgresql_where=sa.text("is_deleted = false"),
    )

    op.drop_constraint("uq_ai_settings_tenant_user", "ai_settings", type_="unique")
    op.drop_index("ix_ai_settings_user_id", table_name="ai_settings")
    op.create_index("ix_ai_settings_user_id", "ai_settings", ["user_id"], unique=True)
