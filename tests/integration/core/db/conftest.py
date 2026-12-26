"""Expose RLS integration fixtures for PostgreSQL FORCE-RLS tests (Wave 1 P1-2 / R2-55).

Re-exported directly rather than via ``pytest_plugins`` because pytest 8 forbids
``pytest_plugins`` in non-top-level conftest files, and scoping these fixtures
to ``tests/integration/core/db/`` avoids shadowing ``test_tenants`` in other suites.
"""

from tests.integration.conftest_rls import (
    rls_bypass,
    rls_context,
    test_posts,
    test_tenants,
    test_users,
)

__all__ = [
    "rls_bypass",
    "rls_context",
    "test_posts",
    "test_tenants",
    "test_users",
]
