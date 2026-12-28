"""Phase 1 full-stack ASGI regression tests for pagination hardening.

Verifies across all 14 migrated GET endpoints that:
- huge ``page`` values return 422 (domain ``UnprocessableRequestError`` envelope, never 500);
- huge ``offset`` / ``skip`` values return 422 (FastAPI ``RequestValidationError`` envelope
  with ``error.code == "VALIDATION_ERROR"`` and ``error.details.fields``, never 500);
- v1 default ``per_page`` values (10, 50, 100) are preserved identically;
- ``app.dependency_overrides[pagination_dependency(default_per_page=...)]`` works end-to-end.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from src.app.core.pagination import PaginationParams, pagination_dependency


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/ai/sessions",
        "/api/v1/ai/sessions/1/messages",
        "/api/v1/api-keys",
        "/api/v1/notifications",
        "/api/v1/tiers/free/rate-limits",
        "/api/v1/files",
        "/api/v1/invitations",
        "/api/v1/tenants",
        "/api/v1/tiers",
        "/api/v1/webhooks",
        "/api/v1/webhooks/deliveries",
    ],
)
async def test_migrated_page_endpoints_reject_huge_page_with_422(
    async_client: AsyncClient,
    superuser_token_headers: dict[str, str],
    path: str,
) -> None:
    """Deep page overflow must raise domain 422 via PaginationParams, never int64 500."""
    response = await async_client.get(
        path,
        params={"page": 999_999_999_999},
        headers=superuser_token_headers,
    )

    assert response.status_code == 422, f"{path}: expected 422, got {response.status_code}: {response.text[:200]}"
    body = response.json()
    assert "error" in body
    assert "exceeds" in body["error"]["message"]
    details = body["error"].get("details")
    assert not (isinstance(details, dict) and "fields" in details)


@pytest.mark.parametrize(
    ("path", "param_name"),
    [
        ("/api/v1/notifications/templates/overrides", "offset"),
        ("/api/v1/roles", "skip"),
        ("/api/v1/admin/jobs/dlq", "offset"),
        ("/api/v1/security/admin/auto-ban/banned", "offset"),
    ],
)
async def test_migrated_offset_skip_endpoints_reject_huge_values_with_422(
    async_client: AsyncClient,
    superuser_token_headers: dict[str, str],
    path: str,
    param_name: str,
) -> None:
    """Huge offset/skip must fail Query(le=MAX_OFFSET) with FastAPI 422 validation envelope."""
    response = await async_client.get(
        path,
        params={param_name: 999_999_999_999},
        headers=superuser_token_headers,
    )

    assert response.status_code == 422, f"{path}: expected 422, got {response.status_code}: {response.text[:200]}"
    body = response.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert isinstance(body["error"]["details"]["fields"], list)
    assert len(body["error"]["details"]["fields"]) >= 1


@pytest.mark.parametrize(
    ("path", "field_name", "expected_default"),
    [
        ("/api/v1/tenants", "per_page", 10),
        ("/api/v1/tiers", "items_per_page", 10),
        ("/api/v1/files", "per_page", 50),
        ("/api/v1/notifications", "per_page", 100),
        ("/api/v1/webhooks", "per_page", 100),
    ],
)
async def test_non_20_default_per_page_preserved_on_migrated_routes(
    async_client: AsyncClient,
    superuser_token_headers: dict[str, str],
    path: str,
    field_name: str,
    expected_default: int,
) -> None:
    """Zero-breakage constraint: migrating to pagination_dependency preserves v1 page sizes."""
    response = await async_client.get(path, headers=superuser_token_headers)

    assert response.status_code == 200, f"{path}: expected 200, got {response.status_code}: {response.text[:200]}"
    body = response.json()
    assert body[field_name] == expected_default


async def test_pagination_dependency_supports_app_dependency_overrides(
    async_client: AsyncClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """Cached pagination_dependency returns stable callables targetable by dependency_overrides."""
    from src.app.main import app

    dep = pagination_dependency(default_per_page=10)
    app.dependency_overrides[dep] = lambda: PaginationParams(page=1, per_page=7)
    try:
        response = await async_client.get("/api/v1/tenants", headers=superuser_token_headers)
        assert response.status_code == 200, f"expected 200, got {response.status_code}: {response.text[:200]}"
        assert response.json()["per_page"] == 7
    finally:
        app.dependency_overrides.pop(dep, None)


async def test_audit_logs_keyset_rejects_malformed_wrong_type_and_oversized_cursors(
    async_client: AsyncClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """Phase 3: cursor_pagination_dependency(id_type=UUID) rejects bad cursors with 422, never 500."""
    from datetime import UTC, datetime

    from src.app.core.pagination import MAX_CURSOR_LENGTH, encode_keyset_cursor

    for bad_cursor in (
        "!!!not-base64!!!",
        encode_keyset_cursor(datetime.now(UTC), 98765),  # int ID against UUID column
    ):
        resp = await async_client.get(
            "/api/v1/audit-logs/keyset",
            params={"cursor": bad_cursor},
            headers=superuser_token_headers,
        )
        assert resp.status_code == 422, f"expected 422 for {bad_cursor!r}, got {resp.status_code}: {resp.text[:200]}"

    oversized = await async_client.get(
        "/api/v1/audit-logs/keyset",
        params={"cursor": "A" * (MAX_CURSOR_LENGTH + 1)},
        headers=superuser_token_headers,
    )
    assert oversized.status_code == 422
    assert oversized.json()["error"]["code"] == "VALIDATION_ERROR"


def test_phase4_keyset_routes_declared_before_uuid_path_routes() -> None:
    """Phase 4: literal /keyset routes must precede UUID path params so FastAPI never 422s on 'keyset'."""
    from src.app.modules.notifications.router import router as notifications_router
    from src.app.modules.webhooks.router import router as webhooks_router

    notif_paths = [r.path for r in notifications_router.routes]
    assert notif_paths.index("/notifications/keyset") < notif_paths.index("/notifications/{notification_id}")

    webhook_paths = [r.path for r in webhooks_router.routes]
    assert webhook_paths.index("/webhooks/deliveries/keyset") < webhook_paths.index("/webhooks/{endpoint_id}")
    assert webhook_paths.index("/webhooks/deliveries/keyset") < webhook_paths.index(
        "/webhooks/deliveries/{delivery_id}"
    )


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/notifications/keyset",
        "/api/v1/webhooks/deliveries/keyset",
    ],
)
async def test_phase4_keyset_endpoints_serve_200_and_reject_bad_cursors_with_422(
    async_client: AsyncClient,
    superuser_token_headers: dict[str, str],
    path: str,
) -> None:
    """Phase 4 keyset routes return BaseKeysetPage on page 1 and 422 on bad/wrong-type/oversized cursors."""
    from datetime import UTC, datetime

    from src.app.core.pagination import MAX_CURSOR_LENGTH, encode_keyset_cursor

    ok = await async_client.get(path, params={"limit": 10}, headers=superuser_token_headers)
    assert ok.status_code == 200, f"{path}: expected 200, got {ok.status_code}: {ok.text[:200]}"
    body = ok.json()
    assert set(body) == {"items", "next_cursor", "has_next", "limit"}
    assert body["limit"] == 10

    for bad_cursor in (
        "!!!not-base64!!!",
        encode_keyset_cursor(datetime.now(UTC), 98765),  # int ID against UUID column
    ):
        resp = await async_client.get(path, params={"cursor": bad_cursor}, headers=superuser_token_headers)
        assert resp.status_code == 422, f"{path}: expected 422 for {bad_cursor!r}, got {resp.status_code}"

    oversized = await async_client.get(
        path,
        params={"cursor": "A" * (MAX_CURSOR_LENGTH + 1)},
        headers=superuser_token_headers,
    )
    assert oversized.status_code == 422
    assert oversized.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize("path", ["/api/v1/notifications", "/api/v1/notifications/keyset"])
async def test_notifications_list_endpoints_reject_invalid_status_enum_with_422(
    async_client: AsyncClient,
    superuser_token_headers: dict[str, str],
    path: str,
) -> None:
    """F-23 regression: invalid status query values fail validation with 422 instead of 200 empty."""
    resp = await async_client.get(path, params={"status": "not-a-valid-status"}, headers=superuser_token_headers)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
