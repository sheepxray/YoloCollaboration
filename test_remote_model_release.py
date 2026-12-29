# -*- coding: utf-8 -*-
"""模型保存链路回归测试。

链路：训练端回传 Collaboration 服务端 → 默认经 FRP 线路到 Home 发布节点上传 GitHub Release
→ FRP 失败时由 Collaboration 服务端直传 GitHub Release 兜底。
"""
import hashlib
import io
import json
import sys
import tempfile
import time
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True

ADMIN_PW = "Remote-model-release-admin-73"
JOB_ID = "rt_0123456789abcdef"


def login(client):
    response = client.post("/api/login", json={"username": "admin", "password": ADMIN_PW})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.get_json()["csrf"]}


def register_worker(client, admin, csrf, name="GPU 节点"):
    response = admin.post(
        "/api/admin/remote/pairings",
        json={"purpose": "worker", "label": name, "ttl_minutes": 10},
        headers=csrf,
    )
    assert response.status_code in (200, 201)
    code = response.get_json()["code"]
    response = client.post(
        "/api/remote/worker/register",
        json={"code": code, "name": name, "hostname": "gpu-box", "version": "1.2.0",
              "capabilities": {"gpu": "RTX", "cuda": True, "local_dataset": True}},
    )
    assert response.status_code == 201, response.get_json()
    body = response.get_json()
    return body["worker_id"], {"Authorization": "Bearer " + body["token"]}


def tiny_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("data.yaml", "train: images/train\nval: images/val\nnames:\n  0: object\n")
        zf.writestr("images/train/a.txt", "x")
        zf.writestr("labels/train/a.txt", "0 0.5 0.5 0.2 0.2\n")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. manifest + GitHub 发布幂等与归属保护（纯逻辑，使用假 gh runner）
# ---------------------------------------------------------------------------

def test_manifest_and_publish_model_release():
    from model_release import (
        ModelPublishError,
        PermanentModelError,
        build_manifest,
        publish_model_release,
        validate_model_manifest,
    )

    with tempfile.TemporaryDirectory(prefix="yolo-model-release-") as td:
        pkg = Path(td) / ("yolo_model_%s.pt" % JOB_ID)
        pkg.write_bytes(b"fake-model-weights")
        digest = hashlib.sha256(pkg.read_bytes()).hexdigest()
        manifest = build_manifest(JOB_ID, pkg, {"best_epoch": 12, "epochs": 12, "metrics": {"mAP50": 0.9}}, "sheepxray/YoloTrain")
        assert manifest["job_id"] == JOB_ID and manifest["repository"] == "sheepxray/YoloTrain"
        assert manifest["asset_name"] == "yolo_model_rt_0123456789abcdef.pt"
        assert manifest["sha256"] == digest and manifest["size"] == len(b"fake-model-weights")
        assert manifest["metadata"]["metrics"]["mAP50"] == 0.9
        validate_model_manifest(manifest, "sheepxray/YoloTrain")

        calls = []
        state = {"exists": False, "draft": False}

        class Proc:
            def __init__(self, returncode=0, stdout="", stderr=""):
                self.returncode, self.stdout, self.stderr = returncode, stdout, stderr

        def runner(argv, timeout=None):
            calls.append(list(argv))
            action = argv[1]  # runner receives args after gh: release <action> tag ...
            if action == "view":
                if not state["exists"]:
                    return Proc(1, "", "release not found")
                release = {
                    "url": "https://github.com/sheepxray/YoloTrain/releases/tag/" + manifest["tag"],
                    "isDraft": state["draft"], "isPrerelease": False,
                    "body": "<!-- yolo-model-job:%s -->" % JOB_ID,
                    "name": manifest["title"],
                    "assets": [{"name": manifest["asset_name"], "size": manifest["size"], "state": "uploaded"}],
                }
                return Proc(0, json.dumps(release), "")
            if action == "create":
                state["exists"] = True
                return Proc(0, "created", "")
            if action == "upload":
                return Proc(0, "uploaded", "")
            if action == "edit":
                state["draft"] = False
                return Proc(0, "edited", "")
            raise AssertionError("unexpected gh args: %r" % (argv,))

        published = publish_model_release(pkg, manifest, gh_path="gh", gh_runner=runner, timeout=30)
        assert published["status"] == "published" and published["tag"] == manifest["tag"]
        assert any(c[:3] == ["release", "create", manifest["tag"]] for c in calls)
        create_count = sum(1 for c in calls if c[:3] == ["release", "create", manifest["tag"]])
        # 幂等：第二次发布直接复用已有 release，不再 create
        published2 = publish_model_release(pkg, manifest, gh_path="gh", gh_runner=runner, timeout=30)
        assert published2["status"] == "published"
        assert sum(1 for c in calls if c[:3] == ["release", "create", manifest["tag"]]) == create_count

        # 同名 release 属于其他任务时必须拒绝，避免覆盖他人产物
        state["exists"] = True

        def foreign_runner(argv, timeout=None):
            return Proc(0, json.dumps({
                "url": "https://github.com/sheepxray/YoloTrain/releases/tag/" + manifest["tag"],
                "isDraft": False, "isPrerelease": False,
                "body": "someone else's release", "name": "other",
                "assets": [],
            }), "")

        try:
            publish_model_release(pkg, manifest, gh_path="gh", gh_runner=foreign_runner, timeout=30)
        except (PermanentModelError, ModelPublishError) as exc:
            assert "归属" in str(exc) or "yolo-model-job" in str(exc) or "release" in str(exc).lower()
        else:
            raise AssertionError("异任务同名 Release 未被拒绝")


# ---------------------------------------------------------------------------
# 2. 服务端模型存储校验
# ---------------------------------------------------------------------------

def test_model_store_upload_validation():
    from model_release_manager import ModelReleaseManager, ModelUploadError

    with tempfile.TemporaryDirectory(prefix="yolo-model-store-") as td:
        manager = ModelReleaseManager({"enabled": True, "root": td, "github_direct_enabled": False})
        payload = b"model-bytes-v1"
        digest = hashlib.sha256(payload).hexdigest()
        info = manager.store_upload(JOB_ID, io.BytesIO(payload), len(payload), digest)
        assert info["size"] == len(payload) and info["sha256"] == digest
        stored = manager.package_path(JOB_ID)
        assert stored.is_file() and stored.read_bytes() == payload
        assert not list(manager.uploads_dir.glob("*.part"))

        for bad_stream, bad_size, bad_sha, keyword in (
            (io.BytesIO(payload), 0, digest, "大小"),
            (io.BytesIO(payload), len(payload), "0" * 64, "SHA-256"),
            (io.BytesIO(payload + b"x"), len(payload), digest, "超过"),
            (io.BytesIO(payload[:2]), len(payload), digest, "不一致"),
        ):
            try:
                manager.store_upload(JOB_ID, bad_stream, bad_size, bad_sha)
            except ModelUploadError as exc:
                assert keyword in str(exc), str(exc)
            else:
                raise AssertionError("无效上传未被拒绝: " + keyword)
        assert not list(manager.uploads_dir.glob("*.part"))


# ---------------------------------------------------------------------------
# 3. 服务端模型管理器：FRP 优先 → 服务端直传兜底
# ---------------------------------------------------------------------------

def test_manager_frp_fallback(monkeypatch):
    import model_release_manager as mrm
    from model_release import build_manifest

    with tempfile.TemporaryDirectory(prefix="yolo-model-manager-") as td:
        root = Path(td)
        config = {
            "enabled": True, "repository": "sheepxray/YoloTrain", "root": str(root / "server"),
            "github_direct_enabled": True, "transfer_retries": 1,
            "remote_poll_seconds": 0.05, "remote_timeout_seconds": 5,
            "github_timeout_seconds": 10,
        }
        events = []
        manager = mrm.ModelReleaseManager(config, lambda jid, patch, message: events.append((jid, dict(patch), message)))
        payload = b"model-bytes-frp"
        digest = hashlib.sha256(payload).hexdigest()
        manager.store_upload(JOB_ID, io.BytesIO(payload), len(payload), digest)

        def direct_fail(*args, **kwargs):
            raise RuntimeError("github direct blocked")

        monkeypatch.setattr(mrm, "publish_model_release", direct_fail)
        uploads = []
        status_calls = {"n": 0}

        class FakeReleaseClient:
            def __init__(self, cfg):
                self.cfg = cfg

            def upload(self, package, manifest):
                uploads.append((Path(package).name, manifest["tag"], manifest["sha256"]))

            def fetch_status(self, job_id):
                status_calls["n"] += 1
                if status_calls["n"] == 1:
                    return {"status": "publishing"}
                return {"status": "published",
                        "release_url": "https://github.com/sheepxray/YoloTrain/releases/tag/model-" + job_id,
                        "published_at": "2026-12-29T00:00:00+00:00"}

        monkeypatch.setattr(mrm, "ReleaseClient", FakeReleaseClient)

        assert manager.start_publish(JOB_ID, {"best_epoch": 3, "epochs": 3}) is True
        deadline = time.time() + 8
        while time.time() < deadline and not any(e[1].get("status") == "published" for e in events):
            time.sleep(0.05)
        statuses = [e[1]["status"] for e in events]
        assert "frp_uploading" in statuses
        assert "awaiting_release" in statuses and statuses[-1] == "published", statuses
        final = events[-1][1]
        assert final["route"] == "frp" and final["worker_direct_error"] == ""
        assert "server_direct_uploading" not in statuses
        assert final.get("frp_error", "") == "" and final.get("server_direct_error", "") == ""
        assert uploads and uploads[0][0] == "yolo_model_rt_0123456789abcdef.pt"
        assert status_calls["n"] >= 2


# ---------------------------------------------------------------------------
# 4. 全链路 API：worker 上传模型 → status done → 服务端 FRP 发布回写任务
# ---------------------------------------------------------------------------

def test_api_upload_and_async_publish(monkeypatch):
    import model_release_manager as mrm
    from app import create_app
    import remote_training

    monkeypatch.setenv("YOLO_MODEL_GITHUB_DIRECT", "0")
    monkeypatch.setenv("YOLO_MODEL_RELEASE_ENABLED", "1")
    monkeypatch.setenv("YOLO_MODEL_RELEASE_REPO", "sheepxray/YoloTrain")
    monkeypatch.setenv("YOLO_MODEL_RELEASE_REMOTE_ROOT", "/tmp/yolo-unused-model-release")

    uploads = []

    class FakeReleaseClient:
        def __init__(self, cfg):
            self.cfg = cfg

        def upload(self, package, manifest):
            uploads.append((Path(package).read_bytes(), manifest))

        def fetch_status(self, job_id):
            return {"status": "published",
                    "release_url": "https://github.com/sheepxray/YoloTrain/releases/tag/" + uploads[-1][1]["tag"],
                    "published_at": "2026-12-29T00:00:00+00:00"}

    monkeypatch.setattr(mrm, "ReleaseClient", FakeReleaseClient)

    with tempfile.TemporaryDirectory(prefix="yolo-model-api-") as td:
        app = create_app(
            data_dir=td, admin_password=ADMIN_PW, secret_key="m" * 32,
            release_config={"enabled": True, "github_direct_enabled": False,
                            "transfer_retries": 1, "remote_poll_seconds": 0.05,
                            "remote_timeout_seconds": 5},
        )
        app.config["TESTING"] = True
        admin = app.test_client()
        csrf = login(admin)
        worker = app.test_client()
        worker_id, auth = register_worker(worker, admin, csrf)

        response = admin.post(
            "/api/admin/remote/jobs",
            data={"params": json.dumps({"dataset_source": "upload", "epochs": 2, "imgsz": 160,
                                         "batch": 2, "device": "cpu", "model": "yolo11n.pt"}),
                  "dataset": (io.BytesIO(tiny_zip()), "tiny.zip")},
            headers=csrf, content_type="multipart/form-data",
        )
        assert response.status_code == 201, response.get_json()
        job_id = response.get_json()["job"]["id"]
        polled = worker.get("/api/remote/worker/poll?wait=0", headers=auth).get_json()
        assert polled["type"] == "job" and polled["job"]["id"] == job_id

        payload = b"weights-from-training-host"
        digest = hashlib.sha256(payload).hexdigest()
        upload_headers = {**auth, "X-Model-Size": str(len(payload)), "X-Model-Sha256": digest,
                          "Content-Type": "application/octet-stream"}

        # 校验失败不落盘
        bad = worker.post(f"/api/remote/worker/jobs/{job_id}/model", data=b"x" * len(payload),
                          headers={**upload_headers, "X-Model-Size": str(len(payload))})
        assert bad.status_code == 400 and "SHA-256" in bad.get_json()["error"]

        uploaded = worker.post(f"/api/remote/worker/jobs/{job_id}/model", data=payload, headers=upload_headers)
        assert uploaded.status_code == 201, uploaded.get_json()
        assert uploaded.get_json()["sha256"] == digest

        # 未归属该节点的 client 无法上传
        other = app.test_client()
        other_id, other_auth = register_worker(other, admin, csrf, name="另一个节点")
        denied = other.post(f"/api/remote/worker/jobs/{job_id}/model", data=payload,
                            headers={**other_auth, "X-Model-Size": str(len(payload)), "X-Model-Sha256": digest,
                                     "Content-Type": "application/octet-stream"})
        assert denied.status_code == 404

        result = {
            "best_weights": "C:/remote/job/best.pt", "best_epoch": 2, "epochs": 2,
            "auto_best": True, "metrics": {"mAP50": 0.88},
            "model_release": {
                "status": "server_received", "route": "server",
                "repository": "sheepxray/YoloTrain", "tag": "model-" + job_id,
                "asset_name": "yolo_model_" + job_id + ".pt", "size": len(payload), "sha256": digest,
                "worker_direct_error": "gh: 未登录",
            },
        }
        done = worker.post(f"/api/remote/worker/jobs/{job_id}/status",
                           json={"status": "done", "result": result, "metrics": {"mAP50": 0.88},
                                 "message": "训练完成"}, headers=auth)
        assert done.status_code == 200 and done.get_json()["status"] == "done"

        deadline = time.time() + 8
        detail = {}
        while time.time() < deadline:
            detail = admin.get(f"/api/admin/remote/jobs/{job_id}").get_json()
            rel = ((detail.get("job") or {}).get("result") or {}).get("model_release") or {}
            if rel.get("status") in ("published", "failed"):
                break
            time.sleep(0.05)
        rel = detail["job"]["result"]["model_release"]
        assert rel["status"] == "published", rel
        assert rel["route"] == "frp"
        assert rel["release_url"].startswith("https://github.com/sheepxray/YoloTrain/releases/tag/")
        assert rel["worker_direct_error"] == "gh: 未登录"
        assert rel.get("server_direct_error", "") == ""
        assert rel["sha256"] == digest
        assert uploads and uploads[0][0] == payload
        assert uploads[0][1]["metadata"]["auto_best"] is True

        # 任务终态后禁止再次上传
        again = worker.post(f"/api/remote/worker/jobs/{job_id}/model", data=payload, headers=upload_headers)
        assert again.status_code == 409

        # 事件流包含模型上传与发布事件；页面含模型保存展示标记
        events = [e["kind"] for e in detail.get("events", [])]
        assert "model_uploaded" in events and "model_release" in events
        script = Path(__file__).resolve().parent.joinpath("static", "app.js").read_text(encoding="utf-8")
        assert "模型保存" in script and "model_release" in script and "worker_direct_error" in script


# ---------------------------------------------------------------------------
# 5. FRP 主机模型发布接收器
# ---------------------------------------------------------------------------

def test_model_release_receiver_publish(monkeypatch):
    import model_release_receiver as mrr
    from model_release import build_manifest

    with tempfile.TemporaryDirectory(prefix="yolo-model-receiver-") as td:
        root = Path(td)
        receiver = mrr.ModelReleaseReceiver(root, {
            "repository": "sheepxray/YoloTrain", "gh_path": "gh", "max_attempts": 2, "retry_delay_seconds": 0,
        })
        payload = b"frp-received-model"
        pkg = receiver.dirs["incoming"] / ("yolo_model_" + JOB_ID + ".pt")
        pkg.write_bytes(payload)
        manifest = build_manifest(JOB_ID, pkg, {"best_epoch": 1, "epochs": 1}, "sheepxray/YoloTrain")
        (receiver.dirs["ready"] / (JOB_ID + ".ready")).write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

        calls = []
        published = {
            "status": "published", "repository": "sheepxray/YoloTrain", "release_url":
            "https://github.com/sheepxray/YoloTrain/releases/tag/" + manifest["tag"],
            "tag": manifest["tag"], "asset_name": manifest["asset_name"], "size": manifest["size"],
            "sha256": manifest["sha256"], "published_at": "2026-12-29T00:00:00+00:00",
        }

        def fake_publish(archive, man, **kwargs):
            calls.append((Path(archive), dict(man), kwargs))
            return published

        monkeypatch.setattr(mrr, "publish_model_release", fake_publish)
        summary = receiver.run_once()
        assert summary["processed"] == [JOB_ID + ".ready"] and calls
        assert summary["published"] == 1
        assert Path(calls[0][0]).is_file() and Path(calls[0][0]).parent.name == manifest["tag"]
        status = json.loads((receiver.dirs["status"] / (JOB_ID + ".json")).read_text(encoding="utf-8"))
        assert status["status"] == "published" and status["release_url"] == published["release_url"]
        assert (receiver.dirs["processed"] / (JOB_ID + ".ready")).is_file()
        assert not (receiver.dirs["ready"] / (JOB_ID + ".ready")).exists()
        # 再跑一次保持幂等
        again = receiver.run_once()
        assert again["processed"] == [] and again["published"] == 0

        # 失败重试：模型先到但传输损坏 → 写 retry_wait，修复后可继续发布
        job_bad = "rt_1111111111111111"
        pkg_bad = receiver.dirs["incoming"] / ("yolo_model_" + job_bad + ".pt")
        pkg_bad.write_bytes(b"corrupt")
        manifest_bad = build_manifest(job_bad, pkg_bad, {}, "sheepxray/YoloTrain")
        manifest_bad["sha256"] = "0" * 64
        (receiver.dirs["ready"] / (job_bad + ".ready")).write_text(json.dumps(manifest_bad, ensure_ascii=False), encoding="utf-8")
        result = receiver.run_once()
        assert result["pending"] == [job_bad + ".ready"]
        status_bad = json.loads((receiver.dirs["status"] / (job_bad + ".json")).read_text(encoding="utf-8"))
        assert status_bad["status"] in ("retry_wait", "failed")
        assert (receiver.dirs["ready"] / (job_bad + ".ready")).exists()


# ---------------------------------------------------------------------------
# 6. 训练端 worker._finalize_model 三级回退
# ---------------------------------------------------------------------------

def test_worker_finalize_three_routes(monkeypatch):
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    import YoloTrain.remote_training.worker as worker_mod
    from YoloTrain.remote_training.worker import RemoteWorker

    with tempfile.TemporaryDirectory(prefix="yolo-model-worker-") as td:
        td = Path(td)
        job_dir = td / "job"
        job_dir.mkdir()
        weights = job_dir / "best.pt"
        weights.write_bytes(b"worker-model-weights")
        progress = {"state": "done", "result": {"best_weights": str(weights), "epochs": 5,
                                                 "best_epoch": 4, "auto_best": True,
                                                 "metrics": {"mAP50": 0.91}}}

        def make_worker():
            w = RemoteWorker(server="http://127.0.0.1:1", name="gpu-test", work_dir=td / ("work-" + str(time.time_ns())),
                             github_repo="sheepxray/YoloTrain")
            calls = []
            w.client.upload_model = lambda job_id, package, sha, size: calls.append((job_id, str(package), sha, size))
            w.client.calls = calls
            w._post_status = lambda job_id, payload: {}
            return w, calls

        # 训练端只负责把权重回传到 Collaboration 服务端（ChromeBook）
        w, calls = make_worker()

        def direct_ok(package, manifest, **kwargs):
            return {"status": "published", "release_url": "https://github.com/sheepxray/YoloTrain/releases/tag/" + manifest["tag"]}

        monkeypatch.setattr(worker_mod, "publish_model_release", direct_ok)
        result, _ = w._finalize_model(JOB_ID, job_dir, progress, {"epochs": 5}, 5)
        rel = result["model_release"]
        assert rel["status"] == "server_received" and rel["route"] == "server"
        assert rel["worker_direct_error"] == ""
        assert calls and calls[0][0] == JOB_ID and calls[0][2] == rel["sha256"]

        # 回传失败：model_release failed，训练本身仍可 done
        w, calls = make_worker()

        def upload_fail(job_id, package, sha, size):
            raise RuntimeError("connection refused")

        w.client.upload_model = upload_fail
        result, _ = w._finalize_model(JOB_ID, job_dir, progress, {"epochs": 5}, 5)
        rel = result["model_release"]
        assert rel["status"] == "failed" and rel["route"] == "none"
        assert "connection refused" in rel["server_upload_error"]
        assert rel["worker_direct_error"] == ""


def main():
    test_manifest_and_publish_model_release()
    test_model_store_upload_validation()
    with tempfile.TemporaryDirectory(prefix="yolo-model-mp-") as td:
        pass
    print("REMOTE MODEL RELEASE UNIT TESTS PASSED")


if __name__ == "__main__":
    main()
