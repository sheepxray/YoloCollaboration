#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Minimal host heartbeat sender for YOLO's service-availability monitor.

Standard library only; compatible with the pinned Windows Python and Linux
python3. The bearer credential stays in a restricted local configuration file
and is never logged. A successful heartbeat means this host has working
outbound network access, DNS/TLS, the public relay and the application server.
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def read_config(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    endpoint = raw.get("endpoint", "")
    token = raw.get("token", "")
    probe_id = raw.get("probe_id", "")
    interval = raw.get("interval_seconds", 30)
    timeout = raw.get("request_timeout_seconds", 10)
    if not isinstance(endpoint, str) or not endpoint.endswith("/api/monitor/heartbeat"):
        raise ValueError("endpoint 必须是监控心跳地址")
    # 公网探针必须走 HTTPS；同一台机器上的标注服务可直接走回环 HTTP。
    https_endpoint = endpoint.startswith("https://")
    local_endpoint = endpoint.startswith("http://127.0.0.1:")
    if not (https_endpoint or local_endpoint):
        raise ValueError("endpoint 必须是 https 地址，或本机 127.0.0.1 的 http 地址")
    if not isinstance(token, str) or not token.startswith("yhp_") or len(token) < 32:
        raise ValueError("探针凭证格式无效")
    if not isinstance(probe_id, str) or not probe_id:
        raise ValueError("缺少 probe_id")
    if not isinstance(interval, int) or not 10 <= interval <= 300:
        raise ValueError("interval_seconds 需为 10–300 的整数")
    if not isinstance(timeout, int) or not 3 <= timeout <= 30:
        raise ValueError("request_timeout_seconds 需为 3–30 的整数")
    return {"endpoint": endpoint, "token": token, "probe_id": probe_id, "interval_seconds": interval, "request_timeout_seconds": timeout}


class Logger:
    def __init__(self, path: Path | None):
        self.path = path
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, message: str) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = stamp + " " + message.replace("\r", " ").replace("\n", " ")[:500]
        if not self.path:
            print(line, flush=True)
            return
        try:
            if self.path.exists() and self.path.stat().st_size > 2 * 1024 * 1024:
                self.path.replace(self.path.with_suffix(self.path.suffix + ".old"))
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            print(line, file=sys.stderr, flush=True)
            print("probe log write failed: " + type(exc).__name__, file=sys.stderr, flush=True)


def send(config: dict, ssl_context: ssl.SSLContext) -> None:
    req = urllib.request.Request(
        config["endpoint"],
        data=b"",
        method="POST",
        headers={
            "Authorization": "Bearer " + config["token"],
            "User-Agent": "YoloServiceMonitor/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=config["request_timeout_seconds"], context=ssl_context) as response:
        payload = json.loads(response.read(4096).decode("utf-8"))
        if response.status != 200 or payload.get("ok") is not True or payload.get("probe_id") != config["probe_id"]:
            raise RuntimeError("unexpected server acknowledgement")


def main() -> int:
    parser = argparse.ArgumentParser(description="YOLO monitor heartbeat sender")
    parser.add_argument("--config", required=True)
    parser.add_argument("--log")
    parser.add_argument("--once", action="store_true", help="发送一次后退出；失败返回非零")
    args = parser.parse_args()
    log = Logger(Path(args.log) if args.log else None)
    try:
        config = read_config(Path(args.config))
    except Exception as exc:
        log.write("probe configuration invalid: " + str(exc))
        return 2
    ssl_context = ssl.create_default_context()
    log.write("probe started id=" + config["probe_id"] + " interval=" + str(config["interval_seconds"]) + "s")
    next_due = time.monotonic()
    while True:
        started = time.monotonic()
        try:
            send(config, ssl_context)
            if args.once:
                log.write("heartbeat ok id=" + config["probe_id"] + " status=200 ms=" + str(round((time.monotonic() - started) * 1000)))
                return 0
            if (time.monotonic() - started) > 1.0:
                log.write("heartbeat ok id=" + config["probe_id"] + " status=200 ms=" + str(round((time.monotonic() - started) * 1000)))
        except urllib.error.HTTPError as exc:
            log.write("heartbeat failed id=" + config["probe_id"] + " http=" + str(exc.code) + "; retrying")
            if args.once:
                return 1
        except Exception as exc:
            # Classified errors avoid leaking headers or tokens into service logs.
            log.write("heartbeat failed id=" + config["probe_id"] + " error=" + type(exc).__name__ + "; retrying")
            if args.once:
                return 1
        now = time.monotonic()
        next_due += config["interval_seconds"]
        if next_due <= now:
            next_due = now + config["interval_seconds"]
        time.sleep(max(0.0, next_due - time.monotonic()))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
