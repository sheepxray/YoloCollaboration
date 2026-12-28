#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Receiver daemon-side script for the frp host.

Scans <root>/ready/*.ready, validates a received archive and publishes it as a
GitHub Release using only the installed GitHub CLI and its logged-in session.
It is safe to run once per minute: state is persisted and each job is idempotent.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


JOB_RE = re.compile(r"^rel-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}$")
TAG_RE = re.compile(r"^dataset-[0-9]{8}-[0-9]{6}-[a-f0-9]{8}$")
ASSET_RE = re.compile(r"^yolo_labeled_[0-9]{8}_[0-9]{6}_[a-f0-9]{8}\.zip$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[a-f0-9]{64}$")
TERMINAL = {"published", "failed", "rejected"}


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


def read_json(path: Path) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            value = json.load(f)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class RetryableError(Exception):
    pass


class PermanentError(Exception):
    pass


class SingleInstanceLock:
    """Non-blocking process lock so a manual run cannot race the scheduled task."""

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
                raise BlockingIOError("another receiver scan is active") from None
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


class ReleaseReceiver:
    def __init__(self, root: Path, config: dict, gh_runner=None):
        self.root = Path(root)
        self.config = config
        self.repository = str(config.get("repository") or "")
        if not REPO_RE.fullmatch(self.repository):
            raise ValueError("receiver config repository is invalid")
        self.gh = str(config.get("gh_path") or "gh")
        self.max_attempts = max(1, int(config.get("max_attempts", 5)))
        self.retry_delay = max(0, float(config.get("retry_delay_seconds", 20)))
        self.gh_timeout = max(10, int(config.get("gh_timeout_seconds", 3600)))
        self.log_path = self.root / "logs" / "receiver.log"
        self.dirs = {name: self.root / name for name in ("incoming", "ready", "status", "published", "processed", "rejected", "logs")}
        for directory in self.dirs.values():
            directory.mkdir(parents=True, exist_ok=True)
        self.gh_runner = gh_runner or self._run_gh

    def log(self, message: str) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(utc_now() + " " + clean_error(message, 1500) + "\n")

    def _write_status(self, job_id: str, **changes) -> dict:
        path = self.dirs["status"] / (job_id + ".json")
        current = read_json(path) or {"job_id": job_id, "created_at": utc_now()}
        current.update(changes)
        current["updated_at"] = utc_now()
        atomic_write_json(path, current)
        return current

    def _run_gh(self, args: list[str], timeout: int | None = None):
        env = os.environ.copy()
        env.update({"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", "GH_NO_UPDATE_NOTIFIER": "1", "GH_PAGER": "cat"})
        # In direct mode Windows reads its dedicated, ACL-protected token here.
        # The token is passed only through the child environment, never argv/logs.
        token_file = self.config.get("github_token_file")
        if token_file:
            try:
                token = Path(str(token_file)).read_text(encoding="utf-8-sig").strip()
            except OSError:
                raise RetryableError("GitHub 直传凭据不可读") from None
            if not token:
                raise RetryableError("GitHub 直传凭据为空")
            env.pop("GITHUB_ENTERPRISE_TOKEN", None)
            env["GH_TOKEN"] = token
        try:
            return subprocess.run(
                [self.gh] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=timeout or self.gh_timeout, env=env, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RetryableError("GitHub CLI 执行失败：" + clean_error(exc, 250)) from None

    @staticmethod
    def _decode(value) -> str:
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace").strip()
        return str(value or "").strip()

    def _gh_failure(self, proc, action: str) -> Exception:
        detail = self._decode(getattr(proc, "stderr", b"")) or self._decode(getattr(proc, "stdout", b""))
        message = "%s失败（gh 退出码 %s）：%s" % (action, getattr(proc, "returncode", "?"), clean_error(detail, 420))
        lowered = detail.lower()
        if any(word in lowered for word in ("rate limit", "secondary rate", "abuse detection", "retry-after", "http 429", "http 500", "http 502", "http 503", "http 504", "timed out", "timeout", "connection reset")):
            return RetryableError(message)
        if any(word in lowered for word in ("not logged", "authentication", "http 401", "bad credentials", "permission denied", "resource not accessible", "x-oauth-scopes", "http 403", "http 404")):
            return PermanentError(message)
        return RetryableError(message)

    def _view_release(self, tag: str) -> dict | None:
        proc = self.gh_runner(
            ["release", "view", tag, "--repo", self.repository, "--json", "url,isDraft,isPrerelease,assets,body,name"], 90
        )
        if proc.returncode == 0:
            try:
                value = json.loads(self._decode(proc.stdout))
                return value if isinstance(value, dict) else {}
            except ValueError:
                raise RetryableError("GitHub CLI 返回了无法解析的 Release 信息")
        detail = self._decode(proc.stderr) + " " + self._decode(proc.stdout)
        lowered = detail.lower()
        if "release not found" in lowered or "not found" in lowered and "release" in lowered:
            return None
        raise self._gh_failure(proc, "查询 Release ")

    def _validate(self, manifest: dict) -> None:
        required = ("job_id", "asset_name", "tag", "sha256", "size", "image_count", "box_count", "class_count", "created_at")
        for key in required:
            if key not in manifest:
                raise PermanentError("发布清单缺少字段：" + key)
        job_id = manifest["job_id"]
        if not isinstance(job_id, str) or not JOB_RE.fullmatch(job_id):
            raise PermanentError("发布任务编号无效")
        if not isinstance(manifest["tag"], str) or not TAG_RE.fullmatch(manifest["tag"]):
            raise PermanentError("Release 标签格式无效")
        if not isinstance(manifest["asset_name"], str) or not ASSET_RE.fullmatch(manifest["asset_name"]):
            raise PermanentError("数据包文件名无效")
        if not isinstance(manifest["sha256"], str) or not SHA_RE.fullmatch(manifest["sha256"]):
            raise PermanentError("SHA-256 格式无效")
        for key, upper in (("size", 2 * 1024 ** 4), ("image_count", 10 ** 7), ("box_count", 10 ** 10), ("class_count", 10000)):
            if isinstance(manifest[key], bool) or not isinstance(manifest[key], int) or not 0 < manifest[key] <= upper:
                raise PermanentError("发布清单计数字段无效：" + key)
        if manifest["class_count"] <= 0 or manifest["image_count"] <= 0:
            raise PermanentError("发布清单中的数据集为空")
        try:
            datetime.fromisoformat(str(manifest["created_at"]).replace("Z", "+00:00"))
        except ValueError:
            raise PermanentError("发布清单时间格式无效") from None
        job_match = re.fullmatch(r"rel-([0-9]{8})T([0-9]{6})Z-([a-f0-9]{8})", job_id)
        if manifest.get("repository") and manifest["repository"] != self.repository:
            raise PermanentError("发布清单的目标仓库与接收器配置不一致")
        if job_match and (
            manifest["tag"] != "dataset-%s-%s-%s" % job_match.groups()
            or manifest["asset_name"] != "yolo_labeled_%s_%s_%s.zip" % job_match.groups()
        ):
            raise PermanentError("任务编号、Release 标签与数据包文件名不一致")

    def _notes(self, manifest: dict) -> str:
        created = str(manifest["created_at"])
        try:
            created = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        except ValueError:
            pass
        lines = [
            "## YOLO 标注数据集", "",
            "由 YOLO 11n 协作标注站自动打包并发布。", "",
            "- 标定图片：**%d 张**" % manifest["image_count"],
            "- 标注框：**%d 个**" % manifest["box_count"],
            "- 类别：**%d 类**" % manifest["class_count"],
            "- 打包时间：%s" % created,
            "- 包内格式：`images/`、`labels/`、`classes.txt`（YOLO 检测标注格式）",
            "- 数据包：`%s`" % manifest["asset_name"],
            "- SHA-256：`%s`" % manifest["sha256"], "",
            "<!-- yolo-release-job:%s -->" % manifest["job_id"],
        ]
        return "\n".join(lines)

    def _release_ours(self, release: dict, job_id: str) -> bool:
        return ("<!-- yolo-release-job:%s -->" % job_id) in str(release.get("body") or "")

    def _asset_ok(self, release: dict, asset: str, size: int) -> bool:
        for item in release.get("assets") or []:
            if isinstance(item, dict) and item.get("name") == asset and int(item.get("size") or 0) == size:
                state = str(item.get("state") or "uploaded").lower()
                return state == "uploaded"
        return False

    def _gh_upload(self, args: list[str], action: str) -> None:
        proc = self.gh_runner(args, self.gh_timeout)
        if proc.returncode != 0:
            raise self._gh_failure(proc, action)

    def process(self, marker: Path) -> bool:
        manifest = read_json(marker)
        if manifest is None:
            # scp normally finishes before the process exits. Do not quarantine
            # a marker that may still be arriving; a later scan retries it.
            return False
        job_id = str(manifest.get("job_id") or marker.stem)
        if not JOB_RE.fullmatch(job_id):
            self._reject_unnamed(marker, "文件名中的任务编号无效")
            return False
        status_path = self.dirs["status"] / (job_id + ".json")
        previous = read_json(status_path) or {}
        if previous.get("status") == "published":
            self._finish_marker(marker, job_id, "processed")
            return True
        if previous.get("status") in {"failed", "rejected"}:
            return False
        if previous.get("status") == "retry_wait":
            try:
                age = time.time() - datetime.fromisoformat(previous["updated_at"]).timestamp()
                if age < self.retry_delay:
                    return False
            except (KeyError, ValueError):
                pass
        attempts = int(previous.get("attempts") or 0) + 1
        try:
            self._validate(manifest)
            asset = manifest["asset_name"]
            tag = manifest["tag"]
            size = manifest["size"]
            incoming = self.dirs["incoming"] / asset
            archive_dir = self.dirs["published"] / tag
            archive = archive_dir / asset
            if attempts == 1:
                self._write_status(job_id, status="verifying", attempts=attempts, repository=self.repository,
                                   tag=tag, asset_name=asset, expected_size=size, error="")
            else:
                self._write_status(job_id, status="verifying", attempts=attempts, error="")
            # Prefer the durable archive when recovering after a previous attempt.
            source = archive if archive.is_file() else incoming
            if not source.is_file():
                raise RetryableError("尚未找到上传的数据包")
            if source.stat().st_size != size:
                raise RetryableError("数据包大小与清单不一致")
            if sha256_file(source) != manifest["sha256"]:
                raise RetryableError("数据包 SHA-256 校验失败")
            release = self._view_release(tag)
            if release is not None:
                if not self._release_ours(release, job_id):
                    raise PermanentError("同名 Release 已存在且不是此任务创建的，已停止发布")
                if not archive.is_file():
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    os.replace(source, archive)
            else:
                archive_dir.mkdir(parents=True, exist_ok=True)
                if archive.exists():
                    if archive.stat().st_size != size or sha256_file(archive) != manifest["sha256"]:
                        raise PermanentError("归档区已有同名但内容不同的数据包")
                    incoming.unlink(missing_ok=True)
                else:
                    os.replace(source, archive)
            self._write_status(job_id, status="publishing", attempts=attempts, error="",
                               title="YOLO 标注数据集 · " + manifest["created_at"][:10], size=size,
                               image_count=manifest["image_count"], box_count=manifest["box_count"])
            if release is None:
                self._gh_upload(
                    ["release", "create", tag, str(archive), "--repo", self.repository,
                     "--title", "YOLO 标注数据集 · " + manifest["created_at"][:10], "--notes", self._notes(manifest)],
                    "创建并上传 GitHub Release ",
                )
                release = self._view_release(tag)
                if release is None:
                    raise RetryableError("GitHub CLI 返回成功，但尚未查到新建的 Release")
            if not self._asset_ok(release, asset, size):
                # Recovers an interrupted release creation where tag exists but
                # the asset is absent or incomplete. --clobber is safe because
                # the release body marker proves this job owns the release.
                self._gh_upload(
                    ["release", "upload", tag, str(archive), "--repo", self.repository, "--clobber"],
                    "上传 Release 资产 ",
                )
                release = self._view_release(tag)
            if release is None or not self._asset_ok(release, asset, size):
                raise RetryableError("GitHub 资产校验失败：远端文件名或大小与发布包不一致")
            if release.get("isDraft"):
                # A direct-upload attempt may have created this draft before it
                # failed. Finishing the asset upload alone does not publish it.
                self._gh_upload(
                    ["release", "edit", tag, "--repo", self.repository, "--draft=false"],
                    "发布草稿 Release ",
                )
                release = self._view_release(tag)
            if release is None or not self._asset_ok(release, asset, size) or release.get("isDraft"):
                raise RetryableError("GitHub Release 尚未正式发布或资产校验失败")
            url = str(release.get("url") or "")
            expected_prefix = "https://github.com/%s/releases/tag/" % self.repository
            if not url.startswith(expected_prefix):
                raise RetryableError("GitHub 返回的 Release 地址异常")
            self._write_status(
                job_id, status="published", attempts=attempts, error="", release_url=url,
                asset_name=asset, size=size, tag=tag, published_at=utc_now(),
            )
            self._finish_marker(marker, job_id, "processed")
            self.log("PUBLISHED %s %s %s" % (job_id, tag, url))
            return True
        except PermanentError as exc:
            self._write_status(job_id, status="failed", attempts=attempts, error=clean_error(exc))
            self._finish_marker(marker, job_id, "rejected")
            self.log("REJECTED %s %s" % (job_id, clean_error(exc)))
        except RetryableError as exc:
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

    def _finish_marker(self, marker: Path, job_id: str, subdir: str) -> None:
        target_dir = self.dirs[subdir]
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / (job_id + ".ready")
        try:
            os.replace(marker, target)
        except FileNotFoundError:
            pass

    def _reject_unnamed(self, marker: Path, error: str) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        try:
            os.replace(marker, self.dirs["rejected"] / ("invalid-" + stamp + "-" + uuid.uuid4().hex[:6] + ".txt"))
        except FileNotFoundError:
            pass
        self.log("INVALID MARKER " + error)

    def run_once(self) -> dict:
        result = {"processed": [], "pending": [], "published": 0}
        markers = sorted(self.dirs["ready"].glob("*.ready"), key=lambda p: (p.stat().st_mtime, p.name))
        for marker in markers:
            marker_id = marker.name
            was_published = False
            try:
                m = read_json(marker)
                job_id = str((m or {}).get("job_id") or marker.stem)
                prior = read_json(self.dirs["status"] / (job_id + ".json")) if JOB_RE.fullmatch(job_id) else None
                was_published = self.process(marker)
                if was_published or not marker.exists():
                    result["processed"].append(marker_id)
                    if was_published or (prior or {}).get("status") == "published":
                        result["published"] += 1
                else:
                    result["pending"].append(marker_id)
            except OSError as exc:
                self.log("SCAN ERROR " + marker_id + " " + clean_error(exc))
                result["pending"].append(marker_id)
        return result


def load_config(root: Path) -> dict:
    config = read_json(root / "config.json")
    if config is None:
        raise RuntimeError("receiver config missing or invalid: " + str(root / "config.json"))
    if not Path(str(config.get("gh_path") or "gh")).is_file():
        raise RuntimeError("GitHub CLI executable not found")
    return config


def main() -> int:
    parser = argparse.ArgumentParser(description="YOLO Release receiver")
    parser.add_argument("--root", type=Path, default=None)
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("command", nargs="?", default="once", choices=["once", "status", "check"])
    parser.add_argument("job_id", nargs="?")
    args = parser.parse_args()
    root = args.root or Path(os.environ.get("YOLO_RELEASE_HOST_ROOT") or Path(__file__).resolve().parents[1])
    if args.command == "status":
        if not args.job_id or not JOB_RE.fullmatch(args.job_id):
            raise SystemExit("invalid job id")
        value = read_json(root / "status" / (args.job_id + ".json"))
        if value is None:
            raise SystemExit(2)
        print(json.dumps(value, ensure_ascii=True))
        return 0
    if args.command == "check":
        cfg = load_config(root)
        if not Path(cfg["gh_path"]).is_file():
            raise SystemExit("gh executable missing")
        print(json.dumps({"root": str(root), "repository": cfg["repository"]}, ensure_ascii=True))
        return 0
    receiver = ReleaseReceiver(root, load_config(root))
    try:
        with SingleInstanceLock(root / "logs" / "receiver.lock"):
            if args.loop:
                while True:
                    try:
                        receiver.run_once()
                    except Exception as exc:
                        receiver.log("WATCHER LOOP ERROR " + clean_error(exc))
                    time.sleep(max(1.0, args.interval))
            result = receiver.run_once()
    except BlockingIOError:
        print(json.dumps({"skipped": "another receiver scan is active"}, ensure_ascii=True))
        return 0
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
