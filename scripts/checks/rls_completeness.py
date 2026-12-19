"""CI Gate (P3.3.4): Verify 100% RLS coverage across ORM models and (optionally) live PostgreSQL.

Static mode (default, runs everywhere without Postgres):
  - Loads all ORM models via ``src.app.models`` and ``08_enable_rls_policies.py``.
  - Asserts every ORM table is explicitly classified in either ``TENANT_TABLES``
    (protected by ENABLE + FORCE RLS) or ``GLOBAL_TABLES`` (explicit allowlist).
  - Asserts ``TENANT_TABLES`` and ``GLOBAL_TABLES`` are disjoint.
  - Asserts every ``TENANT_TABLE`` carries a ``tenant_id`` column and no
    ``GLOBAL_TABLE`` accidentally carries one.

Live PostgreSQL mode (``--live-db``):
  - Connects via ``settings.POSTGRES_URI`` (asyncpg/psycopg) and queries
    ``pg_class`` + ``pg_policies`` to assert every non-global table in ``public``
    has ``relrowsecurity = true``, ``relforcerowsecurity = true``, and a policy
    defining BOTH ``qual`` (USING) and ``with_check`` (WITH CHECK).
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_rls_migration():
    migration_path = REPO_ROOT / "src" / "migrations" / "versions" / "08_enable_rls_policies.py"
    spec = importlib.util.spec_from_file_location("migration_08_rls_completeness", migration_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_static_rls_completeness() -> list[str]:
    """Verify static ORM <-> 08_enable_rls_policies classification completeness."""
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / "src" / ".env", override=False)

    import src.app.models  # noqa: F401
    from src.app.core.db.database import Base

    m08 = _load_rls_migration()
    orm_tables = set(Base.metadata.tables)
    tenant_tables = set(m08.TENANT_TABLES)
    global_tables = set(m08.GLOBAL_TABLES)

    errors: list[str] = []

    overlap = sorted(tenant_tables & global_tables)
    if overlap:
        errors.append(f"Tables listed in BOTH TENANT_TABLES and GLOBAL_TABLES: {overlap}")

    unclassified = sorted(orm_tables - (tenant_tables | global_tables))
    if unclassified:
        errors.append(
            "ORM tables missing from both TENANT_TABLES and GLOBAL_TABLES "
            f"(add to TENANT_TABLES for FORCE RLS or document in GLOBAL_TABLES): {unclassified}"
        )

    stale_tenant = sorted(tenant_tables - orm_tables)
    if stale_tenant:
        errors.append(f"TENANT_TABLES references non-existent ORM tables: {stale_tenant}")

    stale_global = sorted(global_tables - orm_tables)
    if stale_global:
        errors.append(f"GLOBAL_TABLES references non-existent ORM tables: {stale_global}")

    missing_tid = sorted(t for t in (tenant_tables & orm_tables) if "tenant_id" not in Base.metadata.tables[t].columns)
    if missing_tid:
        errors.append(f"TENANT_TABLES entries lacking tenant_id column: {missing_tid}")

    leaked_tid = sorted(t for t in (global_tables & orm_tables) if "tenant_id" in Base.metadata.tables[t].columns)
    if leaked_tid:
        errors.append(f"GLOBAL_TABLES entries unexpectedly carrying tenant_id column: {leaked_tid}")

    return errors


async def check_live_postgres_rls() -> list[str]:
    """Query pg_class + pg_policies on live PostgreSQL to verify FORCE RLS + USING/WITH CHECK."""
    from sqlalchemy import text

    from src.app.core.db.database import get_async_engine

    m08 = _load_rls_migration()
    global_tables = set(m08.GLOBAL_TABLES) | {"alembic_version"}

    engine = get_async_engine()
    errors: list[str] = []
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    """
                    SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relkind = 'r'
                    ORDER BY c.relname
                    """
                )
            )
        ).all()

        policy_rows = (
            await conn.execute(
                text(
                    """
                    SELECT tablename, policyname, qual, with_check
                    FROM pg_policies
                    WHERE schemaname = 'public'
                    """
                )
            )
        ).all()

    policies_by_table: dict[str, list[tuple[str, str | None, str | None]]] = {}
    for tablename, policyname, qual, with_check in policy_rows:
        policies_by_table.setdefault(tablename, []).append((policyname, qual, with_check))

    for table_name, rls_enabled, rls_forced in rows:
        if table_name in global_tables:
            continue
        if not rls_enabled:
            errors.append(f"PostgreSQL table '{table_name}' does NOT have ENABLE ROW LEVEL SECURITY")
        if not rls_forced:
            errors.append(f"PostgreSQL table '{table_name}' does NOT have FORCE ROW LEVEL SECURITY")
        table_policies = policies_by_table.get(table_name, [])
        if not table_policies:
            errors.append(f"PostgreSQL table '{table_name}' has NO RLS policies")
            continue
        has_using_and_check = any(bool(q) and bool(wc) for _, q, wc in table_policies)
        if not has_using_and_check:
            errors.append(
                f"PostgreSQL table '{table_name}' has no policy defining both USING and WITH CHECK"
            )

    await engine.dispose()
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify RLS completeness across ORM and PostgreSQL.")
    parser.add_argument(
        "--live-db",
        action="store_true",
        help="Also verify pg_class (ENABLE+FORCE RLS) and pg_policies (USING+WITH CHECK) on live PostgreSQL.",
    )
    args = parser.parse_args()

    errors = check_static_rls_completeness()
    if args.live_db and not errors:
        errors.extend(asyncio.run(check_live_postgres_rls()))

    if errors:
        print("rls_completeness: FAILED", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    m08 = _load_rls_migration()
    print(
        f"rls_completeness: OK ({len(m08.TENANT_TABLES)} TENANT_TABLES with FORCE RLS, "
        f"{len(m08.GLOBAL_TABLES)} explicit GLOBAL_TABLES, 0 unclassified)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
