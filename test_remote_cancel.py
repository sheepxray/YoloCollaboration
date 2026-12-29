"""远程训练取消：取消请求即时可见、终态落库且不影响后续任务派发。"""
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone

sys.dont_write_bytecode = True
from app import create_app

ADMIN_PW = "Remote-cancel-admin-71"


def login(client):
    response = client.post("/api/login", json={"username": "admin", "password": ADMIN_PW})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.get_json()["csrf"]}


def make_pairing(admin, csrf, purpose):
    response = admin.post(
        "/api/admin/remote/pairings",
        json={"purpose": purpose, "label": "cancel-unit", "ttl_minutes": 10},
        headers=csrf,
    )
    assert response.status_code in (200, 201)
    return response.get_json()


def seed_job(server, job_id, status, worker_id=None, cancel_requested=0, message="queued"):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    station_id = "test_station"
    with closing(sqlite3.connect(server.config["DB_PATH"])) as con:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute(
            "INSERT OR IGNORE INTO remote_stations(id,name,hostname,version,token_hash,enabled,created_at,last_seen_at) "
            "VALUES(?,?,?,?,?,1,?,?)",
            (station_id, "测试标注站", "label-test", "2.0.0", "0" * 64, now, now),
        )
        con.execute(
            "INSERT INTO remote_jobs(id,station_id,worker_id,status,cancel_requested,params,dataset_name,"
            "dataset_size,dataset_sha256,progress,epoch,epochs,message,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, station_id, worker_id, status, cancel_requested, json.dumps({"epochs": 5}),
             "cancel-test.zip", 1, "0" * 64, 0, 0, 5, message, now, now),
        )
        con.commit()


with tempfile.TemporaryDirectory(prefix="yolo-remote-cancel-test-") as td:
    server = create_app(data_dir=td, admin_password=ADMIN_PW, secret_key="c" * 32)
    server.config["TESTING"] = True
    admin = server.test_client()
    csrf = login(admin)
    worker_client = server.test_client()

    pair = make_pairing(admin, csrf, "worker")
    response = worker_client.post(
        "/api/remote/worker/register",
        json={"code": pair["code"], "name": "取消测试训练端", "hostname": "gpu-test", "version": "2.0.0"},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    registered = response.get_json()
    worker_id = registered["worker_id"]
    worker_auth = {"Authorization": "Bearer " + registered["token"]}

    # 取消检查接口的鉴权与参数校验
    assert worker_client.get("/api/remote/worker/jobs/rt_0123456789abcdef/cancel-check").status_code == 401
    assert worker_client.get(
        "/api/remote/worker/jobs/bad-id/cancel-check", headers=worker_auth).status_code == 404
    assert worker_client.get(
        "/api/remote/worker/jobs/rt_ffffffffffffffff/cancel-check", headers=worker_auth).status_code == 404

    job_id = "rt_1111111111111111"
    seed_job(server, job_id, "queued")

    # 1) 节点长轮询领取任务
    response = worker_client.get("/api/remote/worker/poll?wait=0", headers=worker_auth)
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()["type"] == "job"
    assert response.get_json()["job"]["id"] == job_id

    # 2) 开始训练并回传进度
    response = worker_client.post(
        f"/api/remote/worker/jobs/{job_id}/status",
        json={"status": "running", "percent": 20, "epoch": 1, "epochs": 5, "message": "epoch 1/5"},
        headers=worker_auth,
    )
    assert response.status_code == 200
    assert response.get_json()["cancel_requested"] is False
    check = worker_client.get(
        f"/api/remote/worker/jobs/{job_id}/cancel-check", headers=worker_auth).get_json()
    assert check["cancel_requested"] is False and check["already_terminal"] is False
    assert check["status"] == "running"

    # 3) 管理端取消：立即标记取消请求，但不直接把运行中任务写成终态
    response = admin.post(f"/api/admin/remote/jobs/{job_id}/cancel", headers=csrf)
    assert response.status_code == 200, response.get_data(as_text=True)
    job = admin.get(f"/api/admin/remote/jobs/{job_id}").get_json()["job"]
    assert job["status"] == "running"
    assert job["cancel_requested"] is True

    # 4) 节点下一次取消检查立刻看到取消请求；后续进度回传不再覆盖进度
    check = worker_client.get(
        f"/api/remote/worker/jobs/{job_id}/cancel-check", headers=worker_auth).get_json()
    assert check["cancel_requested"] is True and check["already_terminal"] is False
    progress_resp = worker_client.post(
        f"/api/remote/worker/jobs/{job_id}/status",
        json={"status": "running", "percent": 60, "epoch": 3, "epochs": 5, "message": "epoch 3/5"},
        headers=worker_auth,
    ).get_json()
    assert progress_resp["cancel_requested"] is True
    heartbeat = worker_client.post(
        "/api/remote/worker/heartbeat", json={"job_id": job_id}, headers=worker_auth).get_json()
    assert heartbeat["cancel_requested"] is True

    # 5) 节点强杀后回传 cancelled 终态
    response = worker_client.post(
        f"/api/remote/worker/jobs/{job_id}/status",
        json={"status": "cancelled", "message": "已按请求取消训练"},
        headers=worker_auth,
    )
    assert response.status_code == 200
    assert response.get_json()["status"] == "cancelled"
    job = admin.get(f"/api/admin/remote/jobs/{job_id}").get_json()
    assert job["job"]["status"] == "cancelled"
    assert job["job"]["message"] == "已按请求取消训练"
    assert job["job"]["finished_at"]
    check = worker_client.get(
        f"/api/remote/worker/jobs/{job_id}/cancel-check", headers=worker_auth).get_json()
    assert check["already_terminal"] is True and check["status"] == "cancelled"
    # 终态后重复回传不得改变状态
    again = worker_client.post(
        f"/api/remote/worker/jobs/{job_id}/status",
        json={"status": "done", "message": "late"},
        headers=worker_auth,
    ).get_json()
    assert again["already_terminal"] is True
    assert admin.get(f"/api/admin/remote/jobs/{job_id}").get_json()["job"]["status"] == "cancelled"

    # 6) 取消后后续任务仍可正常派发和完成
    next_job = "rt_2222222222222222"
    seed_job(server, next_job, "queued")
    response = worker_client.get("/api/remote/worker/poll?wait=0", headers=worker_auth)
    assert response.status_code == 200
    assert response.get_json()["type"] == "job"
    assert response.get_json()["job"]["id"] == next_job
    done = worker_client.post(
        f"/api/remote/worker/jobs/{next_job}/status",
        json={"status": "done", "result": {"best": "weights/best.pt"}, "metrics": {"mAP": 0.9},
              "message": "训练完成"},
        headers=worker_auth,
    ).get_json()
    assert done["status"] == "done"
    assert admin.get(f"/api/admin/remote/jobs/{next_job}").get_json()["job"]["status"] == "done"

    # 7) 排队中取消直接落终态，且节点不再领取
    queued_job = "rt_3333333333333333"
    seed_job(server, queued_job, "queued")
    assert admin.post(f"/api/admin/remote/jobs/{queued_job}/cancel", headers=csrf).status_code == 200
    assert admin.get(f"/api/admin/remote/jobs/{queued_job}").get_json()["job"]["status"] == "cancelled"
    response = worker_client.get("/api/remote/worker/poll?wait=0", headers=worker_auth)
    assert response.get_json()["type"] == "idle"

print("REMOTE CANCEL TEST PASSED")
