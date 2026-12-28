"""Isolated policy checks for whole-pool and recycle-bin cleanup."""
import io
import gc
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

from PIL import Image

from app import create_app


with tempfile.TemporaryDirectory(prefix="yolo-clear-policy-", ignore_cleanup_errors=True) as td:
    root = Path(td)
    app = create_app(data_dir=root / "data", admin_password="admin-pass-91")
    app.config["TESTING"] = True
    data = Path(app.config["DATA_DIR"])
    uploads = Path(app.config["UPLOADS_DIR"])
    db = Path(app.config["DB_PATH"])
    admin = app.test_client()
    alice = app.test_client()
    anonymous = app.test_client()

    def login(client, username, password):
        response = client.post("/api/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.get_json()
        return response.get_json()["csrf"]

    admin_csrf = login(admin, "admin", "admin-pass-91")
    created = admin.post(
        "/api/admin/users",
        json={"username": "alice", "password": "alice-pass-91", "role": "annotator"},
        headers={"X-CSRF-Token": admin_csrf},
    )
    assert created.status_code == 201, created.get_json()
    alice_csrf = login(alice, "alice", "alice-pass-91")

    def upload(prefix, count):
        for index in range(count):
            buffer = io.BytesIO()
            Image.new("RGB", (12, 10), (20 + index, 40, 90)).save(buffer, "PNG")
            response = admin.post(
                "/api/admin/upload",
                data={"files": (io.BytesIO(buffer.getvalue()), f"{prefix}-{index}.png")},
                headers={"X-CSRF-Token": admin_csrf},
                content_type="multipart/form-data",
            )
            assert response.status_code == 200, response.get_json()
            assert len(response.get_json()["added"]) == 1

    def post(client, url, body=None, csrf=None):
        return client.post(url, json=body or {}, headers={"X-CSRF-Token": csrf} if csrf else {})

    def rows():
        with closing(sqlite3.connect(db)) as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute("SELECT * FROM images ORDER BY id")]

    def counts():
        return admin.get("/api/admin/overview").get_json()["stats"]

    def export_names():
        assert admin.get("/api/admin/export_zip").status_code == 410
        names = ["classes.txt"]
        for row in rows():
            if row["status"] == "labeled":
                names += ["images/" + row["name"], "labels/" + Path(row["name"]).stem + ".txt"]
        return names

    upload("before", 8)
    claimed = post(alice, "/api/claim", {"count": 4}, alice_csrf)
    assert claimed.status_code == 200 and claimed.get_json()["claimed"] == 4
    active = alice.get("/api/state").get_json()["images"]
    assert len(active) == 4
    box = [{"cls": 0, "cx": 0.5, "cy": 0.5, "w": 0.25, "h": 0.3}]
    for im in active[:2]:
        detail = alice.get(f"/api/images/{im['id']}").get_json()["image"]
        saved = post(
            alice, f"/api/images/{im['id']}/boxes",
            {"version": detail["version"], "boxes": box}, alice_csrf,
        )
        assert saved.status_code == 200 and saved.get_json()["image"]["status"] == "labeled"
    for im in active[1:3]:
        response = post(alice, f"/api/images/{im['id']}/trash", {}, alice_csrf)
        assert response.status_code == 200, response.get_json()
    assert counts()["pool"] == 4 and counts()["labeled"] == 1 and counts()["unlabeled"] == 1
    assert counts()["trashed"] == 2 and counts()["total"] == 8

    # Prove files of protected rows and unrelated uploads survive both bulk operations.
    sentinel = uploads / "unrelated-sentinel.bin"
    sentinel.write_bytes(b"keep-me")
    protected = [row for row in rows() if row["status"] != "pool"]
    assert len(protected) == 4
    missing_row = next(row for row in protected if row["status"] == "trashed" and row["boxes_json"] == "[]")
    (uploads / missing_row["name"]).unlink()

    # Authentication, admin role and CSRF are required for both destructive endpoints.
    for route in ("/api/admin/pool/clear", "/api/admin/trash/clear"):
        assert post(anonymous, route).status_code == 401
        assert post(alice, route, csrf=alice_csrf).status_code == 403
        assert post(admin, route).status_code == 403
        assert admin.get(route).status_code == 405
    assert len(rows()) == 8 and sentinel.exists()

    cleared = post(admin, "/api/admin/pool/clear", csrf=admin_csrf)
    assert cleared.status_code == 200, cleared.get_json()
    assert cleared.get_json() == {"ok": True, "cleared": 4, "pool": 0, "cleanup_failed": 0}
    after_pool = rows()
    assert after_pool == protected, "pool cleanup must preserve every field of protected rows"
    for row in protected:
        assert (uploads / row["name"]).exists() == (row["id"] != missing_row["id"])
    assert sentinel.read_bytes() == b"keep-me"
    assert not list(uploads.glob(".trash-purge-*"))
    assert counts()["pool"] == 0 and counts()["total"] == 4
    assert post(admin, "/api/admin/pool/clear", csrf=admin_csrf).get_json()["cleared"] == 0

    # Upload again after a clear, then empty only the recycle bin; active rows and new pool work survive.
    upload("after", 2)
    before_trash_clear = [row for row in rows() if row["status"] != "trashed"]
    assert len(before_trash_clear) == 4
    cleared = post(admin, "/api/admin/trash/clear", csrf=admin_csrf)
    assert cleared.status_code == 200, cleared.get_json()
    assert cleared.get_json() == {"ok": True, "cleared": 2, "trash": 0, "cleanup_failed": 0}
    after_trash = rows()
    assert after_trash == before_trash_clear, "trash cleanup must preserve active and freshly uploaded rows"
    for row in after_trash:
        assert (uploads / row["name"]).is_file()
    assert not (uploads / missing_row["name"]).exists()
    assert sentinel.read_bytes() == b"keep-me"
    assert not list(uploads.glob(".trash-purge-*"))
    assert counts()["pool"] == 2 and counts()["trashed"] == 0 and counts()["total"] == 4
    exported = export_names()
    labeled = next(row for row in after_trash if row["status"] == "labeled")
    assert "images/" + labeled["name"] in exported
    assert "labels/" + Path(labeled["name"]).stem + ".txt" in exported
    assert all(row["name"] not in " ".join(exported) for row in protected if row["status"] == "trashed")
    assert post(admin, "/api/admin/trash/clear", csrf=admin_csrf).get_json()["cleared"] == 0

    cleared = post(admin, "/api/admin/pool/clear", csrf=admin_csrf)
    assert cleared.status_code == 200 and cleared.get_json()["cleared"] == 2
    remaining = rows()
    assert len(remaining) == 2 and all(row["status"] in {"labeled", "unlabeled"} for row in remaining)
    assert all((uploads / row["name"]).is_file() for row in remaining)
    assert sentinel.read_bytes() == b"keep-me"
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []

gc.collect()
print("pool/trash bulk clear policy, isolation, auth, CSRF and replay OK")
