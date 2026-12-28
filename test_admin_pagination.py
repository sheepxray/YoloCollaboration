"""Server-side admin photo paging, filtering, and recycle-bin payload regression."""
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

sys.dont_write_bytecode = True
from app import create_app


with tempfile.TemporaryDirectory(prefix="yolo-page-test-") as td:
    root = Path(td)
    app = create_app(data_dir=root, admin_password="Admin-page-test-91")
    app.config["TESTING"] = True
    admin = app.test_client()
    annotator = app.test_client()
    login = admin.post("/api/login", json={"username": "admin", "password": "Admin-page-test-91"})
    assert login.status_code == 200
    reg = annotator.post("/api/register", json={"username": "bob", "password": "Bob-page-test-91"})
    assert reg.status_code == 201
    bob_id = reg.get_json()["user"]["id"]
    db = Path(app.config["DB_PATH"])
    with closing(sqlite3.connect(db)) as c, c:
        admin_id = c.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
        stamp = "2026-12-28T12:00:00+00:00"
        for i in range(1, 138):
            kind = i % 10
            if kind in (0, 1, 2, 3):
                status = "pool"
            elif kind in (4, 5):
                status = "unlabeled"
            elif kind in (6, 7, 8):
                status = "labeled"
            else:
                status = "trashed"
            boxes = [{"cls": 0, "cx": 0.5, "cy": 0.5, "w": 0.2, "h": 0.2}] * (2 if kind == 8 or status == "trashed" else 0)
            name = f"fixture-{i:03}.jpg"
            if status == "pool":
                c.execute(
                    "INSERT INTO images(name,status,boxes_json,uploaded_by,created_at,updated_at,version) VALUES(?,?,?,?,?,?,?)",
                    (name, status, json.dumps(boxes), admin_id, stamp, stamp, i),
                )
            elif status != "trashed":
                c.execute(
                    "INSERT INTO images(name,status,owner_id,boxes_json,claimed_at,uploaded_by,created_at,updated_at,version) VALUES(?,?,?,?,?,?,?,?,?)",
                    (name, status, bob_id, json.dumps(boxes), stamp, admin_id, stamp, stamp, i),
                )
            else:
                c.execute(
                    "INSERT INTO images(name,status,boxes_json,uploaded_by,created_at,updated_at,version,trashed_at,trashed_by,trashed_owner_id,previous_status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (name, status, json.dumps(boxes), admin_id, stamp, stamp, i, f"2026-12-28T12:{(i - 9) // 10:02}:00+00:00", admin_id, bob_id, "labeled"),
                )

    def page(**params):
        r = admin.get("/api/admin/overview", query_string=params)
        assert r.status_code == 200, (r.status_code, r.get_json())
        return r.get_json()

    default = page()
    assert default["pagination"] == {"page": 1, "page_size": 50, "total": 137, "total_pages": 3}
    assert [im["id"] for im in default["images"]] == list(range(137, 87, -1))
    assert {key: default["stats"][key] for key in ("pool", "unlabeled", "labeled", "trashed", "total")} == {
        "pool": 55, "unlabeled": 28, "labeled": 41, "trashed": 13, "total": 137}
    assert default["stats"]["users"] == 2 and default["stats"]["annotators"] == 1
    assert all("boxes" not in im and "boxes_json" not in im for im in default["images"])
    assert default["images"][0]["version"] == 137 and default["images"][0]["box_count"] == 0
    assert default["images"][-1]["box_count"] == 2  # id 88 is labeled with two boxes

    # Walking all pages returns each photo exactly once, newest first.
    walked = []
    for n in range(1, 8):
        data = page(page=n, page_size=20)
        assert data["pagination"]["page"] == n and data["pagination"]["total_pages"] == 7
        walked.extend(im["id"] for im in data["images"])
    assert walked == list(range(137, 0, -1)) and len(set(walked)) == 137

    # Requested page and page size are never trusted as-is.
    overflow = page(page=999, page_size=100)
    assert overflow["pagination"]["page"] == 2 and len(overflow["images"]) == 37
    assert [im["id"] for im in overflow["images"]] == list(range(37, 0, -1))
    for bad in ({"page": 0}, {"page": -1}, {"page": "abc"}, {"page": ""}, {"page": "1.5"},
                {"page_size": 1}, {"page_size": 51}, {"page_size": "x"}):
        assert admin.get("/api/admin/overview", query_string=bad).status_code == 400, bad
    assert admin.get("/api/admin/overview", query_string={"status": "deleted"}).status_code == 400

    labeled = page(status="labeled", page=1, page_size=20)
    assert labeled["pagination"]["total"] == 41 and labeled["pagination"]["total_pages"] == 3
    assert len(labeled["images"]) == 20 and all(im["status"] == "labeled" for im in labeled["images"])
    expected_labeled = [i for i in range(137, 0, -1) if i % 10 in (6, 7, 8)]
    assert [im["id"] for im in labeled["images"]] == expected_labeled[:20]
    labeled_tail = page(status="labeled", page=2, page_size=20)
    assert [im["id"] for im in labeled_tail["images"]] == expected_labeled[20:40]
    labeled_last = page(status="labeled", page=3, page_size=20)
    assert [im["id"] for im in labeled_last["images"]] == expected_labeled[40:]

    pool = page(status="pool", page=1, page_size=50)
    assert pool["pagination"]["total"] == 55 and len(pool["images"]) == 50
    assert all(im["status"] == "pool" and im["owner_id"] is None for im in pool["images"])
    unlabeled = page(status="unlabeled", page=1, page_size=100)
    assert unlabeled["pagination"] == {"page": 1, "page_size": 100, "total": 28, "total_pages": 1}
    assert len(unlabeled["images"]) == 28 and all(im["owner_username"] == "bob" for im in unlabeled["images"])
    trashed = page(status="trashed", page=1, page_size=20)
    assert trashed["pagination"]["total"] == 13 and len(trashed["images"]) == 13
    assert all(im["status"] == "trashed" and im["trashed_owner_username"] == "bob" for im in trashed["images"])
    empty = page(status="labeled", page=99, page_size=50)
    assert empty["pagination"] == {"page": 1, "page_size": 50, "total": 41, "total_pages": 1}

    # The full recycle-bin list is a separate, on-demand endpoint for the dedicated page.
    trash_response = admin.get("/api/admin/trash")
    assert trash_response.status_code == 200
    trash_payload = trash_response.get_json()
    assert trash_payload["total"] == len(trash_payload["images"]) == 13
    assert all(im["status"] == "trashed" for im in trash_payload["images"])
    assert [im["id"] for im in trash_payload["images"]] == sorted([im["id"] for im in trash_payload["images"]], reverse=True)

    # Neither the admin list nor the recycle-bin endpoint leaks to normal annotators.
    assert annotator.get("/api/admin/overview").status_code == 403
    assert annotator.get("/api/admin/trash").status_code == 403
    fresh = app.test_client()
    assert fresh.get("/api/admin/overview").status_code == 401
    assert fresh.get("/api/admin/trash").status_code == 401
    assert fresh.get("/api/admin/overview", query_string={"page": 1}).status_code == 401

print("admin photo pagination, status filtering, range/error checks, trash payload and authorization OK")
