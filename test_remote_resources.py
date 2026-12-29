"""Remote-training worker resource telemetry regression checks."""
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True
from app import create_app
from remote_training import normalize_resources, public_worker

ADMIN_PW = "Remote-resource-admin-71"


def login(client):
    response = client.post("/api/login", json={"username": "admin", "password": ADMIN_PW})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.get_json()["csrf"]}


def register_worker(client, admin, csrf):
    response = admin.post(
        "/api/admin/remote/pairings",
        json={"purpose": "worker", "label": "unit", "ttl_minutes": 10},
        headers=csrf,
    )
    assert response.status_code in (200, 201)
    code = response.get_json()["code"]
    response = client.post(
        "/api/remote/worker/register",
        json={
            "code": code,
            "name": "测试训练端",
            "hostname": "gpu-box",
            "version": "2.0.0",
            "capabilities": {"gpu": "RTX 5060", "cuda": True, "local_dataset": True},
        },
    )
    assert response.status_code == 201
    body = response.get_json()
    return body["worker_id"], {"Authorization": "Bearer " + body["token"]}


with tempfile.TemporaryDirectory(prefix="yolo-remote-resources-test-") as td:
    server = create_app(data_dir=td, admin_password=ADMIN_PW, secret_key="r" * 32)
    server.config["TESTING"] = True
    admin = server.test_client()
    csrf = login(admin)
    worker_client = server.test_client()
    worker_id, auth = register_worker(worker_client, admin, csrf)

    overview = admin.get("/api/admin/remote/overview").get_json()
    worker = next(w for w in overview["workers"] if w["id"] == worker_id)
    assert worker["resources"] is None and worker["resources_stale"] is True

    # Malformed / hostile values are clipped or dropped before storage.
    payload = {
        "job_id": "",
        "resources": {
            "cpu": {"percent": 137.5, "cores": 99999},
            "memory": {"used": 500, "total": 1000, "percent": -5},
            "gpu": {
                "available": True,
                "devices": [
                    {
                        "index": 0,
                        "name": "NVIDIA <RTX> \u0000 5060",
                        "used": 3 * 1024 ** 3,
                        "total": 6 * 1024 ** 3,
                        "percent": 50.0,
                        "utilization": 44.4,
                    },
                    {"index": 1, "name": "bad", "used": "nan", "total": -1},
                ],
            },
            "evil": "x" * 100000,
        },
    }
    response = worker_client.post("/api/remote/worker/heartbeat", json=payload, headers=auth)
    assert response.status_code == 200
    worker = next(
        w for w in admin.get("/api/admin/remote/overview").get_json()["workers"]
        if w["id"] == worker_id
    )
    resources = worker["resources"]
    assert resources is not None and worker["resources_stale"] is False
    assert resources["cpu"] == {"percent": 100.0, "cores": 4096}
    assert resources["memory"]["used"] == 500 and resources["memory"]["total"] == 1000
    assert resources["memory"]["percent"] == 0.0
    first = resources["gpu"]["devices"][0]
    assert first["name"] == "NVIDIA <RTX> 5060"
    assert first["used"] == 3 * 1024 ** 3 and first["total"] == 6 * 1024 ** 3
    assert first["percent"] == 50.0 and first["utilization"] == 44.4
    assert "evil" not in resources and "received_at" in resources and "age_seconds" in resources

    # Heartbeats without resources (older workers / rejected payloads) keep the last valid snapshot.
    for body in ({"job_id": ""}, {"job_id": "", "resources": "junk"}):
        assert worker_client.post("/api/remote/worker/heartbeat", json=body, headers=auth).status_code == 200
        worker = next(
            w for w in admin.get("/api/admin/remote/overview").get_json()["workers"]
            if w["id"] == worker_id
        )
        assert worker["resources"] is not None and worker["resources"]["cpu"]["percent"] == 100.0

    # Snapshots older than the staleness window are flagged while the worker stays online.
    stamp = datetime.now(timezone.utc)
    with closing(sqlite3.connect(server.config["DB_PATH"])) as con:
        stale_snapshot = dict(resources)
        stale_snapshot["received_at"] = (stamp - timedelta(seconds=120)).isoformat(timespec="seconds")
        con.execute(
            "UPDATE remote_workers SET resources=?, last_seen_at=? WHERE id=?",
            (json.dumps(stale_snapshot), stamp.isoformat(timespec="seconds"), worker_id),
        )
        con.commit()
    worker = next(
        w for w in admin.get("/api/admin/remote/overview").get_json()["workers"]
        if w["id"] == worker_id
    )
    assert worker["online"] is True and worker["resources_stale"] is True
    assert worker["resources"]["age_seconds"] >= 45

    page = admin.get("/").get_data(as_text=True)
    assert 'id="rmMonitorCard"' in page and 'id="rmMonitorBody"' in page

    # Legacy database without remote_workers.resources is migrated in place.
    with closing(sqlite3.connect(server.config["DB_PATH"])) as con:
        con.execute("ALTER TABLE remote_workers DROP COLUMN resources")
        con.commit()
    migrated = create_app(data_dir=td, admin_password=ADMIN_PW, secret_key="r" * 32)
    with closing(sqlite3.connect(migrated.config["DB_PATH"])) as con:
        columns = [row[1] for row in con.execute("PRAGMA table_info(remote_workers)")]
    assert "resources" in columns

print("REMOTE RESOURCES TEST PASSED")
