#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Disk-backed dataset packaging and automatic GitHub Release publishing.

The web process packages a consistent labeled snapshot to disk, then a worker
uploads the finished archive and its manifest to a separate Windows host over
SCP/SSH. A small receiver on that host performs the GitHub CLI upload.

This module intentionally contains no credentials. SSH uses a dedicated key
and a pinned known_hosts file; GitHub credentials belong only to the receiver.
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
TERMINAL = {"published", "failed"}
ACTIVE = {"queued", "packaging", "packaged", "transferring", "awaiting_release"}
LOCAL_STAGES = {
    "queued": "等待后台任务",
    "packaging": "正在打包",
    "packaged": "打包完成",
    "transferring": "正在发送到发布主机",
    "awaiting_release": "等待 GitHub Release 发布",
    "published": "已发布",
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
        os.replace(temp, path)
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


class ReleaseManager:
    """Single-job coordinator backed by JSON state files and daemon workers."""

    def __init__(self, config: dict, upload_lock: threading.Lock):
        self.config = config
        self.upload_lock = upload_lock
        self.enabled = bool(config.get("enabled", False))
        self.repository = str(config.get("repository") or "")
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
            job["stage"] = LOCAL_STAGES.get(job["status"], job["status"])
            atomic_write_json(path, job)
            return job

    def get(self, job_id: str) -> dict | None:
        if not JOB_RE.fullmatch(job_id):
            return None
        return read_json(self.state_dir / (job_id + ".json"))

    def latest(self) -> dict | None:
        candidates = []
        for path in self.state_dir.glob("rel-*.json"):
            job = read_json(path)
            if job and JOB_RE.fullmatch(str(job.get("job_id", ""))):
                candidates.append((str(job.get("created_at", "")), job))
        return max(candidates, key=lambda item: (item[0], item[1].get("job_id", "")))[1] if candidates else None

    def active_job(self) -> dict | None:
        job = self.latest()
        return job if job and job.get("status") in ACTIVE else None

    def config_error(self) -> str:
        if not self.enabled:
            return "自动发布尚未启用，请配置发布主机后重试"
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository):
            return "GitHub 目标仓库配置无效"
        for key in ("frp_host", "frp_port", "frp_user", "identity_file", "known_hosts_file", "remote_root"):
            if not self.config.get(key):
                return "发布主机配置不完整：" + key
        if not Path(self.config["identity_file"]).is_file():
            return "发布主机 SSH 私钥尚未配置"
        if not Path(self.config["known_hosts_file"]).is_file():
            return "发布主机 SSH 指纹尚未配置"
        return ""

    def start(self, username: str) -> tuple[dict | None, str, int]:
        error = self.config_error()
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
                return None, "当前没有已标定照片，无法打包发布", 400
            now = datetime.now(timezone.utc)
            token = now.strftime("%Y%m%dT%H%M%SZ")
            suffix = secrets.token_hex(4)
            job_id = f"rel-{token}-{suffix}"
            tag = f"dataset-{now.strftime('%Y%m%d')}-{now.strftime('%H%M%S')}-{suffix}"
            asset = f"yolo_labeled_{now.strftime('%Y%m%d')}_{now.strftime('%H%M%S')}_{suffix}.zip"
            job = {
                "job_id": job_id, "status": "queued", "stage": LOCAL_STAGES["queued"],
                "created_at": utc_now(), "updated_at": utc_now(), "created_by": username,
                "repository": self.repository, "tag": tag, "asset_name": asset,
                "progress": {"phase": "queued", "current": 0, "total": count, "percent": 0},
                "image_count": 0, "box_count": 0, "class_count": 0,
                "size": 0, "sha256": "", "release_url": "", "error": "",
                "remote_status": "",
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
            self._transfer(job_id, job, stage_dir)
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

    def _transfer(self, job_id: str, job: dict, stage_dir: Path) -> None:
        manifest = {
            "schema": 1, "job_id": job_id, "asset_name": job["asset_name"], "tag": job["tag"],
            "repository": self.repository, "sha256": job["sha256"], "size": job["size"],
            "image_count": job["image_count"], "box_count": job["box_count"],
            "class_count": job["class_count"], "created_at": job["created_at"],
        }
        config = dict(self.config)
        config["work_dir"] = str(stage_dir)
        client = ReleaseClient(config)
        for attempt in range(1, self.retries + 1):
            self._write(job_id, status="transferring", transfer_attempt=attempt,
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
        self._monitor_remote(job_id)

    def _monitor_remote(self, job_id: str) -> None:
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
                        self._write(job_id, status="failed", remote_status=remote_status,
                                    error="GitHub 自动发布失败：" + clean_error(remote.get("error"), 400),
                                    progress={"phase": "failed", "current": 1, "total": 1, "percent": 100})
                        shutil.rmtree(self.work_root / job_id, ignore_errors=True)
                        return
                    self._write(job_id, remote_status=remote_status, remote_attempt=remote.get("attempts", 0))
            time.sleep(self.poll_interval)
        self._write(job_id, status="failed", error="等待发布主机完成 GitHub Release 超时，请检查主机日志",
                    progress={"phase": "failed", "current": 1, "total": 1, "percent": 100})

    def _prune_packages(self) -> None:
        """Keep a few recent ready archives locally; GitHub and the receiver retain published copies."""
        keep = max(0, int(self.config.get("keep_local_packages", 3)))
        published = []
        for path in self.state_dir.glob("rel-*.json"):
            job = read_json(path)
            if job and job.get("status") == "published" and job.get("package"):
                published.append((str(job.get("published_at") or job.get("created_at") or ""), Path(job["package"])))
        published.sort(key=lambda item: item[0], reverse=True)
        for _stamp, package in published[keep:]:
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
    }
