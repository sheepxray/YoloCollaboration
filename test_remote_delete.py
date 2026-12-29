"""Manual cleanup of revoked remote-training records."""
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone

sys.dont_write_bytecode = True
from app import create_app

ADMIN_PW = "Remote-delete-admin-71"


def login(client):
    response = client.post("/api/login", json={"username": "admin", "password": ADMIN_PW})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.get_json()["csrf"]}


def make_pairing(admin, csrf, purpose):
    response = admin.post(
        "/api/admin/remote/pairings",
        json={"purpose": purpose, "label": "unit", "ttl_minutes": 10},
        headers=csrf,
    )
    assert response.status_code in (200, 201)
    data = response.get_json()
    data["id"] = data["pairing"]["id"]
    return data


with tempfile.TemporaryDirectory(prefix="yolo-remote-delete-test-") as td:
    server = create_app(data_dir=td, admin_password=ADMIN_PW, secret_key="d" * 32)
    server.config["TESTING"] = True
    admin = server.test_client()
    csrf = login(admin)
    worker_client = server.test_client()
    station_client = server.test_client()

    # Register one worker and one station through their one-time pairing codes.
    worker_pair = make_pairing(admin, csrf, "worker")
    response = worker_client.post(
        "/api/remote/worker/register",
        json={"code": worker_pair["code"], "name": "测试训练端", "hostname": "gpu-box", "version": "2.0.0"},
    )
    assert response.status_code == 201
    worker_id = response.get_json()["worker_id"]
    worker_auth = {"Authorization": "Bearer " + response.get_json()["token"]}

    station_pair = make_pairing(admin, csrf, "station")
    response = station_client.post(
        "/api/remote/station/register",
        json={"code": station_pair["code"], "name": "测试标注站", "hostname": "label-box", "version": "2.0.0"},
    )
    assert response.status_code == 201
    station_id = response.get_json()["station_id"]

    # Active records cannot be deleted until revoked.
    assert admin.delete(f"/api/admin/remote/workers/{worker_id}", headers=csrf).status_code == 409
    assert admin.delete(f"/api/admin/remote/stations/{station_id}", headers=csrf).status_code == 409

    # Used pairings are deletable; active pairings require revoke first.
    assert admin.delete(f"/api/admin/remote/pairings/{worker_pair['id']}", headers=csrf).status_code == 200
    active_pair = make_pairing(admin, csrf, "worker")
    assert admin.delete(f"/api/admin/remote/pairings/{active_pair['id']}", headers=csrf).status_code == 409
    assert admin.post(f"/api/admin/remote/pairings/{active_pair['id']}/revoke", headers=csrf).status_code == 200
    assert admin.delete(f"/api/admin/remote/pairings/{active_pair['id']}", headers=csrf).status_code == 200
    assert admin.delete(f"/api/admin/remote/pairings/{active_pair['id']}", headers=csrf).status_code == 404

    # Seed jobs directly so the test focuses on cleanup behavior.
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    finished = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(timespec="seconds")
    with closing(sqlite3.connect(server.config["DB_PATH"])) as con:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute(
            "INSERT INTO remote_jobs(id,station_id,worker_id,status,params,dataset_name,dataset_size,dataset_sha256,"
            "progress,epoch,epochs,message,created_at,updated_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("rt_del_done", station_id, worker_id, "done", json.dumps({"epochs": 1}), "d.zip", 1, "0" * 64,
             100, 1, 1, "done", now, now, finished),
        )
        con.execute(
            "INSERT INTO remote_jobs(id,station_id,worker_id,status,params,dataset_name,dataset_size,dataset_sha256,"
            "progress,epoch,epochs,message,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("rt_del_queued", station_id, None, "queued", json.dumps({"epochs": 1}), "q.zip", 1, "0" * 64,
             0, 0, 1, "queued", now, now),
        )
        con.execute(
            "INSERT INTO remote_job_events(job_id,ts,kind,message) VALUES(?,?,?,?)",
            ("rt_del_done", now, "done", "done"),
        )
        con.commit()

    # Revoking the worker fails its running job; deleting it keeps historical jobs but detaches them.
    assert admin.post(f"/api/admin/remote/workers/{worker_id}/revoke", headers=csrf).status_code == 200
    assert worker_client.post("/api/remote/worker/heartbeat", json={}, headers=worker_auth).status_code == 401
    response = admin.delete(f"/api/admin/remote/workers/{worker_id}", headers=csrf)
    assert response.status_code == 200 and response.get_json()["detached_jobs"] == 1
    overview = admin.get("/api/admin/remote/overview").get_json()
    assert all(w["id"] != worker_id for w in overview["workers"])
    with closing(sqlite3.connect(server.config["DB_PATH"])) as con:
        row = con.execute("SELECT worker_id FROM remote_jobs WHERE id='rt_del_done'").fetchone()
        assert row is not None and row[0] is None

    # Revoking the station cancels its queued job; deleting it cascades jobs and events.
    assert admin.post(f"/api/admin/remote/stations/{station_id}/revoke", headers=csrf).status_code == 200
    response = admin.delete(f"/api/admin/remote/stations/{station_id}", headers=csrf)
    assert response.status_code == 200 and response.get_json()["deleted_jobs"] == 2
    overview = admin.get("/api/admin/remote/overview").get_json()
    assert all(s["id"] != station_id for s in overview["stations"])
    with closing(sqlite3.connect(server.config["DB_PATH"])) as con:
        assert con.execute("SELECT COUNT(*) FROM remote_jobs WHERE station_id=?", (station_id,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM remote_job_events WHERE job_id='rt_del_done'").fetchone()[0] == 0

print("REMOTE DELETE TEST PASSED")
