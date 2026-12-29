# -*- coding: utf-8 -*-
"""一键训练到最佳（auto_best）回归测试。"""
import io
import json
import sys
import tempfile
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True

from app import create_app
from remote_training import RemoteError, validate_job_params

ADMIN_PW = "Remote-auto-best-admin-71"


def login(client):
    response = client.post("/api/login", json={"username": "admin", "password": ADMIN_PW})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.get_json()["csrf"]}


def register_worker(client, admin, csrf, name, capabilities):
    response = admin.post(
        "/api/admin/remote/pairings",
        json={"purpose": "worker", "label": name, "ttl_minutes": 10},
        headers=csrf,
    )
    assert response.status_code in (200, 201)
    code = response.get_json()["code"]
    response = client.post(
        "/api/remote/worker/register",
        json={"code": code, "name": name, "hostname": "gpu-box", "version": "1.1.0", "capabilities": capabilities},
    )
    assert response.status_code == 201
    body = response.get_json()
    return body["worker_id"], {"Authorization": "Bearer " + body["token"]}


def tiny_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("data.yaml", "train: images/train\nval: images/val\nnames:\n  0: object\n")
        zf.writestr("images/train/a.txt", "x")
        zf.writestr("labels/train/a.txt", "0 0.5 0.5 0.2 0.2\n")
    return buf.getvalue()


def test_validation():
    normal = validate_job_params({"epochs": 50})
    assert normal["auto_best"] is False and normal["epochs"] == 50 and "auto_patience" not in normal

    auto = validate_job_params({"epochs": 50, "auto_best": True})
    assert auto["auto_best"] is True and auto["epochs"] == 300 and auto["auto_patience"] == 30

    auto500 = validate_job_params({"epochs": 500, "auto_best": "1"})
    assert auto500["epochs"] == 500 and auto500["auto_patience"] == 50

    for raw in ("maybe", [], {}):
        try:
            validate_job_params({"epochs": 50, "auto_best": raw})
        except RemoteError as exc:
            assert "auto_best" in exc.message
        else:
            raise AssertionError("非法 auto_best 未拒绝：" + repr(raw))


def test_api_and_worker_poll():
    with tempfile.TemporaryDirectory(prefix="yolo-auto-best-test-") as td:
        server = create_app(data_dir=td, admin_password=ADMIN_PW, secret_key="a" * 32)
        server.config["TESTING"] = True
        admin = server.test_client()
        csrf = login(admin)
        old_client = server.test_client()
        new_client = server.test_client()
        old_id, old_auth = register_worker(
            old_client, admin, csrf, "旧节点", {"gpu": "RTX", "cuda": True, "local_dataset": True}
        )
        new_id, new_auth = register_worker(
            new_client, admin, csrf, "新节点", {"gpu": "RTX", "cuda": True, "local_dataset": True, "auto_best": True}
        )

        params = lambda source="local": json.dumps({
            "dataset_source": source, "epochs": 50, "imgsz": 640, "batch": 16,
            "device": "0", "val_ratio": 0.15, "model": "yolo26n.pt", "auto_best": True,
        })

        response = admin.post("/api/admin/remote/jobs", data={"params": params(), "worker_id": old_id}, headers=csrf)
        assert response.status_code == 400 and "不支持一键训练到最佳" in response.get_json()["error"]

        response = admin.post("/api/admin/remote/jobs", data={"params": params(), "worker_id": new_id}, headers=csrf)
        assert response.status_code == 201
        accepted = response.get_json()["job"]
        assert accepted["params"]["auto_best"] is True
        assert accepted["params"]["epochs"] == 300 and accepted["params"]["auto_patience"] == 30
        assert accepted["epochs"] == 300
        assert admin.post(f"/api/admin/remote/jobs/{accepted['id']}/cancel", headers=csrf).status_code == 200

        # 未指定节点的自动寻优上传任务：旧节点领取不到，新节点可以领取。
        response = admin.post(
            "/api/admin/remote/jobs",
            data={"params": params("upload"), "dataset": (io.BytesIO(tiny_zip()), "tiny.zip")},
            headers=csrf, content_type="multipart/form-data",
        )
        assert response.status_code == 201, response.get_json()
        upload_job = response.get_json()["job"]
        assert upload_job["params"]["auto_best"] is True and upload_job["worker_id"] is None

        old_poll = old_client.get("/api/remote/worker/poll?wait=0", headers=old_auth).get_json()
        assert old_poll.get("type") != "job", old_poll
        new_poll = new_client.get("/api/remote/worker/poll?wait=0", headers=new_auth).get_json()
        assert new_poll.get("type") == "job" and new_poll["job"]["id"] == upload_job["id"]
        assert new_poll["job"]["params"]["auto_best"] is True and new_poll["job"]["epochs"] == 300

        # 新版节点可在心跳中刷新能力标记（旧凭证无需重新配对即可获得 auto_best）。
        assert old_client.post(
            "/api/remote/worker/heartbeat",
            json={"job_id": "", "capabilities": {"local_dataset": True, "auto_best": True}},
            headers=old_auth,
        ).status_code == 200
        overview = admin.get("/api/admin/remote/overview").get_json()
        old_worker = next(w for w in overview["workers"] if w["id"] == old_id)
        assert old_worker["capabilities"].get("auto_best") is True

        page = admin.get("/").get_data(as_text=True)
        assert 'id="rmJobAutoBestBtn"' in page and "一键训练到最佳" in page
        script = Path(__file__).resolve().parent.joinpath("static", "app.js").read_text(encoding="utf-8")
        assert "submitRemoteJob(true)" in script and "auto_best: !!autoBest" in script


def test_worker_and_trainer_simulation():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from YoloTrain.remote_training.worker import RemoteWorker

    with tempfile.TemporaryDirectory(prefix="yolo-auto-best-sim-") as td:
        job_dir = Path(td) / "job"
        job_dir.mkdir()
        data_yaml = Path(td) / "data.yaml"
        data_yaml.write_text("path: .\ntrain: images/train\nval: images/val\nnames:\n  0: object\n", encoding="utf-8")
        worker = RemoteWorker(server="http://127.0.0.1:1", name="sim", work_dir=Path(td) / "work", simulate=True,
                              sim_seconds=0.4, heartbeat_interval=60)
        posted = []
        worker._post_status = lambda job_id, payload: posted.append(payload) or {}
        worker._run_training("rt_0000000000000000", job_dir, data_yaml,
                             {"imgsz": 32, "batch": 1, "device": "cpu", "model": "yolo11n.pt",
                              "auto_best": True, "auto_patience": 3}, 12)
        progress = json.loads((job_dir / "progress.json").read_text(encoding="utf-8"))
        assert progress["state"] == "done" and progress["result"]["auto_best"] is True
        assert progress["result"]["epochs"] == 12 and "自动寻优" in progress["message"]
        assert any(p.get("status") == "done" and p.get("result", {}).get("auto_best") is True for p in posted)
        assert any("自动寻优" in str(p.get("message") or "") for p in posted if p.get("status") == "running")


if __name__ == "__main__":
    test_validation()
    test_api_and_worker_poll()
    test_worker_and_trainer_simulation()
    print("REMOTE AUTO BEST TEST PASSED")
