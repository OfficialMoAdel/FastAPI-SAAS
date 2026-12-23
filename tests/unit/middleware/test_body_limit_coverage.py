"""Unit tests for RequestBodyLimitMiddleware (ASGI)."""

from __future__ import annotations

from unittest.mock import AsyncMock

from src.app.middleware.body_limit import RequestBodyLimitMiddleware

DEFAULT_MAX = 10 * 1024 * 1024


async def _make_scope(headers=None, path="/upload") -> dict:
    return {
        "type": "http",
        "headers": headers or [],
        "path": path,
        "client": ["127.0.0.1", 1234],
    }


async def _run_middleware(middleware, scope, body_chunks, send_calls):
    async def receive():
        if body_chunks:
            return {"type": "http.request", "body": body_chunks.pop(0), "more_body": bool(body_chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        send_calls.append(message)

    await middleware(scope, receive, send)


async def test_non_http_scope_passes_through() -> None:
    calls = []
    app = AsyncMock()
    middleware = RequestBodyLimitMiddleware(app, DEFAULT_MAX)
    scope = {"type": "websocket"}
    await middleware(scope, AsyncMock(), calls.append)
    app.assert_awaited_once()


async def test_small_body_passes() -> None:
    app = AsyncMock()
    middleware = RequestBodyLimitMiddleware(app, DEFAULT_MAX)
    scope = await _make_scope()
    send_calls = []
    await _run_middleware(middleware, scope, [b"small body"], send_calls)
    app.assert_awaited_once()


async def test_content_length_too_large_returns_413() -> None:
    app = AsyncMock()
    middleware = RequestBodyLimitMiddleware(app, 100)
    scope = await _make_scope(headers=[(b"content-length", b"1000")])
    send_calls = []
    await _run_middleware(middleware, scope, [], send_calls)
    app.assert_not_awaited()
    assert send_calls[0]["status"] == 413


async def test_multiple_conflicting_content_length_returns_400() -> None:
    app = AsyncMock()
    middleware = RequestBodyLimitMiddleware(app, DEFAULT_MAX)
    scope = await _make_scope(headers=[(b"content-length", b"10"), (b"content-length", b"20")])
    send_calls = []
    await _run_middleware(middleware, scope, [], send_calls)
    app.assert_not_awaited()
    assert send_calls[0]["status"] == 400


async def test_chunked_body_too_large_raises_413() -> None:
    async def _app(s, receive, send):
        while True:
            msg = await receive()
            if not msg.get("more_body", False):
                break

    middleware = RequestBodyLimitMiddleware(_app, 10)
    scope = await _make_scope()
    send_calls = []
    # chunks exceed 10 bytes total
    await _run_middleware(middleware, scope, [b"aaaaaaaaaa", b"bbbb"], send_calls)
    assert send_calls[0]["status"] == 413


async def test_invalid_content_length_returns_400() -> None:
    """P1-2 (15.3): Malformed Content-Length must be rejected with 400 (RFC 9110/9112)."""
    app = AsyncMock()
    middleware = RequestBodyLimitMiddleware(app, DEFAULT_MAX)
    scope = await _make_scope(headers=[(b"content-length", b"not-a-number")])
    send_calls = []
    await _run_middleware(middleware, scope, [b"ok"], send_calls)
    app.assert_not_awaited()
    assert send_calls[0]["status"] == 400


# =============================================================================
# P0.2 Multipart Parser Limits (consolidated from test_multipart_limits.py)
# =============================================================================


def test_multipart_settings_defaults() -> None:
    from src.app.core.config import settings

    assert settings.app.MULTIPART_MAX_PART_SIZE >= 1024
    assert settings.app.MULTIPART_MAX_FILES >= 1
    assert settings.app.MULTIPART_MAX_FIELDS >= 1


def test_upload_routes_declare_single_file_form_limit() -> None:
    from src.app.modules.storage.routers.files import router as files_router
    from src.app.modules.user_preferences.router import router as preferences_router

    file_upload_route = next(r for r in files_router.routes if getattr(r, "path", "").endswith("/upload"))
    image_upload_route = next(
        r
        for r in preferences_router.routes
        if getattr(r, "path", "").endswith("/image") and "PATCH" in getattr(r, "methods", set())
    )

    assert file_upload_route.form_limits == {"max_files": 1}
    assert image_upload_route.form_limits == {"max_files": 1}


def test_multipart_limits_reject_excess_files_and_fields() -> None:
    from fastapi import FastAPI, File, UploadFile
    from fastapi.testclient import TestClient

    app = FastAPI(
        form_limits={
            "max_files": 1,
            "max_fields": 2,
            "max_part_size": 1024,
        }
    )

    @app.post("/upload")
    async def _upload(file: UploadFile = File(...)) -> dict[str, str]:
        return {"filename": file.filename or ""}

    client = TestClient(app)

    resp_files = client.post(
        "/upload",
        files=[
            ("file", ("a.txt", b"hello", "text/plain")),
            ("extra", ("b.txt", b"world", "text/plain")),
        ],
    )
    assert resp_files.status_code == 400

    resp_fields = client.post(
        "/upload",
        files={"file": ("a.txt", b"hello", "text/plain")},
        data={"f1": "1", "f2": "2", "f3": "3"},
    )
    assert resp_fields.status_code == 400
