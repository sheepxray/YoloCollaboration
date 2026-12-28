#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Provision heartbeat probe credentials directly on the monitoring server.

This is a local administrator utility, not a web API. Only SHA-256 token hashes
are stored in SQLite. Run it after the updated application has created the
monitor tables during startup.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from pathlib import Path


def open_db(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise SystemExit("数据库不存在：" + str(path))
    con = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=15000")
    return con


def require_tables(con: sqlite3.Connection) -> None:
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"monitor_probes", "monitor_heartbeats"}.issubset(tables):
        raise SystemExit("监控表不存在：请先部署新版 app.py 并重启服务")


def main() -> None:
    parser = argparse.ArgumentParser(description="管理服务监控探针")
    parser.add_argument("--db", default=os.environ.get("YOLO_MONITOR_DB", str(Path(__file__).resolve().parent / "data" / "yolo.db")))
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("provision", help="注册探针并生成随机凭证")
    add.add_argument("--id", required=True)
    add.add_argument("--name", required=True)
    add.add_argument("--location", required=True)
    add.add_argument("--description", default="")
    sub.add_parser("list", help="列出探针（不显示凭证）")
    disable = sub.add_parser("disable", help="停用探针，保留历史心跳")
    disable.add_argument("--id", required=True)
    args = parser.parse_args()
    con = open_db(Path(args.db))
    try:
        require_tables(con)
        if args.command == "provision":
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,40}", args.id):
                raise SystemExit("探针 id 仅可用 3–41 位小写字母、数字和短横线")
            for label, value in (("名称", args.name), ("位置", args.location), ("说明", args.description)):
                if not isinstance(value, str) or len(value) > 120:
                    raise SystemExit(label + "不得超过 120 个字符")
            token = "yhp_" + secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            try:
                con.execute(
                    "INSERT INTO monitor_probes(id,name,location,description,token_hash,created_at,enabled) VALUES(?,?,?,?,?,?,1)",
                    (args.id, args.name.strip(), args.location.strip(), args.description.strip(), token_hash, time.time()),
                )
            except sqlite3.IntegrityError:
                raise SystemExit("探针 id 已存在；请选择新 id，不要覆盖现有凭证")
            print(json.dumps({"probe_id": args.id, "token": token}, ensure_ascii=True))
        elif args.command == "list":
            rows = con.execute("SELECT id,name,location,created_at,enabled FROM monitor_probes ORDER BY created_at,id").fetchall()
            print(json.dumps([dict(r) for r in rows], ensure_ascii=True))
        elif args.command == "disable":
            cur = con.execute("UPDATE monitor_probes SET enabled=0 WHERE id=?", (args.id,))
            if cur.rowcount != 1:
                raise SystemExit("探针不存在")
            print(json.dumps({"probe_id": args.id, "enabled": False}, ensure_ascii=True))
    finally:
        con.close()


if __name__ == "__main__":
    main()
