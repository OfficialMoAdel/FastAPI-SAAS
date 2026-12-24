"""Layer 3: Access Control - RBAC, API access, and rate limiting

Revision ID: 03_access_control
Revises: 02_authentication
Create Date: 2026-01-30

Tables: permissions, roles, role_permissions, user_roles, api_keys, rate_limit

Roles are created EMPTY on purpose. `roles.tenant_id` is NOT NULL and a
migration runs before any tenant exists, so seeding an admin role here would
either invent a tenant-blind role (breaking isolation) or fail outright.
Operators grant per-role permissions afterwards via
`src/scripts/grant_tasks_manage.py`.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "03_access_control"
down_revision: str | None = "02_authentication"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ===== PERMISSIONS =====
    op.create_table(
        "permissions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_permissions")),
    )
    op.create_index("ix_permissions_id", "permissions", ["id"])
    op.create_index("ix_permissions_slug", "permissions", ["slug"], unique=True)

    # Seeds the permission catalog.
    #
    # Derives permission slugs from the enum in `src/app/core/rbac/permissions.py`
    # at migration time instead of using a hardcoded list. This prevents catalog
    # drift, which previously left new enum permissions ungrantable.
    #
    # Roles are created empty below, so this ensures all declared permissions are
    # available for operators to grant from a clean database.
    # P1-E (37.4): Use --sql offline-safe SQL statements via op.execute() so
    # `alembic upgrade head --sql` works cleanly without a live DB bind.
    from src.app.core.rbac.permissions import Permission as _PermissionEnum

    for _perm in _PermissionEnum:
        _slug = _perm.value.replace("'", "''")
        _desc = _perm.name.replace("_", " ").title().replace("'", "''")
        op.execute(
            f"INSERT INTO permissions (slug, description) VALUES ('{_slug}', '{_desc}') ON CONFLICT (slug) DO NOTHING"
        )

    # ===== ROLES =====
    op.create_table(
        "roles",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column("is_system", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_roles")),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name=op.f("fk_roles_tenant_id"), ondelete="CASCADE"),
    )
    op.create_index("ix_roles_id", "roles", ["id"])
    op.create_index("ix_roles_tenant_id", "roles", ["tenant_id"])
    op.create_unique_constraint("uq_role_tenant_name", "roles", ["tenant_id", "name"])

    # ===== ROLE_PERMISSIONS =====
    op.create_table(
        "role_permissions",
        sa.Column("role_id", sa.Integer(), nullable=False),
        sa.Column("permission_id", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("role_id", "permission_id", name=op.f("pk_role_permissions")),
        sa.ForeignKeyConstraint(
            ["role_id"], ["roles.id"], name=op.f("fk_role_permissions_role_id"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["permission_id"], ["permissions.id"], name=op.f("fk_role_permissions_permission_id"), ondelete="CASCADE"
        ),
    )
    op.create_index("ix_role_permissions_permission_id", "role_permissions", ["permission_id"])

    # ===== USER_ROLES =====
    op.create_table(
        "user_roles",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("role_id", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "tenant_id", "role_id", name=op.f("pk_user_roles")),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_user_roles_user_id"), ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_user_roles_tenant_id"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["role_id"], ["roles.id"], name=op.f("fk_user_roles_role_id"), ondelete="CASCADE"),
    )
    op.create_index("ix_user_roles_tenant_id", "user_roles", ["tenant_id"])
    op.create_index("ix_user_roles_role_id", "user_roles", ["role_id"])
    op.create_index("idx_user_roles_tenant_user", "user_roles", ["tenant_id", "user_id"])
    op.create_index("idx_user_roles_role_tenant", "user_roles", ["role_id", "tenant_id"])
    op.create_index("idx_user_roles_user_role", "user_roles", ["user_id", "role_id"])

    # ===== TENANT_INVITATIONS (P1.7.1) =====
    op.create_table(
        "tenant_invitations",
        sa.Column("id", sa.UUID(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("role_id", sa.Integer(), nullable=True),
        sa.Column("invited_by_user_id", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenant_invitations")),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_tenant_invitations_tenant_id"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["role_id"], ["roles.id"], name=op.f("fk_tenant_invitations_role_id"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["invited_by_user_id"],
            ["users.id"],
            name=op.f("fk_tenant_invitations_invited_by_user_id"),
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_tenant_invitations_tenant_id", "tenant_invitations", ["tenant_id"])
    op.create_index("ix_tenant_invitations_email", "tenant_invitations", ["email"])
    op.create_index("ix_tenant_invitations_role_id", "tenant_invitations", ["role_id"])
    op.create_index("ix_tenant_invitations_invited_by_user_id", "tenant_invitations", ["invited_by_user_id"])
    op.create_index("ix_tenant_invitations_token_hash", "tenant_invitations", ["token_hash"], unique=True)
    op.create_index("idx_tenant_invitations_tenant_email", "tenant_invitations", ["tenant_id", "email"])
    # P1-5 (11.3): Prevent concurrent duplicate pending invitations for the
    # same (tenant_id, lower(email)) pair at the database level.
    op.create_index(
        "uq_tenant_invitations_pending_tenant_email",
        "tenant_invitations",
        ["tenant_id", sa.text("lower(email)")],
        unique=True,
        postgresql_where=sa.text("accepted_at IS NULL AND revoked_at IS NULL"),
        sqlite_where=sa.text("accepted_at IS NULL AND revoked_at IS NULL"),
    )

    # ===== TENANT_MEMBERSHIPS (P4.4.4: Multi-Org Membership) =====
    op.create_table(
        "tenant_memberships",
        sa.Column("id", sa.UUID(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("role_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default=sa.text("'active'")),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("joined_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenant_memberships")),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_tenant_memberships_tenant_id"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_tenant_memberships_user_id"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["role_id"], ["roles.id"], name=op.f("fk_tenant_memberships_role_id"), ondelete="SET NULL"
        ),
        sa.UniqueConstraint("tenant_id", "user_id", name="uq_tenant_memberships_tenant_user"),
        sa.CheckConstraint("status IN ('active', 'suspended', 'revoked')", name="ck_tenant_memberships_status_valid"),
    )
    op.create_index("ix_tenant_memberships_role_id", "tenant_memberships", ["role_id"])
    op.create_index("idx_tenant_memberships_user_status", "tenant_memberships", ["user_id", "status"])
    op.create_index("idx_tenant_memberships_tenant_status", "tenant_memberships", ["tenant_id", "status"])
    # P1-E (37.3): Guarantee at most one default workspace per user.
    op.create_index(
        "uq_tenant_memberships_user_default",
        "tenant_memberships",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("is_default = true"),
        sqlite_where=sa.text("is_default = 1"),
    )

    # ===== API_KEYS =====
    op.create_table(
        "api_keys",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        # api_keys.key_prefix is String(8) on the ORM
        # (api_keys/models.py, KEY_PREFIX_LENGTH = 8). This layer said 10, so a
        # migrated database had a wider column than the code that fills it. Every
        # generated prefix fits both, so nothing has broken; the fix is that the
        # schema stops claiming something the model does not (FastAPI_saas-vthy).
        sa.Column("key_prefix", sa.String(length=8), nullable=False),
        sa.Column("hashed_key", sa.String(length=255), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "valid_from",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp when key becomes valid for grace period rotation",
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        # `api_keys.scopes` uses Text to match the ORM (api_keys/models.py) and the
        # application's string-based read/write path. The service layer stores it via
        # `json_dumps` and reads it with `json_loads` (service.py:652).
        #
        # Declaring this as JSONB (FastAPI_saas-vthy) caused asyncpg to return a list,
        # breaking `json_loads` and failing API-key authentication with a 500 error.
        # Text ensures the ORM reads a string, keeping the validation path intact.
        # Since nothing queries scopes as JSON, JSONB offered no benefit.
        sa.Column("scopes", sa.Text(), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_keys")),
        sa.UniqueConstraint("name", "tenant_id", name="uq_api_key_name_tenant"),
        sa.UniqueConstraint("hashed_key", name=op.f("uq_api_keys_hashed_key")),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_api_keys_user_id"), ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name=op.f("fk_api_keys_tenant_id"), ondelete="CASCADE"),
    )
    op.create_index("ix_api_keys_user_id", "api_keys", ["user_id"])
    op.create_index("idx_api_keys_tenant_active", "api_keys", ["tenant_id", "is_active"])

    # ===== RATE_LIMIT =====
    op.create_table(
        "rate_limit",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tier_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("path", sa.String(length=255), nullable=False),
        sa.Column("limit", sa.Integer(), nullable=False),
        sa.Column("period", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rate_limit")),
        sa.ForeignKeyConstraint(["tier_id"], ["tier.id"], name=op.f("fk_rate_limit_tier_id"), ondelete="CASCADE"),
        sa.CheckConstraint('"limit" > 0', name=op.f("ck_rate_limit_limit_positive")),
        sa.CheckConstraint("period > 0", name=op.f("ck_rate_limit_period_positive")),
        sa.UniqueConstraint("name", name=op.f("uq_rate_limit_name")),
        sa.UniqueConstraint("tier_id", "path", name="uq_rate_limit_tier_path"),
    )
    op.create_index("ix_rate_limit_tier_id", "rate_limit", ["tier_id"])


def downgrade() -> None:
    op.drop_table("rate_limit")
    op.drop_table("api_keys")
    op.drop_table("tenant_memberships")
    op.drop_table("tenant_invitations")
    op.drop_table("user_roles")
    op.drop_table("role_permissions")
    op.drop_table("roles")
    op.drop_table("permissions")
