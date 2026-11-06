"""P4-1 eager-load gate: it must fail, not just log.

The gate used to append suspicious paths and unconditionally return True.
These tests pin the AST-level contract: a ``BaseService.get_multi`` call
through ``self`` or ``super()`` needs a statically non-empty ``eager_loads``
argument unless its module is explicitly exempt.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
VALIDATOR_PATH = REPO_ROOT / "scripts" / "perf-validation" / "isomorphism_validator.py"


@pytest.fixture(scope="module")
def validator() -> Any:
    spec = importlib.util.spec_from_file_location("eager_load_isomorphism_validator", VALIDATOR_PATH)
    assert spec is not None, f"cannot load {VALIDATOR_PATH}"
    assert spec.loader is not None, f"no loader for {VALIDATOR_PATH}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _violations(validator: Any, source: str, rel_path: str = "src/app/modules/demo/service.py", **kwargs: Any):
    return validator._find_eager_load_violations(ast.parse(source), rel_path, **kwargs)


def test_current_repository_passes_the_real_gate(validator: Any) -> None:
    import asyncio

    assert asyncio.run(validator.test_p4_1_eager_load_requirement()) is True


def test_missing_eager_loads_is_a_violation(validator: Any) -> None:
    source = """
class UserService(BaseService[User]):
    async def list(self):
        return await self.get_multi(db)
"""
    violations = _violations(validator, source)
    assert len(violations) == 1
    assert "missing eager_loads" in violations[0][1]


def test_empty_and_none_eager_loads_are_violations(validator: Any) -> None:
    source = """
class UserService(BaseService[User]):
    async def one(self):
        return await self.get_multi(db, eager_loads=[])

    async def two(self):
        return await self.get_multi(db, eager_loads=None)
"""
    violations = _violations(validator, source)
    assert len(violations) == 2
    assert all("empty/None" in reason for _, reason in violations)


def test_non_empty_literal_eager_loads_is_accepted(validator: Any) -> None:
    source = """
class UserService(BaseService[User]):
    async def list(self):
        return await self.get_multi(db, eager_loads=["tier"])
"""
    assert _violations(validator, source) == []


def test_crud_calls_are_out_of_scope(validator: Any) -> None:
    source = """
class UserService(BaseService[User]):
    async def list(self):
        return await self.crud.get_multi(db)

class Other:
    async def list(self):
        return await self.get_multi(db)
"""
    assert _violations(validator, source) == []


def test_super_call_is_in_scope(validator: Any) -> None:
    source = """
class UserService(BaseService[User]):
    async def list(self):
        return await super().get_multi(db)
"""
    violations = _violations(validator, source)
    assert len(violations) == 1


def test_indirect_subclass_is_in_scope(validator: Any) -> None:
    source = """
class Middle(BaseService[User]):
    pass

class UserService(Middle):
    async def list(self):
        return await self.get_multi(db)
"""
    assert len(_violations(validator, source)) == 1


def test_configured_relationships_must_be_present(validator: Any) -> None:
    source = """
class UserService(BaseService[User]):
    async def list(self):
        return await self.get_multi(db, eager_loads=["account"])
"""
    requirements = {"src/app/modules/demo/service.py": {"tier"}}
    violations = _violations(validator, source, requirements=requirements)
    assert len(violations) == 1
    assert "tier" in violations[0][1]


def test_dynamic_eager_loads_fail_when_requirements_are_configured(validator: Any) -> None:
    source = """
class UserService(BaseService[User]):
    async def list(self, relationships):
        return await self.get_multi(db, eager_loads=relationships)
"""
    requirements = {"src/app/modules/demo/service.py": {"tier"}}
    violations = _violations(validator, source, requirements=requirements)
    assert len(violations) == 1
    assert "not statically verifiable" in violations[0][1]


def test_exempt_module_is_skipped(validator: Any) -> None:
    source = """
class UserService(BaseService[User]):
    async def list(self):
        return await self.get_multi(db)
"""
    assert _violations(validator, source, exempt_modules={"src/app/modules/demo/service.py"}) == []
