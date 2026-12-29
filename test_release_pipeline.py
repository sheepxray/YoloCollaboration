"""End-to-end packaging, upload, receiver validation and idempotent publishing.

No real SSH host or GitHub account is contacted. The fake transport copies to a
temporary receiver root, and a stateful fake gh CLI models the three commands
used by the production receiver.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

import release_pipeline
from app import create_app
from release_pipeline import ReleaseClient, atomic_write_json, read_json
from release_receiver import ReleaseReceiver, SingleInstanceLock


def proc(stdout="", stderr="", returncode=0):
    return SimpleNamespace(stdout=stdout.encode(), stderr=stderr.encode(), returncode=returncode)


class FakeGh:
    def __init__(self):
        self.releases = {}
        self.create_calls = 0
        self.upload_calls = 0
        self.publish_calls = 0
        self.seen_tokens = []
        self.fail_create_after_commit = False
        self.repo = "sheepxray/YoloCollaboration"

    def __call__(self, args, timeout):
        self.seen_tokens.append(os.environ.get("GH_TOKEN"))
        if args[:2] == ["release", "view"]:
            tag = args[2]
            release = self.releases.get(tag)
            if release is None:
                return proc(stderr="release not found", returncode=1)
            return proc(stdout=json.dumps(release))
        if args[:2] == ["release", "create"]:
            self.create_calls += 1
            tag, filename = args[2], args[3]
            path = Path(filename)
            assert path.is_file() and path.stat().st_size > 0
            notes = args[args.index("--notes") + 1]
            release = {
                "url": f"https://github.com/{self.repo}/releases/tag/{tag}",
                "isDraft": False, "title": args[args.index("--title") + 1], "body": notes,
                "assets": [],
            }
            self.releases[tag] = release
            if self.fail_create_after_commit:
                release["assets"] = [{"name": path.name, "size": path.stat().st_size, "state": "starter"}]
                return proc(stderr="network timeout while uploading", returncode=1)
            release["assets"] = [{"name": path.name, "size": path.stat().st_size, "state": "uploaded"}]
            return proc(stdout=release["url"])
        if args[:2] == ["release", "upload"]:
            self.upload_calls += 1
            tag, filename = args[2], args[3]
            path = Path(filename)
            assert "--clobber" in args
            self.releases[tag]["assets"] = [{"name": path.name, "size": path.stat().st_size, "state": "uploaded"}]
            return proc(stdout="uploaded")
        if args[:2] == ["release", "edit"]:
            self.publish_calls += 1
            tag = args[2]
            assert "--draft=false" in args
            release = self.releases[tag]
            release["isDraft"] = False
            release["url"] = f"https://github.com/{self.repo}/releases/tag/{tag}"
            return proc(stdout=release["url"])
        raise AssertionError("unexpected gh invocation: " + repr(args))


with tempfile.TemporaryDirectory(prefix="yolo-release-test-", ignore_cleanup_errors=True) as td:
    root = Path(td)
    remote = root / "frp-host"
    for name in ("incoming", "ready"):
        (remote / name).mkdir(parents=True)
    identity = root / "fake-id"; identity.write_text("not-a-real-key", encoding="ascii")
    known = root / "fake-known_hosts"; known.write_text("host ssh-ed25519 AAAA", encoding="ascii")

    uploaded = threading.Event()
    continue_upload = threading.Event()
    transport_calls = []

    class LocalReleaseClient(ReleaseClient):
        def __init__(self, config):
            self.transfer_dir = Path(config["work_dir"])
        def upload(self, package, manifest):
            transport_calls.append(manifest["job_id"])
            target = remote / "incoming" / manifest["asset_name"]
            target.write_bytes(package.read_bytes())
            atomic_write_json(remote / "ready" / (manifest["job_id"] + ".ready"), manifest)
            uploaded.set()
            assert continue_upload.wait(10), "test did not release upload gate"
        def fetch_status(self, job_id):
            return read_json(remote / "status" / (job_id + ".json"))

    release_pipeline.ReleaseClient = LocalReleaseClient
    app = create_app(
        data_dir=root / "app-data", admin_password="admin-pass-91",
        release_config={
            "enabled": True, "repository": "sheepxray/YoloCollaboration",
            "frp_host": "frp-shy.com", "frp_port": 51376, "frp_user": "shwx52",
            "remote_root": "C:/ProgramData/YoloRelease", "identity_file": str(identity),
            "known_hosts_file": str(known), "transfer_retries": 1,
            "remote_poll_seconds": 0.05, "remote_timeout_seconds": 15,
        },
    )
    app.config["TESTING"] = True
    admin = app.test_client()
    annotator = app.test_client()
    anonymous = app.test_client()
    login = admin.post("/api/login", json={"username": "admin", "password": "admin-pass-91"})
    assert login.status_code == 200
    csrf = login.get_json()["csrf"]
    headers = {"X-CSRF-Token": csrf}
    created = admin.post("/api/admin/users", json={"username": "alice", "password": "alice-pass-91", "role": "annotator"}, headers=headers)
    assert created.status_code == 201
    alice_login = annotator.post("/api/login", json={"username": "alice", "password": "alice-pass-91"})
    alice_csrf = alice_login.get_json()["csrf"]

    def post(url, body=None, client=admin, token=csrf):
        return client.post(url, json=body or {}, headers={"X-CSRF-Token": token})

    # API access control and CSRF, including the intentionally retired in-memory export.
    assert anonymous.get("/api/admin/releases").status_code == 401
    assert annotator.get("/api/admin/releases").status_code == 403
    assert post("/api/admin/releases", client=annotator, token=alice_csrf).status_code == 403
    assert admin.post("/api/admin/releases").status_code == 403
    assert admin.get("/api/admin/export_zip").status_code == 410
    status = admin.get("/api/admin/releases").get_json()
    assert status["ok"] and status["config"]["enabled"] and status["config"]["repository"] == "sheepxray/YoloCollaboration"
    assert not {"identity_file", "known_hosts_file", "root"} & status["config"].keys()
    assert post("/api/admin/releases").status_code == 400, "no labeled photos yet"

    for i in range(4):
        b = io.BytesIO()
        Image.new("RGB", (12, 10), (40 + i, 80, 120)).save(b, "PNG")
        r = admin.post("/api/admin/upload", headers=headers, data={"files": (io.BytesIO(b.getvalue()), f"fixture-{i}.png")}, content_type="multipart/form-data")
        assert r.status_code == 200 and len(r.get_json()["added"]) == 1
    assert post("/api/claim", {"count": 4}).status_code == 200
    owned = admin.get("/api/state").get_json()["images"]
    assert len(owned) == 4
    box = {"cls": 0, "cx": 0.5, "cy": 0.4, "w": 0.3, "h": 0.2}
    for im in owned[:3]:
        detail = admin.get(f"/api/images/{im['id']}").get_json()["image"]
        saved = post(f"/api/images/{im['id']}/boxes", {"version": detail["version"], "boxes": [box]})
        assert saved.status_code == 200 and saved.get_json()["image"]["status"] == "labeled"
    # The fourth image remains unlabeled; one labeled image goes to recycle.
    trashed_id = owned[2]["id"]
    detail = admin.get(f"/api/images/{trashed_id}").get_json()["image"]
    assert post(f"/api/images/{trashed_id}/trash", {"version": detail["version"]}).status_code == 200
    assert admin.get("/api/admin/overview").get_json()["stats"]["labeled"] == 2

    started = post("/api/admin/releases")
    assert started.status_code == 202, started.get_json()
    job0 = started.get_json()["job"]
    assert job0["status"] == "queued" and job0["repository"] == "sheepxray/YoloCollaboration"
    assert uploaded.wait(15), "packaging did not reach transfer: %r files=%r job0=%r" % (app.extensions["release_manager"].latest(), list(app.extensions["release_manager"].state_dir.glob("*")), job0)
    assert transport_calls == [job0["job_id"]]

    manager = app.extensions["release_manager"]
    assert manager.active_job()["job_id"] == job0["job_id"]
    conflict = post("/api/admin/releases")
    assert conflict.status_code == 409 and conflict.get_json()["job"]["job_id"] == job0["job_id"]
    assert admin.get("/api/admin/releases/" + job0["job_id"]).status_code == 200
    assert admin.get("/api/admin/releases/not-a-job").status_code == 404

    # The archive is already complete while transfer is deliberately paused.
    archive_path = remote / "incoming" / job0["asset_name"]
    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    manifest = read_json(remote / "ready" / (job0["job_id"] + ".ready"))
    assert manifest["sha256"] == digest and manifest["size"] == archive_path.stat().st_size
    with zipfile.ZipFile(archive_path) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert names.count("classes.txt") == 1
        assert len([n for n in names if n.startswith("images/")]) == 2
        assert len([n for n in names if n.startswith("labels/") and n.endswith(".txt")]) == 2
        assert archive.read("classes.txt") == b"red_piece\nwhite_piece\n"
        exported_names = [Path(n).name for n in names if n.startswith("images/")]
        for name in exported_names:
            assert f"labels/{Path(name).stem}.txt" in names
            assert archive.read(f"labels/{Path(name).stem}.txt") == b"0 0.500000 0.400000 0.300000 0.200000\n"
        assert set(exported_names) == {owned[0]["name"], owned[1]["name"]}
        assert owned[3]["name"] not in exported_names, "unlabeled photo must not be packaged"
        assert owned[2]["name"] not in exported_names, "recycled photo must not be packaged"

    # Changes after the snapshot do not change this archive or manifest.
    remaining = next(im for im in owned[:2] if im["id"] != trashed_id)
    detail = admin.get(f"/api/images/{remaining['id']}").get_json()["image"]
    assert post(f"/api/images/{remaining['id']}/boxes", {"version": detail["version"], "boxes": [box, {**box, "cls": 1}]}).status_code == 200
    unlabeled = owned[3]
    detail = admin.get(f"/api/images/{unlabeled['id']}").get_json()["image"]
    assert post(f"/api/images/{unlabeled['id']}/boxes", {"version": detail["version"], "boxes": [box]}).status_code == 200
    assert hashlib.sha256(archive_path.read_bytes()).hexdigest() == digest
    assert manifest == read_json(remote / "ready" / (job0["job_id"] + ".ready"))

    fake_gh = FakeGh()
    receiver = ReleaseReceiver(remote, {"repository": "sheepxray/YoloCollaboration", "gh_path": str(identity), "max_attempts": 2, "retry_delay_seconds": 0}, gh_runner=fake_gh)
    continue_upload.set()
    result = receiver.run_once()
    assert result["published"] == 1 and fake_gh.create_calls == 1
    assert not (remote / "ready" / (job0["job_id"] + ".ready")).exists()
    assert (remote / "processed" / (job0["job_id"] + ".ready")).is_file()
    published_archive = remote / "published" / job0["tag"] / job0["asset_name"]
    assert published_archive.is_file() and hashlib.sha256(published_archive.read_bytes()).hexdigest() == digest
    assert not archive_path.exists(), "verified upload is moved into the durable archive"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        final = admin.get("/api/admin/releases").get_json()["job"]
        if final["status"] == "published":
            break
        time.sleep(0.05)
    else:
        raise AssertionError("manager did not observe published status")
    expected_url = f"https://github.com/sheepxray/YoloCollaboration/releases/tag/{job0['tag']}"
    assert final["release_url"] == expected_url and final["image_count"] == 2 and final["box_count"] == 2
    assert final["sha256"] == digest and final["size"] == manifest["size"] and final["error"] == ""
    assert admin.get("/api/admin/releases/" + job0["job_id"]).get_json()["job"]["status"] == "published"
    assert not list((Path(app.config["DATA_DIR"]) / "releases" / "work" / job0["job_id"]).glob("*"))

    # Duplicate delivery is acknowledged without creating another Release.
    atomic_write_json(remote / "ready" / (job0["job_id"] + ".ready"), manifest)
    duplicate = receiver.run_once()
    assert duplicate["published"] == 1 and fake_gh.create_calls == 1 and fake_gh.upload_calls == 0
    assert (remote / "processed" / (job0["job_id"] + ".ready")).is_file()

    # A failure after GitHub created the tag but before the asset completed is
    # resumed by finding our job marker and repairing the asset with --clobber.
    manifest2 = dict(manifest)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    stamp2 = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    suffix = "0123abcd"
    manifest2.update(job_id=f"rel-{stamp}-{suffix}", tag=f"dataset-{stamp2}-{suffix}", asset_name=f"yolo_labeled_{stamp2.replace('-', '_')}_{suffix}.zip")
    archive2 = remote / "incoming" / manifest2["asset_name"]
    archive2.write_bytes(published_archive.read_bytes())
    manifest2["sha256"] = hashlib.sha256(archive2.read_bytes()).hexdigest()
    manifest2["size"] = archive2.stat().st_size
    atomic_write_json(remote / "ready" / (manifest2["job_id"] + ".ready"), manifest2)
    fake_gh.fail_create_after_commit = True
    assert receiver.run_once()["pending"] == [manifest2["job_id"] + ".ready"]
    first = read_json(remote / "status" / (manifest2["job_id"] + ".json"))
    assert first["status"] == "retry_wait" and fake_gh.create_calls == 2
    fake_gh.fail_create_after_commit = False
    repaired = receiver.run_once()
    assert repaired["published"] == 1 and fake_gh.create_calls == 2 and fake_gh.upload_calls == 1
    assert read_json(remote / "status" / (manifest2["job_id"] + ".json"))["status"] == "published"

    # A draft left by an interrupted direct upload must be explicitly published
    # after FRP repairs the asset; uploaded bytes alone do not publish it.
    manifest2b = dict(manifest2)
    suffix2b = "4567cdef"
    manifest2b.update(job_id=f"rel-{stamp}-{suffix2b}", tag=f"dataset-{stamp2}-{suffix2b}", asset_name=f"yolo_labeled_{stamp2.replace('-', '_')}_{suffix2b}.zip")
    original_bytes = published_archive.read_bytes()
    (remote / "incoming" / manifest2b["asset_name"]).write_bytes(original_bytes)
    atomic_write_json(remote / "ready" / (manifest2b["job_id"] + ".ready"), manifest2b)
    fake_gh.releases[manifest2b["tag"]] = {
        "url": f"https://github.com/{fake_gh.repo}/releases/tag/untagged-recovery", "isDraft": True,
        "body": receiver._notes(manifest2b), "assets": [{"name": manifest2b["asset_name"], "size": len(original_bytes), "state": "uploaded"}],
    }
    draft_result = receiver.run_once()
    assert draft_result["published"] == 1 and fake_gh.publish_calls == 1
    repaired_draft = read_json(remote / "status" / (manifest2b["job_id"] + ".json"))
    assert repaired_draft["status"] == "published" and repaired_draft["release_url"].endswith("/" + manifest2b["tag"])
    assert fake_gh.releases[manifest2b["tag"]]["isDraft"] is False

    # Corrupt bytes never reach gh, and a single allowed attempt is rejected.
    root_bad = root / "bad-receiver"
    gh_bad = FakeGh()
    bad = ReleaseReceiver(root_bad, {"repository": "sheepxray/YoloCollaboration", "gh_path": str(identity), "max_attempts": 1, "retry_delay_seconds": 0}, gh_runner=gh_bad)
    manifest3 = dict(manifest2)
    suffix3 = "deadbeef"
    manifest3.update(job_id=f"rel-{stamp}-{suffix3}", tag=f"dataset-{stamp2}-{suffix3}", asset_name=f"yolo_labeled_{stamp2.replace('-', '_')}_{suffix3}.zip")
    manifest3["sha256"] = "0" * 64
    (root_bad / "incoming" / manifest3["asset_name"]).write_bytes(published_archive.read_bytes())
    atomic_write_json(root_bad / "ready" / (manifest3["job_id"] + ".ready"), manifest3)
    assert bad.run_once()["processed"] == [manifest3["job_id"] + ".ready"]
    assert read_json(root_bad / "status" / (manifest3["job_id"] + ".json"))["status"] == "failed"
    assert gh_bad.create_calls == 0
    assert (root_bad / "rejected" / (manifest3["job_id"] + ".ready")).is_file()

    def wait_status(expected, timeout=15):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            current = manager.latest()
            if current and current["status"] == expected:
                return current
            time.sleep(0.05)
        raise AssertionError("release did not reach %r: %r" % (expected, manager.latest()))

    # Default route publishes through FRP to Home first.
    token_file = root / "github-token-fixture"; token = "fixture-token-never-print"
    token_file.write_text(token + "\n", encoding="utf-8")
    manager.config.update(github_direct_enabled=True, github_token_file=str(token_file), gh_path=str(identity))
    manager.direct_enabled = True
    saved_publisher = release_pipeline.DirectGitHubPublisher
    try:
        success_gh = FakeGh()
        release_pipeline.DirectGitHubPublisher = lambda config, direct_root: saved_publisher(config, direct_root, gh_runner=success_gh)
        started_direct = post("/api/admin/releases")
        assert started_direct.status_code == 202, started_direct.get_json()
        direct_job = started_direct.get_json()["job"]
        assert direct_job["upload_route"] == "frp", direct_job
        assert uploaded.wait(15)
        await_state = wait_status("awaiting_release")
        assert await_state["job_id"] == direct_job["job_id"] and await_state["upload_route"] == "frp"
        assert len(transport_calls) == 2, "FRP first must not invoke the direct publisher"
        continue_upload.set()
        receiver = ReleaseReceiver(remote, {"repository": "sheepxray/YoloCollaboration", "gh_path": str(identity), "max_attempts": 2, "retry_delay_seconds": 0}, gh_runner=success_gh)
        assert receiver.run_once()["published"] == 1
        final_direct = wait_status("published")
        assert final_direct["job_id"] == direct_job["job_id"] and final_direct["upload_route"] == "frp"
        assert final_direct["release_url"] == f"https://github.com/sheepxray/YoloCollaboration/releases/tag/{final_direct['tag']}"
        assert final_direct["direct_error"] == "" and final_direct["error"] == ""
        assert success_gh.create_calls == 1 and success_gh.upload_calls == 0
        assert "github_token_file" not in admin.get("/api/admin/releases").get_json()["config"]
        assert not (Path(app.config["DATA_DIR"]) / "releases" / "work" / direct_job["job_id"]).exists()

        # If the FRP transport fails, the same archive falls back to ChromeBook
        # direct upload and records both the FRP and direct results.
        fallback_gh = FakeGh()
        release_pipeline.DirectGitHubPublisher = lambda config, direct_root: saved_publisher(config, direct_root, gh_runner=fallback_gh)
        saved_client = release_pipeline.ReleaseClient

        class FailingReleaseClient:
            def __init__(self, config):
                pass

            def upload(self, package, manifest):
                raise RuntimeError("frp tunnel unavailable")

            def fetch_status(self, job_id):
                return None

        release_pipeline.ReleaseClient = FailingReleaseClient
        try:
            started_fallback = post("/api/admin/releases")
            assert started_fallback.status_code == 202, started_fallback.get_json()
            fallback_job = started_fallback.get_json()["job"]
            final_fallback = wait_status("published")
            assert final_fallback["job_id"] == fallback_job["job_id"] and final_fallback["upload_route"] == "direct"
            assert final_fallback["release_url"] == f"https://github.com/sheepxray/YoloCollaboration/releases/tag/{fallback_job['tag']}"
            assert "frp tunnel unavailable" in final_fallback["frp_error"]
            assert final_fallback["direct_error"] == "" and final_fallback["error"] == ""
            assert fallback_gh.create_calls == 1 and fallback_gh.upload_calls == 0
            republished = fallback_gh.releases[fallback_job["tag"]]
            assert republished["assets"][0]["name"] == fallback_job["asset_name"] and republished["assets"][0]["state"] == "uploaded"
            assert token not in json.dumps(admin.get("/api/admin/releases").get_json())
        finally:
            release_pipeline.ReleaseClient = saved_client

        # The actual subprocess adapter receives the token via GH_TOKEN only.
        import release_receiver
        captured = {}
        real_run = release_receiver.subprocess.run
        def capture_run(cmd, **kwargs):
            captured.update(cmd=cmd, **kwargs)
            return proc(stdout="Logged in")
        release_receiver.subprocess.run = capture_run
        try:
            env_receiver = ReleaseReceiver(root / "env-receiver", {"repository": "sheepxray/YoloCollaboration", "gh_path": str(identity), "github_token_file": str(token_file)})
            assert env_receiver._run_gh(["auth", "status"]).returncode == 0
        finally:
            release_receiver.subprocess.run = real_run
        assert captured["env"]["GH_TOKEN"] == token and "GITHUB_ENTERPRISE_TOKEN" not in captured["env"]
        assert token not in repr(captured["cmd"]) and captured["env"]["GH_PROMPT_DISABLED"] == "1"
    finally:
        release_pipeline.DirectGitHubPublisher = saved_publisher

    # Non-blocking process lock protects a running scan from a second invocation.
    with SingleInstanceLock(root / "single.lock"):
        try:
            with SingleInstanceLock(root / "single.lock"):
                raise AssertionError("second lock unexpectedly acquired")
        except BlockingIOError:
            pass

print("release snapshot, direct GitHub upload, frp fallback/resume, receiver retry/idempotence, auth and lock OK")
