# -*- coding: utf-8 -*-
"""训练模型保存链路（服务端部分）。

链路：训练端回传 Collaboration 服务端 → 默认经 FRP 线路送到 Home 发布节点上传 GitHub Release
→ FRP 失败时由 Collaboration 服务端直传 GitHub Release 兜底。
本模块管理该链路：接收 worker 回传的 best.pt，后台先通过 SCP 把模型包与 manifest 送到
Home 上的 YoloModelRelease 接收器发布；失败且启用服务端直传时再直传 GitHub。
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from pathlib import Path

from release_pipeline import ReleaseClient, clean_error, read_json, utc_now
from model_release import (
    DEFAULT_REPO,
    JOB_ID_RE,
    MAX_MODEL_BYTES,
    ModelPublishError,
    build_manifest,
    model_asset,
    model_tag,
    publish_model_release,
)


class ModelUploadError(Exception):
    """模型回传文件校验失败（属于业务错误）。"""


class ModelReleaseManager:
    def __init__(self, config: dict, on_update=None, gh_runner_factory=None):
        self.config = dict(config or {})
        self.enabled = bool(self.config.get("enabled", True))
        self.repository = str(self.config.get("repository") or DEFAULT_REPO)
        self.direct_enabled = bool(self.config.get("github_direct_enabled", False))
        self.root = Path(self.config.get("root") or "models")
        self.models_dir = self.root / "models"
        self.uploads_dir = self.root / "uploads"
        self.work_dir = self.root / "work"
        for directory in (self.models_dir, self.uploads_dir, self.work_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.retries = max(1, int(self.config.get("transfer_retries", 3)))
        self.remote_timeout = max(1, int(self.config.get("remote_timeout_seconds", 6 * 3600)))
        self.poll_interval = max(0.05, float(self.config.get("remote_poll_seconds", 5)))
        self.gh_runner_factory = gh_runner_factory
        self.on_update = on_update
        self._lock = threading.RLock()
        self._active: set[str] = set()

    # ------------------------------------------------------------ 文件接收
    def package_path(self, job_id: str) -> Path:
        return self.models_dir / model_asset(job_id)

    def has_upload(self, job_id: str) -> bool:
        return self.package_path(job_id).is_file()

    def store_upload(self, job_id: str, stream, expected_size: int, expected_sha256: str) -> dict:
        if not JOB_ID_RE.fullmatch(str(job_id or "")):
            raise ModelUploadError("任务编号格式无效")
        expected_sha256 = str(expected_sha256 or "").strip().lower()
        try:
            expected_size = int(expected_size)
        except Exception:
            raise ModelUploadError("模型文件大小无效") from None
        if expected_size <= 0 or expected_size > MAX_MODEL_BYTES:
            raise ModelUploadError("模型文件大小超出限制")
        if len(expected_sha256) != 64 or any(c not in "0123456789abcdef" for c in expected_sha256):
            raise ModelUploadError("模型文件 SHA-256 摘要无效")
        tmp = self.uploads_dir / ("%s.%s.part" % (job_id, uuid.uuid4().hex))
        digest = hashlib.sha256()
        total = 0
        try:
            with open(tmp, "wb") as fh:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > expected_size:
                        raise ModelUploadError("模型文件大小超过声明值")
                    digest.update(chunk)
                    fh.write(chunk)
                fh.flush()
                os.fsync(fh.fileno())
            if total != expected_size:
                raise ModelUploadError("模型文件大小与声明不一致")
            if digest.hexdigest() != expected_sha256:
                raise ModelUploadError("模型文件 SHA-256 校验失败")
            final = self.package_path(job_id)
            os.replace(tmp, final)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
        return {
            "asset_name": model_asset(job_id),
            "tag": model_tag(job_id),
            "size": total,
            "sha256": expected_sha256,
            "received_at": utc_now(),
        }

    # ------------------------------------------------------------ 后台发布
    def start_publish(self, job_id: str, metadata: dict | None = None) -> bool:
        if not self.enabled:
            self._emit(job_id, {"status": "skipped", "reason": "服务端模型发布未启用"}, "")
            return False
        with self._lock:
            if job_id in self._active:
                return False
            self._active.add(job_id)
        thread = threading.Thread(
            target=self._publish_job, args=(job_id, dict(metadata or {})),
            daemon=True, name="model-release-" + job_id[-8:],
        )
        thread.start()
        return True

    def _emit(self, job_id: str, patch: dict, message: str = "") -> None:
        callback = self.on_update
        if callback is None:
            return
        try:
            callback(job_id, patch, message)
        except Exception:
            pass

    def _publish_job(self, job_id: str, metadata: dict) -> None:
        package = self.package_path(job_id)
        worker_error = str(metadata.get("worker_direct_error") or "")
        base = {"repository": self.repository, "tag": model_tag(job_id), "asset_name": model_asset(job_id)}
        frp_error = ""
        direct_error = ""
        route = "frp"
        try:
            if not package.is_file():
                raise ModelUploadError("服务端尚未收到该任务的模型权重文件")
            manifest = build_manifest(job_id, package, metadata, self.repository)
            base.update({"size": manifest["size"], "sha256": manifest["sha256"]})
            # 1) 默认线路：经 FRP 把模型发布包送到 Home 发布节点，由它上传 GitHub Release。
            try:
                self._emit(job_id, {
                    **base, "status": "frp_uploading", "route": "frp",
                    "worker_direct_error": worker_error, "server_direct_error": "",
                }, "模型已到 Collaboration 服务端，正在通过 FRP 线路上传到 Home 发布节点…")
                client = ReleaseClient({
                    **self.config, "work_dir": str(self.work_dir),
                })
                last_upload_error = ""
                for attempt in range(self.retries):
                    try:
                        client.upload(package, manifest)
                        last_upload_error = ""
                        break
                    except Exception as exc:
                        last_upload_error = clean_error(exc)
                        if attempt < self.retries - 1:
                            time.sleep(min(2.0 * (attempt + 1), 10.0))
                if last_upload_error:
                    raise RuntimeError("FRP 上传模型发布包失败：" + last_upload_error)
                self._emit(job_id, {
                    **base, "status": "awaiting_release", "route": "frp",
                    "worker_direct_error": worker_error, "server_direct_error": "",
                }, "模型发布包已通过 FRP 线路送达 Home 发布节点，等待 GitHub Release 发布…")
                deadline = time.monotonic() + self.remote_timeout
                last_status = ""
                while True:
                    status = client.fetch_status(job_id) or {}
                    stage = str(status.get("status") or "")
                    if stage != last_status and stage:
                        last_status = stage
                        if stage == "publishing":
                            self._emit(job_id, {
                                **base, "status": "awaiting_release", "route": "frp",
                                "worker_direct_error": worker_error, "server_direct_error": "",
                                "frp_status": stage,
                            }, "Home 发布节点正在上传模型到 GitHub Release…")
                    if stage == "published" and status.get("release_url"):
                        self._emit(job_id, {
                            **base, "status": "published", "route": "frp",
                            "release_url": str(status.get("release_url")),
                            "published_at": str(status.get("published_at") or utc_now()),
                            "worker_direct_error": worker_error, "server_direct_error": "",
                            "frp_status": "published", "frp_error": "",
                        }, "模型已发布：GitHub Release（FRP 线路）")
                        return
                    if stage in ("failed", "rejected"):
                        raise RuntimeError("Home 发布节点发布失败：" + clean_error(status.get("error") or "未知错误"))
                    if time.monotonic() >= deadline:
                        raise RuntimeError("等待 Home 发布节点超时")
                    time.sleep(self.poll_interval)
            except Exception as exc:
                frp_error = clean_error(exc)
            # 2) FRP 线路失败：改由 Collaboration 服务端（ChromeBook）直传 GitHub Release。
            route = "server_direct"
            self._emit(job_id, {
                **base, "status": "server_direct_uploading", "route": "server_direct",
                "worker_direct_error": worker_error, "frp_error": frp_error,
                "server_direct_error": "",
            }, "FRP 线路发布失败，改为服务端直传 GitHub Release…")
            if self.direct_enabled:
                try:
                    runner = self.gh_runner_factory() if self.gh_runner_factory else None
                    published = publish_model_release(
                        package, manifest,
                        gh_path=str(self.config.get("gh_path") or "gh"),
                        gh_runner=runner,
                        timeout=float(self.config.get("github_timeout_seconds", 600)),
                        token_file=str(self.config.get("github_token_file") or ""),
                    )
                    self._emit(job_id, {
                        **base, **published, "route": "server_direct",
                        "worker_direct_error": worker_error, "server_direct_error": "",
                        "frp_error": frp_error,
                    }, "模型已发布：GitHub Release（服务端直传）")
                    return
                except Exception as exc:
                    direct_error = clean_error(exc)
            else:
                direct_error = "服务端直传未启用"
            raise RuntimeError(
                "FRP 线路发布失败：%s；服务端直传 GitHub 失败：%s" % (frp_error, direct_error)
            )
        except Exception as exc:
            error = clean_error(exc)
            patch = {
                **base, "status": "failed", "route": route,
                "worker_direct_error": worker_error, "server_direct_error": direct_error,
                "frp_error": frp_error,
                "error": error,
            }
            self._emit(job_id, patch, "模型发布失败：" + error)
        finally:
            with self._lock:
                self._active.discard(job_id)
