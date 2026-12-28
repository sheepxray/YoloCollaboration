"""Isolated checks for per-request upload count and LAN/public byte limits."""
import io
import os
import tempfile
from contextlib import closing
from pathlib import Path

from PIL import Image

from app import create_app


def png_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (40, 90, 150)).save(buffer, "PNG")
    return buffer.getvalue()


def login(client):
    response = client.post("/api/login", json={"username": "admin", "password": "upload-pass-91"})
    assert response.status_code == 200, response.get_json()
    return response.get_json()["csrf"]


with tempfile.TemporaryDirectory(prefix="yolo-upload-limits-", ignore_cleanup_errors=True) as td:
    app = create_app(data_dir=Path(td) / "data", admin_password="upload-pass-91")
    app.config["TESTING"] = True
    client = app.test_client()
    csrf = login(client)
    policy = client.get("/api/admin/overview").get_json()
    assert app.config["MAX_CONTENT_LENGTH"] == 200 * 1024 * 1024
    assert policy["max_upload_mb"] == 200
    assert policy["max_upload_files"] == 1000
    public_policy = client.get("/api/admin/overview", headers={"Cf-Ray": "fixture"}).get_json()
    assert public_policy["max_upload_mb"] == 100 and public_policy["max_upload_files"] == 1000

    raw = png_bytes()

    def payload(count, prefix="photo"):
        return {"files": [(io.BytesIO(raw), f"{prefix}-{index}.png") for index in range(count)]}

    headers = {"X-CSRF-Token": csrf, "Cf-Ray": "fixture"}
    rejected = client.post(
        "/api/admin/upload", data=payload(1001), headers=headers, content_type="multipart/form-data",
    )
    assert rejected.status_code == 400, (rejected.status_code, rejected.get_data(as_text=True)[:600])
    assert "1000" in rejected.get_json()["error"]
    assert client.get("/api/admin/overview").get_json()["stats"]["total"] == 0

    # The public policy advertised to the browser is below Cloudflare's edge cap,
    # while the LAN request path accepts a single request of up to 1,000 photos.
    accepted = client.post(
        "/api/admin/upload", data=payload(1000), headers=headers, content_type="multipart/form-data",
    )
    result = accepted.get_json()
    assert accepted.status_code == 200 and len(result["added"]) == 1000, result.get("error")
    assert result["skipped"] == []
    summary = client.get("/api/admin/overview").get_json()
    assert summary["stats"]["pool"] == 1000 and summary["stats"]["total"] == 1000
    assert summary["max_upload_files"] == 1000

    # The count limit is configurable; a smaller value is enforced consistently
    # in the policy response and server-side upload validation.
    os.environ["YOLO_MAX_UPLOAD_FILES"] = "2"
    try:
        small = create_app(data_dir=Path(td) / "small", admin_password="upload-pass-91")
        small.config["TESTING"] = True
        sc = small.test_client()
        csrf2 = login(sc)
        assert sc.get("/api/admin/overview").get_json()["max_upload_files"] == 2
        too_many = sc.post(
            "/api/admin/upload", data=payload(3, "tiny"),
            headers={"X-CSRF-Token": csrf2}, content_type="multipart/form-data",
        )
        assert too_many.status_code == 400 and "2" in too_many.get_json()["error"]
        ok = sc.post(
            "/api/admin/upload", data=payload(2, "tiny"),
            headers={"X-CSRF-Token": csrf2}, content_type="multipart/form-data",
        )
        assert ok.status_code == 200 and len(ok.get_json()["added"]) == 2
    finally:
        os.environ.pop("YOLO_MAX_UPLOAD_FILES", None)

print("upload limits: 1000 per request; LAN 200 MB; Cloudflare-facing policy 100 MB; override enforcement OK")
