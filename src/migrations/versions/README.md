# Versions

## Overview

This directory holds the 8 named Alembic origin layers that build the entire
PostgreSQL schema for the FastAPI SaaS application. Each module is one linear
revision in a single chain: foundation entities first, then authentication,
access control, billing, content/storage, AI features, observability, and
finally row level security enforcement. Revisions are descriptive layer names
(`01_foundation` … `08_enable_rls_policies`), never date-stamped.

## Interface

- `01_foundation.py:revision` — `01_foundation`; creates tables `tenants`,
  `tier`, `users`, and `post`. Seeds the system tenant
  (`00000000-0000-0000-0000-000000000000`) via a raw `INSERT ... ON CONFLICT
  DO NOTHING` in `01_foundation.py:upgrade()`.
- `02_authentication.py:revision` — `02_authentication`; creates
  `token_blacklist` (token column is `Text`, not `VARCHAR(500)`),
  `passkey_credentials`, `magic_links`, `mfa_methods`,
  `password_reset_tokens`, `email_verification_tokens`, `sso_settings`
  (host-level, no `tenant_id`), and `user_sso_connections`.
- `03_access_control.py:revision` — `03_access_control`; creates `permissions`,
  `roles`, `role_permissions`, `user_roles`, `api_keys` (`scopes` is `Text`,
  not JSONB), and `rate_limit`. Seeds the permission catalog by iterating the
  `Permission` enum from `src.app.core.rbac.permissions` at migration time;
  roles are created empty (no tenant exists yet).
- `04_billing.py:revision` — `04_billing`; creates `stripe_settings`,
  `subscription_plans`, `products`, `pricing`, `user_subscriptions`,
  `billing_records`, and `webhook_events` (claim/completion tracking with
  `claimed_by` / `claimed_at` / `completed_at`).
- `05_content_storage.py:revision` — `05_content_storage`; creates
  `storage_settings`, `files` (`storage_path` is `String(1024)`),
  `user_preferences` (quiet hours are `String(5)` "HH:MM", plus a one-way
  reconciliation `UPDATE` collapsing the legacy JSON email-notification flag
  into `email_notifications_enabled`), `feature_flags`, and
  `feature_flag_overrides`.
- `06_ai_features.py:revision` — `06_ai_features`; creates `ai_chat_sessions`,
  `ai_chat_messages` (role check constraint on `user` / `assistant` / `system`),
  `ai_settings` (temperature and max-token check constraints), and
  `ai_token_usage` (tenant/user/session all nullable).
- `07_observability.py:revision` — `07_observability`; creates `audit_logs`,
  `rls_audit_log`, `notifications` (status check constraint on `pending` /
  `sent` / `failed`), `email_template_overrides`, `webhook_endpoints`
  (`secret` is `NOT NULL`; `endpoint_metadata` avoids the reserved `metadata`
  attribute name), `webhook_deliveries`, `outbox_events`, and
  `idempotency_keys`.
- `08_enable_rls_policies.py:TENANT_TABLES` — the 34 tenant-scoped tables that
  receive RLS; `GLOBAL_TENANT_TABLES` is the frozenset
  `{"notifications", "ai_token_usage"}` of tables whose `tenant_id` is legally
  nullable. `08_enable_rls_policies.py:_tenant_read_predicate()` builds the
  read `USING` predicate (relaxed for global tables),
  `08_enable_rls_policies.py:_tenant_write_predicate()` always builds the
  strict `WITH CHECK` predicate, and `08_enable_rls_policies.py:upgrade()`
  installs the `auth` schema, `auth.current_tenant_id()`, `auth.bypass_rls()`,
  `tenant_isolation` / `bypass_rls` policies, and partial active-row indexes.
- Every module: `upgrade()` / `downgrade()` drop-side effects are declared in
  reverse dependency order; `down_revision` links form the linear chain
  `01_foundation` → … → `08_enable_rls_policies`.

## Invariants

- Linear chain: each layer's `down_revision` names the previous layer, so
  `alembic upgrade head` applies `01_foundation` through
  `08_enable_rls_policies` exactly once in order.
- Roles are created empty: `roles.tenant_id` is `NOT NULL` and no tenant
  exists before layer 1 runs, so seeding an admin role would break tenant
  isolation; operators grant permissions afterwards.
- RLS read/write predicates deliberately differ for globally-nullable tenant
  tables: reads admit `tenant_id IS NULL`, writes never do — global rows may
  only be written through the audited `auth.bypass_rls()` path.
- Schema drift guards are encoded in the migrations themselves (e.g.
  `token_blacklist.token` `Text` for raw refresh tokens,
  `api_keys.scopes` `Text` for the string read/write path,
  `files.storage_path` `String(1024)`, quiet hours `String(5)`), so ORM and
  database widths/nullability stay in parity.

## Side Effects

- DDL on the target PostgreSQL database: `CREATE TABLE` / `CREATE INDEX` /
  `CREATE POLICY` executed through Alembic `op` plus raw `op.execute(...)`
  SQL (GIN indexes, `auth` schema/functions, table and policy comments).
- Seed data written during upgrade: the system tenant row (layer 1) and the
  full permission catalog derived from the `Permission` enum (layer 3).
- One data reconciliation: layer 5's `UPDATE` on `user_preferences` folds
  legacy JSON email opt-outs into the `email_notifications_enabled` column.
- Downgrades drop tables, indexes, policies, functions, and the `auth`
  schema in reverse order; they do not delete rows from other layers.

## Verification

- Run: `uv run pytest`
