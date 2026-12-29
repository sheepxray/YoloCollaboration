"""Mode routing, protected browser downloads and retention for release jobs."""
from __future__ import annotations

import hashlib
import io
import tempfile
import time
import zipfile
from pathlib import Path

from PIL import Image

import release_pipeline
from app import create_app


def wait_job(manager, job_id, expected, timeout=12):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        job = manager.get(job_id)
        if job and job["status"] == expected:
            return job
        if job and job["status"] == "failed":
            raise AssertionError("job failed unexpectedly: " + repr(job))
        time.sleep(0.03)
    raise AssertionError("job did not reach %s: %r" % (expected, manager.get(job_id)))


with tempfile.TemporaryDirectory(prefix="yolo-release-modes-", ignore_cleanup_errors=True) as td:
    root = Path(td)
    key = root / "fixture-key"
    key.write_text("fixture", encoding="ascii")
    app = create_app(
        data_dir=root / "data", admin_password="admin-pass-91",
        release_config={
            "enabled": False, "repository": "sheepxray/YoloCollaboration",
            "frp_host": "frp-shy.com", "frp_port": 51376, "frp_user": "fixture",
            "identity_file": str(key), "known_hosts_file": str(key),
            "remote_root": "C:/fixture", "keep_download_packages": 2,
        },
    )
    app.config["TESTING"] = True
    manager = app.extensions["release_manager"]
    admin = app.test_client()
    annotator = app.test_client()
    anonymous = app.test_client()
    csrf = admin.post("/api/login", json={"username": "admin", "password": "admin-pass-91"}).get_json()["csrf"]
    headers = {"X-CSRF-Token": csrf}
    assert admin.post("/api/admin/users", json={"username": "alice", "password": "alice-pass-91", "role": "annotator"}, headers=headers).status_code == 201
    alice_csrf = annotator.post("/api/login", json={"username": "alice", "password": "alice-pass-91"}).get_json()["csrf"]

    def post(url, body=None, client=admin, token=csrf):
        return client.post(url, json=body or {}, headers={"X-CSRF-Token": token})

    image = io.BytesIO()
    Image.new("RGB", (12, 10), (40, 80, 120)).save(image, "PNG")
    uploaded = admin.post("/api/admin/upload", headers=headers, data={"files": (io.BytesIO(image.getvalue()), "one.png")}, content_type="multipart/form-data")
    assert uploaded.status_code == 200
    assert post("/api/claim", {"count": 1}).status_code == 200
    owned = admin.get("/api/state").get_json()["images"][0]
    detail = admin.get(f"/api/images/{owned['id']}").get_json()["image"]
    box = {"cls": 0, "cx": 0.5, "cy": 0.4, "w": 0.3, "h": 0.2}
    assert post(f"/api/images/{owned['id']}/boxes", {"version": detail["version"], "boxes": [box]}).status_code == 200

    # Invalid methods and disabled publishing routes are rejected. Only the
    # browser-download route works without any GitHub or FRP configuration.
    assert admin.post("/api/admin/releases", json={"mode": "invalid"}, headers=headers).status_code == 400
    assert admin.post("/api/admin/releases", json={"mode": 12}, headers=headers).status_code == 400
    assert admin.post("/api/admin/releases", json={"mode": "direct"}, headers=headers).status_code == 503
    assert admin.post("/api/admin/releases", json={"mode": "frp"}, headers=headers).status_code == 503
    assert admin.post("/api/admin/releases", json={"mode": "auto"}, headers=headers).status_code == 503

    started = admin.post("/api/admin/releases", json={"mode": "download"}, headers=headers)
    assert started.status_code == 202, started.get_json()
    first = started.get_json()["job"]
    assert first["mode"] == "download" and first["upload_route"] == "download"
    assert "package" not in first and "root" not in started.get_json()["config"]
    assert anonymous.get(f"/api/admin/releases/{first['job_id']}/download").status_code == 401
    assert annotator.get(f"/api/admin/releases/{first['job_id']}/download").status_code == 403
    ready = wait_job(manager, first["job_id"], "ready_download")
    assert ready["completed_at"]
    assert ready["release_url"] == "" and ready["direct_error"] == "" and ready["error"] == ""
    package = Path(ready["package"])
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    assert digest == ready["sha256"] and package.stat().st_size == ready["size"] > 0
    response = admin.get(f"/api/admin/releases/{first['job_id']}/download")
    assert response.status_code == 200 and response.mimetype == "application/zip"
    assert response.data == package.read_bytes()
    assert "attachment" in response.headers["Content-Disposition"] and ready["asset_name"] in response.headers["Content-Disposition"]
    assert "no-store" in response.headers.get("Cache-Control", ""), response.headers.get("Cache-Control")
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert archive.testzip() is None
        assert archive.read("labels/one.txt") == b"0 0.500000 0.400000 0.300000 0.200000\n"
    response.close()
    assert admin.get("/api/admin/releases/rel-20000101T000000Z-deadbeef/download").status_code == 404

    # Two recent download archives remain; the oldest is removed from disk and
    # its endpoint reports a missing package without blocking new jobs.
    jobs = [ready]
    for _ in range(2):
        started = admin.post("/api/admin/releases", json={"mode": "download"}, headers=headers)
        assert started.status_code == 202
        queued = started.get_json()["job"]
        jobs.append(wait_job(manager, queued["job_id"], "ready_download"))
        time.sleep(0.03)
    until = time.monotonic() + 3
    while Path(jobs[0]["package"]).exists() and time.monotonic() < until:
        time.sleep(0.03)
    assert not Path(jobs[0]["package"]).exists(), (manager.config.get("keep_download_packages"), [(j["job_id"], j["completed_at"], Path(j["package"]).exists()) for j in jobs], [p.name for p in manager.packages_dir.iterdir()])
    assert admin.get(f"/api/admin/releases/{jobs[0]['job_id']}/download").status_code == 404
    for job in jobs[1:]:
        assert Path(job["package"]).is_file()
        assert admin.get(f"/api/admin/releases/{job['job_id']}/download").status_code == 200

    # Forced FRP must never invoke the Windows direct publisher.
    manager.enabled = True
    manager.direct_enabled = True
    direct_calls = []
    frp_calls = []

    class DirectSpy:
        def __init__(self, config, root_dir):
            pass
        def publish(self, package, manifest):
            direct_calls.append(manifest["job_id"])
            return {"status": "published", "release_url": "https://github.com/sheepxray/YoloCollaboration/releases/tag/" + manifest["tag"], "published_at": release_pipeline.utc_now()}

    class FrpSpyClient:
        def __init__(self, config):
            pass
        def upload(self, package, manifest):
            frp_calls.append(manifest["job_id"])
            assert hashlib.sha256(package.read_bytes()).hexdigest() == manifest["sha256"]
        def fetch_status(self, job_id):
            job = manager.get(job_id)
            return {"job_id": job_id, "status": "published", "published_at": release_pipeline.utc_now(),
                    "release_url": "https://github.com/sheepxray/YoloCollaboration/releases/tag/" + job["tag"]}

    saved_direct, saved_client = release_pipeline.DirectGitHubPublisher, release_pipeline.ReleaseClient
    try:
        release_pipeline.DirectGitHubPublisher = DirectSpy
        release_pipeline.ReleaseClient = FrpSpyClient
        started = admin.post("/api/admin/releases", json={"mode": "frp"}, headers=headers)
        assert started.status_code == 202, started.get_json()
        forced = started.get_json()["job"]
        assert forced["mode"] == "frp" and forced["upload_route"] == "frp"
        done_frp = wait_job(manager, forced["job_id"], "published")
        assert done_frp["mode"] == "frp" and done_frp["upload_route"] == "frp" and done_frp["direct_error"] == ""
        assert frp_calls == [forced["job_id"]] and direct_calls == []

        # Explicit direct mode uses only Windows direct upload on success.
        started = admin.post("/api/admin/releases", json={"mode": "direct"}, headers=headers)
        assert started.status_code == 202, started.get_json()
        direct = started.get_json()["job"]
        assert direct["mode"] == "direct" and direct["upload_route"] == "direct"
        done_direct = wait_job(manager, direct["job_id"], "published")
        assert done_direct["mode"] == "direct" and done_direct["upload_route"] == "direct"
        assert direct_calls == [direct["job_id"]] and frp_calls == [forced["job_id"]]

        # Explicit auto mode now prefers FRP and does not touch direct when FRP succeeds.
        release_pipeline.DirectGitHubPublisher = DirectSpy
        release_pipeline.ReleaseClient = FrpSpyClient
        started = admin.post("/api/admin/releases", json={"mode": "auto"}, headers=headers)
        assert started.status_code == 202, started.get_json()
        auto = started.get_json()["job"]
        assert auto["mode"] == "auto" and auto["upload_route"] == "frp"
        done_auto = wait_job(manager, auto["job_id"], "published")
        assert done_auto["upload_route"] == "frp"
        assert direct_calls == [direct["job_id"]] and frp_calls[-1] == auto["job_id"]
    finally:
        release_pipeline.DirectGitHubPublisher, release_pipeline.ReleaseClient = saved_direct, saved_client

print("release modes: direct, forced FRP, authenticated browser ZIP, no-upload download, retention OK")
