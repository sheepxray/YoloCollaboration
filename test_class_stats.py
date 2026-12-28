"""Isolated regression for valid, per-class labeled image statistics."""
import io
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from PIL import Image

sys.dont_write_bytecode = True
from app import create_app

BOX0 = {"cls": 0, "cx": .5, "cy": .5, "w": .2, "h": .2}
BOX1 = {"cls": 1, "cx": .4, "cy": .4, "w": .25, "h": .25}


def check(condition, message):
    if not condition:
        raise AssertionError(message)


with tempfile.TemporaryDirectory(prefix="yolo-class-stats-") as td:
    root = Path(td)
    app = create_app(data_dir=root, admin_password="Test-admin-pass-91")
    app.config["TESTING"] = True
    admin = app.test_client()
    alice = app.test_client()

    login = admin.post("/api/login", json={"username": "admin", "password": "Test-admin-pass-91"})
    check(login.status_code == 200, login.get_json())
    ac = login.get_json()["csrf"]
    reg = alice.post("/api/register", json={"username": "alice", "password": "alice-pass-91"})
    check(reg.status_code == 201, reg.get_json())
    uc = reg.get_json()["csrf"]
    ah = {"X-CSRF-Token": ac}
    uh = {"X-CSRF-Token": uc}

    names = ["multi", "white-only", "both", "trashable", "pool-a", "pool-b", "pool-c"]

    def upload(name, i):
        buf = io.BytesIO()
        Image.new("RGB", (12, 12), (30 + i * 15, 70, 110)).save(buf, "PNG")
        res = admin.post("/api/admin/upload", headers=ah, data={"files": (io.BytesIO(buf.getvalue()), name + ".png")}, content_type="multipart/form-data")
        check(res.status_code == 200 and len(res.get_json()["added"]) == 1, res.get_json())

    for i, name in enumerate(names[:4]):
        upload(name, i)
    # Claim the four main fixtures before uploading the unattended pool fixtures.
    claim = alice.post("/api/claim", headers=uh, json={"count": 4})
    check(claim.status_code == 200 and claim.get_json()["claimed"] == 4, claim.get_json())
    for i, name in enumerate(names[4:], 4):
        upload(name, i)
    ids = {name: idx + 1 for idx, name in enumerate(names)}

    def save(client, name, boxes, headers):
        cur = client.get(f"/api/images/{ids[name]}").get_json()["image"]
        res = client.post(f"/api/images/{ids[name]}/boxes", headers=headers, json={"version": cur["version"], "boxes": boxes})
        check(res.status_code == 200, res.get_json())
        return res.get_json()["image"]

    save(alice, "multi", [BOX0, BOX0, BOX0, BOX1], uh)
    save(alice, "white-only", [BOX1, BOX1], uh)
    save(alice, "both", [BOX0, BOX1, BOX1], uh)
    save(alice, "trashable", [BOX0], uh)

    def report():
        res = admin.get("/api/admin/overview")
        check(res.status_code == 200, res.get_json())
        return res.get_json()

    def counts(data=None):
        data = data or report()
        return [(c["class_name"], c["image_count"], c["box_count"]) for c in data["class_stats"]]

    data = report()
    check(counts(data) == [("red_piece", 3, 5), ("white_piece", 3, 5)], counts(data))
    check(data["stats"]["labeled"] == 4, data["stats"])
    check(all(c["class_index"] == i for i, c in enumerate(data["class_stats"])), data["class_stats"])

    # Filtering or changing the metadata page must not silently change global class totals.
    filtered = admin.get("/api/admin/overview?status=trashed&page=1&page_size=20")
    check(filtered.status_code == 200 and counts(filtered.get_json()) == [("red_piece", 3, 5), ("white_piece", 3, 5)], filtered.get_json())

    # Soft delete excludes the photo immediately; restore makes it count again.
    row = save(alice, "trashable", [BOX0], uh)
    moved = alice.post(f"/api/images/{ids['trashable']}/trash", headers=uh, json={"version": row["version"]})
    check(moved.status_code == 200, moved.get_json())
    check(counts() == [("red_piece", 2, 4), ("white_piece", 3, 5)], counts())
    restored = admin.post(f"/api/admin/images/{ids['trashable']}/restore", headers=ah, json={})
    check(restored.status_code == 200, restored.get_json())
    check(counts() == [("red_piece", 3, 5), ("white_piece", 3, 5)], counts())

    # Inject malformed legacy boxes and stale boxes on unlabeled/pool photos to prove filtering.
    valid = {"cls": 0.0, "cx": .5, "cy": .5, "w": .2, "h": .2}
    invalid = [
        {"cls": True, "cx": .5, "cy": .5, "w": .2, "h": .2},
        {"cls": -1, "cx": .5, "cy": .5, "w": .2, "h": .2},
        {"cls": 99, "cx": .5, "cy": .5, "w": .2, "h": .2},
        {"cls": 0.5, "cx": .5, "cy": .5, "w": .2, "h": .2},
        {"cls": "0", "cx": .5, "cy": .5, "w": .2, "h": .2},
        {"cls": 1, "cx": .5, "cy": .5, "w": 0, "h": .2},
        {"cls": 1, "cx": 2, "cy": .5, "w": .2, "h": .2},
        {"cls": 1, "cx": .99, "cy": .5, "w": .2, "h": .2},
        {"cls": 1, "cx": .5, "cy": .5, "w": float("nan"), "h": .2},
        {"cls": 1, "cx": .5, "cy": .5},
        None,
    ]
    with closing(sqlite3.connect(Path(app.config["DATA_DIR"]) / "yolo.db")) as con:
        con.execute("UPDATE images SET boxes_json=? WHERE id=?", (json.dumps([valid, BOX0] + invalid + [BOX1]), ids["multi"]))
        # Labeled row with unreadable JSON: ignored by per-class stats.
        con.execute("UPDATE images SET status='labeled', owner_id=?, boxes_json='{broken' WHERE id=?", (reg.get_json()["user"]["id"], ids["pool-a"]))
        # Stale boxes on rows whose status is not labeled: ignored.
        con.execute("UPDATE images SET status='unlabeled', owner_id=?, boxes_json=? WHERE id=?", (reg.get_json()["user"]["id"], json.dumps([BOX0]), ids["pool-b"]))
        con.execute("UPDATE images SET boxes_json=? WHERE id=?", (json.dumps([BOX0]), ids["pool-c"]))
        con.commit()
    # multi now has 2 valid red + 1 valid white (the float cls 0.0 is valid); other valid counts unchanged.
    check(counts() == [("red_piece", 3, 4), ("white_piece", 3, 5)], counts())

    # Adding a class reports every configured class in order, including zero-count classes.
    changed = admin.post("/api/admin/classes", headers=ah, json={"classes": ["red_piece", "white_piece", "blue_piece"]})
    check(changed.status_code == 200, changed.get_json())
    check(counts() == [("red_piece", 3, 4), ("white_piece", 3, 5), ("blue_piece", 0, 0)], counts())
    blue = {"cls": 2, "cx": .5, "cy": .5, "w": .3, "h": .3}
    with closing(sqlite3.connect(Path(app.config["DATA_DIR"]) / "yolo.db")) as con:
        con.execute("UPDATE images SET status='labeled', owner_id=?, boxes_json=? WHERE id=?", (reg.get_json()["user"]["id"], json.dumps([blue, blue]), ids["pool-c"]))
        con.commit()
    check(counts() == [("red_piece", 3, 4), ("white_piece", 3, 5), ("blue_piece", 1, 2)], counts())

    # Permanent deletion removes the photo's contribution; repeated boxes count once per image.
    row = alice.get(f"/api/images/{ids['white-only']}").get_json()["image"]
    trashed = alice.post(f"/api/images/{ids['white-only']}/trash", headers=uh, json={"version": row["version"]})
    check(trashed.status_code == 200, trashed.get_json())
    check(counts() == [("red_piece", 3, 4), ("white_piece", 2, 3), ("blue_piece", 1, 2)], counts())
    # Admin may purge another owner's trashed photo. Find its current version from the page.
    page = report()
    trashed_row = next(i for i in page["images"] if i["id"] == ids["white-only"])
    purged = admin.delete(f"/api/admin/images/{ids['white-only']}", headers=ah, json={"version": trashed_row["version"]})
    check(purged.status_code == 200, purged.get_json())
    check(counts() == [("red_piece", 3, 4), ("white_piece", 2, 3), ("blue_piece", 1, 2)], counts())

    # Class stats are admin-only, like the rest of the overview response.
    anon = app.test_client()
    check(anon.get("/api/admin/overview").status_code == 401, "anonymous access")
    check(alice.get("/api/admin/overview").status_code == 403, "annotator access")

print("class annotation statistics OK")
