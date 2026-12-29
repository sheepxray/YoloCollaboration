#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""YOLO 多人协作标注站：账号、共享资源池、个人未标注池、已标定池。"""
from __future__ import annotations

import hmac
import hashlib
import io
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path, PurePosixPath

from flask import (
    Flask,
    current_app,
    g,
    jsonify,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
)
from PIL import Image
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.security import check_password_hash, generate_password_hash

from release_pipeline import ReleaseManager, public_release_config, read_json
from model_release_manager import ModelReleaseManager
from remote_training import (
    REMOTE_MACHINE_ENDPOINTS,
    REMOTE_SCHEMA,
    register_remote_routes,
)

BASE_DIR = Path(__file__).resolve().parent
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
MAX_BOXES_PER_IMAGE = 2000
MAX_CLAIM_PER_REQUEST = 500
USERNAME_RE = re.compile(r"^[A-Za-z0-9_\-. \u4e00-\u9fff]{2,24}$")
UPLOAD_LOCK = threading.Lock()
# Heartbeat monitoring: each enabled probe is expected to report every 30 seconds.
# Three missed reports (90 s) mark it offline. Samples are retained for 90 days.
MONITOR_INTERVAL_SECONDS = 30
MONITOR_OFFLINE_AFTER_SECONDS = 90
MONITOR_RETENTION_SECONDS = 90 * 24 * 60 * 60
MONITOR_RANGES = {
    "1h": (60 * 60, 60),
    "6h": (6 * 60 * 60, 300),
    "24h": (24 * 60 * 60, 900),
    "7d": (7 * 24 * 60 * 60, 3600),
    "30d": (30 * 24 * 60 * 60, 6 * 3600),
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect_db(path: str | Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path), timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=15000")
    return con


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect_db(current_app.config["DB_PATH"])
    return g.db


@contextmanager
def immediate(con: sqlite3.Connection):
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        con.execute("ROLLBACK")
        raise
    else:
        con.execute("COMMIT")


def permanently_delete_images(con, uploads: Path, where_sql: str, params=(), label="图片") -> tuple[int, int]:
    """Delete matching rows and their images atomically; caller holds UPLOAD_LOCK.

    where_sql is always an internal constant. Missing files do not block deleting stale rows.
    Cleanup failures after commit leave only hidden, unexported orphan files and are reported.
    """
    staged: list[tuple[Path, Path]] = []
    try:
        with immediate(con):
            rows = con.execute(f"SELECT id,name FROM images WHERE {where_sql} ORDER BY id", params).fetchall()
            # Validate every path and storage entry before moving or deleting anything.
            for row in rows:
                path = uploads / row["name"]
                if path.parent.resolve() != uploads.resolve():
                    raise OSError(f"{label}路径无效")
                if path.exists() and not path.is_file():
                    raise OSError(f"{label}存储条目不是普通文件")
            for row in rows:
                path = uploads / row["name"]
                if path.exists():
                    hidden = uploads / (".trash-purge-" + secrets.token_hex(12))
                    os.replace(path, hidden)
                    staged.append((path, hidden))
            cur = con.execute(f"DELETE FROM images WHERE {where_sql}", params)
            if cur.rowcount != len(rows):
                raise RuntimeError(f"{label}清理数量不一致")
    except Exception:
        # The transaction rolled back. Put every temporary move back before reporting failure.
        for original, hidden in reversed(staged):
            try:
                if not original.exists():
                    os.replace(hidden, original)
            except OSError:
                current_app.logger.exception("Unable to restore staged image %s", original.name)
        raise
    cleanup_failed = 0
    for original, hidden in staged:
        try:
            hidden.unlink()
        except OSError:
            cleanup_failed += 1
            current_app.logger.exception("Unable to unlink deleted image %s", original.name)
            try:
                hidden.unlink(missing_ok=True)
            except OSError:
                pass
    return len(rows), cleanup_failed


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'annotator' CHECK(role IN ('admin','annotator')),
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pool' CHECK(status IN ('pool','unlabeled','labeled','trashed')),
    owner_id INTEGER REFERENCES users(id),
    boxes_json TEXT NOT NULL DEFAULT '[]',
    claimed_at TEXT,
    labeled_at TEXT,
    uploaded_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 0,
    trashed_at TEXT,
    trashed_by INTEGER REFERENCES users(id),
    trashed_owner_id INTEGER REFERENCES users(id),
    previous_status TEXT CHECK(previous_status IS NULL OR previous_status IN ('unlabeled','labeled')),
    CHECK ((status = 'pool' AND owner_id IS NULL AND trashed_at IS NULL AND trashed_by IS NULL AND trashed_owner_id IS NULL AND previous_status IS NULL)
        OR (status IN ('unlabeled','labeled') AND owner_id IS NOT NULL AND trashed_at IS NULL AND trashed_by IS NULL AND trashed_owner_id IS NULL AND previous_status IS NULL)
        OR (status = 'trashed' AND owner_id IS NULL AND trashed_at IS NOT NULL AND trashed_by IS NOT NULL AND trashed_owner_id IS NOT NULL AND previous_status IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_images_owner_status ON images(owner_id, status);
CREATE INDEX IF NOT EXISTS idx_images_status ON images(status);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS monitor_probes (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    location TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    token_hash TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1))
);
CREATE TABLE IF NOT EXISTS monitor_heartbeats (
    probe_id TEXT NOT NULL REFERENCES monitor_probes(id) ON DELETE CASCADE,
    ts INTEGER NOT NULL,
    PRIMARY KEY (probe_id, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_monitor_heartbeats_ts ON monitor_heartbeats(ts);
"""


def setting_get(con: sqlite3.Connection, key: str, default=None):
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row is None:
        return default
    return row["value"]


def setting_set(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def get_classes(con: sqlite3.Connection) -> list[str]:
    try:
        value = json.loads(setting_get(con, "classes", "[]"))
        if isinstance(value, list) and value:
            return [str(x) for x in value]
    except Exception:
        pass
    return ["red_piece", "white_piece"]


def parse_legacy_boxes(label_file: Path) -> list[dict]:
    boxes: list[dict] = []
    if not label_file.exists():
        return boxes
    try:
        for line in label_file.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) < 5:
                continue
            cls = int(float(parts[0]))
            cx, cy, w, h = (float(x) for x in parts[1:5])
            if cls < 0 or w <= 0 or h <= 0:
                continue
            boxes.append({"cls": cls, "cx": cx, "cy": cy, "w": w, "h": h})
    except Exception:
        return []
    return boxes


def init_storage(app: Flask, admin_password: str | None = None) -> None:
    data = Path(app.config["DATA_DIR"])
    uploads = Path(app.config["UPLOADS_DIR"])
    labels = Path(app.config["LABELS_DIR"])
    for folder in (data, uploads, labels):
        folder.mkdir(parents=True, exist_ok=True)
    con = connect_db(app.config["DB_PATH"])
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        image_schema = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='images'").fetchone()
        image_columns = {r["name"] for r in con.execute("PRAGMA table_info(images)")}
        old_columns = {"id", "name", "width", "height", "status", "owner_id", "boxes_json", "claimed_at",
                       "labeled_at", "uploaded_by", "created_at", "updated_at", "version"}
        new_columns = old_columns | {"trashed_at", "trashed_by", "trashed_owner_id", "previous_status"}
        old_layout = image_schema and "'trashed'" not in image_schema["sql"] and image_columns == old_columns
        extended_layout = image_schema and "CHECK(status IN ('pool','unlabeled','labeled','trashed'))" not in image_schema["sql"] and image_columns == new_columns
        if old_layout or extended_layout:
            # Extend the SQLite CHECK constraint without changing photos or annotations.
            # Fail closed on an unexpected schema instead of rebuilding user data.
            migration_note = "images schema detected; migrating transactionally"
            definition = re.search(r"CREATE TABLE IF NOT EXISTS images\b.*?;\s*CREATE INDEX", SCHEMA, re.S)
            if definition is None:
                raise RuntimeError("找不到图片表的迁移定义")
            create_sql = definition.group(0).rsplit(";", 1)[0]
            columns = ", ".join(sorted(image_columns))
            with immediate(con):
                print(migration_note, flush=True)
                if extended_layout and con.execute("PRAGMA foreign_key_check").fetchall():
                    raise RuntimeError("图片表外键校验失败，已停止迁移")
                if con.execute("SELECT COUNT(*) FROM images WHERE status NOT IN ('pool','unlabeled','labeled')").fetchone()[0]:
                    raise RuntimeError("存在未知图片状态，已停止迁移")
                con.execute(create_sql.replace("IF NOT EXISTS images", "images_trash_migration", 1))
                con.execute(f"INSERT INTO images_trash_migration({columns}) SELECT {columns} FROM images")
                if con.execute("SELECT COUNT(*) FROM images_trash_migration").fetchone()[0] != con.execute("SELECT COUNT(*) FROM images").fetchone()[0]:
                    raise RuntimeError("图片表迁移行数不一致")
                con.execute("DROP TABLE images")
                con.execute("ALTER TABLE images_trash_migration RENAME TO images")
                for row in con.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='images_trash_migration' AND sql IS NOT NULL"):
                    con.execute(f'CREATE INDEX IF NOT EXISTS {row["name"]} ON images(owner_id, status)' if row["name"] == "idx_images_owner_status" else f'CREATE INDEX IF NOT EXISTS {row["name"]} ON images(status)')
        con.executescript(SCHEMA)
        con.executescript(REMOTE_SCHEMA)
        # 旧库增量迁移：训练节点随心跳上报的最新资源快照（JSON）
        worker_columns = {r["name"] for r in con.execute("PRAGMA table_info(remote_workers)")}
        if "resources" not in worker_columns:
            con.execute("ALTER TABLE remote_workers ADD COLUMN resources TEXT NOT NULL DEFAULT ''")

        if setting_get(con, "classes") is None:
            classes = ["red_piece", "white_piece"]
            try:
                old_cfg = json.loads((data / "config.json").read_text(encoding="utf-8"))
                if isinstance(old_cfg.get("classes"), list) and old_cfg["classes"]:
                    classes = [str(x) for x in old_cfg["classes"]]
            except Exception:
                pass
            setting_set(con, "classes", json.dumps(classes, ensure_ascii=False))

        admin = con.execute("SELECT * FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
        if admin is None:
            supplied = admin_password or os.environ.get("YOLO_ADMIN_PASSWORD", "").strip()
            generated = not bool(supplied)
            pw = supplied or ("Yolo-" + secrets.token_urlsafe(12))
            try:
                with immediate(con):
                    cur = con.execute(
                        "INSERT INTO users(username,password_hash,role,is_active,created_at) "
                        "VALUES(?,?,?,?,?)",
                        ("admin", generate_password_hash(pw), "admin", 1, utc_now()),
                    )
                    admin_id = cur.lastrowid
            except sqlite3.IntegrityError:
                admin = con.execute("SELECT * FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
                admin_id = admin["id"] if admin else None
            else:
                if generated:
                    pw_file = data / "ADMIN_INITIAL_PASSWORD.txt"
                    pw_file.write_text(
                        "username: admin\npassword: " + pw + "\n", encoding="utf-8"
                    )
                    try:
                        os.chmod(pw_file, 0o600)
                    except OSError:
                        pass
                    app.logger.warning("Created initial admin. Password saved to %s", pw_file)
        else:
            admin_id = admin["id"]

        if admin_id is not None and setting_get(con, "legacy_migrated") is None:
            old_meta = {}
            try:
                old_meta = json.loads((data / "meta.json").read_text(encoding="utf-8"))
            except Exception:
                pass
            now = utc_now()
            with immediate(con):
                for path in sorted(uploads.iterdir(), key=lambda p: p.name):
                    if not path.is_file() or path.suffix.lower() not in ALLOWED_EXTENSIONS:
                        continue
                    existing = con.execute("SELECT id FROM images WHERE name=?", (path.name,)).fetchone()
                    if existing:
                        continue
                    boxes = parse_legacy_boxes(labels / (path.stem + ".txt"))
                    status = "labeled" if boxes else "pool"
                    owner_id = admin_id if boxes else None
                    dims = old_meta.get(path.name) if isinstance(old_meta, dict) else None
                    width, height = 0, 0
                    if isinstance(dims, dict):
                        width, height = int(dims.get("w") or 0), int(dims.get("h") or 0)
                    if not width or not height:
                        try:
                            with Image.open(path) as im:
                                width, height = im.size
                        except Exception:
                            pass
                    con.execute(
                        "INSERT INTO images(name,width,height,status,owner_id,boxes_json,labeled_at,"
                        "uploaded_by,created_at,updated_at,version) VALUES(?,?,?,?,?,?,?,?,?,?,0)",
                        (
                            path.name,
                            width,
                            height,
                            status,
                            owner_id,
                            json.dumps(boxes, ensure_ascii=False),
                            now if boxes else None,
                            admin_id,
                            now,
                            now,
                        ),
                    )
                setting_set(con, "legacy_migrated", now)
    finally:
        con.close()


def create_app(
    data_dir: str | Path | None = None,
    admin_password: str | None = None,
    secret_key: str | None = None,
    release_config: dict | None = None,
) -> Flask:
    app = Flask(__name__, static_folder=str(BASE_DIR / "static"), template_folder=str(BASE_DIR / "templates"))
    data = Path(data_dir) if data_dir is not None else Path(os.environ.get("YOLO_DATA_DIR", str(BASE_DIR / "data")))
    data.mkdir(parents=True, exist_ok=True)
    max_upload_mb = max(1, int(os.environ.get("YOLO_MAX_UPLOAD_MB", "200")))
    public_upload_mb = max(1, min(int(os.environ.get("YOLO_PUBLIC_UPLOAD_MB", "100")), max_upload_mb))
    max_upload_files = max(1, min(10000, int(os.environ.get("YOLO_MAX_UPLOAD_FILES", "1000"))))
    app.config.update(
        DATA_DIR=str(data),
        UPLOADS_DIR=str(data / "uploads"),
        LABELS_DIR=str(data / "labels"),
        REMOTE_DIR=str(data / "remote"),
        DB_PATH=str(data / "yolo.db"),
        MAX_CONTENT_LENGTH=max_upload_mb * 1024 * 1024,
        # Werkzeug's default multipart-part cap is 1,000 and counts file parts.
        # Leave room for oversized offers to reach the bounded, clearer JSON error.
        MAX_FORM_PARTS=max_upload_files * 2 + 16,
        # Requests forwarded by Cloudflare pass through its request-size limit.
        # Keep the browser upload batches below that edge limit for public users.
        PUBLIC_UPLOAD_MB=public_upload_mb,
        MAX_UPLOAD_FILES=max_upload_files,
        SESSION_COOKIE_NAME="yolo_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("YOLO_COOKIE_SECURE", "0") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(days=14),
    )
    release = {
        "enabled": False,
        "repository": os.environ.get("YOLO_RELEASE_REPO", "sheepxray/YoloCollaboration"),
        "frp_host": os.environ.get("YOLO_RELEASE_HOST", "frp-shy.com"),
        "frp_port": int(os.environ.get("YOLO_RELEASE_PORT", "51376")),
        "frp_user": os.environ.get("YOLO_RELEASE_USER", "shwx52"),
        "remote_root": os.environ.get("YOLO_RELEASE_REMOTE_ROOT", "C:/ProgramData/YoloRelease"),
        "identity_file": os.environ.get("YOLO_RELEASE_IDENTITY", ""),
        "known_hosts_file": os.environ.get("YOLO_RELEASE_KNOWN_HOSTS", ""),
        "scp_path": os.environ.get("YOLO_RELEASE_SCP", r"C:\Windows\System32\OpenSSH\scp.exe"),
        "transfer_retries": 3,
        "remote_poll_seconds": 5,
        "remote_timeout_seconds": 6 * 3600,
        "github_direct_enabled": os.environ.get("YOLO_GITHUB_DIRECT", "0") == "1",
        "gh_path": os.environ.get("YOLO_GH_PATH", r"C:\ProgramData\YoloCollaboration\release-transport\gh.exe"),
        "github_token_file": os.environ.get("YOLO_GH_TOKEN_FILE", r"C:\ProgramData\YoloCollaboration\release-transport\github_token"),
        "github_timeout_seconds": int(os.environ.get("YOLO_GITHUB_TIMEOUT_SECONDS", "600")),
    }
    saved_release = read_json(Path(os.environ.get("YOLO_RELEASE_CONFIG", str(data / "release_config.json")))) or {}
    if isinstance(saved_release, dict):
        release.update({key: value for key, value in saved_release.items() if key in release})
    if release_config is not None:
        release.update(release_config)
    release.update(root=str(data / "releases"), uploads_dir=str(data / "uploads"), db_path=str(data / "yolo.db"))
    app.config["RELEASE_CONFIG"] = release
    model_release = dict(release)
    model_release.update({
        "enabled": (
            os.environ.get("YOLO_MODEL_RELEASE_ENABLED", "1") == "1"
            and bool(release.get("enabled"))
        ),
        "repository": os.environ.get("YOLO_MODEL_RELEASE_REPO", "sheepxray/YoloTrain"),
        "remote_root": os.environ.get("YOLO_MODEL_RELEASE_REMOTE_ROOT", "C:/ProgramData/YoloModelRelease"),
        "root": str(data / "models"),
        # 模型发布默认先经 FRP 送 Home 发布节点，失败再由服务端直传 GitHub 兜底。
        "github_direct_enabled": os.environ.get("YOLO_MODEL_GITHUB_DIRECT", "1") == "1",
    })
    app.config["MODEL_RELEASE_CONFIG"] = model_release
    key = secret_key or os.environ.get("YOLO_SECRET_KEY", "").strip()
    if not key:
        key_file = data / "secret.key"
        try:
            key = key_file.read_text(encoding="utf-8").strip()
        except OSError:
            key = ""
        if len(key) < 32:
            key = secrets.token_hex(32)
            key_file.write_text(key, encoding="utf-8")
            try:
                os.chmod(key_file, 0o600)
            except OSError:
                pass
    app.secret_key = key
    init_storage(app, admin_password)
    app.extensions["release_manager"] = ReleaseManager(release, UPLOAD_LOCK)
    app.extensions["model_release_manager"] = ModelReleaseManager(model_release, None)
    app.extensions["remote_condition"] = threading.Condition()
    app.extensions["remote_register_lock"] = threading.Lock()
    app.extensions["remote_register_failures"] = []
    # 远程训练路由注册时会把模型发布进度回调挂到 model_release_manager，需先初始化扩展。
    register_routes(app)
    return app


def public_user(row) -> dict:
    return {
        "id": row["id"],
        "username": row["username"],
        "role": row["role"],
        "created_at": row["created_at"],
    }


def box_count(row) -> int:
    try:
        value = json.loads(row["boxes_json"] or "[]")
        return len(value) if isinstance(value, list) else 0
    except Exception:
        return 0


def class_annotation_stats(con: sqlite3.Connection, classes: list[str]) -> list[dict]:
    """Count valid labeled photos (once per class) and valid boxes per class.

    Only active, non-trashed labeled photos contribute. Geometry and class checks
    match normalize_boxes so malformed legacy or stale-class records are ignored.
    """
    stats = [
        {"class_index": i, "class_name": name, "image_count": 0, "box_count": 0}
        for i, name in enumerate(classes)
    ]
    eps = 1e-4
    for row in con.execute("SELECT boxes_json FROM images WHERE status='labeled'"):
        try:
            boxes = json.loads(row["boxes_json"] or "[]")
        except Exception:
            continue
        if not isinstance(boxes, list):
            continue
        seen = set()
        for box in boxes:
            if not isinstance(box, dict):
                continue
            cls = box.get("cls")
            if isinstance(cls, bool) or not isinstance(cls, (int, float)) or int(cls) != cls:
                continue
            cls = int(cls)
            if cls < 0 or cls >= len(stats):
                continue
            try:
                cx, cy, w, h = (float(box[k]) for k in ("cx", "cy", "w", "h"))
            except (KeyError, TypeError, ValueError):
                continue
            if not all(math.isfinite(v) for v in (cx, cy, w, h)):
                continue
            if not (0 <= cx <= 1 and 0 <= cy <= 1 and 0 < w <= 1 and 0 < h <= 1):
                continue
            if cx - w / 2 < -eps or cy - h / 2 < -eps or cx + w / 2 > 1 + eps or cy + h / 2 > 1 + eps:
                continue
            stats[cls]["box_count"] += 1
            seen.add(cls)
        for cls in seen:
            stats[cls]["image_count"] += 1
    return stats


def image_dict(row, include_boxes: bool = False) -> dict:
    boxes = []
    if include_boxes:
        try:
            boxes = json.loads(row["boxes_json"] or "[]")
        except Exception:
            boxes = []
    return {
        "id": row["id"],
        "name": row["name"],
        "width": row["width"],
        "height": row["height"],
        "status": row["status"],
        "labeled": row["status"] == "labeled",
        "owner_id": row["owner_id"],
        "box_count": box_count(row),
        "version": row["version"],
        "claimed_at": row["claimed_at"],
        "labeled_at": row["labeled_at"],
        "updated_at": row["updated_at"],
        "boxes": boxes,
    }


def admin_image_dict(row) -> dict:
    """Image metadata for the admin tables; never sends image bytes or box payloads."""
    return {
        "id": row["id"],
        "name": row["name"],
        "status": row["status"],
        "box_count": box_count(row),
        "owner_id": row["owner_id"],
        "owner_username": row["owner_username"],
        "trashed_at": row["trashed_at"],
        "trashed_by": row["trashed_by"],
        "trashed_owner_id": row["trashed_owner_id"],
        "trashed_owner_username": row["trashed_owner_username"],
        "trashed_by_username": row["trashed_by_username"],
        "version": row["version"],
        "updated_at": row["updated_at"],
    }


def monitor_probe_dict(row, now: float) -> dict:
    """Public probe state; token hashes and request payloads never leave the server."""
    last_seen = row["last_seen"]
    if last_seen is None:
        state = "waiting"
        age = None
    else:
        age = max(0.0, round(now - float(last_seen), 1))
        state = "online" if age <= MONITOR_OFFLINE_AFTER_SECONDS else "offline"
    return {
        "id": row["id"],
        "name": row["name"],
        "location": row["location"],
        "description": row["description"],
        "created_at": row["created_at"],
        "last_seen": last_seen,
        "age_seconds": age,
        "state": state,
    }


def monitor_status_snapshot(con: sqlite3.Connection, now: float | None = None) -> dict:
    now = time.time() if now is None else float(now)
    rows = con.execute(
        "SELECT p.id,p.name,p.location,p.description,p.created_at,p.enabled,MAX(h.ts) AS last_seen "
        "FROM monitor_probes p LEFT JOIN monitor_heartbeats h ON h.probe_id=p.id "
        "WHERE p.enabled=1 GROUP BY p.id ORDER BY p.created_at,p.id"
    ).fetchall()
    probes = [monitor_probe_dict(row, now) for row in rows]
    online = sum(p["state"] == "online" for p in probes)
    waiting = sum(p["state"] == "waiting" for p in probes)
    if probes and online == len(probes):
        overall = "online"
    elif online:
        overall = "degraded"
    elif waiting == len(probes):
        overall = "waiting"
    elif waiting:
        overall = "degraded"
    else:
        overall = "offline"
    return {
        "server_time": round(now, 3),
        "heartbeat_interval_seconds": MONITOR_INTERVAL_SECONDS,
        "offline_after_seconds": MONITOR_OFFLINE_AFTER_SECONDS,
        "retention_days": MONITOR_RETENTION_SECONDS // 86400,
        "summary": {"total": len(probes), "online": online, "offline": len(probes) - online - waiting,
                    "waiting": waiting, "state": overall},
        "probes": probes,
    }


def merge_online_intervals(timestamps, start: float, end: float, offline_after: float) -> list[tuple[float, float]]:
    """A successful heartbeat covers its timestamp plus the offline grace window."""
    merged: list[list[float]] = []
    for ts in sorted(timestamps):
        left, right = max(start, float(ts)), min(end, float(ts) + offline_after)
        if right <= left:
            continue
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    return [(a, b) for a, b in merged]


def interval_coverage(intervals: list[tuple[float, float]], start: float, end: float) -> float:
    return max(0.0, sum(max(0.0, min(end, b) - max(start, a)) for a, b in intervals))


def intersect_intervals(groups: list[list[tuple[float, float]]]) -> list[tuple[float, float]]:
    if not groups:
        return []
    result = list(groups[0])
    for other in groups[1:]:
        intersections = []
        for a, b in result:
            for c, d in other:
                left, right = max(a, c), min(b, d)
                if right > left:
                    intersections.append((left, right))
        result = intersections
        if not result:
            break
    return result


def monitor_history_snapshot(con: sqlite3.Connection, range_key: str, now: float | None = None) -> dict:
    now = time.time() if now is None else float(now)
    range_seconds, bucket_size = MONITOR_RANGES[range_key]
    rows = con.execute(
        "SELECT id,name,location,description,created_at FROM monitor_probes WHERE enabled=1 ORDER BY created_at,id"
    ).fetchall()
    if not rows:
        return {
            "generated_at": round(now, 3), "range": range_key, "range_seconds": range_seconds,
            "bucket_seconds": bucket_size, "bucket_count": 0, "tracking_since": None, "chart_start": None,
            "overall": None, "probes": [], "heartbeat_interval_seconds": MONITOR_INTERVAL_SECONDS,
            "offline_after_seconds": MONITOR_OFFLINE_AFTER_SECONDS,
        }
    tracking_since = min(float(r["created_at"]) for r in rows)
    chart_start = max(now - range_seconds, tracking_since)
    bucket_count = max(1, math.ceil(max(0.0, now - chart_start) / bucket_size))
    probe_ids = [r["id"] for r in rows]
    placeholders = ",".join("?" for _ in probe_ids)
    lower = int(chart_start - MONITOR_OFFLINE_AFTER_SECONDS - 1)
    rows_h = con.execute(
        f"SELECT probe_id,ts FROM monitor_heartbeats WHERE probe_id IN ({placeholders}) AND ts>=? AND ts<=? ORDER BY ts",
        (*probe_ids, lower, int(now) + 1),
    ).fetchall()
    by_probe: dict[str, list[int]] = {pid: [] for pid in probe_ids}
    for beat in rows_h:
        by_probe[beat["probe_id"]].append(int(beat["ts"]))

    def bucket_values(intervals, observed_from):
        values = []
        for index in range(bucket_count):
            left = chart_start + index * bucket_size
            right = min(now, left + bucket_size)
            observed = max(0.0, right - max(left, observed_from))
            covered = min(observed, interval_coverage(intervals, left, right))
            values.append({
                "start": round(left, 3), "end": round(right, 3),
                "availability": round(100.0 * covered / observed, 2) if observed > 0 else None,
            })
        return values

    all_intervals = []
    probes_out = []
    last_seen_by_id = {r["id"]: (max(by_probe[r["id"]]) if by_probe[r["id"]] else None) for r in rows}
    for row in rows:
        observed_from = max(chart_start, float(row["created_at"]))
        intervals = merge_online_intervals(by_probe[row["id"]], observed_from, now, MONITOR_OFFLINE_AFTER_SECONDS)
        all_intervals.append(intervals)
        observed = max(0.0, now - observed_from)
        covered = interval_coverage(intervals, observed_from, now)
        last_seen = last_seen_by_id[row["id"]]
        age = None if last_seen is None else max(0.0, round(now - float(last_seen), 1))
        state = "waiting" if last_seen is None else ("online" if age <= MONITOR_OFFLINE_AFTER_SECONDS else "offline")
        probes_out.append({
            "id": row["id"], "name": row["name"], "location": row["location"],
            "description": row["description"], "created_at": row["created_at"], "last_seen": last_seen,
            "age_seconds": age, "state": state,
            "availability": round(100.0 * covered / observed, 2) if observed > 0 else None,
            "online_seconds": round(covered, 1), "observed_seconds": round(observed, 1),
            "buckets": bucket_values(intervals, observed_from),
        })
    overall_from = max(float(r["created_at"]) for r in rows)
    overall_intervals = intersect_intervals(all_intervals)
    overall_observed = max(0.0, now - max(chart_start, overall_from))
    overall_covered = interval_coverage(overall_intervals, max(chart_start, overall_from), now)
    return {
        "generated_at": round(now, 3), "range": range_key, "range_seconds": range_seconds,
        "bucket_seconds": bucket_size, "bucket_count": bucket_count,
        "tracking_since": round(tracking_since, 3), "chart_start": round(chart_start, 3),
        "overall": {
            "availability": round(100.0 * overall_covered / overall_observed, 2) if overall_observed > 0 else None,
            "online_seconds": round(overall_covered, 1), "observed_seconds": round(overall_observed, 1),
            "buckets": bucket_values(overall_intervals, max(chart_start, overall_from)),
        },
        "probes": probes_out,
        "heartbeat_interval_seconds": MONITOR_INTERVAL_SECONDS,
        "offline_after_seconds": MONITOR_OFFLINE_AFTER_SECONDS,
    }


def personal_stats(con: sqlite3.Connection, user_id: int) -> dict:
    pool = con.execute("SELECT COUNT(*) AS n FROM images WHERE status='pool'").fetchone()["n"]
    unlabeled = con.execute(
        "SELECT COUNT(*) AS n FROM images WHERE owner_id=? AND status='unlabeled'", (user_id,)
    ).fetchone()["n"]
    labeled = con.execute(
        "SELECT COUNT(*) AS n FROM images WHERE owner_id=? AND status='labeled'", (user_id,)
    ).fetchone()["n"]
    trashed = con.execute(
        "SELECT COUNT(*) AS n FROM images WHERE trashed_owner_id=? AND status='trashed'", (user_id,)
    ).fetchone()["n"] if "trashed_owner_id" in {r["name"] for r in con.execute("PRAGMA table_info(images)")} else 0
    return {"pool": pool, "my_unlabeled": unlabeled, "my_labeled": labeled, "my_trashed": trashed}


def normalize_boxes(raw, nclasses: int) -> list[dict]:
    if not isinstance(raw, list):
        raise ValueError("boxes 必须是数组")
    if len(raw) > MAX_BOXES_PER_IMAGE:
        raise ValueError(f"单张图最多 {MAX_BOXES_PER_IMAGE} 个框")
    result = []
    for i, box in enumerate(raw, 1):
        if not isinstance(box, dict):
            raise ValueError(f"第 {i} 个框格式错误")
        cls = box.get("cls")
        if isinstance(cls, bool) or not isinstance(cls, (int, float)) or int(cls) != cls:
            raise ValueError(f"第 {i} 个框的类别无效")
        cls = int(cls)
        if cls < 0 or cls >= nclasses:
            raise ValueError(f"第 {i} 个框的类别不存在")
        try:
            cx, cy, w, h = (float(box[k]) for k in ("cx", "cy", "w", "h"))
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"第 {i} 个框坐标缺失")
        if not all(math.isfinite(v) for v in (cx, cy, w, h)):
            raise ValueError(f"第 {i} 个框坐标无效")
        if not (0 <= cx <= 1 and 0 <= cy <= 1 and 0 < w <= 1 and 0 < h <= 1):
            raise ValueError(f"第 {i} 个框超出图片范围")
        eps = 1e-4
        if cx - w / 2 < -eps or cy - h / 2 < -eps or cx + w / 2 > 1 + eps or cy + h / 2 > 1 + eps:
            raise ValueError(f"第 {i} 个框超出图片范围")
        result.append(
            {
                "cls": cls,
                "cx": round(min(1.0, max(0.0, cx)), 6),
                "cy": round(min(1.0, max(0.0, cy)), 6),
                "w": round(min(1.0, w), 6),
                "h": round(min(1.0, h), 6),
            }
        )
    return result


def validate_username(value) -> str:
    if not isinstance(value, str):
        raise ValueError("请输入用户名")
    username = value.strip()
    if not USERNAME_RE.match(username):
        raise ValueError("用户名需为 2–24 位，可使用中英文、数字、下划线、短横线、点或空格")
    return username


def validate_password(value) -> str:
    if not isinstance(value, str) or not (6 <= len(value) <= 128):
        raise ValueError("密码长度需为 6–128 位")
    return value


def register_routes(app: Flask) -> None:
    @app.before_request
    def load_identity():
        g.user = None
        uid = session.get("uid")
        if uid is not None:
            row = get_db().execute(
                "SELECT id, username, role, created_at FROM users WHERE id=? AND is_active=1", (uid,)
            ).fetchone()
            if row is not None:
                g.user = row
            else:
                session.clear()
        if (
            request.method in {"POST", "PUT", "PATCH", "DELETE"}
            and request.path.startswith("/api/")
            and request.endpoint not in ({"api_login", "api_register", "api_monitor_heartbeat"} | REMOTE_MACHINE_ENDPOINTS)
        ):
            if g.user is None:
                return jsonify({"error": "请先登录"}), 401
            token = session.get("csrf") or ""
            supplied = request.headers.get("X-CSRF-Token") or ""
            if not token or not hmac.compare_digest(token.encode("utf-8"), supplied.encode("utf-8")):
                return jsonify({"error": "页面校验已过期，请刷新后重试"}), 403
        return None

    def login_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if g.user is None:
                return jsonify({"error": "请先登录"}), 401
            return fn(*args, **kwargs)

        return wrapper

    def admin_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if g.user is None:
                return jsonify({"error": "请先登录"}), 401
            if g.user["role"] != "admin":
                return jsonify({"error": "需要管理员权限"}), 403
            return fn(*args, **kwargs)

        return wrapper

    def session_payload(user_row) -> dict:
        session.clear()
        session.permanent = True
        session["uid"] = user_row["id"]
        session["csrf"] = secrets.token_urlsafe(24)
        return {"authenticated": True, "user": public_user(user_row), "csrf": session["csrf"]}

    @app.after_request
    def headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        if request.path.startswith("/api/") or request.path == "/":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(_err):
        limit = current_app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
        return jsonify({"error": f"本次上传内容超过 {limit} MB 限制，请分批上传"}), 413

    @app.get("/")
    def index():
        return render_template("index.html")

    # ---------------- account ----------------
    @app.get("/api/me")
    def api_me():
        if g.user is None:
            return jsonify({"authenticated": False})
        return jsonify({"authenticated": True, "user": public_user(g.user), "csrf": session.get("csrf")})

    @app.post("/api/register")
    def api_register():
        body = request.get_json(silent=True) or {}
        try:
            username = validate_username(body.get("username"))
            password = validate_password(body.get("password"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        con = get_db()
        try:
            now = utc_now()
            with immediate(con):
                cur = con.execute(
                    "INSERT INTO users(username,password_hash,role,is_active,created_at) VALUES(?,?,?,?,?)",
                    (username, generate_password_hash(password), "annotator", 1, now),
                )
                user_id = cur.lastrowid
        except sqlite3.IntegrityError:
            return jsonify({"error": "用户名已被使用，请换一个"}), 409
        row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return jsonify(session_payload(row)), 201

    @app.post("/api/login")
    def api_login():
        body = request.get_json(silent=True) or {}
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        row = get_db().execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone()
        if row is None or not row["is_active"] or not check_password_hash(row["password_hash"], password):
            return jsonify({"error": "用户名或密码错误"}), 401
        return jsonify(session_payload(row))

    @app.post("/api/logout")
    @login_required
    def api_logout():
        session.clear()
        return jsonify({"ok": True})

    # ---------------- service availability monitoring ----------------
    @app.post("/api/monitor/heartbeat")
    def api_monitor_heartbeat():
        """Authenticated machine-to-machine heartbeat; intentionally not a browser-session API."""
        supplied = request.headers.get("Authorization", "")
        if not supplied.startswith("Bearer ") or not 32 <= len(supplied[7:]) <= 160:
            return jsonify({"error": "探针凭证无效"}), 401
        token_hash = hashlib.sha256(supplied[7:].encode("utf-8")).hexdigest()
        con = get_db()
        now = int(time.time())
        with immediate(con):
            probe = con.execute(
                "SELECT id FROM monitor_probes WHERE token_hash=? AND enabled=1", (token_hash,)
            ).fetchone()
            if probe is None:
                return jsonify({"error": "探针凭证无效"}), 401
            con.execute("INSERT OR IGNORE INTO monitor_heartbeats(probe_id,ts) VALUES(?,?)", (probe["id"], now))
            if now % 40 == 0:
                con.execute("DELETE FROM monitor_heartbeats WHERE ts < ?", (now - MONITOR_RETENTION_SECONDS,))
        return jsonify({"ok": True, "probe_id": probe["id"], "server_time": now})

    @app.get("/api/monitor/status")
    @login_required
    def api_monitor_status():
        return jsonify(monitor_status_snapshot(get_db()))

    @app.get("/api/monitor/history")
    @login_required
    def api_monitor_history():
        range_key = request.args.get("range", "24h")
        if range_key not in MONITOR_RANGES:
            return jsonify({"error": "不支持的时间范围"}), 400
        return jsonify(monitor_history_snapshot(get_db(), range_key))

    # ---------------- annotator ----------------
    @app.get("/api/state")
    @login_required
    def api_state():
        con = get_db()
        rows = con.execute(
            "SELECT * FROM images WHERE owner_id=? AND status IN ('unlabeled','labeled') ORDER BY "
            "CASE status WHEN 'unlabeled' THEN 0 ELSE 1 END, id DESC",
            (g.user["id"],),
        ).fetchall()
        return jsonify(
            {
                "user": public_user(g.user),
                "classes": get_classes(con),
                "images": [image_dict(r) for r in rows],
                "stats": personal_stats(con, g.user["id"]),
            }
        )

    @app.get("/api/summary")
    @login_required
    def api_summary():
        return jsonify(personal_stats(get_db(), g.user["id"]))

    @app.post("/api/claim")
    @login_required
    def api_claim():
        body = request.get_json(silent=True) or {}
        count = body.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or not (1 <= count <= MAX_CLAIM_PER_REQUEST):
            return jsonify({"error": f"领取数量需为 1–{MAX_CLAIM_PER_REQUEST} 的整数"}), 400
        con = get_db()
        now = utc_now()
        ids: list[int] = []
        with immediate(con):
            picked = con.execute(
                "SELECT id FROM images WHERE status='pool' AND owner_id IS NULL ORDER BY RANDOM() LIMIT ?",
                (count,),
            ).fetchall()
            ids = [int(r["id"]) for r in picked]
            for image_id in ids:
                con.execute(
                    "UPDATE images SET status='unlabeled', owner_id=?, boxes_json='[]', claimed_at=?, "
                    "labeled_at=NULL, updated_at=?, version=version+1 WHERE id=? AND status='pool' AND owner_id IS NULL",
                    (g.user["id"], now, now, image_id),
                )
        claimed = []
        if ids:
            placeholders = ",".join("?" for _ in ids)
            rows = con.execute(f"SELECT * FROM images WHERE id IN ({placeholders})", ids).fetchall()
            by_id = {int(r["id"]): r for r in rows}
            claimed = [image_dict(by_id[i]) for i in ids if i in by_id]
        stats = personal_stats(con, g.user["id"])
        return jsonify(
            {
                "ok": True,
                "requested": count,
                "claimed": len(claimed),
                "images": claimed,
                "stats": stats,
            }
        )

    @app.get("/api/images/<int:image_id>")
    @login_required
    def api_get_image(image_id: int):
        row = get_db().execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
        if row is None:
            return jsonify({"error": "图片不存在"}), 404
        if row["status"] == "trashed" and g.user["role"] != "admin":
            return jsonify({"error": "这张图片已移入回收池", "code": "image_trashed"}), 409
        if g.user["role"] != "admin" and row["owner_id"] != g.user["id"]:
            return jsonify({"error": "这张图不在你的图片池中"}), 403
        return jsonify({"image": image_dict(row, include_boxes=True)})

    @app.post("/api/images/<int:image_id>/boxes")
    @login_required
    def api_save_boxes(image_id: int):
        body = request.get_json(silent=True) or {}
        con = get_db()
        try:
            boxes = normalize_boxes(body.get("boxes"), len(get_classes(con)))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        client_version = body.get("version")
        if client_version is not None and (isinstance(client_version, bool) or not isinstance(client_version, int)):
            return jsonify({"error": "版本号无效"}), 400
        now = utc_now()
        status = "labeled" if boxes else "unlabeled"
        encoded = json.dumps(boxes, ensure_ascii=False)
        with immediate(con):
            row = con.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
            if row is None:
                return jsonify({"error": "图片不存在"}), 404
            if row["owner_id"] != g.user["id"]:
                return jsonify({"error": "这张图不在你的图片池中"}), 403
            if row["status"] not in ("unlabeled", "labeled"):
                return jsonify({"error": "这张图片已移入回收池，请刷新图片池", "code": "image_trashed"}), 409
            if client_version is not None and row["version"] != client_version:
                return jsonify({"error": "这张图已在其他窗口被更新", "code": "version_conflict", "image": image_dict(row, True)}), 409
            con.execute(
                "UPDATE images SET boxes_json=?, status=?, labeled_at=?, updated_at=?, version=version+1 WHERE id=?",
                (encoded, status, now if boxes else None, now, image_id),
            )
            updated = con.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
        return jsonify({"ok": True, "image": image_dict(updated, include_boxes=True)})

    @app.post("/api/images/<int:image_id>/release")
    @login_required
    def api_release_image(image_id: int):
        con = get_db()
        now = utc_now()
        with immediate(con):
            row = con.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
            if row is None:
                return jsonify({"error": "图片不存在"}), 404
            if row["owner_id"] != g.user["id"]:
                return jsonify({"error": "只能释放自己池中的图片"}), 403
            if row["status"] not in ("unlabeled", "labeled"):
                return jsonify({"error": "这张图片已移入回收池，请刷新图片池", "code": "image_trashed"}), 409
            con.execute(
                "UPDATE images SET status='pool', owner_id=NULL, boxes_json='[]', claimed_at=NULL, "
                "labeled_at=NULL, updated_at=?, version=version+1 WHERE id=?",
                (now, image_id),
            )
        return jsonify({"ok": True, "stats": personal_stats(con, g.user["id"])})

    @app.post("/api/images/<int:image_id>/trash")
    @login_required
    def api_trash_image(image_id: int):
        body = request.get_json(silent=True) or {}
        client_version = body.get("version")
        if client_version is not None and (isinstance(client_version, bool) or not isinstance(client_version, int)):
            return jsonify({"error": "版本号无效"}), 400
        con = get_db()
        now = utc_now()
        with immediate(con):
            row = con.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
            if row is None:
                return jsonify({"error": "图片不存在"}), 404
            owner = row["owner_id"]
            if g.user["role"] != "admin" and owner != g.user["id"]:
                return jsonify({"error": "只能删除自己图片池中的图片"}), 403
            if row["status"] not in ("unlabeled", "labeled") or owner is None:
                return jsonify({"error": "这张图片不在可删除的图片池中"}), 409
            if client_version is not None and client_version != row["version"]:
                return jsonify({"error": "图片已被修改，请刷新后再删除", "code": "version_conflict", "image": image_dict(row, True)}), 409
            con.execute(
                "UPDATE images SET status='trashed', trashed_at=?, trashed_by=?, trashed_owner_id=?, previous_status=?, "
                "owner_id=NULL, updated_at=?, version=version+1 WHERE id=?",
                (now, g.user["id"], owner, row["status"], now, image_id),
            )
        return jsonify({"ok": True, "stats": personal_stats(con, g.user["id"])})

    @app.post("/api/admin/images/<int:image_id>/restore")
    @admin_required
    def api_admin_restore_image(image_id: int):
        body = request.get_json(silent=True) or {}
        client_version = body.get("version")
        if client_version is not None and (isinstance(client_version, bool) or not isinstance(client_version, int)):
            return jsonify({"error": "版本号无效"}), 400
        con = get_db()
        now = utc_now()
        with immediate(con):
            row = con.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
            if row is None:
                return jsonify({"error": "图片不存在"}), 404
            if row["status"] != "trashed":
                return jsonify({"error": "这张图片不在回收池中", "code": "not_trashed"}), 409
            if client_version is not None and client_version != row["version"]:
                return jsonify({"error": "回收池记录已变化，请刷新后重试", "code": "version_conflict"}), 409
            owner_id = row["trashed_owner_id"]
            owner_row = con.execute("SELECT is_active FROM users WHERE id=?", (owner_id,)).fetchone()
            if owner_row is None or not owner_row["is_active"]:
                return jsonify({"error": "原领取者的账号已停用或不存在，可重试恢复或永久删除"}), 409
            con.execute(
                "UPDATE images SET status=?, owner_id=?, trashed_at=NULL, trashed_by=NULL, trashed_owner_id=NULL, "
                "previous_status=NULL, updated_at=?, version=version+1 WHERE id=?",
                (row["previous_status"], owner_id, now, image_id),
            )
        return jsonify({"ok": True, "owner_id": owner_id})

    @app.delete("/api/admin/images/<int:image_id>")
    @admin_required
    def api_admin_purge_image(image_id: int):
        body = request.get_json(silent=True) or {}
        client_version = body.get("version")
        if client_version is not None and (isinstance(client_version, bool) or not isinstance(client_version, int)):
            return jsonify({"error": "版本号无效"}), 400
        con = get_db()
        with UPLOAD_LOCK:
            uploads = Path(current_app.config["UPLOADS_DIR"])
            staged = None
            with immediate(con):
                row = con.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
                if row is None:
                    return jsonify({"error": "图片不存在"}), 404
                if row["status"] != "trashed":
                    return jsonify({"error": "仅可永久删除回收池中的图片；请先将图片移入回收池"}), 409
                if client_version is not None and client_version != row["version"]:
                    return jsonify({"error": "回收池记录已变化，请刷新后重试", "code": "version_conflict"}), 409
                path = uploads / row["name"]
                if path.parent.resolve() != uploads.resolve():
                    return jsonify({"error": "图片路径无效"}), 400
                if path.exists():
                    if not path.is_file():
                        raise OSError("图片存储条目不是普通文件")
                    staged = uploads / (".trash-purge-" + secrets.token_hex(12))
                    os.replace(path, staged)
                con.execute("DELETE FROM images WHERE id=? AND status='trashed'", (image_id,))
            # The delete is committed and the record cannot be exported. Clean up the
            # file after commit; a transient cleanup error must not resurrect the row.
            try:
                if staged is not None:
                    staged.unlink()
            except OSError:
                current_app.logger.exception("Unable to unlink staged purge for image %s", image_id)
                # If the process dies during cleanup, a later (admin) purge can reclaim
                # only exact-named orphan files with no live image record.
                if staged is not None:
                    try:
                        if not con.execute("SELECT 1 FROM images WHERE name=?", (row["name"],)).fetchone():
                            staged.unlink(missing_ok=True)
                    except Exception:
                        pass
        return jsonify({"ok": True, "id": image_id})

    @app.get("/image/<path:name>")
    @login_required
    def serve_image(name: str):
        con = get_db()
        row = con.execute("SELECT status, owner_id, name FROM images WHERE name=?", (name,)).fetchone()
        if row is None:
            return jsonify({"error": "图片不存在"}), 404
        if g.user["role"] != "admin" and (row["status"] == "trashed" or row["owner_id"] != g.user["id"]):
            return jsonify({"error": "无权查看这张图片"}), 403
        resp = send_from_directory(current_app.config["UPLOADS_DIR"], name, conditional=True)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    # ---------------- admin ----------------
    @app.get("/api/admin/overview")
    @admin_required
    def api_admin_overview():
        # Pagination is applied in SQLite before serialization. The browser therefore
        # only ever receives one page of metadata, not every uploaded filename/status.
        status = request.args.get("status", "all")
        if status not in {"all", "pool", "unlabeled", "labeled", "trashed"}:
            return jsonify({"error": "照片状态筛选无效"}), 400
        raw_page = request.args.get("page", "1")
        raw_page_size = request.args.get("page_size", "50")
        if not re.fullmatch(r"[0-9]+", raw_page) or not re.fullmatch(r"[0-9]+", raw_page_size):
            return jsonify({"error": "分页参数无效"}), 400
        page_size = int(raw_page_size)
        if page_size not in {20, 50, 100}:
            return jsonify({"error": "每页数量仅支持 20、50 或 100"}), 400
        requested_page = int(raw_page)
        if requested_page < 1:
            return jsonify({"error": "页码必须从 1 开始"}), 400
        con = get_db()
        counts = {r["status"]: r["n"] for r in con.execute("SELECT status, COUNT(*) AS n FROM images GROUP BY status")}
        total = sum(counts.values())
        users = [
            {
                "id": r["id"],
                "username": r["username"],
                "role": r["role"],
                "is_active": bool(r["is_active"]),
                "created_at": r["created_at"],
                "unlabeled": r["unlabeled"],
                "labeled": r["labeled"],
                "trashed": r["trashed"],
            }
            for r in con.execute(
                "SELECT u.id,u.username,u.role,u.is_active,u.created_at,"
                "COALESCE(SUM(CASE WHEN i.status='unlabeled' THEN 1 ELSE 0 END),0) AS unlabeled,"
                "COALESCE(SUM(CASE WHEN i.status='labeled' THEN 1 ELSE 0 END),0) AS labeled,"
                "COALESCE(SUM(CASE WHEN i.status='trashed' AND i.trashed_owner_id=u.id THEN 1 ELSE 0 END),0) AS trashed "
                "FROM users u LEFT JOIN images i ON i.owner_id=u.id GROUP BY u.id ORDER BY u.id"
            )
        ]
        where_sql = "" if status == "all" else " WHERE i.status=?"
        where_params = () if status == "all" else (status,)
        filtered_total = con.execute("SELECT COUNT(*) FROM images i" + where_sql, where_params).fetchone()[0]
        total_pages = max(1, math.ceil(filtered_total / page_size))
        # A deletion can empty the last page. Return the nearest remaining page
        # instead of leaving the table blank until the admin clicks "previous".
        page = min(requested_page, total_pages)
        rows = con.execute(
            "SELECT i.*, u.username AS owner_username, tb.username AS trashed_by_username, "
            "tu.username AS trashed_owner_username FROM images i LEFT JOIN users u ON u.id=i.owner_id "
            "LEFT JOIN users tb ON tb.id=i.trashed_by LEFT JOIN users tu ON tu.id=i.trashed_owner_id"
            + where_sql + " ORDER BY i.id DESC LIMIT ? OFFSET ?",
            where_params + (page_size, (page - 1) * page_size),
        ).fetchall()
        images = [admin_image_dict(r) for r in rows]
        classes = get_classes(con)
        return jsonify(
            {
                "stats": {
                    "pool": counts.get("pool", 0),
                    "unlabeled": counts.get("unlabeled", 0),
                    "labeled": counts.get("labeled", 0),
                    "trashed": counts.get("trashed", 0),
                    "total": total,
                    "users": len(users),
                    "annotators": sum(1 for u in users if u["role"] == "annotator" and u["is_active"]),
                },
                "users": users,
                "images": images,
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "total": filtered_total,
                    "total_pages": total_pages,
                },
                "classes": classes,
                "class_stats": class_annotation_stats(con, classes),
                "max_upload_mb": min(
                    current_app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024),
                    current_app.config["PUBLIC_UPLOAD_MB"],
                ) if request.headers.get("Cf-Ray") else current_app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024),
                "max_upload_files": current_app.config["MAX_UPLOAD_FILES"],
            }
        )

    @app.get("/api/admin/trash")
    @admin_required
    def api_admin_trash():
        """Full recycle-bin payload, loaded only when that dedicated view is opened."""
        con = get_db()
        rows = con.execute(
            "SELECT i.*, u.username AS owner_username, tb.username AS trashed_by_username, "
            "tu.username AS trashed_owner_username FROM images i LEFT JOIN users u ON u.id=i.owner_id "
            "LEFT JOIN users tb ON tb.id=i.trashed_by LEFT JOIN users tu ON tu.id=i.trashed_owner_id "
            "WHERE i.status='trashed' ORDER BY i.trashed_at DESC, i.id DESC"
        ).fetchall()
        return jsonify({"images": [admin_image_dict(r) for r in rows], "total": len(rows)})

    @app.post("/api/admin/users")
    @admin_required
    def api_admin_create_user():
        body = request.get_json(silent=True) or {}
        try:
            username = validate_username(body.get("username"))
            password = validate_password(body.get("password"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        role = body.get("role") or "annotator"
        if role not in {"annotator", "admin"}:
            return jsonify({"error": "角色无效"}), 400
        con = get_db()
        try:
            now = utc_now()
            with immediate(con):
                cur = con.execute(
                    "INSERT INTO users(username,password_hash,role,is_active,created_at) VALUES(?,?,?,?,?)",
                    (username, generate_password_hash(password), role, 1, now),
                )
                uid = cur.lastrowid
        except sqlite3.IntegrityError:
            return jsonify({"error": "用户名已被使用"}), 409
        row = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        return jsonify({"ok": True, "user": public_user(row)}), 201

    @app.post("/api/admin/users/<int:user_id>/active")
    @admin_required
    def api_admin_set_active(user_id: int):
        body = request.get_json(silent=True) or {}
        active = body.get("active")
        if not isinstance(active, bool):
            return jsonify({"error": "active 需为布尔值"}), 400
        if user_id == g.user["id"] and not active:
            return jsonify({"error": "不能停用当前登录的管理员账号"}), 400
        con = get_db()
        now = utc_now()
        with immediate(con):
            target = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            if target is None:
                return jsonify({"error": "用户不存在"}), 404
            con.execute("UPDATE users SET is_active=? WHERE id=?", (1 if active else 0, user_id))
            if not active:
                con.execute(
                    "UPDATE images SET status='pool', owner_id=NULL, boxes_json='[]', claimed_at=NULL, "
                    "labeled_at=NULL, updated_at=?, version=version+1 WHERE owner_id=? AND status='unlabeled'",
                    (now, user_id),
                )
        return jsonify({"ok": True})

    @app.post("/api/admin/users/<int:user_id>/password")
    @admin_required
    def api_admin_reset_password(user_id: int):
        body = request.get_json(silent=True) or {}
        try:
            password = validate_password(body.get("password"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        con = get_db()
        with immediate(con):
            target = con.execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone()
            if target is None:
                return jsonify({"error": "用户不存在"}), 404
            con.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(password), user_id))
        return jsonify({"ok": True})

    @app.post("/api/admin/classes")
    @admin_required
    def api_admin_classes():
        body = request.get_json(silent=True) or {}
        raw = body.get("classes")
        if not isinstance(raw, list):
            return jsonify({"error": "classes 必须是数组"}), 400
        classes = []
        for item in raw:
            value = str(item).strip()
            if value and value not in classes:
                if len(value) > 50:
                    return jsonify({"error": "单个类别名最多 50 个字符"}), 400
                classes.append(value)
        if not classes or len(classes) > 50:
            return jsonify({"error": "类别数量需为 1–50 个"}), 400
        con = get_db()
        with immediate(con):
            setting_set(con, "classes", json.dumps(classes, ensure_ascii=False))
        return jsonify({"ok": True, "classes": classes})

    @app.post("/api/admin/upload")
    @admin_required
    def api_admin_upload():
        files = request.files.getlist("files")
        if not files:
            return jsonify({"error": "没有收到图片文件"}), 400
        max_files = current_app.config["MAX_UPLOAD_FILES"]
        if len(files) > max_files:
            return jsonify({"error": f"单次最多上传 {max_files} 张，请分批上传"}), 400
        con = get_db()
        uploads = Path(current_app.config["UPLOADS_DIR"])
        added, skipped = [], []
        now = utc_now()
        with UPLOAD_LOCK:
            for upload in files:
                original = re.split(r"[\\/]", upload.filename or "")[-1]
                ext = Path(original).suffix.lower()
                if ext not in ALLOWED_EXTENSIONS:
                    skipped.append({"name": original, "reason": "不支持的图片格式"})
                    continue
                raw = upload.read()
                if not raw:
                    skipped.append({"name": original, "reason": "文件为空"})
                    continue
                try:
                    with Image.open(io.BytesIO(raw)) as probe:
                        probe.verify()
                    with Image.open(io.BytesIO(raw)) as probe:
                        probe.load()
                        width, height = probe.size
                    if width <= 0 or height <= 0 or width > 50000 or height > 50000:
                        raise ValueError("bad dimensions")
                except Exception:
                    skipped.append({"name": original, "reason": "不是有效图片或已损坏"})
                    continue
                base = re.sub(r'[\\/:*?"<>|\s]+', "_", Path(original).stem).strip("_") or "img"
                base = base[:100]
                index = 0
                while True:
                    final = f"{base}{ext}" if index == 0 else f"{base}_{index}{ext}"
                    exists_db = con.execute("SELECT 1 FROM images WHERE name=?", (final,)).fetchone()
                    if not (uploads / final).exists() and exists_db is None:
                        break
                    index += 1
                dst = uploads / final
                try:
                    with open(dst, "xb") as out:
                        out.write(raw)
                    con.execute(
                        "INSERT INTO images(name,width,height,status,owner_id,boxes_json,uploaded_by,created_at,updated_at,version) "
                        "VALUES(?,?,?,'pool',NULL,'[]',?,?,?,0)",
                        (final, width, height, g.user["id"], now, now),
                    )
                except Exception:
                    try:
                        dst.unlink(missing_ok=True)
                    except OSError:
                        pass
                    skipped.append({"name": original, "reason": "保存失败"})
                    continue
                added.append({"name": final, "width": width, "height": height})
        return jsonify({"ok": True, "added": added, "skipped": skipped, "stats": personal_stats(con, g.user["id"])})

    @app.post("/api/admin/reset_pool")
    @admin_required
    def api_admin_reset_pool():
        con = get_db()
        now = utc_now()
        with immediate(con):
            cur = con.execute(
                "UPDATE images SET status='pool', owner_id=NULL, boxes_json='[]', claimed_at=NULL, "
                "labeled_at=NULL, updated_at=?, version=version+1 "
                "WHERE status IN ('unlabeled','labeled') AND owner_id IS NOT NULL",
                (now,),
            )
            changed = cur.rowcount
        stats = {r["status"]: r["n"] for r in con.execute("SELECT status, COUNT(*) AS n FROM images GROUP BY status")}
        return jsonify({"ok": True, "reset": changed, "pool": stats.get("pool", 0)})

    @app.post("/api/admin/pool/clear")
    @admin_required
    def api_admin_clear_pool():
        """Permanently delete only unclaimed images, never assigned work or trash."""
        con = get_db()
        with UPLOAD_LOCK:
            uploads = Path(current_app.config["UPLOADS_DIR"])
            cleared, cleanup_failed = permanently_delete_images(
                con, uploads, "status='pool' AND owner_id IS NULL", label="资源池图片"
            )
            remaining = con.execute(
                "SELECT COUNT(*) FROM images WHERE status='pool' AND owner_id IS NULL"
            ).fetchone()[0]
        return jsonify({"ok": True, "cleared": cleared, "pool": remaining, "cleanup_failed": cleanup_failed})

    @app.post("/api/admin/trash/clear")
    @admin_required
    def api_admin_clear_trash():
        """Permanently empty the recycle bin without touching assigned or pooled images."""
        con = get_db()
        with UPLOAD_LOCK:
            uploads = Path(current_app.config["UPLOADS_DIR"])
            cleared, cleanup_failed = permanently_delete_images(con, uploads, "status='trashed'", label="回收池图片")
            remaining = con.execute("SELECT COUNT(*) FROM images WHERE status='trashed'").fetchone()[0]
        return jsonify({"ok": True, "cleared": cleared, "trash": remaining, "cleanup_failed": cleanup_failed})

    @app.get("/api/admin/export_zip")
    @admin_required
    def api_admin_export_zip():
        return jsonify({"error": "请刷新页面后使用管理后台的“打包下载 ZIP”按钮"}), 410

    def public_release_job(job: dict | None) -> dict | None:
        if not job:
            return None
        allowed = (
            "job_id", "status", "stage", "created_at", "updated_at", "created_by",
            "repository", "tag", "asset_name", "progress", "image_count", "box_count",
            "class_count", "size", "sha256", "release_url", "error", "remote_status",
            "remote_attempt", "transfer_attempt", "published_at",
            "upload_route", "upload_attempt", "direct_error", "frp_error", "mode", "completed_at",
        )
        return {key: job.get(key) for key in allowed if key in job}

    @app.get("/api/admin/releases")
    @admin_required
    def api_admin_release_status():
        manager = current_app.extensions["release_manager"]
        return jsonify({
            "ok": True,
            "job": public_release_job(manager.latest()),
            "config": public_release_config(manager.config),
        })

    @app.post("/api/admin/releases")
    @admin_required
    def api_admin_release_start():
        manager = current_app.extensions["release_manager"]
        body = request.get_json(silent=True) or {}
        mode = body.get("mode", "auto") if isinstance(body, dict) else None
        if not isinstance(mode, str) or mode not in {"auto", "direct", "frp", "download"}:
            return jsonify({"error": "不支持的打包方式"}), 400
        job, error, code = manager.start(g.user["username"], mode)
        if not job:
            return jsonify({"error": error}), code
        payload = {"ok": code == 202, "job": public_release_job(job), "config": public_release_config(manager.config)}
        if error:
            payload["error"] = error
        return jsonify(payload), code

    @app.get("/api/admin/releases/<job_id>")
    @admin_required
    def api_admin_release_detail(job_id: str):
        manager = current_app.extensions["release_manager"]
        job = manager.get(job_id)
        if not job:
            return jsonify({"error": "发布任务不存在"}), 404
        return jsonify({"ok": True, "job": public_release_job(job), "config": public_release_config(manager.config)})

    @app.get("/api/admin/releases/<job_id>/download")
    @admin_required
    def api_admin_release_download(job_id: str):
        manager = current_app.extensions["release_manager"]
        job = manager.get(job_id)
        if not job or job.get("mode") != "download" or job.get("status") != "ready_download":
            return jsonify({"error": "下载包不存在或尚未打包完成"}), 404
        package = Path(str(job.get("package") or ""))
        try:
            valid_path = package.resolve().parent == manager.packages_dir.resolve() and package.is_file()
        except OSError:
            valid_path = False
        if not valid_path:
            return jsonify({"error": "下载包已被清理或文件缺失，请重新打包"}), 404
        response = send_file(
            package, mimetype="application/zip", as_attachment=True,
            download_name=job["asset_name"], conditional=True, max_age=0,
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response

    # ---------------- 远程训练（安全配对 / 节点长轮询 / 任务下发与进度回传） ----------------
    register_remote_routes(app, {
        "get_db": get_db,
        "immediate": immediate,
        "utc_now": utc_now,
        "login_required": login_required,
        "admin_required": admin_required,
    })


app = create_app()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=7860, debug=False, threaded=True)
