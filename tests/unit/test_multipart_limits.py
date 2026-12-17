"""P0.2: Verify multipart parser limits are configured and enforced."""

from fastapi import FastAPI, File, UploadFile
from fastapi.testclient import TestClient

from src.app.core.config import settings
from src.app.modules.storage.routers.files import router as files_router
from src.app.modules.user_preferences.router import router as preferences_router


def test_multipart_settings_defaults() -> None:
    assert settings.app.MULTIPART_MAX_PART_SIZE >= 1024
    assert settings.app.MULTIPART_MAX_FILES >= 1
    assert settings.app.MULTIPART_MAX_FIELDS >= 1


def test_upload_routes_declare_single_file_form_limit() -> None:
    file_upload_route = next(r for r in files_router.routes if getattr(r, "path", "").endswith("/upload"))
    image_upload_route = next(
        r
        for r in preferences_router.routes
        if getattr(r, "path", "").endswith("/image") and "PATCH" in getattr(r, "methods", set())
    )

    assert file_upload_route.form_limits == {"max_files": 1}
    assert image_upload_route.form_limits == {"max_files": 1}


def test_multipart_limits_reject_excess_files_and_fields() -> None:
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
