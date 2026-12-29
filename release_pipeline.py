#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Disk-backed dataset packaging and automatic GitHub Release publishing.

The web process packages a consistent labeled snapshot to disk. Its worker then
prefers to publish directly from the annotation server using GitHub CLI. If
that route fails (network, credential, CLI or upload error), the same finished
archive and manifest fall back to the existing SCP/SSH receiver on the frp host.
ReleaseReceiver's idempotent marker logic safely resumes a partially-created
Release on the fallback host.

No credential is embedded in this module. The optional Windows token file is
ACL-protected and is exposed only through the gh child process environment.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path


JOB_RE = re.compile(r"^rel-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}$")
TAG_RE = re.compile(r"^dataset-[0-9]{8}-[0-9]{6}-[a-f0-9]{8}$")
ASSET_RE = re.compile(r"^yolo_labeled_[0-9]{8}_[0-9]{6}_[a-f0-9]{8}\.zip$")
TERMINAL = {"published", "failed", "ready_download"}
ACTIVE = {"queued", "packaging", "packaged", "uploading", "transferring", "awaiting_release"}
MODES = {"auto", "direct", "frp", "download"}
LOCAL_STAGES = {
    "queued": "等待后台任务",
    "packaging": "正在打包",
    "packaged": "打包完成",
    "uploading": "正在经 FRP 线路发送到 Home",
    "transferring": "正在经 FRP 线路发送到 Home",
    "awaiting_release": "等待 GitHub Release 发布",
    "published": "已发布",
    "ready_download": "打包完成，可下载",
    "failed": "发布失败",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path, progress=None) -> str:
    h = hashlib.sha256()
    done = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done)
    return h.hexdigest()


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with open(temp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        # The admin browser and worker read status concurrently. Windows file
        # sharing can briefly reject ReplaceFile with WinError 5/32; retry the
        # atomic rename instead of reporting a spurious publishing failure.
        for attempt in range(25):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if attempt == 24:
                    raise
                time.sleep(0.01 * (attempt + 1))
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def clean_error(value: object, limit: int = 600) -> str:
    text = str(value or "未知错误")
    text = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,})\b", "[REDACTED]", text)
    text = re.sub(r"(?i)(authorization|token)(\s*[:=]\s*)(\S+)", r"\1\2[REDACTED]", text)
    text = " ".join(text.split())
    return text[:limit]


def read_json(path: Path) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            value = json.load(f)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


class ReleaseClient:
    """SCP-only transport from the annotation host to the release receiver."""

    def __init__(self, config: dict):
        self.config = config
        self.host = str(config["frp_host"])
        self.port = int(config["frp_port"])
        self.user = str(config["frp_user"])
        self.identity = str(config["identity_file"])
        self.known_hosts = str(config["known_hosts_file"])
        self.remote_root = str(config["remote_root"]).rstrip("/\\").replace("\\", "/")
        self.scp = str(config.get("scp_path") or "scp")
        self.connect_timeout = int(config.get("connect_timeout_seconds", 25))
        self.upload_timeout = int(config.get("upload_timeout_seconds", 6 * 3600))
        self.transfer_dir = Path(config["work_dir"])

    def _base(self) -> list[str]:
        return [
            self.scp, "-B", "-i", self.identity, "-P", str(self.port),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self.known_hosts}",
            "-o", f"ConnectTimeout={self.connect_timeout}",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
        ]

    def _run(self, local: Path, remote_rel: str, timeout: int) -> None:
        remote = f"{self.user}@{self.host}:{self.remote_root}/{remote_rel}"
        try:
            result = subprocess.run(
                self._base() + [str(local), remote],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError("SSH 传输失败：" + clean_error(exc, 200)) from None
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or b"").decode("utf-8", "replace").strip()
            raise RuntimeError("SSH 传输失败（退出码 %d）：%s" % (result.returncode, clean_error(detail, 300)))

    def upload(self, package: Path, manifest: dict) -> None:
        job_id = manifest["job_id"]
        asset = manifest["asset_name"]
        self.transfer_dir.mkdir(parents=True, exist_ok=True)
        self._run(package, "incoming/" + asset, self.upload_timeout)
        # The receiver ignores archives until this marker arrives. The archive
        # transfer has already returned successfully before it is sent.
        local_marker = self.transfer_dir / (job_id + ".ready")
        with open(local_marker, "w", encoding="utf-8", newline="\n") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        try:
            last_error: Exception | None = None
            for attempt in range(3):
                try:
                    self._run(local_marker, "ready/" + job_id + ".ready", self.connect_timeout + 30)
                    return
                except RuntimeError as exc:
                    last_error = exc
                    if attempt < 2:
                        time.sleep(1 + attempt)
            raise last_error or RuntimeError("上传发布清单失败")
        finally:
            try:
                local_marker.unlink()
            except FileNotFoundError:
                pass

    def fetch_status(self, job_id: str) -> dict | None:
        stamp = uuid.uuid4().hex
        temp = self.transfer_dir / (".status-" + stamp + ".json")
        remote = f"{self.user}@{self.host}:{self.remote_root}/status/{job_id}.json"
        try:
            result = subprocess.run(
                self._base() + [remote, str(temp)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=self.connect_timeout + 25, check=False,
            )
            if result.returncode != 0:
                return None
            return read_json(temp)
        except (OSError, subprocess.TimeoutExpired):
            return None
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                    pass


class DirectGitHubPublisher:
    """Publish a finished archive from this Windows host with authenticated gh.

    Reuse the receiver's tested create/verify/resume logic against a private
    per-job scratch root. The durable package in the release directory is never
    moved or modified, so a failed direct attempt can still fall back to frp.
    """

    def __init__(self, config: dict, root: Path, gh_runner=None):
        self.config = config
        self.root = Path(root)
        self.gh_runner = gh_runner

    def publish(self, package: Path, manifest: dict) -> dict:
        from release_receiver import ReleaseReceiver

        incoming = self.root / "incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        archive = incoming / manifest["asset_name"]
        try:
            os.link(package, archive)
        except OSError:
            shutil.copy2(package, archive)
        atomic_write_json(self.root / "ready" / (manifest["job_id"] + ".ready"), manifest)
        receiver_config = {
            "repository": self.config.get("repository", ""),
            "gh_path": str(self.config.get("gh_path") or "gh"),
            "github_token_file": str(self.config.get("github_token_file") or ""),
            "max_attempts": 1,
            "retry_delay_seconds": 0,
            "gh_timeout_seconds": max(30, int(self.config.get("github_timeout_seconds", 600))),
        }
        receiver = ReleaseReceiver(self.root, receiver_config, gh_runner=self.gh_runner)
        receiver.run_once()
        status = read_json(self.root / "status" / (manifest["job_id"] + ".json")) or {}
        if status.get("status") == "published" and status.get("release_url"):
            return status
        raise RuntimeError("GitHub CLI 未能完成发布：" + clean_error(status.get("error") or "未返回发布结果", 420))


class ReleaseManager:
    """Single-job coordinator backed by JSON state files and daemon workers."""

    def __init__(self, config: dict, upload_lock: threading.Lock):
        self.config = config
        self.upload_lock = upload_lock
        self.enabled = bool(config.get("enabled", False))
        self.repository = str(config.get("repository") or "")
        self.direct_enabled = bool(config.get("github_direct_enabled", False))
        self.root = Path(config["root"])
        self.state_dir = self.root / "state"
        self.work_root = self.root / "work"
        self.packages_dir = self.root / "packages"
        self.uploads_dir = Path(config["uploads_dir"])
        self.db_path = Path(config["db_path"])
        self.retries = max(1, int(config.get("transfer_retries", 3)))
        self.remote_timeout = max(1, int(config.get("remote_timeout_seconds", 6 * 3600)))
        self.poll_interval = max(0.1, float(config.get("remote_poll_seconds", 5)))
        self._state_lock = threading.RLock()
        for directory in (self.state_dir, self.work_root, self.packages_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self._recover()

    def _recover(self) -> None:
        for path in list(self.state_dir.glob("rel-*.json")):
            job = read_json(path)
            if not job or not isinstance(job.get("job_id"), str):
                continue
            if job.get("status") == "awaiting_release":
                threading.Thread(target=self._monitor_remote, args=(job["job_id"],), daemon=True).start()
            elif job.get("status") not in TERMINAL:
                job.update(status="failed", stage="服务重启，任务已中断，请重新打包",
                           error="服务在任务完成前重启，请重新点击打包", updated_at=utc_now())
                atomic_write_json(path, job)

    def _write(self, job_id: str, **changes) -> dict:
        with self._state_lock:
            path = self.state_dir / (job_id + ".json")
            job = read_json(path)
            if not job:
                raise RuntimeError("发布任务不存在")
            job.update(changes)
            job["updated_at"] = utc_now()
            job["stage"] = self._stage_for(job["status"], job.get("mode", "direct"))
            atomic_write_json(path, job)
            return job

    @staticmethod
    def _stage_for(status: str, mode: str) -> str:
        if mode == "frp" and status == "transferring":
            return "正在经 FRP 指定线路发布"
        if mode == "frp" and status == "awaiting_release":
            return "等待发布主机完成 GitHub Release"
        return LOCAL_STAGES.get(status, status)

    def get(self, job_id: str) -> dict | None:
        if not JOB_RE.fullmatch(job_id):
            return None
        return read_json(self.state_dir / (job_id + ".json"))

    def latest(self) -> dict | None:
        candidates = []
        for path in self.state_dir.glob("rel-*.json"):
            job = read_json(path)
            if job and JOB_RE.fullmatch(str(job.get("job_id", ""))):
                try:
                    written_ns = path.stat().st_mtime_ns
                except OSError:
                    written_ns = 0
                candidates.append((str(job.get("created_at", "")), written_ns, job))
        # created_at has whole-second precision; file write order breaks ties
        # when a fast direct upload is followed immediately by another release.
        return max(candidates, key=lambda item: (item[0], item[1], item[2].get("job_id", "")))[2] if candidates else None

    def active_job(self) -> dict | None:
        job = self.latest()
        return job if job and job.get("status") in ACTIVE else None

    def config_error(self, mode: str = "direct") -> str:
        if mode == "download":
            return ""
        if not self.enabled:
            return "自动发布尚未启用，请配置发布主机后重试"
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository):
            return "GitHub 目标仓库配置无效"
        if mode == "direct" and not self.direct_enabled:
            return "Windows 直传尚未启用，请改用 FRP 发布"
        for key in ("frp_host", "frp_port", "frp_user", "identity_file", "known_hosts_file", "remote_root"):
            if not self.config.get(key):
                return "发布主机配置不完整：" + key
        if not Path(self.config["identity_file"]).is_file():
            return "发布主机 SSH 私钥尚未配置"
        if not Path(self.config["known_hosts_file"]).is_file():
            return "发布主机 SSH 指纹尚未配置"
        return ""

    def start(self, username: str, mode: str = "auto") -> tuple[dict | None, str, int]:
        if mode not in MODES:
            return None, "不支持的打包方式", 400
        error = self.config_error(mode)
        if error:
            return None, error, 503
        with self._state_lock:
            active = self.active_job()
            if active:
                return active, "已有打包发布任务正在进行，请等待完成", 409
            with self.upload_lock:
                con = sqlite3.connect(str(self.db_path), timeout=15)
                try:
                    count = con.execute("SELECT COUNT(*) FROM images WHERE status='labeled'").fetchone()[0]
                finally:
                    con.close()
            if not count:
                return None, "当前没有已标定照片，无法打包" + ("下载" if mode == "download" else "发布"), 400
            now = datetime.now(timezone.utc)
            token = now.strftime("%Y%m%dT%H%M%SZ")
            suffix = secrets.token_hex(4)
            job_id = f"rel-{token}-{suffix}"
            tag = f"dataset-{now.strftime('%Y%m%d')}-{now.strftime('%H%M%S')}-{suffix}"
            asset = f"yolo_labeled_{now.strftime('%Y%m%d')}_{now.strftime('%H%M%S')}_{suffix}.zip"
            job = {
                "job_id": job_id, "status": "queued", "stage": self._stage_for("queued", mode), "mode": mode,
                "created_at": utc_now(), "updated_at": utc_now(), "created_by": username,
                "repository": self.repository, "tag": tag, "asset_name": asset,
                "progress": {"phase": "queued", "current": 0, "total": count, "percent": 0},
                "image_count": 0, "box_count": 0, "class_count": 0,
                "size": 0, "sha256": "", "release_url": "", "error": "",
                "remote_status": "", "upload_route": "direct" if mode == "direct" else ("frp" if mode in {"auto", "frp"} else mode),
                "direct_error": "", "frp_error": "",
            }
            atomic_write_json(self.state_dir / (job_id + ".json"), job)
        threading.Thread(target=self._run_job, args=(job_id,), daemon=True).start()
        return job, "", 202

    def _run_job(self, job_id: str) -> None:
        job = self.get(job_id)
        if not job:
            return
        stage_dir = self.work_root / job_id
        try:
            job = self._package(job_id, stage_dir)
            if job.get("mode") == "download":
                job = self._write(
                    job_id, status="ready_download", completed_at=utc_now(), error="",
                    progress={"phase": "ready_download", "current": 1, "total": 1, "percent": 100},
                )
                self._prune_packages()
                return
            self._publish(job_id, job, stage_dir)
        except Exception as exc:
            self._write(job_id, status="failed", error=clean_error(exc), progress={"phase": "failed", "current": 0, "total": 0, "percent": 0})
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    def _package(self, job_id: str, stage_dir: Path) -> dict:
        job = self._write(job_id, status="packaging", progress={"phase": "snapshot", "current": 0, "total": 0, "percent": 0})
        payload = stage_dir / "payload"
        image_dir, label_dir = payload / "images", payload / "labels"
        image_dir.mkdir(parents=True, exist_ok=True)
        label_dir.mkdir(parents=True, exist_ok=True)
        snapshot = stage_dir / "snapshot.db"
        # Uploads and permanent deletion take the same lock. Capture a coherent
        # SQLite snapshot and hard-link immutable originals before releasing it.
        with self.upload_lock:
            src = sqlite3.connect(str(self.db_path), timeout=15)
            dst = sqlite3.connect(str(snapshot))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            snap = sqlite3.connect(str(snapshot))
            snap.row_factory = sqlite3.Row
            try:
                rows = snap.execute("SELECT * FROM images WHERE status='labeled' ORDER BY name, id").fetchall()
                setting = snap.execute("SELECT value FROM settings WHERE key='classes'").fetchone()
                classes = json.loads(setting["value"]) if setting else []
                if not isinstance(classes, list) or not all(isinstance(x, str) for x in classes):
                    raise RuntimeError("标注类别配置损坏")
                if not rows:
                    raise RuntimeError("打包时没有已标定照片")
                used_names: set[str] = set()
                stems: set[str] = set()
                linked = []
                for row in rows:
                    name = row["name"]
                    if not isinstance(name, str) or not name or Path(name).name != name or name in {".", ".."}:
                        raise RuntimeError("照片文件名无效：" + str(name))
                    if name.lower() in used_names:
                        raise RuntimeError("照片文件名重复：" + name)
                    stem = Path(name).stem
                    if stem.lower() in stems:
                        raise RuntimeError("标签文件重名：" + stem)
                    used_names.add(name.lower())
                    stems.add(stem.lower())
                    source = self.uploads_dir / name
                    if not source.is_file():
                        raise RuntimeError("已标定照片缺失：" + name)
                    target = image_dir / name
                    try:
                        os.link(source, target)
                    except OSError:
                        shutil.copy2(source, target)
                    linked.append((row, stem))
            finally:
                snap.close()
        total = len(linked)
        boxes_total = 0
        for current, (row, stem) in enumerate(linked, 1):
            try:
                boxes = json.loads(row["boxes_json"] or "[]")
            except Exception:
                raise RuntimeError("标注数据损坏：" + row["name"]) from None
            if not isinstance(boxes, list):
                raise RuntimeError("标注数据损坏：" + row["name"])
            lines = []
            for box in boxes:
                if not isinstance(box, dict):
                    raise RuntimeError("标注数据损坏：" + row["name"])
                cls = int(box["cls"])
                if cls < 0 or cls >= len(classes):
                    raise RuntimeError("标注类别超出范围：" + row["name"])
                lines.append(f"{cls} {float(box['cx']):.6f} {float(box['cy']):.6f} {float(box['w']):.6f} {float(box['h']):.6f}")
            boxes_total += len(lines)
            # write through the staged copy so the release remains tied to this snapshot
            with open(label_dir / (stem + ".txt"), "w", encoding="utf-8", newline="\n") as f:
                f.write(("\n".join(lines) + "\n") if lines else "")
            if current == 1 or current == total or current % 25 == 0:
                self._write(job_id, progress={"phase": "labels", "current": current, "total": total, "percent": round(current * 8 / total, 1)})
        with open(payload / "classes.txt", "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(classes) + "\n")
        asset = job["asset_name"]
        target = self.packages_dir / asset
        temporary = target.with_name("." + asset + ".tmp")
        try:
            last_percent = -1
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as zf:
                zf.write(payload / "classes.txt", arcname="classes.txt")
                for current, (row, stem) in enumerate(linked, 1):
                    zf.write(image_dir / row["name"], arcname="images/" + row["name"])
                    zf.write(label_dir / (stem + ".txt"), arcname="labels/" + stem + ".txt")
                    percent = 8 + round(current * 82 / total, 1)
                    if current == total or int(percent) > last_percent:
                        last_percent = int(percent)
                        self._write(job_id, progress={"phase": "zip", "current": current, "total": total, "percent": percent})
            with open(temporary, "r+b") as f:
                os.fsync(f.fileno())
            os.replace(temporary, target)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        size = target.stat().st_size

        last_hash_percent = [-1]

        def hashing(done):
            percent = round(90 + done * 10 / max(1, size), 1)
            if done != size and int(percent) == last_hash_percent[0]:
                return
            last_hash_percent[0] = int(percent)
            self._write(job_id, progress={"phase": "hash", "current": done, "total": size, "percent": percent})

        checksum = sha256_file(target, hashing)
        shutil.rmtree(payload, ignore_errors=True)
        try:
            snapshot.unlink()
        except FileNotFoundError:
            pass
        return self._write(
            job_id, status="packaged", size=size, sha256=checksum,
            image_count=total, box_count=boxes_total, class_count=len(classes),
            package=str(target),
            progress={"phase": "packaged", "current": total, "total": total, "percent": 100},
        )

    def _manifest(self, job: dict) -> dict:
        return {
            "schema": 1, "job_id": job["job_id"], "asset_name": job["asset_name"], "tag": job["tag"],
            "repository": self.repository, "sha256": job["sha256"], "size": job["size"],
            "image_count": job["image_count"], "box_count": job["box_count"],
            "class_count": job["class_count"], "created_at": job["created_at"],
        }

    def _publish(self, job_id: str, job: dict, stage_dir: Path) -> None:
        """Default auto route uses FRP to Home first, then ChromeBook direct GitHub."""
        manifest = self._manifest(job)
        mode = job.get("mode", "auto")
        if mode == "direct":
            self._publish_direct(job_id, job, stage_dir, manifest, allow_fallback=False)
            return
        if mode == "frp":
            self._transfer_frp(job_id, job, stage_dir, manifest)
            return
        # auto: FRP to Home first; if the FRP route fails, fall back to
        # ChromeBook direct GitHub upload while preserving the original archive.
        try:
            self._transfer_frp(job_id, job, stage_dir, manifest, raise_on_failure=True)
            return
        except Exception as exc:
            frp_error = clean_error(exc, 600)
            self._write(job_id, frp_error=frp_error)
        if self.direct_enabled:
            self._publish_direct(
                job_id, job, stage_dir, manifest, allow_fallback=False,
                frp_error=frp_error,
            )
            return
        self._write(
            job_id, status="failed", upload_route="frp", frp_error=frp_error,
            error="FRP 发布失败：" + frp_error,
            progress={"phase": "failed", "current": 1, "total": 1, "percent": 100},
        )

    def _publish_direct(self, job_id: str, job: dict, stage_dir: Path, manifest: dict,
                        allow_fallback: bool, frp_error: str = "") -> None:
        direct_root = stage_dir / "github-direct"
        self._write(job_id, status="uploading", upload_route="direct", upload_attempt=1,
                    direct_error="", error="",
                    progress={"phase": "direct_upload", "current": 0, "total": 1, "percent": 100})
        try:
            published = DirectGitHubPublisher(self.config, direct_root).publish(Path(job["package"]), manifest)
            self._write(
                job_id, status="published", upload_route="direct", direct_error="",
                frp_error=frp_error or str(job.get("frp_error") or ""),
                release_url=str(published["release_url"]),
                published_at=published.get("published_at") or utc_now(),
                error="", progress={"phase": "published", "current": 1, "total": 1, "percent": 100},
            )
            shutil.rmtree(self.work_root / job_id, ignore_errors=True)
            self._prune_packages()
        except Exception as exc:
            if allow_fallback:
                fallback_reason = clean_error(exc, 600)
                self._write(job_id, upload_route="frp", direct_error=fallback_reason)
                self._transfer_frp(job_id, job, stage_dir, manifest)
                return
            direct_error = clean_error(exc)
            self._write(
                job_id, status="failed", upload_route="direct", direct_error=direct_error,
                frp_error=frp_error,
                error=("FRP 发布失败：" + frp_error + "；服务端直传 GitHub 失败：" + direct_error)
                if frp_error else "服务端直传 GitHub 失败：" + direct_error,
                progress={"phase": "failed", "current": 1, "total": 1, "percent": 100},
            )
        finally:
            shutil.rmtree(direct_root, ignore_errors=True)

    def _transfer_frp(self, job_id: str, job: dict, stage_dir: Path, manifest: dict,
                      raise_on_failure: bool = False) -> None:
        config = dict(self.config)
        config["work_dir"] = str(stage_dir)
        client = ReleaseClient(config)
        for attempt in range(1, self.retries + 1):
            self._write(job_id, status="transferring", upload_route="frp", transfer_attempt=attempt,
                        progress={"phase": "upload", "current": 0, "total": 1, "percent": 100})
            try:
                client.upload(Path(job["package"]), manifest)
                break
            except Exception as exc:
                if attempt >= self.retries:
                    raise RuntimeError("发送到发布主机失败：" + clean_error(exc, 300)) from None
                time.sleep(min(5, attempt))
        self._write(job_id, status="awaiting_release", remote_status="received",
                    progress={"phase": "awaiting_release", "current": 1, "total": 1, "percent": 100})
        self._monitor_remote(job_id, raise_on_failure=raise_on_failure)

    def _monitor_remote(self, job_id: str, raise_on_failure: bool = False) -> None:
        job = self.get(job_id)
        if not job or job.get("status") != "awaiting_release":
            return
        config = dict(self.config)
        config["work_dir"] = str(self.work_root / job_id)
        Path(config["work_dir"]).mkdir(parents=True, exist_ok=True)
        client = ReleaseClient(config)
        deadline = time.monotonic() + self.remote_timeout
        previous = None
        while time.monotonic() < deadline:
            current = self.get(job_id)
            if not current or current.get("status") != "awaiting_release":
                return
            remote = client.fetch_status(job_id)
            if remote and remote.get("job_id") == job_id:
                remote_status = str(remote.get("status") or "")
                if remote_status != previous:
                    previous = remote_status
                    if remote_status == "published" and remote.get("release_url"):
                        self._write(job_id, status="published", remote_status="published",
                                    release_url=str(remote["release_url"]), published_at=remote.get("published_at") or utc_now(),
                                    error="", progress={"phase": "published", "current": 1, "total": 1, "percent": 100})
                        shutil.rmtree(self.work_root / job_id, ignore_errors=True)
                        self._prune_packages()
                        return
                    if remote_status in {"failed", "rejected"}:
                        detail = "GitHub 自动发布失败：" + clean_error(remote.get("error"), 400)
                        self._write(job_id, status="failed", remote_status=remote_status,
                                    error=detail,
                                    progress={"phase": "failed", "current": 1, "total": 1, "percent": 100})
                        if raise_on_failure:
                            raise RuntimeError(detail)
                        shutil.rmtree(self.work_root / job_id, ignore_errors=True)
                        return
                    self._write(job_id, remote_status=remote_status, remote_attempt=remote.get("attempts", 0))
            time.sleep(self.poll_interval)
        timeout_error = "等待发布主机完成 GitHub Release 超时，请检查主机日志"
        self._write(job_id, status="failed", error=timeout_error,
                    progress={"phase": "failed", "current": 1, "total": 1, "percent": 100})
        if raise_on_failure:
            raise RuntimeError(timeout_error)

    def _prune_packages(self) -> None:
        """Retain recent local copies for published and browser-download jobs."""
        groups = (
            ("published", "published_at", "keep_local_packages", 3),
            ("ready_download", "completed_at", "keep_download_packages", 2),
        )
        for status, stamp_key, keep_key, default_keep in groups:
            keep = max(0, int(self.config.get(keep_key, default_keep)))
            ready = []
            for path in self.state_dir.glob("rel-*.json"):
                candidate = read_json(path)
                if candidate and candidate.get("status") == status and candidate.get("package"):
                    ready.append((
                        str(candidate.get(stamp_key) or candidate.get("created_at") or ""),
                        str(candidate.get("created_at") or ""),
                        path.stat().st_mtime_ns,
                        str(candidate.get("job_id") or ""),
                        Path(candidate["package"]),
                    ))
            ready.sort(key=lambda item: item[:4], reverse=True)
            for _stamp, _created, _mtime_ns, _job_id, package in ready[keep:]:
                try:
                    if package.resolve().parent == self.packages_dir.resolve() and package.is_file():
                        package.unlink()
                except OSError:
                    pass


def public_release_config(config: dict) -> dict:
    return {
        "enabled": bool(config.get("enabled")),
        "repository": str(config.get("repository") or ""),
        "frp_host": str(config.get("frp_host") or ""),
        "direct_enabled": bool(config.get("github_direct_enabled", False)),
    }
