#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FRP 主机上的训练模型发布接收器（第三级上传链路）。

由 Collaboration 服务端把模型权重和 manifest 通过 SCP 送到
<root>/incoming/<asset>，写 <root>/ready/<job_id>.ready 触发；本脚本扫描 ready，
校验文件大小 / SHA-256 后调用 gh 发布到 GitHub Release，并持续写
<root>/status/<job_id>.json 供服务端轮询。
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from model_release import (
    DEFAULT_REPO,
    JOB_ID_RE,
    MAX_MODEL_BYTES,
    ModelPublishError,
    PermanentModelError,
    RetryableModelError,
    asset_ok,
    model_asset,
    model_tag,
    publish_model_release,
    release_ours,
    validate_model_manifest,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_error(value: object, limit: int = 900) -> str:
    text = str(value or "未知错误")
    text = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,})\b", "[REDACTED]", text)
    text = re.sub(r"(?i)(authorization|token)(\s*[:=]\s*)(\S+)", r"\1\2[REDACTED]", text)
    return " ".join(text.split())[:limit]


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with open(temp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def read_json(path: Path) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            value = json.load(fh)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


class ModelReleaseReceiver:
    def __init__(self, root: Path, config: dict):
        self.root = Path(root)
        self.config = dict(config or {})
        self.repository = str(self.config.get("repository") or DEFAULT_REPO)
        if not re.fullmatch(r"[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+", self.repository):
            raise ValueError("invalid repository in receiver config")
        self.gh_path = str(self.config.get("gh_path") or "gh")
        self.token_file = str(self.config.get("github_token_file") or "")
        self.gh_timeout = max(60, int(self.config.get("gh_timeout_seconds", 3600)))
        self.max_attempts = max(1, int(self.config.get("max_attempts", 5)))
        self.retry_delay = max(0.0, float(self.config.get("retry_delay_seconds", 20)))
        self.poll_interval = max(0.05, float(self.config.get("status_poll_seconds", 3)))
        self.dirs = {name: self.root / name for name in
                     ("incoming", "ready", "status", "published", "processed", "rejected", "logs")}
        for directory in self.dirs.values():
            directory.mkdir(parents=True, exist_ok=True)

    def log(self, message: str) -> None:
        path = self.dirs["logs"] / "model_release_receiver.log"
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(utc_now() + " " + clean_error(message, 1500) + "\n")

    def _write_status(self, job_id: str, **changes) -> dict:
        path = self.dirs["status"] / (job_id + ".json")
        current = read_json(path) or {"job_id": job_id, "created_at": utc_now()}
        current.update(changes)
        current["updated_at"] = utc_now()
        atomic_write_json(path, current)
        return current

    def _finish_marker(self, marker: Path, job_id: str, subdir: str) -> None:
        target_dir = self.dirs[subdir]
        target_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(marker, target_dir / (job_id + ".ready"))
        except FileNotFoundError:
            pass

    def _reject_unnamed(self, marker: Path, error: str) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        try:
            os.replace(marker, self.dirs["rejected"] / ("invalid-" + stamp + "-" + uuid.uuid4().hex[:6] + ".txt"))
        except FileNotFoundError:
            pass
        self.log("INVALID MARKER " + error)

    def process(self, marker: Path) -> bool:
        manifest = read_json(marker)
        if manifest is None:
            return False
        job_id = str(manifest.get("job_id") or marker.stem)
        if not JOB_ID_RE.fullmatch(job_id):
            self._reject_unnamed(marker, "任务编号无效：" + job_id[:80])
            return False
        status_path = self.dirs["status"] / (job_id + ".json")
        previous = read_json(status_path) or {}
        previous_status = previous.get("status")
        if previous_status == "published":
            self._finish_marker(marker, job_id, "processed")
            return True
        if previous_status in ("failed", "rejected"):
            return False
        if previous_status in ("retry_wait", "publishing", "verifying"):
            try:
                age = time.time() - datetime.fromisoformat(str(previous.get("updated_at"))).timestamp()
                if previous_status == "retry_wait" and age < self.retry_delay:
                    return False
                if previous_status in ("verifying", "publishing") and age < max(self.retry_delay, 5.0):
                    return False
            except (KeyError, TypeError, ValueError):
                pass
        attempts = int(previous.get("attempts") or 0) + 1
        try:
            validate_model_manifest(manifest, self.repository)
            asset = manifest["asset_name"]
            tag = manifest["tag"]
            size = manifest["size"]
            incoming = self.dirs["incoming"] / asset
            archive_dir = self.dirs["published"] / tag
            archive = archive_dir / asset
            self._write_status(
                job_id, status="verifying", attempts=attempts, repository=self.repository,
                tag=tag, asset_name=asset, created_at=manifest.get("created_at"),
                metadata=manifest.get("metadata") or {}, expected_size=size, error="",
            )
            source = archive if archive.is_file() else incoming
            if not source.is_file():
                raise RetryableModelError("尚未找到上传的模型权重文件")
            if source.stat().st_size != size:
                raise RetryableModelError("模型文件大小与清单不一致")
            if sha256_file(source) != manifest["sha256"]:
                raise RetryableModelError("模型文件 SHA-256 校验失败")
            archive_dir.mkdir(parents=True, exist_ok=True)
            if source == incoming:
                os.replace(source, archive)
            self._write_status(job_id, status="publishing", attempts=attempts, error="")
            result = publish_model_release(
                archive, manifest, gh_path=self.gh_path,
                timeout=self.gh_timeout, token_file=self.token_file,
            )
            self._write_status(
                job_id, status="published", attempts=attempts, error="",
                release_url=result.get("release_url", ""), asset_name=asset, size=size,
                tag=tag, sha256=manifest["sha256"], published_at=result.get("published_at") or utc_now(),
            )
            self._finish_marker(marker, job_id, "processed")
            self.log("PUBLISHED %s %s %s" % (job_id, tag, result.get("release_url", "")))
            return True
        except PermanentModelError as exc:
            self._write_status(job_id, status="failed", attempts=attempts, error=clean_error(exc))
            self._finish_marker(marker, job_id, "rejected")
            self.log("REJECTED %s %s" % (job_id, clean_error(exc)))
        except (ModelPublishError, RetryableModelError) as exc:
            terminal = attempts >= self.max_attempts
            self._write_status(job_id, status="failed" if terminal else "retry_wait", attempts=attempts, error=clean_error(exc))
            if terminal:
                self._finish_marker(marker, job_id, "rejected")
            self.log(("FAILED " if terminal else "RETRY ") + job_id + " " + clean_error(exc))
        except Exception as exc:
            terminal = attempts >= self.max_attempts
            self._write_status(job_id, status="failed" if terminal else "retry_wait", attempts=attempts, error=clean_error(exc))
            if terminal:
                self._finish_marker(marker, job_id, "rejected")
            self.log("ERROR " + job_id + " " + clean_error(exc))
        return False

    def run_once(self) -> dict:
        result = {"processed": [], "pending": [], "published": 0}
        markers = sorted(self.dirs["ready"].glob("*.ready"), key=lambda p: (p.stat().st_mtime, p.name))
        for marker in markers:
            try:
                m = read_json(marker)
                job_id = str((m or {}).get("job_id") or marker.stem)
                was_published = self.process(marker)
                if was_published or not marker.exists():
                    result["processed"].append(marker.name)
                    if was_published:
                        result["published"] += 1
                else:
                    result["pending"].append(marker.name)
            except OSError as exc:
                self.log("SCAN ERROR " + marker.name + " " + clean_error(exc))
                result["pending"].append(marker.name)
        return result


class SingleInstanceLock:
    def __init__(self, path: Path):
        self.path = path
        self.file = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = open(self.path, "a+b")
        if self.file.tell() == 0:
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            self.file = None
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK} or getattr(exc, "winerror", 0) in {33, 36}:
                raise BlockingIOError("another model receiver scan is active") from None
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.file is None:
            return
        try:
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.file.close()
            self.file = None


def load_config(root: Path) -> dict:
    config = read_json(root / "config.json")
    if config is None:
        raise RuntimeError("receiver config missing or invalid: " + str(root / "config.json"))
    if not Path(str(config.get("gh_path") or "gh")).is_file():
        raise RuntimeError("GitHub CLI executable not found")
    return config


def main() -> int:
    parser = argparse.ArgumentParser(description="YOLO model release receiver")
    parser.add_argument("--root", type=Path, default=None)
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("command", nargs="?", default="once", choices=["once", "status", "check"])
    parser.add_argument("job_id", nargs="?")
    args = parser.parse_args()
    root = args.root or Path(os.environ.get("YOLO_MODEL_RELEASE_HOST_ROOT") or Path(__file__).resolve().parent)
    if args.command == "status":
        if not args.job_id or not JOB_ID_RE.fullmatch(args.job_id):
            raise SystemExit("invalid job id")
        value = read_json(root / "status" / (args.job_id + ".json"))
        if value is None:
            raise SystemExit(2)
        print(json.dumps(value, ensure_ascii=True))
        return 0
    if args.command == "check":
        cfg = load_config(root)
        print(json.dumps({"root": str(root), "repository": cfg["repository"]}, ensure_ascii=True))
        return 0
    receiver = ModelReleaseReceiver(root, load_config(root))
    try:
        with SingleInstanceLock(root / "logs" / "model_release_receiver.lock"):
            if args.loop:
                while True:
                    try:
                        receiver.run_once()
                    except Exception as exc:
                        receiver.log("WATCHER LOOP ERROR " + clean_error(exc))
                    time.sleep(max(1.0, args.interval))
            result = receiver.run_once()
    except BlockingIOError:
        print(json.dumps({"skipped": "another model receiver scan is active"}, ensure_ascii=True))
        return 0
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
