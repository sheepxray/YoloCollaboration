# -*- coding: utf-8 -*-
"""远程训练控制面：安全配对、出站长连接（HTTP 长轮询）、任务下发与进度回传。

角色：
- GPU 训练节点（worker）：YoloTrain 本地标注训练站（或独立的 remote_training 服务）用「训练节点」
  配对码换取 Bearer 凭证后，只发起出站长轮询领取任务、回传进度与结果。
- 标注站（station）：可选的第三方标注端角色，用「标注站」配对码创建/查询/取消训练任务。
- 管理员：在 Collaboration 管理端「远程训练」页生成一次性配对码、直接下发训练任务、
  查看节点/站点/任务、吊销与取消。

所有配对码与凭证只在创建时返回一次明文，数据库只存 SHA-256 摘要。
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import math
import random
import re
import secrets
import sqlite3
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from flask import current_app, g, jsonify, request, send_file

from model_release_manager import ModelReleaseManager, ModelUploadError

AUTO_BEST_MIN_EPOCHS = 300

REMOTE_SCHEMA = """
CREATE TABLE IF NOT EXISTS remote_pairings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code_hash TEXT NOT NULL UNIQUE,
    purpose TEXT NOT NULL CHECK(purpose IN ('worker','station')),
    label TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    used_by TEXT,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS remote_workers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    hostname TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '',
    capabilities TEXT NOT NULL DEFAULT '{}',
    token_hash TEXT NOT NULL UNIQUE,
    resources TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    created_at TEXT NOT NULL,
    last_seen_at TEXT,
    last_connected_at TEXT,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS remote_stations (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    hostname TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '',
    token_hash TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    created_at TEXT NOT NULL,
    last_seen_at TEXT,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS remote_jobs (
    id TEXT PRIMARY KEY,
    station_id TEXT NOT NULL REFERENCES remote_stations(id) ON DELETE CASCADE,
    worker_id TEXT REFERENCES remote_workers(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','dispatched','running','done','error','cancelled','lost')),
    params TEXT NOT NULL DEFAULT '{}',
    dataset_name TEXT NOT NULL DEFAULT '',
    dataset_size INTEGER NOT NULL DEFAULT 0,
    dataset_sha256 TEXT NOT NULL DEFAULT '',
    progress REAL NOT NULL DEFAULT 0,
    epoch INTEGER NOT NULL DEFAULT 0,
    epochs INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    metrics TEXT,
    result TEXT,
    error TEXT NOT NULL DEFAULT '',
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_remote_jobs_status ON remote_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_remote_jobs_station ON remote_jobs(station_id, created_at);
CREATE TABLE IF NOT EXISTS remote_job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES remote_jobs(id) ON DELETE CASCADE,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    data TEXT
);
CREATE INDEX IF NOT EXISTS idx_remote_job_events_job ON remote_job_events(job_id, id);
"""

# 机器对机器接口：使用各自的 Bearer 凭证，不走浏览器会话与 CSRF 校验。
REMOTE_MACHINE_ENDPOINTS = frozenset({
    "api_remote_worker_register",
    "api_remote_worker_poll",
    "api_remote_worker_heartbeat",
    "api_remote_worker_cancel_check",
    "api_remote_worker_job_status",
    "api_remote_worker_job_dataset",
    "api_remote_worker_job_model",
    "api_remote_worker_revoke",
    "api_remote_station_register",
    "api_remote_station_revoke",
    "api_remote_station_overview",
    "api_remote_station_jobs",
    "api_remote_station_job_detail",
    "api_remote_station_job_cancel",
})

REMOTE_POLL_MAX_WAIT_SECONDS = 25
REMOTE_DEFAULT_POLL_WAIT_SECONDS = 15
REMOTE_HEARTBEAT_SECONDS = 5
REMOTE_WORKER_OFFLINE_SECONDS = 25
REMOTE_RESOURCE_STALE_SECONDS = 45
REMOTE_PAIR_TTL_DEFAULT_MINUTES = 10
REMOTE_PAIR_TTL_MAX_MINUTES = 60
REMOTE_REGISTER_FAILURE_WINDOW = 60
REMOTE_REGISTER_FAILURE_LIMIT = 30
ADMIN_STATION_ID = "admin_console"
REMOTE_MAX_DATASET_UNCOMPRESSED = 4 * 1024 * 1024 * 1024
REMOTE_MAX_DATASET_ENTRIES = 50000
REMOTE_TERMINAL_STATUSES = ("done", "error", "cancelled", "lost")
REMOTE_ACTIVE_STATUSES = ("queued", "dispatched", "running")

PAIR_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
PAIR_CODE_LENGTH = 12
DEVICE_RE = re.compile(r"^(cpu|\d+(,\d+)*)$")
MODEL_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
JOB_ID_RE = re.compile(r"^rt_[0-9a-f]{16}$")


class RemoteError(Exception):
    """业务错误：带 HTTP 状态码与可展示的中文消息。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# ---------------------------------------------------------------- 基础工具
def utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def utc_now() -> str:
    return utc_now_dt().isoformat(timespec="seconds")


def utc_after(minutes: float = 0, seconds: float = 0) -> str:
    return (utc_now_dt() + timedelta(minutes=minutes, seconds=seconds)).isoformat(timespec="seconds")


def parse_utc(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def seconds_since(value) -> float | None:
    dt = parse_utc(value)
    if dt is None:
        return None
    return (utc_now_dt() - dt).total_seconds()


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_pair_code(raw) -> str:
    text = str(raw or "").strip().upper()
    return re.sub(r"[^A-Z0-9]", "", text)


def generate_pair_code() -> str:
    chars = [secrets.choice(PAIR_CODE_ALPHABET) for _ in range(PAIR_CODE_LENGTH)]
    return "".join(chars)


def format_pair_code(code: str) -> str:
    return "-".join(code[i:i + 4] for i in range(0, len(code), 4))


def public_pairing(row) -> dict:
    now = utc_now()
    if row["revoked_at"]:
        status = "revoked"
    elif row["used_at"]:
        status = "used"
    elif row["expires_at"] <= now:
        status = "expired"
    else:
        status = "active"
    return {
        "id": row["id"],
        "purpose": row["purpose"],
        "label": row["label"],
        "purpose_label": "远程训练节点" if row["purpose"] == "worker" else "标注站",
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "used_at": row["used_at"],
        "used_by": row["used_by"],
        "revoked_at": row["revoked_at"],
        "status": status,
    }


def public_worker(row, now_dt: datetime | None = None) -> dict:
    now_dt = now_dt or utc_now_dt()
    last_seen = parse_utc(row["last_seen_at"])
    online = bool(row["enabled"]) and last_seen is not None and (now_dt - last_seen).total_seconds() <= REMOTE_WORKER_OFFLINE_SECONDS
    try:
        caps = json.loads(row["capabilities"] or "{}")
    except Exception:
        caps = {}
    resources = None
    if "resources" in row.keys() and row["resources"]:
        try:
            resources = json.loads(row["resources"])
        except Exception:
            resources = None
    if not isinstance(resources, dict):
        resources = None
    resources_stale = True
    if resources is not None:
        received = parse_utc(resources.get("received_at"))
        if received is not None:
            age = max(0.0, (now_dt - received).total_seconds())
            resources["age_seconds"] = round(age, 1)
            resources_stale = (not online) or age > REMOTE_RESOURCE_STALE_SECONDS
    return {
        "id": row["id"],
        "name": row["name"],
        "hostname": row["hostname"],
        "version": row["version"],
        "capabilities": caps if isinstance(caps, dict) else {},
        "enabled": bool(row["enabled"]),
        "online": online,
        "created_at": row["created_at"],
        "last_seen_at": row["last_seen_at"],
        "last_connected_at": row["last_connected_at"],
        "revoked_at": row["revoked_at"],
        "resources": resources,
        "resources_stale": resources_stale,
    }


def _clamp_number(value, low: float, high: float):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return max(low, min(high, number))


def normalize_resources(raw) -> dict | None:
    """校验并裁剪训练节点心跳上报的资源快照，只保留有限数值与受控字段。"""
    if not isinstance(raw, dict):
        return None
    cpu_raw = raw.get("cpu") if isinstance(raw.get("cpu"), dict) else {}
    cpu_percent = _clamp_number(cpu_raw.get("percent"), 0.0, 100.0)
    cores = _clamp_number(cpu_raw.get("cores"), 1.0, 4096.0)

    mem_raw = raw.get("memory") if isinstance(raw.get("memory"), dict) else {}
    mem_total = _clamp_number(mem_raw.get("total"), 0.0, 1e15)
    mem_used = _clamp_number(mem_raw.get("used"), 0.0, 1e15)
    if mem_total is not None and mem_used is not None:
        mem_used = min(mem_used, mem_total)
    mem_percent = _clamp_number(mem_raw.get("percent"), 0.0, 100.0)
    if mem_percent is None and mem_total and mem_used is not None:
        mem_percent = mem_used / mem_total * 100.0

    gpu_raw = raw.get("gpu") if isinstance(raw.get("gpu"), dict) else {}
    devices = []
    raw_devices = gpu_raw.get("devices") if isinstance(gpu_raw.get("devices"), list) else []
    for item in raw_devices[:16]:
        if not isinstance(item, dict):
            continue
        total = _clamp_number(item.get("total"), 0.0, 1e15)
        used = _clamp_number(item.get("used"), 0.0, 1e15)
        if total is not None and used is not None:
            used = min(used, total)
        percent = _clamp_number(item.get("percent"), 0.0, 100.0)
        if percent is None and total and used is not None:
            percent = used / total * 100.0
        index = _clamp_number(item.get("index"), 0.0, 64.0)
        name = _clean_text(item.get("name"), 80)
        utilization = _clamp_number(item.get("utilization"), 0.0, 100.0)
        devices.append({
            "index": int(index) if index is not None else len(devices),
            "name": name,
            "used": round(used) if used is not None else None,
            "total": round(total) if total is not None else None,
            "percent": round(percent, 1) if percent is not None else None,
            "utilization": round(utilization, 1) if utilization is not None else None,
        })
    gpu = {"available": bool(devices), "devices": devices}
    if not devices and gpu_raw.get("error"):
        gpu["error"] = _clean_text(gpu_raw.get("error"), 120)
    return {
        "cpu": {
            "percent": round(cpu_percent, 1) if cpu_percent is not None else None,
            "cores": int(cores) if cores is not None else None,
        },
        "memory": {
            "used": round(mem_used) if mem_used is not None else None,
            "total": round(mem_total) if mem_total is not None else None,
            "percent": round(mem_percent, 1) if mem_percent is not None else None,
        },
        "gpu": gpu,
    }


def public_station(row, now_dt: datetime | None = None) -> dict:
    now_dt = now_dt or utc_now_dt()
    last_seen = parse_utc(row["last_seen_at"])
    online = bool(row["enabled"]) and last_seen is not None and (now_dt - last_seen).total_seconds() <= 120
    return {
        "id": row["id"],
        "name": row["name"],
        "hostname": row["hostname"],
        "version": row["version"],
        "enabled": bool(row["enabled"]),
        "online": online,
        "created_at": row["created_at"],
        "last_seen_at": row["last_seen_at"],
        "revoked_at": row["revoked_at"],
    }


def public_job(row, worker_online: bool | None = None) -> dict:
    def load(text, default):
        try:
            value = json.loads(text) if text else default
            return value
        except Exception:
            return default

    result = load(row["result"], None)
    data = {
        "id": row["id"],
        "station_id": row["station_id"],
        "worker_id": row["worker_id"],
        "status": row["status"],
        "params": load(row["params"], {}),
        "dataset_name": row["dataset_name"],
        "dataset_size": row["dataset_size"],
        "dataset_sha256": row["dataset_sha256"],
        "progress": round(float(row["progress"] or 0), 2),
        "epoch": row["epoch"],
        "epochs": row["epochs"],
        "message": row["message"],
        "metrics": load(row["metrics"], None),
        "result": result,
        "error": row["error"],
        "cancel_requested": bool(row["cancel_requested"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }
    if worker_online is not None:
        data["worker_online"] = worker_online
    # 附带名称（行里有该列时）
    keys = row.keys()
    if "station_name" in keys:
        data["station_name"] = row["station_name"]
    if "worker_name" in keys:
        data["worker_name"] = row["worker_name"]
    return data


def validate_job_params(raw) -> dict:
    if not isinstance(raw, dict):
        raw = {}

    def as_int(key, default, low, high, label):
        value = raw.get(key, default)
        if isinstance(value, bool) or value is None or value == "":
            raise RemoteError(f"{label} 需为整数")
        try:
            number = int(value)
        except Exception:
            raise RemoteError(f"{label} 需为整数")
        if isinstance(value, float) and not value.is_integer():
            raise RemoteError(f"{label} 需为整数")
        if number < low or number > high:
            raise RemoteError(f"{label} 需在 {low}~{high}")
        return number

    epochs = as_int("epochs", 100, 1, 5000, "epochs")
    imgsz = as_int("imgsz", 640, 160, 1536, "imgsz")
    batch = as_int("batch", 16, 1, 256, "batch")
    try:
        val_ratio = float(raw.get("val_ratio", 0.15))
    except Exception:
        raise RemoteError("val_ratio 需为数字")
    if not (0.05 <= val_ratio <= 0.5):
        raise RemoteError("val_ratio 需在 0.05~0.5")
    device = str(raw.get("device", "0") or "0").strip() or "0"
    if len(device) > 32 or not DEVICE_RE.match(device):
        raise RemoteError("device 只能是 cpu 或 GPU 编号（如 0、0,1）")
    model = str(raw.get("model", "yolo26n.pt") or "yolo26n.pt").strip() or "yolo26n.pt"
    if not MODEL_RE.match(model):
        raise RemoteError("model 只能是不含路径的权重文件名（如 yolo26n.pt）")
    dataset_source = str(raw.get("dataset_source", "upload") or "upload").strip().lower()
    if dataset_source not in ("upload", "local"):
        raise RemoteError("dataset_source 只能是 upload 或 local")
    auto_raw = raw.get("auto_best", False)
    if isinstance(auto_raw, bool):
        auto_best = auto_raw
    elif auto_raw is None or auto_raw == "":
        auto_best = False
    elif isinstance(auto_raw, (int, float)) and auto_raw in (0, 1):
        auto_best = bool(auto_raw)
    elif isinstance(auto_raw, str) and auto_raw.strip().lower() in ("1", "true", "yes", "on", "0", "false", "no", "off"):
        auto_best = auto_raw.strip().lower() in ("1", "true", "yes", "on")
    else:
        raise RemoteError("auto_best 需为布尔值")
    params = {
        "epochs": epochs,
        "imgsz": imgsz,
        "batch": batch,
        "val_ratio": val_ratio,
        "device": device,
        "model": model,
        "dataset_source": dataset_source,
        "auto_best": auto_best,
    }
    if auto_best:
        # 一键训练到最佳：至少给足 300 轮上限，配合验证集早停避免无效训练
        params["epochs"] = max(epochs, AUTO_BEST_MIN_EPOCHS)
        params["auto_patience"] = max(20, min(60, round(params["epochs"] * 0.1)))
    return params


def _worker_capabilities(row) -> dict:
    try:
        caps = json.loads(row["capabilities"] or "{}") if row is not None else {}
    except Exception:
        caps = {}
    return caps if isinstance(caps, dict) else {}


def _worker_supports_auto_best(row) -> bool:
    return _worker_capabilities(row).get("auto_best") is True


def _clean_text(value, limit: int, default: str = "") -> str:
    text = str(value if value is not None else "").strip()
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text[:limit] or default


# ---------------------------------------------------------------- 注册
def register_remote_routes(app, helpers: dict) -> None:
    get_db = helpers["get_db"]
    immediate = helpers["immediate"]
    login_required = helpers["login_required"]
    admin_required = helpers["admin_required"]

    def remote_dir() -> Path:
        path = Path(app.config["REMOTE_DIR"])
        (path / "datasets").mkdir(parents=True, exist_ok=True)
        return path

    def dataset_path(job_id: str) -> Path:
        return remote_dir() / "datasets" / (job_id + ".zip")

    def notify_workers() -> None:
        cond = app.extensions.get("remote_condition")
        if cond is not None:
            with cond:
                cond.notify_all()

    def apply_model_release_update(job_id: str, patch: dict, message: str = "") -> None:
        """模型发布后台线程（manager）把最新发布状态合并回任务的 result.model_release。"""
        # 该回调由发布线程调用，不在请求上下文内；get_db() 依赖 Flask 应用上下文。
        with app.app_context():
            con = get_db()
            now = utc_now()
            with immediate(con):
                job = con.execute("SELECT * FROM remote_jobs WHERE id=?", (job_id,)).fetchone()
                if job is None:
                    return
                try:
                    result = json.loads(job["result"] or "{}")
                except Exception:
                    result = {}
                if not isinstance(result, dict):
                    result = {}
                old = result.get("model_release") if isinstance(result.get("model_release"), dict) else {}
                merged = dict(old)
                merged.update(patch or {})
                result["model_release"] = merged
                try:
                    result_json = json.dumps(result, ensure_ascii=False)[:8000]
                except Exception:
                    result_json = job["result"]
                text = _clean_text(message, 300) or job["message"]
                con.execute(
                    "UPDATE remote_jobs SET result=?, message=?, updated_at=? WHERE id=?",
                    (result_json, text, now, job_id),
                )
                log_event(con, job_id, "model_release", text, {"model_release": merged})

    def model_publish_metadata(job, result: dict) -> dict:
        try:
            params = json.loads(job["params"] or "{}")
        except Exception:
            params = {}
        rel = result.get("model_release") if isinstance(result.get("model_release"), dict) else {}
        meta = {key: result.get(key) for key in (
            "best_epoch", "epochs", "requested_epochs", "early_stopped", "auto_best",
            "best_fitness", "patience", "metrics", "model_imgsz",
        ) if result.get(key) is not None}
        meta["metrics"] = result.get("metrics") or {}
        meta["params"] = params
        meta["worker_direct_error"] = str(rel.get("worker_direct_error") or "")
        return meta

    manager_for_update = app.extensions.get("model_release_manager")
    if manager_for_update is not None:
        manager_for_update.on_update = apply_model_release_update

    def log_event(con, job_id: str, kind: str, message: str = "", data=None) -> None:
        try:
            payload = json.dumps(data, ensure_ascii=False)[:8000] if data is not None else None
        except Exception:
            payload = None
        con.execute(
            "INSERT INTO remote_job_events(job_id, ts, kind, message, data) VALUES(?,?,?,?,?)",
            (job_id, utc_now(), kind, (message or "")[:500], payload),
        )

    def remove_dataset(job_id: str) -> None:
        try:
            dataset_path(job_id).unlink(missing_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------ 凭证提取
    def bearer_token() -> str:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return ""
        token = header[7:].strip()
        if not 20 <= len(token) <= 200:
            return ""
        return token

    def auth_worker():
        token = bearer_token()
        if not token:
            return None
        with immediate(get_db()):
            pass  # 仅确保连接处于已知状态（自动提交模式）
        row = get_db().execute(
            "SELECT * FROM remote_workers WHERE token_hash=? AND enabled=1 AND revoked_at IS NULL",
            (sha256_hex(token),),
        ).fetchone()
        return row

    def auth_station():
        token = bearer_token()
        if not token:
            return None
        row = get_db().execute(
            "SELECT * FROM remote_stations WHERE token_hash=? AND enabled=1 AND revoked_at IS NULL",
            (sha256_hex(token),),
        ).fetchone()
        return row

    def unauthorized(message: str = "设备凭证无效"):
        return jsonify({"error": message}), 401

    def touch_worker(con, worker_id: str) -> None:
        con.execute("UPDATE remote_workers SET last_seen_at=? WHERE id=?", (utc_now(), worker_id))

    def touch_station(con, station_id: str) -> None:
        con.execute("UPDATE remote_stations SET last_seen_at=? WHERE id=?", (utc_now(), station_id))

    # ------------------------------------------------------------ 注册失败限速
    def check_register_limit() -> None:
        attempts = app.extensions.setdefault("remote_register_failures", [])
        now = time.time()
        with app.extensions["remote_register_lock"]:
            attempts[:] = [t for t in attempts if now - t < REMOTE_REGISTER_FAILURE_WINDOW]
            if len(attempts) >= REMOTE_REGISTER_FAILURE_LIMIT:
                raise RemoteError("配对尝试过于频繁，请稍后再试", 429)

    def record_register_failure() -> None:
        attempts = app.extensions.setdefault("remote_register_failures", [])
        with app.extensions["remote_register_lock"]:
            attempts.append(time.time())

    def consume_pairing(con, code: str, purpose: str, used_by: str) -> bool:
        """原子消费一次性配对码；成功返回 True。"""
        normalized = normalize_pair_code(code)
        if len(normalized) != PAIR_CODE_LENGTH or any(c not in PAIR_CODE_ALPHABET for c in normalized):
            return False
        code_hash = sha256_hex(normalized)
        now = utc_now()
        with immediate(con):
            row = con.execute(
                "SELECT * FROM remote_pairings WHERE code_hash=? AND purpose=?", (code_hash, purpose)
            ).fetchone()
            if row is None or row["used_at"] or row["revoked_at"] or row["expires_at"] <= now:
                return False
            cur = con.execute(
                "UPDATE remote_pairings SET used_at=?, used_by=? WHERE id=? AND used_at IS NULL AND revoked_at IS NULL",
                (now, used_by, row["id"]),
            )
            return cur.rowcount == 1

    # ============================================================ 远程训练节点（worker）
    @app.post("/api/remote/worker/register")
    def api_remote_worker_register():
        body = request.get_json(silent=True) or {}
        check_register_limit()
        code = body.get("code")
        name = _clean_text(body.get("name"), 64, "远程训练节点")
        hostname = _clean_text(body.get("hostname"), 128)
        version = _clean_text(body.get("version"), 32)
        caps = body.get("capabilities")
        if isinstance(caps, str):
            try:
                caps = json.loads(caps)
            except Exception:
                caps = {}
        if not isinstance(caps, dict):
            caps = {}
        try:
            caps_json = json.dumps(caps, ensure_ascii=False)[:4000]
            json.loads(caps_json)
        except Exception:
            caps_json = "{}"
        con = get_db()
        worker_id = "wk_" + secrets.token_hex(8)
        if not consume_pairing(con, code, "worker", worker_id):
            record_register_failure()
            return jsonify({"error": "配对码无效、已使用或已过期"}), 400
        token = "yrt_w_" + secrets.token_urlsafe(32)
        now = utc_now()
        with immediate(con):
            con.execute(
                "INSERT INTO remote_workers(id,name,hostname,version,capabilities,token_hash,enabled,created_at,last_seen_at,last_connected_at) "
                "VALUES(?,?,?,?,?,?,1,?,?,?)",
                (worker_id, name, hostname, version, caps_json, sha256_hex(token), now, now, now),
            )
        return jsonify({
            "ok": True,
            "worker_id": worker_id,
            "name": name,
            "token": token,
            "poll_wait_seconds": REMOTE_DEFAULT_POLL_WAIT_SECONDS,
            "heartbeat_seconds": REMOTE_HEARTBEAT_SECONDS,
            "server_time": now,
        }), 201

    def worker_job_payload(row) -> dict:
        try:
            params = json.loads(row["params"] or "{}")
        except Exception:
            params = {}
        return {
            "id": row["id"],
            "params": params,
            "epochs": row["epochs"],
            "dataset_name": row["dataset_name"],
            "dataset_size": row["dataset_size"],
            "dataset_sha256": row["dataset_sha256"],
            "created_at": row["created_at"],
        }

    @app.get("/api/remote/worker/poll")
    def api_remote_worker_poll():
        """出站长轮询：有任务立即返回，否则挂起最多 wait 秒（HTTP 长轮询）。"""
        worker = auth_worker()
        if worker is None:
            return unauthorized()
        con = get_db()
        try:
            wait = float(request.args.get("wait", REMOTE_DEFAULT_POLL_WAIT_SECONDS))
        except Exception:
            wait = REMOTE_DEFAULT_POLL_WAIT_SECONDS
        wait = max(0.0, min(REMOTE_POLL_MAX_WAIT_SECONDS, wait))
        deadline = time.monotonic() + wait
        touch_worker(con, worker["id"])
        cond = app.extensions["remote_condition"]
        try:
            while True:
                job_row = None
                now = utc_now()
                with immediate(con):
                    current = con.execute(
                        "SELECT enabled, revoked_at FROM remote_workers WHERE id=?", (worker["id"],)
                    ).fetchone()
                    if current is None or not current["enabled"] or current["revoked_at"]:
                        return unauthorized("节点已被吊销")
                    # 1) 已预派给本节点但尚未确认领取的任务
                    job_row = con.execute(
                        "SELECT * FROM remote_jobs WHERE worker_id=? AND status='dispatched' ORDER BY created_at LIMIT 1",
                        (worker["id"],),
                    ).fetchone()
                    if job_row is None:
                        # 2) 指定给本节点的排队任务优先，其次是任意节点的排队任务；
                        #    自动寻优任务只派给声明 auto_best 能力的节点，避免旧节点静默忽略。
                        candidates = con.execute(
                            "SELECT * FROM remote_jobs WHERE status='queued' AND (worker_id=? OR worker_id IS NULL) "
                            "ORDER BY CASE WHEN worker_id=? THEN 0 ELSE 1 END, created_at",
                            (worker["id"], worker["id"]),
                        ).fetchall()
                        worker_caps = _worker_capabilities(worker)
                        for candidate in candidates:
                            try:
                                candidate_params = json.loads(candidate["params"] or "{}")
                            except Exception:
                                candidate_params = {}
                            if (candidate["worker_id"] is None and isinstance(candidate_params, dict)
                                    and candidate_params.get("auto_best") is True
                                    and worker_caps.get("auto_best") is not True):
                                continue
                            cur = con.execute(
                                "UPDATE remote_jobs SET worker_id=?, status='dispatched', updated_at=? "
                                "WHERE id=? AND status='queued'",
                                (worker["id"], now, candidate["id"]),
                            )
                            if cur.rowcount == 1:
                                log_event(con, candidate["id"], "dispatched", f"已派发到节点 {worker['name']}")
                                job_row = con.execute("SELECT * FROM remote_jobs WHERE id=?", (candidate["id"],)).fetchone()
                                break
                    touch_worker(con, worker["id"])
                if job_row is not None:
                    return jsonify({"type": "job", "job": worker_job_payload(job_row), "server_time": now})
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                with cond:
                    cond.wait(timeout=min(remaining, 1.0))
                # 等待期间连接可能被别的请求使用过，重新取一次
                con = get_db()
            touch_worker(con, worker["id"])
            return jsonify({"type": "idle", "server_time": utc_now()})
        except (BrokenPipeError, ConnectionResetError, GeneratorExit):
            return jsonify({"type": "idle", "server_time": utc_now()})

    @app.post("/api/remote/worker/heartbeat")
    def api_remote_worker_heartbeat():
        worker = auth_worker()
        if worker is None:
            return unauthorized()
        con = get_db()
        body = request.get_json(silent=True) or {}
        job_id = str(body.get("job_id") or "")
        cancel_requested = False
        resources = normalize_resources(body.get("resources"))
        caps = body.get("capabilities")
        if isinstance(caps, str):
            try:
                caps = json.loads(caps)
            except Exception:
                caps = None
        caps_json = ""
        if isinstance(caps, dict):
            try:
                caps_json = json.dumps(caps, ensure_ascii=False)[:4000]
                json.loads(caps_json)
            except Exception:
                caps_json = ""
        resources_json = ""
        if resources is not None:
            resources["received_at"] = utc_now()
            resources_json = json.dumps(resources, ensure_ascii=False)
            if len(resources_json) > 8000:
                resources_json = ""
        with immediate(con):
            touch_worker(con, worker["id"])
            if caps_json:
                con.execute("UPDATE remote_workers SET capabilities=? WHERE id=?", (caps_json, worker["id"]))
            if resources_json:
                con.execute("UPDATE remote_workers SET resources=? WHERE id=?", (resources_json, worker["id"]))
            if job_id and JOB_ID_RE.match(job_id):
                job = con.execute(
                    "SELECT cancel_requested, status FROM remote_jobs WHERE id=? AND worker_id=?",
                    (job_id, worker["id"]),
                ).fetchone()
                if job is not None:
                    cancel_requested = bool(job["cancel_requested"]) or job["status"] == "cancelled"
        return jsonify({"ok": True, "cancel_requested": cancel_requested, "server_time": utc_now()})

    @app.get("/api/remote/worker/jobs/<job_id>/cancel-check")
    def api_remote_worker_cancel_check(job_id: str):
        """训练子进程高频调用的轻量取消检查：只返回取消/终态标记，不更新进度。"""
        worker = auth_worker()
        if worker is None:
            return unauthorized()
        if not JOB_ID_RE.match(job_id or ""):
            return jsonify({"error": "任务不存在"}), 404
        con = get_db()
        job = con.execute(
            "SELECT cancel_requested, status FROM remote_jobs WHERE id=? AND worker_id=?",
            (job_id, worker["id"]),
        ).fetchone()
        if job is None:
            return jsonify({"error": "任务不存在或未分配给当前节点"}), 404
        return jsonify({
            "ok": True,
            "cancel_requested": bool(job["cancel_requested"]) or job["status"] == "cancelled",
            "already_terminal": job["status"] in REMOTE_TERMINAL_STATUSES,
            "status": job["status"],
            "server_time": utc_now(),
        })

    @app.post("/api/remote/worker/jobs/<job_id>/status")
    def api_remote_worker_job_status(job_id: str):
        worker = auth_worker()
        if worker is None:
            return unauthorized()
        if not JOB_ID_RE.match(job_id or ""):
            return jsonify({"error": "任务不存在"}), 404
        body = request.get_json(silent=True) or {}
        status = str(body.get("status") or "")
        if status not in {"running", "done", "error", "cancelled"}:
            return jsonify({"error": "不支持的任务状态"}), 400
        con = get_db()
        now = utc_now()
        outcome = {"ok": True, "cancel_requested": False, "already_terminal": False}
        notify = False
        publish_meta = None
        with immediate(con):
            job = con.execute(
                "SELECT * FROM remote_jobs WHERE id=? AND worker_id=?", (job_id, worker["id"])
            ).fetchone()
            if job is None:
                return jsonify({"error": "任务不存在或未分配给当前节点"}), 404
            touch_worker(con, worker["id"])
            if job["status"] in REMOTE_TERMINAL_STATUSES:
                outcome["already_terminal"] = True
                outcome["cancel_requested"] = bool(job["cancel_requested"]) or job["status"] == "cancelled"
                outcome["status"] = job["status"]
                return jsonify(outcome)
            if status == "running":
                if job["cancel_requested"]:
                    outcome["cancel_requested"] = True
                    outcome["status"] = job["status"]
                    return jsonify(outcome)
                try:
                    percent = float(body.get("percent", job["progress"]))
                except Exception:
                    percent = float(job["progress"] or 0)
                percent = max(0.0, min(100.0, percent))
                try:
                    epoch = max(0, int(body.get("epoch", job["epoch"])))
                except Exception:
                    epoch = int(job["epoch"] or 0)
                epochs = job["epochs"] or 0
                try:
                    epochs = max(epochs, int(body.get("epochs", epochs)))
                except Exception:
                    pass
                message = _clean_text(body.get("message"), 300)
                metrics = body.get("metrics")
                metrics_json = None
                if isinstance(metrics, dict):
                    try:
                        metrics_json = json.dumps(metrics, ensure_ascii=False)[:4000]
                    except Exception:
                        metrics_json = None
                con.execute(
                    "UPDATE remote_jobs SET status='running', started_at=COALESCE(started_at, ?), updated_at=?, "
                    "progress=?, epoch=?, epochs=?, message=?, metrics=COALESCE(?, metrics) WHERE id=?",
                    (now, now, percent, epoch, epochs, message, metrics_json, job_id),
                )
                if job["status"] != "running" or job["epoch"] != epoch or job["message"] != message:
                    log_event(con, job_id, "progress", message or f"epoch {epoch}/{epochs}", {"percent": percent, "epoch": epoch, "epochs": epochs})
            elif status == "done":
                result = body.get("result")
                result_json = None
                if isinstance(result, dict):
                    try:
                        result_json = json.dumps(result, ensure_ascii=False)[:8000]
                    except Exception:
                        result_json = None
                metrics = body.get("metrics", None)
                metrics_json = None
                if isinstance(metrics, dict):
                    try:
                        metrics_json = json.dumps(metrics, ensure_ascii=False)[:4000]
                    except Exception:
                        metrics_json = None
                message = _clean_text(body.get("message"), 300, "训练完成")
                con.execute(
                    "UPDATE remote_jobs SET status='done', progress=100, epoch=epochs, updated_at=?, finished_at=?, message=?, "
                    "metrics=COALESCE(?, metrics), result=?, error='' WHERE id=?",
                    (now, now, message, metrics_json, result_json, job_id),
                )
                log_event(con, job_id, "done", message, {"result": result})
                outcome["status"] = "done"
                notify = True
                remove_dataset(job_id)
                if isinstance(result, dict):
                    rel = result.get("model_release")
                    if isinstance(rel, dict) and rel.get("status") == "server_received":
                        publish_meta = {"job_id": job_id, "metadata": model_publish_metadata(job, result)}
            elif status == "error":
                error = _clean_text(body.get("error") or body.get("message"), 600, "远程训练失败")
                con.execute(
                    "UPDATE remote_jobs SET status='error', updated_at=?, finished_at=?, error=?, message=? WHERE id=?",
                    (now, now, error, error, job_id),
                )
                log_event(con, job_id, "error", error)
                outcome["status"] = "error"
                notify = True
                remove_dataset(job_id)
            else:  # cancelled
                message = _clean_text(body.get("message"), 300, "已取消")
                con.execute(
                    "UPDATE remote_jobs SET status='cancelled', cancel_requested=1, updated_at=?, finished_at=?, message=? WHERE id=?",
                    (now, now, message, job_id),
                )
                log_event(con, job_id, "cancelled", message)
                outcome["status"] = "cancelled"
                notify = True
                remove_dataset(job_id)
        if notify:
            notify_workers()
        if publish_meta is not None:
            manager = app.extensions.get("model_release_manager")
            if manager is not None:
                manager.start_publish(publish_meta["job_id"], publish_meta["metadata"])
        return jsonify(outcome)

    @app.get("/api/remote/worker/jobs/<job_id>/dataset")
    def api_remote_worker_job_dataset(job_id: str):
        worker = auth_worker()
        if worker is None:
            return unauthorized()
        if not JOB_ID_RE.match(job_id or ""):
            return jsonify({"error": "任务不存在"}), 404
        con = get_db()
        job = con.execute(
            "SELECT id, status, dataset_name FROM remote_jobs WHERE id=? AND worker_id=?", (job_id, worker["id"])
        ).fetchone()
        if job is None:
            return jsonify({"error": "任务不存在或未分配给当前节点"}), 404
        if job["status"] not in ("dispatched", "running"):
            return jsonify({"error": "任务已结束，数据集不再可用"}), 409
        path = dataset_path(job_id)
        if not path.is_file():
            return jsonify({"error": "数据集文件不存在"}), 404
        with immediate(con):
            touch_worker(con, worker["id"])
        response = send_file(path, mimetype="application/zip", as_attachment=True,
                             download_name=job["dataset_name"] or (job_id + ".zip"),
                             conditional=False, max_age=0)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.post("/api/remote/worker/jobs/<job_id>/model")
    def api_remote_worker_job_model(job_id: str):
        """训练端直传 GitHub 失败后，回传模型权重到 Collaboration 服务端。"""
        worker = auth_worker()
        if worker is None:
            return unauthorized()
        if not JOB_ID_RE.match(job_id or ""):
            return jsonify({"error": "任务不存在"}), 404
        con = get_db()
        job = con.execute(
            "SELECT id, status, worker_id FROM remote_jobs WHERE id=? AND worker_id=?",
            (job_id, worker["id"]),
        ).fetchone()
        if job is None:
            return jsonify({"error": "任务不存在或未分配给当前节点"}), 404
        touch_worker(con, worker["id"])
        if job["status"] in REMOTE_TERMINAL_STATUSES:
            return jsonify({"error": "任务已结束，不再接收模型文件"}), 409
        manager = app.extensions.get("model_release_manager")
        if manager is None or not manager.enabled:
            return jsonify({"error": "服务端模型发布未启用"}), 503
        try:
            info = manager.store_upload(
                job_id, request.stream,
                request.headers.get("X-Model-Size", ""),
                request.headers.get("X-Model-Sha256", ""),
            )
        except ModelUploadError as exc:
            return jsonify({"error": str(exc)}), 400
        except OSError as exc:
            return jsonify({"error": "保存模型文件失败：" + _clean_text(exc, 200)}), 500
        now = utc_now()
        with immediate(con):
            log_event(con, job_id, "model_uploaded", "模型权重已回传到 Collaboration 服务端", info)
            con.execute(
                "UPDATE remote_jobs SET message=?, updated_at=? WHERE id=?",
                ("模型权重已回传，等待服务端发布…", now, job_id),
            )
        return jsonify({"ok": True, **info}), 201

    @app.post("/api/remote/worker/revoke")
    def api_remote_worker_revoke():
        """训练节点主动断开连接：服务端立即吊销当前节点凭证。"""
        worker = auth_worker()
        if worker is None:
            return unauthorized()
        con = get_db()
        now = utc_now()
        notify = False
        with immediate(con):
            con.execute(
                "UPDATE remote_workers SET enabled=0, revoked_at=COALESCE(revoked_at, ?) WHERE id=?",
                (now, worker["id"]),
            )
            reassigned = con.execute(
                "SELECT id FROM remote_jobs WHERE worker_id=? AND status IN ('queued','dispatched')",
                (worker["id"],),
            ).fetchall()
            for job in reassigned:
                con.execute(
                    "UPDATE remote_jobs SET worker_id=NULL, status='queued', updated_at=?, message=? WHERE id=?",
                    (now, "原训练节点已断开连接，等待其他节点领取", job["id"]),
                )
                log_event(con, job["id"], "requeued", f"节点 {worker['name']} 主动断开，任务退回队列")
            running = con.execute(
                "SELECT id FROM remote_jobs WHERE worker_id=? AND status='running'", (worker["id"],)
            ).fetchall()
            for job in running:
                con.execute(
                    "UPDATE remote_jobs SET status='error', updated_at=?, finished_at=?, error=?, message=? WHERE id=?",
                    (now, now, "训练节点已断开连接", "训练节点已断开连接", job["id"]),
                )
                log_event(con, job["id"], "error", "训练节点已断开连接")
                remove_dataset(job["id"])
            notify = bool(reassigned or running)
        if notify:
            notify_workers()
        return jsonify({"ok": True})

    # ============================================================ 标注站（station）
    @app.post("/api/remote/station/register")
    def api_remote_station_register():
        body = request.get_json(silent=True) or {}
        check_register_limit()
        code = body.get("code")
        name = _clean_text(body.get("name"), 64, "YoloTrain 标注站")
        hostname = _clean_text(body.get("hostname"), 128)
        version = _clean_text(body.get("version"), 32)
        con = get_db()
        station_id = "st_" + secrets.token_hex(8)
        if not consume_pairing(con, code, "station", station_id):
            record_register_failure()
            return jsonify({"error": "配对码无效、已使用或已过期"}), 400
        token = "yrt_s_" + secrets.token_urlsafe(32)
        now = utc_now()
        with immediate(con):
            con.execute(
                "INSERT INTO remote_stations(id,name,hostname,version,token_hash,enabled,created_at,last_seen_at) "
                "VALUES(?,?,?,?,?,1,?,?)",
                (station_id, name, hostname, version, sha256_hex(token), now, now),
            )
        return jsonify({"ok": True, "station_id": station_id, "name": name, "token": token, "server_time": now}), 201

    @app.post("/api/remote/station/revoke")
    def api_remote_station_revoke():
        station = auth_station()
        if station is None:
            return unauthorized()
        con = get_db()
        with immediate(con):
            con.execute(
                "UPDATE remote_stations SET enabled=0, revoked_at=? WHERE id=?", (utc_now(), station["id"])
            )
            con.execute(
                "UPDATE remote_jobs SET status='cancelled', cancel_requested=1, finished_at=?, updated_at=?, message=? "
                "WHERE station_id=? AND status='queued'",
                (utc_now(), utc_now(), "标注站已断开连接", station["id"]),
            )
        return jsonify({"ok": True})

    def station_jobs(con, station_id: str, limit: int = 50):
        rows = con.execute(
            "SELECT j.*, w.name AS worker_name, w.last_seen_at AS worker_last_seen FROM remote_jobs j "
            "LEFT JOIN remote_workers w ON w.id = j.worker_id WHERE j.station_id=? ORDER BY j.created_at DESC LIMIT ?",
            (station_id, limit),
        ).fetchall()
        now_dt = utc_now_dt()
        out = []
        for row in rows:
            last_seen = parse_utc(row["worker_last_seen"])
            online = last_seen is not None and (now_dt - last_seen).total_seconds() <= REMOTE_WORKER_OFFLINE_SECONDS
            out.append(public_job(row, worker_online=online))
        return out

    @app.get("/api/remote/station/overview")
    def api_remote_station_overview():
        station = auth_station()
        if station is None:
            return unauthorized()
        con = get_db()
        with immediate(con):
            touch_station(con, station["id"])
        workers = con.execute("SELECT * FROM remote_workers WHERE enabled=1 AND revoked_at IS NULL ORDER BY created_at").fetchall()
        now_dt = utc_now_dt()
        return jsonify({
            "ok": True,
            "station": public_station(station, now_dt),
            "workers": [public_worker(w, now_dt) for w in workers],
            "jobs": station_jobs(con, station["id"]),
            "server_time": utc_now(),
        })

    DATASET_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}

    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _normalize_annotation_zip(path: Path, val_ratio: float = 0.15) -> None:
        """标注站导出包只有 images/labels/classes 时，就地补 data.yaml 并切分 train/val。

        这样即使远端训练节点还是旧版 worker（只认 data.yaml），也能直接训练。
        """
        with zipfile.ZipFile(path) as zf:
            infos = [info for info in zf.infolist() if not info.is_dir()]
            names = {info.filename for info in infos}
            if "data.yaml" in names:
                return
            image_names = sorted(
                name for name in names
                if name.startswith("images/") and PurePosixPath(name).suffix.lower() in DATASET_IMAGE_SUFFIXES
            )
            if not image_names:
                raise RemoteError("数据集缺少 images/ 或 labels/ 目录")
            flat_images = [name for name in image_names if name.count("/") == 1]
            split_ok = (
                any(name.startswith("images/train/") for name in image_names)
                and any(name.startswith("images/val/") for name in image_names)
            )
            label_names = sorted(
                name for name in names
                if name.startswith("labels/") and name.lower().endswith(".txt")
            )
            classes = []
            if "classes.json" in names:
                try:
                    payload = json.loads(zf.read("classes.json").decode("utf-8-sig"))
                    raw = payload.get("classes") if isinstance(payload, dict) else payload
                    if isinstance(raw, list):
                        classes = [str(item).strip() for item in raw]
                except Exception as exc:
                    raise RemoteError(f"classes.json 解析失败：{str(exc)[:80]}")
            if not classes and "classes.txt" in names:
                try:
                    text = zf.read("classes.txt").decode("utf-8-sig", errors="replace")
                    classes = [line.strip() for line in text.splitlines() if line.strip()]
                except Exception as exc:
                    raise RemoteError(f"classes.txt 读取失败：{str(exc)[:80]}")
            max_id = -1
            for label_name in label_names:
                try:
                    text = zf.read(label_name).decode("utf-8-sig", errors="replace")
                except Exception:
                    continue
                for line in text.splitlines():
                    parts = line.split()
                    if not parts:
                        continue
                    try:
                        class_id = int(float(parts[0]))
                    except ValueError:
                        continue
                    if class_id >= 0:
                        max_id = max(max_id, class_id)
            if classes:
                classes = [name or f"class_{index}" for index, name in enumerate(classes)]
                if max_id >= len(classes):
                    raise RemoteError(f"标签类别 id {max_id} 超出 classes 定义（共 {len(classes)} 类）")
            elif max_id >= 0:
                classes = [f"class_{index}" for index in range(max_id + 1)]
            else:
                raise RemoteError("数据集标签为空，无法生成 data.yaml")

            pairs: list[tuple[str, str, str]] = []
            if not split_ok:
                for image_name in flat_images:
                    pure = PurePosixPath(image_name)
                    label_name = "labels/" + pure.stem + ".txt"
                    if label_name in names:
                        pairs.append((image_name, label_name, pure.name))
                if len(pairs) < 2:
                    raise RemoteError("数据集至少需要 2 张带标签的图片，才能自动切分训练集/验证集")
                random.Random(42).shuffle(pairs)
                ratio = min(0.5, max(0.05, float(val_ratio or 0.15)))
                n_val = max(1, int(round(len(pairs) * ratio)))
                n_val = min(n_val, len(pairs) - 1)

            yaml_lines = [
                "path: .",
                "train: images/train",
                "val: images/val",
                "names:",
            ]
            for index, name in enumerate(classes):
                yaml_lines.append(f"  {index}: '" + str(name).replace("'", "''") + "'")
            yaml_text = "\n".join(yaml_lines) + "\n"
            tmp_path = path.with_name(path.name + ".normalize")
            try:
                with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as out:
                    if split_ok:
                        for info in infos:
                            out.writestr(info.filename, zf.read(info))
                        for extra in ("README.txt", "classes.json", "classes.txt"):
                            if extra in names and extra not in {info.filename for info in infos}:
                                out.writestr(extra, zf.read(extra))
                    else:
                        for split, items in (("val", pairs[:n_val]), ("train", pairs[n_val:])):
                            for image_name, label_name, image_base in items:
                                out.writestr(f"images/{split}/{image_base}", zf.read(image_name))
                                out.writestr(f"labels/{split}/{PurePosixPath(label_name).name}", zf.read(label_name))
                        for extra in ("README.txt", "classes.json", "classes.txt"):
                            if extra in names:
                                out.writestr(extra, zf.read(extra))
                    out.writestr("data.yaml", yaml_text)
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        tmp_path.replace(path)

    def validate_dataset_zip(path: Path, val_ratio: float = 0.15) -> tuple[int, int]:
        """校验标注站上传的数据集 zip；返回 (文件数, 规范化后的文件大小)。

        兼容两类包：标准训练数据集（含 data.yaml）与 YoloTrain 导出的标注包
        （images/ + labels/ + classes.json/classes.txt/README.txt，无 data.yaml）。
        后者在服务端就地补 data.yaml 并切分 train/val，兼容旧版训练节点。
        """
        try:
            size = path.stat().st_size
        except OSError:
            raise RemoteError("数据集上传失败")
        if size <= 0:
            raise RemoteError("数据集为空")
        try:
            with zipfile.ZipFile(path) as zf:
                infos = zf.infolist()
                if len(infos) > REMOTE_MAX_DATASET_ENTRIES:
                    raise RemoteError("数据集文件数量过多")
                total = 0
                has_yaml = False
                names = set()
                for info in infos:
                    name = info.filename
                    if not name or "\\" in name or "\x00" in name:
                        raise RemoteError("数据集压缩包包含非法路径")
                    pure = PurePosixPath(name)
                    if pure.is_absolute() or ".." in pure.parts or (pure.parts and pure.parts[0].endswith(":")):
                        raise RemoteError("数据集压缩包包含非法路径")
                    # 允许 YoloTrain 标注站直接导出的标注包（images/ + labels/ +
                    # classes.json/classes.txt/README.txt）。没有 data.yaml 时由训练
                    # 节点在解压后自动切分训练集/验证集并生成 data.yaml。
                    if pure.parts and pure.parts[0] not in {"data.yaml", "images", "labels", "classes.json", "classes.txt", "README.txt"}:
                        raise RemoteError("数据集压缩包包含不允许的条目：" + name[:80])
                    if name == "data.yaml" and not info.is_dir():
                        has_yaml = True
                    total += max(0, int(info.file_size))
                    if total > REMOTE_MAX_DATASET_UNCOMPRESSED:
                        raise RemoteError("数据集解压后体积超过限制")
                    names.add(name)
                if not any(n.startswith("images/") for n in names) or not any(n.startswith("labels/") for n in names):
                    raise RemoteError("数据集缺少 images/ 或 labels/ 目录")
                # 校验压缩包可读（避免损坏包进入队列）
                bad = zf.testzip()
                if bad is not None:
                    raise RemoteError("数据集压缩包损坏：" + str(bad)[:80])
            _normalize_annotation_zip(path, val_ratio=val_ratio)
        except RemoteError:
            raise
        except zipfile.BadZipFile:
            raise RemoteError("数据集不是有效的 ZIP 文件")
        except OSError:
            raise RemoteError("数据集校验失败")
        return len(infos), path.stat().st_size

    @app.post("/api/remote/station/jobs")
    def api_remote_station_jobs():
        station = auth_station()
        if station is None:
            return unauthorized()
        con = get_db()
        raw_params = request.form.get("params")
        if raw_params:
            try:
                raw_params = json.loads(raw_params)
            except Exception:
                return jsonify({"error": "params 需为 JSON"}), 400
        else:
            raw_params = {k: request.form.get(k) for k in ("epochs", "imgsz", "batch", "val_ratio", "device", "model", "auto_best") if request.form.get(k) not in (None, "")}
        try:
            params = validate_job_params(raw_params)
        except RemoteError as exc:
            return jsonify({"error": exc.message}), exc.status
        preferred_worker = _clean_text(request.form.get("worker_id"), 32)
        if preferred_worker:
            w = con.execute(
                "SELECT id, capabilities FROM remote_workers WHERE id=? AND enabled=1 AND revoked_at IS NULL", (preferred_worker,)
            ).fetchone()
            if w is None:
                return jsonify({"error": "指定的训练节点不存在或已停用"}), 400
            if params.get("auto_best") and not _worker_supports_auto_best(w):
                return jsonify({"error": "所选训练节点不支持一键训练到最佳，请先升级并重启训练端"}), 400
        upload = request.files.get("dataset")
        if upload is None or not (upload.filename or "").strip():
            return jsonify({"error": "请随任务上传标注数据集 zip"}), 400
        job_id = "rt_" + secrets.token_hex(8)
        final_path = dataset_path(job_id)
        part_path = final_path.with_suffix(".zip.part")
        digest = hashlib.sha256()
        try:
            with open(part_path, "wb") as fh:
                while True:
                    chunk = upload.stream.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    fh.write(chunk)
            entries, size = validate_dataset_zip(part_path, val_ratio=params["val_ratio"])
            digest_hex = _file_sha256(part_path)
            part_path.replace(final_path)
        except RemoteError as exc:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass
            return jsonify({"error": exc.message}), exc.status
        except OSError:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass
            return jsonify({"error": "数据集保存失败"}), 500
        now = utc_now()
        dataset_name = _clean_text(upload.filename, 128, job_id + ".zip")
        try:
            with immediate(con):
                touch_station(con, station["id"])
                con.execute(
                    "INSERT INTO remote_jobs(id,station_id,worker_id,status,params,dataset_name,dataset_size,dataset_sha256,"
                    "progress,epoch,epochs,message,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,0,0,?,?,?,?)",
                    (job_id, station["id"], preferred_worker or None, "queued", json.dumps(params, ensure_ascii=False),
                     dataset_name, size, digest_hex, params["epochs"], "等待训练节点领取", now, now),
                )
                log_event(con, job_id, "created", "标注站已提交任务并上传数据集", {"entries": entries, "size": size})
        except Exception:
            final_path.unlink(missing_ok=True)
            raise
        notify_workers()
        job = con.execute(
            "SELECT j.*, w.name AS worker_name, w.last_seen_at AS worker_last_seen, s.name AS station_name "
            "FROM remote_jobs j LEFT JOIN remote_workers w ON w.id=j.worker_id "
            "LEFT JOIN remote_stations s ON s.id=j.station_id WHERE j.id=?", (job_id,)
        ).fetchone()
        return jsonify({"ok": True, "job": public_job(job)}), 201

    def station_job_row(con, job_id: str, station_id: str):
        return con.execute(
            "SELECT j.*, w.name AS worker_name, w.last_seen_at AS worker_last_seen, s.name AS station_name "
            "FROM remote_jobs j LEFT JOIN remote_workers w ON w.id=j.worker_id "
            "LEFT JOIN remote_stations s ON s.id=j.station_id WHERE j.id=? AND j.station_id=?",
            (job_id, station_id),
        ).fetchone()

    def job_events(con, job_id: str, limit: int = 100):
        rows = con.execute(
            "SELECT id, ts, kind, message, data FROM remote_job_events WHERE job_id=? ORDER BY id DESC LIMIT ?",
            (job_id, limit),
        ).fetchall()
        out = []
        for row in reversed(rows):
            try:
                data = json.loads(row["data"]) if row["data"] else None
            except Exception:
                data = None
            out.append({"id": row["id"], "ts": row["ts"], "kind": row["kind"], "message": row["message"], "data": data})
        return out

    @app.get("/api/remote/station/jobs/<job_id>")
    def api_remote_station_job_detail(job_id: str):
        station = auth_station()
        if station is None:
            return unauthorized()
        if not JOB_ID_RE.match(job_id or ""):
            return jsonify({"error": "任务不存在"}), 404
        con = get_db()
        with immediate(con):
            touch_station(con, station["id"])
        row = station_job_row(con, job_id, station["id"])
        if row is None:
            return jsonify({"error": "任务不存在"}), 404
        return jsonify({"ok": True, "job": public_job(row), "events": job_events(con, job_id)})

    def cancel_job(con, job_id: str, actor: str) -> tuple[bool, str]:
        """取消任务。排队中直接取消；已派发/运行中标记取消请求，由节点下次心跳/进度回传获知。"""
        now = utc_now()
        remove = False
        with immediate(con):
            job = con.execute("SELECT * FROM remote_jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                return False, "任务不存在"
            if job["status"] in REMOTE_TERMINAL_STATUSES:
                return False, "任务已结束，不能取消"
            if job["status"] == "queued":
                con.execute(
                    "UPDATE remote_jobs SET status='cancelled', cancel_requested=1, updated_at=?, finished_at=?, message=? WHERE id=?",
                    (now, now, "已在排队阶段取消", job_id),
                )
                log_event(con, job_id, "cancelled", f"{actor} 取消了排队中的任务")
                remove = True
            else:
                con.execute(
                    "UPDATE remote_jobs SET cancel_requested=1, updated_at=?, message=? WHERE id=?",
                    (now, "收到取消请求，等待训练节点停止", job_id),
                )
                log_event(con, job_id, "cancel_requested", f"{actor} 请求取消任务")
        if remove:
            remove_dataset(job_id)
        notify_workers()
        return True, ""

    @app.post("/api/remote/station/jobs/<job_id>/cancel")
    def api_remote_station_job_cancel(job_id: str):
        station = auth_station()
        if station is None:
            return unauthorized()
        if not JOB_ID_RE.match(job_id or ""):
            return jsonify({"error": "任务不存在"}), 404
        con = get_db()
        exists = station_job_row(con, job_id, station["id"])
        if exists is None:
            return jsonify({"error": "任务不存在"}), 404
        with immediate(con):
            touch_station(con, station["id"])
        ok, error = cancel_job(con, job_id, f"标注站 {station['name']}")
        if not ok:
            return jsonify({"error": error}), 409
        row = station_job_row(con, job_id, station["id"])
        return jsonify({"ok": True, "job": public_job(row)})

    # ============================================================ 管理端 API
    @app.get("/api/admin/remote/overview")
    @admin_required
    def api_admin_remote_overview():
        con = get_db()
        now_dt = utc_now_dt()
        workers = con.execute("SELECT * FROM remote_workers ORDER BY created_at DESC").fetchall()
        stations = con.execute(
            "SELECT * FROM remote_stations WHERE id<>? ORDER BY created_at DESC", (ADMIN_STATION_ID,)
        ).fetchall()
        pairings = con.execute("SELECT * FROM remote_pairings ORDER BY id DESC LIMIT 40").fetchall()
        rows = con.execute(
            "SELECT j.*, w.name AS worker_name, w.last_seen_at AS worker_last_seen, s.name AS station_name "
            "FROM remote_jobs j LEFT JOIN remote_workers w ON w.id=j.worker_id "
            "LEFT JOIN remote_stations s ON s.id=j.station_id ORDER BY j.created_at DESC LIMIT 100"
        ).fetchall()
        jobs = []
        for row in rows:
            last_seen = parse_utc(row["worker_last_seen"])
            online = last_seen is not None and (now_dt - last_seen).total_seconds() <= REMOTE_WORKER_OFFLINE_SECONDS
            jobs.append(public_job(row, worker_online=online))
        worker_list = [public_worker(w, now_dt) for w in workers]
        station_list = [public_station(s, now_dt) for s in stations]
        counts = {}
        for row in con.execute("SELECT status, COUNT(*) AS n FROM remote_jobs GROUP BY status").fetchall():
            counts[row["status"]] = row["n"]
        return jsonify({
            "ok": True,
            "server_time": utc_now(),
            "workers": worker_list,
            "stations": station_list,
            "pairings": [public_pairing(p) for p in pairings],
            "jobs": jobs,
            "stats": {
                "workers_total": len(worker_list),
                "workers_online": sum(1 for w in worker_list if w["online"]),
                "stations_total": len(station_list),
                "stations_online": sum(1 for s in station_list if s["online"]),
                "jobs_queued": counts.get("queued", 0),
                "jobs_running": counts.get("running", 0) + counts.get("dispatched", 0),
                "jobs_done": counts.get("done", 0),
                "jobs_error": counts.get("error", 0) + counts.get("lost", 0),
                "jobs_cancelled": counts.get("cancelled", 0),
            },
        })

    @app.post("/api/admin/remote/jobs")
    @admin_required
    def api_admin_remote_job_create():
        """管理员直接下发远程训练任务：上传数据集 ZIP，或让 YoloTrain 训练端使用本机已标注数据。"""
        con = get_db()
        raw_params = request.form.get("params")
        if raw_params:
            try:
                raw_params = json.loads(raw_params)
            except Exception:
                return jsonify({"error": "params 需为 JSON"}), 400
        else:
            raw_params = {
                k: request.form.get(k)
                for k in ("epochs", "imgsz", "batch", "val_ratio", "device", "model", "dataset_source", "auto_best")
                if request.form.get(k) not in (None, "")
            }
        try:
            params = validate_job_params(raw_params)
        except RemoteError as exc:
            return jsonify({"error": exc.message}), exc.status
        preferred_worker = _clean_text(request.form.get("worker_id"), 32)
        worker_row = None
        if preferred_worker:
            worker_row = con.execute(
                "SELECT id, capabilities FROM remote_workers WHERE id=? AND enabled=1 AND revoked_at IS NULL", (preferred_worker,)
            ).fetchone()
            if worker_row is None:
                return jsonify({"error": "指定的训练节点不存在或已停用"}), 400
            if params.get("auto_best") and not _worker_supports_auto_best(worker_row):
                return jsonify({"error": "所选训练节点不支持一键训练到最佳，请先升级并重启训练端"}), 400
        dataset_source = params["dataset_source"]
        if dataset_source == "local" and not preferred_worker:
            return jsonify({"error": "使用训练端本地数据集时必须指定训练节点"}), 400
        if dataset_source == "local":
            try:
                caps = json.loads(worker_row["capabilities"] or "{}")
            except Exception:
                caps = {}
            if not (isinstance(caps, dict) and caps.get("local_dataset") is True):
                return jsonify({
                    "error": "所选训练节点不支持读取本机标注数据集，请选择 YoloTrain 训练端节点，或改用上传数据集模式"
                }), 400
        job_id = "rt_" + secrets.token_hex(8)
        final_path = dataset_path(job_id)
        dataset_name = "训练端本地标注数据集"
        size = 0
        digest_hex = ""
        entries = 0
        remove_on_fail = []
        if dataset_source == "upload":
            upload = request.files.get("dataset")
            if upload is None or not (upload.filename or "").strip():
                return jsonify({"error": "请上传标注数据集 zip，或选择使用训练端本地数据集"}), 400
            part_path = final_path.with_suffix(".zip.part")
            digest = hashlib.sha256()
            try:
                with open(part_path, "wb") as fh:
                    while True:
                        chunk = upload.stream.read(1024 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk)
                        fh.write(chunk)
                entries, size = validate_dataset_zip(part_path, val_ratio=params["val_ratio"])
                digest_hex = _file_sha256(part_path)
                part_path.replace(final_path)
                dataset_name = _clean_text(upload.filename, 128, job_id + ".zip")
                remove_on_fail.append(final_path)
            except RemoteError as exc:
                try:
                    part_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return jsonify({"error": exc.message}), exc.status
            except OSError:
                try:
                    part_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return jsonify({"error": "数据集保存失败"}), 500
        now = utc_now()
        if params.get("auto_best"):
            message = "等待支持自动寻优的训练节点领取"
        else:
            message = "等待训练节点领取本机数据集任务" if dataset_source == "local" else "等待训练节点领取"
        try:
            with immediate(con):
                con.execute(
                    "INSERT OR IGNORE INTO remote_stations(id,name,hostname,version,token_hash,enabled,created_at,last_seen_at) "
                    "VALUES(?,?,?,?,?,0,?,?)",
                    (ADMIN_STATION_ID, "Collaboration 管理端", "", "", sha256_hex(secrets.token_urlsafe(32)), now, now),
                )
                con.execute(
                    "INSERT INTO remote_jobs(id,station_id,worker_id,status,params,dataset_name,dataset_size,dataset_sha256,"
                    "progress,epoch,epochs,message,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,0,0,?,?,?,?)",
                    (job_id, ADMIN_STATION_ID, preferred_worker or None, "queued",
                     json.dumps(params, ensure_ascii=False), dataset_name, size, digest_hex,
                     params["epochs"], message, now, now),
                )
                log_event(
                    con, job_id, "created",
                    "管理端已下发任务" + ("（使用训练端本地数据集）" if dataset_source == "local" else "并上传数据集"),
                    {"entries": entries, "size": size, "dataset_source": dataset_source,
                     "admin": g.user["username"]},
                )
        except Exception:
            for path in remove_on_fail:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        notify_workers()
        job = con.execute(
            "SELECT j.*, w.name AS worker_name, w.last_seen_at AS worker_last_seen, s.name AS station_name "
            "FROM remote_jobs j LEFT JOIN remote_workers w ON w.id=j.worker_id "
            "LEFT JOIN remote_stations s ON s.id=j.station_id WHERE j.id=?", (job_id,)
        ).fetchone()
        return jsonify({"ok": True, "job": public_job(job)}), 201

    @app.post("/api/admin/remote/pairings")
    @admin_required
    def api_admin_remote_pairing_create():
        body = request.get_json(silent=True) or {}
        purpose = str(body.get("purpose") or "worker")
        if purpose not in ("worker", "station"):
            return jsonify({"error": "purpose 只能是 worker 或 station"}), 400
        label = _clean_text(body.get("label"), 64)
        try:
            ttl_minutes = int(body.get("ttl_minutes", REMOTE_PAIR_TTL_DEFAULT_MINUTES))
        except Exception:
            return jsonify({"error": "ttl_minutes 需为整数"}), 400
        ttl_minutes = max(1, min(REMOTE_PAIR_TTL_MAX_MINUTES, ttl_minutes))
        con = get_db()
        now = utc_now()
        expires_at = utc_after(minutes=ttl_minutes)
        code = ""
        for _ in range(5):
            candidate = generate_pair_code()
            try:
                with immediate(con):
                    con.execute(
                        "INSERT INTO remote_pairings(code_hash,purpose,label,created_at,expires_at) VALUES(?,?,?,?,?)",
                        (sha256_hex(candidate), purpose, label, now, expires_at),
                    )
                code = candidate
                break
            except sqlite3.IntegrityError:
                continue
        if not code:
            return jsonify({"error": "生成配对码失败，请重试"}), 500
        row = con.execute("SELECT * FROM remote_pairings WHERE code_hash=?", (sha256_hex(code),)).fetchone()
        return jsonify({
            "ok": True,
            "code": format_pair_code(code),
            "pairing": public_pairing(row),
            "notice": "配对码只显示这一次，请立即复制并在有效期内使用。",
        }), 201

    @app.post("/api/admin/remote/pairings/<int:pairing_id>/revoke")
    @admin_required
    def api_admin_remote_pairing_revoke(pairing_id: int):
        con = get_db()
        with immediate(con):
            row = con.execute("SELECT * FROM remote_pairings WHERE id=?", (pairing_id,)).fetchone()
            if row is None:
                return jsonify({"error": "配对码不存在"}), 404
            if row["used_at"]:
                return jsonify({"error": "配对码已被使用，请吊销对应设备"}), 409
            con.execute("UPDATE remote_pairings SET revoked_at=COALESCE(revoked_at, ?) WHERE id=?", (utc_now(), pairing_id))
        return jsonify({"ok": True})

    @app.delete("/api/admin/remote/pairings/<int:pairing_id>")
    @admin_required
    def api_admin_remote_pairing_delete(pairing_id: int):
        """手动删除一条已失效（已使用/已过期/已吊销）的配对码记录。"""
        con = get_db()
        now = utc_now()
        with immediate(con):
            row = con.execute("SELECT * FROM remote_pairings WHERE id=?", (pairing_id,)).fetchone()
            if row is None:
                return jsonify({"error": "配对码不存在"}), 404
            if public_pairing(row)["status"] == "active":
                return jsonify({"error": "配对码仍可使用，请先作废再删除"}), 409
            con.execute("DELETE FROM remote_pairings WHERE id=?", (pairing_id,))
        return jsonify({"ok": True})

    @app.get("/api/admin/remote/jobs/<job_id>")
    @admin_required
    def api_admin_remote_job_detail(job_id: str):
        if not JOB_ID_RE.match(job_id or ""):
            return jsonify({"error": "任务不存在"}), 404
        con = get_db()
        row = con.execute(
            "SELECT j.*, w.name AS worker_name, w.last_seen_at AS worker_last_seen, s.name AS station_name "
            "FROM remote_jobs j LEFT JOIN remote_workers w ON w.id=j.worker_id "
            "LEFT JOIN remote_stations s ON s.id=j.station_id WHERE j.id=?", (job_id,)
        ).fetchone()
        if row is None:
            return jsonify({"error": "任务不存在"}), 404
        return jsonify({"ok": True, "job": public_job(row), "events": job_events(con, job_id, 200)})

    @app.post("/api/admin/remote/jobs/<job_id>/cancel")
    @admin_required
    def api_admin_remote_job_cancel(job_id: str):
        if not JOB_ID_RE.match(job_id or ""):
            return jsonify({"error": "任务不存在"}), 404
        con = get_db()
        ok, error = cancel_job(con, job_id, f"管理员 {g.user['username']}")
        if not ok:
            return jsonify({"error": error}), 409
        return jsonify({"ok": True})

    @app.post("/api/admin/remote/workers/<worker_id>/revoke")
    @admin_required
    def api_admin_remote_worker_revoke(worker_id: str):
        con = get_db()
        now = utc_now()
        notify = False
        with immediate(con):
            row = con.execute("SELECT * FROM remote_workers WHERE id=?", (worker_id,)).fetchone()
            if row is None:
                return jsonify({"error": "训练节点不存在"}), 404
            con.execute(
                "UPDATE remote_workers SET enabled=0, revoked_at=COALESCE(revoked_at, ?) WHERE id=?", (now, worker_id)
            )
            # 已派发但未开始的任务退回队列，交给其他节点
            dispatched = con.execute(
                "SELECT id FROM remote_jobs WHERE worker_id=? AND status='dispatched'", (worker_id,)
            ).fetchall()
            for job in dispatched:
                con.execute(
                    "UPDATE remote_jobs SET worker_id=NULL, status='queued', updated_at=?, message=? WHERE id=?",
                    (now, "原训练节点已被吊销，等待其他节点领取", job["id"]),
                )
                log_event(con, job["id"], "requeued", f"节点 {row['name']} 被吊销，任务退回队列")
            running = con.execute(
                "SELECT id FROM remote_jobs WHERE worker_id=? AND status='running'", (worker_id,)
            ).fetchall()
            for job in running:
                con.execute(
                    "UPDATE remote_jobs SET status='error', updated_at=?, finished_at=?, error=?, message=? WHERE id=?",
                    (now, now, "训练节点已被管理员吊销", "训练节点已被管理员吊销", job["id"]),
                )
                log_event(con, job["id"], "error", "训练节点已被管理员吊销")
                remove_dataset(job["id"])
            notify = bool(dispatched or running)
        if notify:
            notify_workers()
        return jsonify({"ok": True})

    @app.delete("/api/admin/remote/workers/<worker_id>")
    @admin_required
    def api_admin_remote_worker_delete(worker_id: str):
        """手动删除已吊销的训练节点记录；历史任务保留但解除节点关联。"""
        con = get_db()
        with immediate(con):
            row = con.execute("SELECT * FROM remote_workers WHERE id=?", (worker_id,)).fetchone()
            if row is None:
                return jsonify({"error": "训练节点不存在"}), 404
            if row["enabled"] or not row["revoked_at"]:
                return jsonify({"error": "请先吊销训练节点再删除"}), 409
            active = con.execute(
                "SELECT COUNT(*) FROM remote_jobs WHERE worker_id=? AND status IN ('queued','dispatched','running')",
                (worker_id,),
            ).fetchone()[0]
            if active:
                return jsonify({"error": "该训练节点仍有进行中的任务，请先取消或等待任务结束"}), 409
            cur = con.execute("UPDATE remote_jobs SET worker_id=NULL WHERE worker_id=?", (worker_id,))
            detached_jobs = cur.rowcount
            con.execute("DELETE FROM remote_workers WHERE id=?", (worker_id,))
        return jsonify({"ok": True, "detached_jobs": detached_jobs})

    @app.post("/api/admin/remote/stations/<station_id>/revoke")
    @admin_required
    def api_admin_remote_station_revoke(station_id: str):
        con = get_db()
        now = utc_now()
        with immediate(con):
            row = con.execute("SELECT * FROM remote_stations WHERE id=?", (station_id,)).fetchone()
            if row is None:
                return jsonify({"error": "标注站不存在"}), 404
            con.execute(
                "UPDATE remote_stations SET enabled=0, revoked_at=COALESCE(revoked_at, ?) WHERE id=?",
                (now, station_id),
            )
            queued = con.execute(
                "SELECT id FROM remote_jobs WHERE station_id=? AND status='queued'", (station_id,)
            ).fetchall()
            for job in queued:
                con.execute(
                    "UPDATE remote_jobs SET status='cancelled', cancel_requested=1, updated_at=?, finished_at=?, message=? WHERE id=?",
                    (now, now, "标注站已被管理员吊销，排队任务取消", job["id"]),
                )
                log_event(con, job["id"], "cancelled", "标注站已被管理员吊销，排队任务取消")
                remove_dataset(job["id"])
        return jsonify({"ok": True})

    @app.delete("/api/admin/remote/stations/<station_id>")
    @admin_required
    def api_admin_remote_station_delete(station_id: str):
        """手动删除已吊销的标注站；其名下任务与事件随外键级联删除，数据集文件同步清理。"""
        con = get_db()
        with immediate(con):
            row = con.execute("SELECT * FROM remote_stations WHERE id=?", (station_id,)).fetchone()
            if row is None:
                return jsonify({"error": "标注站不存在"}), 404
            if row["enabled"] or not row["revoked_at"]:
                return jsonify({"error": "请先吊销标注站再删除"}), 409
            active = con.execute(
                "SELECT COUNT(*) FROM remote_jobs WHERE station_id=? AND status IN ('queued','dispatched','running')",
                (station_id,),
            ).fetchone()[0]
            if active:
                return jsonify({"error": "该标注站仍有进行中的任务，请先取消或等待任务结束"}), 409
            job_rows = con.execute("SELECT id FROM remote_jobs WHERE station_id=?", (station_id,)).fetchall()
            deleted_jobs = len(job_rows)
            con.execute("DELETE FROM remote_stations WHERE id=?", (station_id,))
        for job in job_rows:
            remove_dataset(job["id"])
        return jsonify({"ok": True, "deleted_jobs": deleted_jobs})
