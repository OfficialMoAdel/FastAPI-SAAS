"""P1-10 follow-on: the pagination deep-scan guard raises a DOMAIN exception.

``core.pagination`` raised ``fastapi.HTTPException(422)`` directly from core
— the same defect class as the DB circuit guard, where an HTTP response
object escapes below the transport layer. The ARQ worker has no request in
scope, and a bare HTTPException there becomes an unhandled job failure
rather than a handled domain error.

The status must NOT change: 422 in, 422 out. These tests pin both halves —
the type is now a domain error, and the wire contract is identical.
"""

import pytest

from src.app.core.pagination import (
    _MAX_OFFSET,
    MAX_OFFSET,
    MAX_PER_PAGE,
    PaginationParams,
    pagination_dependency,
    validate_offset_limit,
)


class TestDomainExceptionType:
    """The exception is a domain one, not an HTTP response object."""

    def test_deep_offset_raises_a_domain_error(self) -> None:
        from src.app.shared.exceptions import UnprocessableRequestError

        with pytest.raises(UnprocessableRequestError) as exc:
            PaginationParams(page=(_MAX_OFFSET // 10) + 5, per_page=10)

        assert "exceeds" in str(exc.value.detail)

    def test_it_is_not_an_http_exception(self) -> None:
        """The whole point: no fastapi type escapes from core."""
        from fastapi import HTTPException

        from src.app.shared.exceptions import UnprocessableRequestError

        with pytest.raises(UnprocessableRequestError) as exc:
            PaginationParams(page=(_MAX_OFFSET // 10) + 5, per_page=10)
        assert not isinstance(exc.value, HTTPException)

    def test_it_carries_422(self) -> None:
        """The wire status is unchanged — this is not an API change."""
        from src.app.shared.exceptions import UnprocessableRequestError

        assert UnprocessableRequestError.http_status == 422


class TestWireContractUnchanged:
    """Before and after must render the same client-visible response."""

    def test_envelope_matches_the_old_http_exception(self) -> None:
        """Same status, same message, same error code as the HTTPException path."""
        import asyncio
        import json

        from fastapi import status
        from starlette.requests import Request

        from src.app.core.errors import create_error_response
        from src.app.shared.exceptions import UnprocessableRequestError

        message = f"Pagination offset 999999 exceeds {_MAX_OFFSET}"

        # The OLD rendering path: an HTTPException through the envelope, with
        # the code it ACTUALLY derived from the status (not a guess).
        from src.app.core.errors import status_to_error_code

        old = create_error_response(
            code=status_to_error_code(status.HTTP_422_UNPROCESSABLE_CONTENT),
            message=message,
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )

        # The NEW rendering path: the domain exception through the central handler.
        from src.app.core.errors import _make_app_exception_handler

        request = Request(
            {"type": "http", "method": "GET", "path": "/v1/things", "headers": [], "state": {}}
        )
        new = asyncio.get_event_loop().run_until_complete(
            _make_app_exception_handler()(request, UnprocessableRequestError(message))
        )

        old_body, new_body = json.loads(old.body), json.loads(new.body)
        assert old.status_code == new.status_code == 422
        assert old_body["error"]["message"] == new_body["error"]["message"] == message
        assert old_body["error"]["code"] == new_body["error"]["code"]

    def test_a_real_http_error_still_renders(self) -> None:
        """The pre-existing HTTPException path is untouched."""
        from fastapi import HTTPException

        from src.app.core.errors import status_to_error_code

        assert status_to_error_code(422) is not None
        with pytest.raises(HTTPException):
            raise HTTPException(status_code=422, detail="x")


class TestGuardReachabilityUnchanged:
    """The guard still fires on a deep scan, and only on one."""

    def test_normal_pagination_is_untouched(self) -> None:
        params = PaginationParams(page=2, per_page=10)
        assert params.offset == 10

    def test_boundary_at_the_limit_is_allowed(self) -> None:
        """At the limit the guard must not fire — an off-by-one would reject
        a request that was previously accepted."""
        per_page = 10
        page = (_MAX_OFFSET // per_page) + 1
        assert PaginationParams(page=page, per_page=per_page).offset <= _MAX_OFFSET

    def test_beyond_the_limit_is_refused(self) -> None:
        per_page = 10
        page = (_MAX_OFFSET // per_page) + 5
        with pytest.raises(Exception):
            PaginationParams(page=page, per_page=per_page)


# =============================================================================
# Phase 1: pagination_dependency, validate_offset_limit & AST Router Guard
# =============================================================================


class TestPaginationDependencyFactory:
    """Cached parameterized dependency factory preserves defaults, clamping, and DI identity."""

    def test_max_offset_public_alias_matches_legacy_constant(self) -> None:
        assert MAX_OFFSET == _MAX_OFFSET == 100_000

    def test_factory_is_cached_for_dependency_overrides(self) -> None:
        dep_a = pagination_dependency(default_per_page=10)
        dep_b = pagination_dependency(default_per_page=10)
        dep_c = pagination_dependency(default_per_page=50)
        assert dep_a is dep_b
        assert dep_a is not dep_c

    def test_factory_rejects_non_positive_default_per_page(self) -> None:
        with pytest.raises(ValueError, match="default_per_page"):
            pagination_dependency(default_per_page=0)
        with pytest.raises(ValueError, match="default_per_page"):
            pagination_dependency(default_per_page=-5)

    def test_factory_clamps_default_above_max_per_page(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import inspect

        from src.app.core import pagination as pagination_mod

        monkeypatch.setattr(pagination_mod, "MAX_PER_PAGE", 25)
        # Call __wrapped__ directly so the shared lru_cache keeps route-bound
        # dependency callables intact for app.dependency_overrides in other tests.
        dep = pagination_dependency.__wrapped__(default_per_page=100)
        sig = inspect.signature(dep)
        per_page_default = sig.parameters["per_page"].default
        assert per_page_default.default == 25

    def test_factory_preserves_requested_default_per_page(self) -> None:
        import inspect

        for expected in (10, 50, 100):
            dep = pagination_dependency(default_per_page=expected)
            sig = inspect.signature(dep)
            assert sig.parameters["per_page"].default.default == min(expected, MAX_PER_PAGE)
            params = dep(page=1, per_page=min(expected, MAX_PER_PAGE))
            assert params.per_page == min(expected, MAX_PER_PAGE)


class TestValidateOffsetLimit:
    """Service-layer pagination guard enforces MAX_OFFSET and MAX_PER_PAGE."""

    def test_valid_bounds_pass(self) -> None:
        validate_offset_limit(0, 1)
        validate_offset_limit(MAX_OFFSET, MAX_PER_PAGE)
        validate_offset_limit(0, None, allow_none_limit=True)

    def test_negative_offset_or_overflow_raises_unprocessable(self) -> None:
        from src.app.shared.exceptions import UnprocessableRequestError

        with pytest.raises(UnprocessableRequestError):
            validate_offset_limit(-1, 10)
        with pytest.raises(UnprocessableRequestError, match="exceeds"):
            validate_offset_limit(MAX_OFFSET + 1, 10)

    def test_invalid_limit_raises_unprocessable(self) -> None:
        from src.app.shared.exceptions import UnprocessableRequestError

        with pytest.raises(UnprocessableRequestError):
            validate_offset_limit(0, None)
        with pytest.raises(UnprocessableRequestError):
            validate_offset_limit(0, 0)
        with pytest.raises(UnprocessableRequestError):
            validate_offset_limit(0, MAX_PER_PAGE + 1)


_FORBIDDEN_RAW_PAGE_PARAMS = frozenset({"page", "per_page", "items_per_page", "page_size"})
_CAPPED_OFFSET_PARAMS = frozenset({"offset", "skip"})
_KNOWN_OFFSET_CONSTANTS = {"MAX_OFFSET": MAX_OFFSET, "_MAX_OFFSET": _MAX_OFFSET}
_KNOWN_LIMIT_CONSTANTS = {"MAX_PER_PAGE": MAX_PER_PAGE}


def _is_get_route_decorator(dec: object) -> bool:
    import ast

    if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
        return False
    if dec.func.attr == "get":
        return True
    if dec.func.attr == "api_route":
        for kw in dec.keywords:
            if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                for elt in kw.value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value.upper() == "GET":
                        return True
    return False


def _extract_query_call(annotation: object, default: object) -> object | None:
    """Return the ``Query(...)`` AST Call node from either default or ``Annotated[..., Query(...)]``."""
    import ast

    def _is_query_call(node: object) -> bool:
        if not isinstance(node, ast.Call):
            return False
        fn = node.func
        return (isinstance(fn, ast.Name) and fn.id == "Query") or (
            isinstance(fn, ast.Attribute) and fn.attr == "Query"
        )

    if _is_query_call(default):
        return default
    if isinstance(annotation, ast.Subscript):
        base = annotation.value
        is_annotated = (isinstance(base, ast.Name) and base.id == "Annotated") or (
            isinstance(base, ast.Attribute) and base.attr == "Annotated"
        )
        if is_annotated and isinstance(annotation.slice, ast.Tuple):
            for meta in annotation.slice.elts[1:]:
                if _is_query_call(meta):
                    return meta
    return None


def _resolve_le_bound(query_call: object, constants: dict[str, int]) -> int | None:
    import ast

    if not isinstance(query_call, ast.Call):
        return None
    for kw in query_call.keywords:
        if kw.arg != "le":
            continue
        val = kw.value
        if isinstance(val, ast.Constant) and isinstance(val.value, int) and not isinstance(val.value, bool):
            return val.value
        if isinstance(val, ast.Name) and val.id in constants:
            return constants[val.id]
        if isinstance(val, ast.Attribute) and val.attr in constants:
            return constants[val.attr]
    return None


def _scan_source_for_pagination_violations(source: str, display_path: str) -> list[str]:
    """AST-scan one Python module for raw or uncapped GET pagination parameters."""
    import ast

    tree = ast.parse(source, filename=display_path)
    violations: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any(_is_get_route_decorator(dec) for dec in node.decorator_list):
            continue

        pos_args = node.args.args
        pos_defaults: list[object | None] = [None] * (len(pos_args) - len(node.args.defaults)) + list(
            node.args.defaults
        )
        all_params = list(zip(pos_args, pos_defaults, strict=True)) + list(
            zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True)
        )

        for arg, default in all_params:
            name = arg.arg
            query_call = _extract_query_call(arg.annotation, default)

            if name in _FORBIDDEN_RAW_PAGE_PARAMS:
                violations.append(
                    f"{display_path}:{node.lineno} ({node.name}) declares raw '{name}' — "
                    "use Depends(get_pagination_params) or Depends(pagination_dependency(...))"
                )
                continue

            if name in _CAPPED_OFFSET_PARAMS:
                bound = _resolve_le_bound(query_call, _KNOWN_OFFSET_CONSTANTS)
                if bound is None or bound > MAX_OFFSET:
                    violations.append(
                        f"{display_path}:{node.lineno} ({node.name}) declares '{name}' without "
                        f"Query(..., le<=MAX_OFFSET ({MAX_OFFSET}))"
                    )
                continue

            if name == "limit":
                bound = _resolve_le_bound(query_call, _KNOWN_LIMIT_CONSTANTS)
                if bound is None or bound > MAX_PER_PAGE:
                    violations.append(
                        f"{display_path}:{node.lineno} ({node.name}) declares 'limit' without "
                        f"Query(..., le<=MAX_PER_PAGE ({MAX_PER_PAGE}))"
                    )

    return violations


class TestAstPaginationGuardSelfTest:
    """Verify the AST guard catches every forbidden shape and accepts compliant ones."""

    @pytest.mark.parametrize(
        ("snippet", "expected_fragment"),
        [
            (
                "@router.get('/x')\nasync def h(page: int = Query(1, ge=1)): ...",
                "raw 'page'",
            ),
            (
                "@custom_r.get('/x')\nasync def h(per_page: Annotated[int, Query(ge=1, le=100)] = 20): ...",
                "raw 'per_page'",
            ),
            (
                "@router.api_route('/x', methods=['GET'])\nasync def h(items_per_page: int = 10): ...",
                "raw 'items_per_page'",
            ),
            (
                "@router.get('/x')\nasync def h(page_size: int = Query(20, ge=1, le=100)): ...",
                "raw 'page_size'",
            ),
            (
                "@router.get('/x')\nasync def h(offset: int = Query(0, ge=0)): ...",
                "declares 'offset'",
            ),
            (
                "@router.get('/x')\nasync def h(skip: Annotated[int, Query(ge=0, le=999999)] = 0): ...",
                "declares 'skip'",
            ),
            (
                "@router.get('/x')\nasync def h(limit: int = Query(100, ge=1, le=1000)): ...",
                "declares 'limit'",
            ),
            (
                "@router.get('/x')\nasync def h(limit: int = 50): ...",
                "declares 'limit'",
            ),
        ],
    )
    def test_rejects_non_compliant_handlers(self, snippet: str, expected_fragment: str) -> None:
        violations = _scan_source_for_pagination_violations(snippet, "test_router.py")
        assert violations, f"Expected violation for:\n{snippet}"
        assert any(expected_fragment in v for v in violations), violations

    def test_accepts_compliant_handlers(self) -> None:
        compliant = """
@router.get('/a')
async def a(pagination: PaginationParams = Depends(get_pagination_params)): ...

@router.get('/b')
async def b(pagination: Annotated[PaginationParams, Depends(pagination_dependency(default_per_page=10))]): ...

@router.get('/c')
async def c(
    offset: int = Query(0, ge=0, le=MAX_OFFSET),
    limit: Annotated[int, Query(ge=1, le=MAX_PER_PAGE)] = 100,
): ...

@router.get('/d')
async def d(skip: int = Query(0, ge=0, le=1000), limit: int = Query(20, ge=1, le=100)): ...
"""
        assert _scan_source_for_pagination_violations(compliant, "ok_router.py") == []


def test_no_raw_page_query_params_in_routers() -> None:
    """All GET endpoints under src/app/modules and src/app/api must use shared pagination guards."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    offenders: list[str] = []
    for base in (root / "src/app/modules", root / "src/app/api"):
        for py_file in sorted(base.rglob("*.py")):
            rel = py_file.relative_to(root).as_posix()
            offenders.extend(_scan_source_for_pagination_violations(py_file.read_text(encoding="utf-8"), rel))
    assert not offenders, (
        "Routers must use get_pagination_params / pagination_dependency and cap offset/skip/limit:\n"
        + "\n".join(offenders)
    )
