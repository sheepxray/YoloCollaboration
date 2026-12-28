#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""YOLO external-monitor reporter. Standard library only, Python 3.8+.

Each loop executes an actual HTTP check, then reports that result (success or
failure) to the Cloudflare Worker. The bearer token is read from the local
config and is never placed in logs or command-line arguments.
"""
from __future__ import annotations

import argparse
import http.client
import json
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

USER_AGENT = "YoloCloudProbe/1.0"


class ProbeError(Exception):
    pass


def read_config(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    endpoint = raw.get("endpoint", "")
    token = raw.get("token", "")
    probe_id = raw.get("probe_id", "")
    check_url = raw.get("check_url", "")
    interval = raw.get("interval_seconds", 30)
    timeout = raw.get("request_timeout_seconds", 10)
    if not isinstance(endpoint, str) or not (endpoint.startswith("https://") or endpoint.startswith("http://127.0.0.1:")) or not endpoint.endswith("/ingest"):
        raise ValueError("endpoint 必须是 https://…/ingest 或本机回环 /ingest")
    if not isinstance(token, str) or not token.startswith("ycp_") or not 40 <= len(token) <= 128:
        raise ValueError("探针凭证格式无效")
    if not isinstance(probe_id, str) or not 2 <= len(probe_id) <= 64:
        raise ValueError("probe_id 无效")
    tcp_target = None
    if isinstance(check_url, str) and check_url.startswith("tcp://127.0.0.1:"):
        try:
            parsed = urllib.parse.urlsplit(check_url)
            tcp_target = parsed.port
            if parsed.hostname != "127.0.0.1" or tcp_target is None or not 1 <= tcp_target <= 65535 or parsed.path or parsed.query or parsed.username:
                tcp_target = None
        except ValueError:
            tcp_target = None
        if tcp_target is None:
            raise ValueError("check_url 的 TCP 端口无效")
    elif not isinstance(check_url, str) or not (check_url.startswith("https://") or check_url.startswith("http://127.0.0.1:")):
        raise ValueError("check_url 需为 https 地址、本机 127.0.0.1 HTTP 地址或本机 TCP 地址")
    if not isinstance(interval, int) or isinstance(interval, bool) or not 10 <= interval <= 300:
        raise ValueError("interval_seconds 需为 10–300 的整数")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 3 <= timeout <= 30:
        raise ValueError("request_timeout_seconds 需为 3–30 的整数")
    return {"endpoint": endpoint, "token": token, "probe_id": probe_id, "check_url": check_url,
            "tcp_port": tcp_target,
            "interval_seconds": interval, "request_timeout_seconds": timeout}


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


def opener(context: ssl.SSLContext | None = None) -> urllib.request.OpenerDirector:
    handlers = [urllib.request.ProxyHandler({})]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers)


def classify(exc: BaseException) -> str:
    reason = getattr(exc, "reason", None)
    if isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(reason, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, ssl.SSLError) or isinstance(reason, ssl.SSLError):
        return "tls_error"
    if isinstance(exc, (ValueError, http.client.HTTPException)):
        return "protocol_error"
    return "network_error"


def active_check(config: dict, ssl_context: ssl.SSLContext) -> dict:
    started = time.monotonic()
    if config.get("tcp_port") is not None:
        # A local TCP handshake is direct evidence that this host and its
        # management service are reachable. No HTTP status exists for this path.
        try:
            with socket.create_connection(("127.0.0.1", config["tcp_port"]), timeout=config["request_timeout_seconds"]):
                pass
            latency = min(600000, round((time.monotonic() - started) * 1000))
            return {"ok": True, "latency_ms": latency, "http_status": None}
        except Exception as exc:
            latency = min(600000, round((time.monotonic() - started) * 1000))
            error = "timeout" if isinstance(exc, (TimeoutError, socket.timeout)) else (
                "tcp_refused" if isinstance(exc, ConnectionRefusedError) else "network_error")
            return {"ok": False, "latency_ms": latency, "http_status": None, "error": error}
    req = urllib.request.Request(config["check_url"], method="GET", headers={
        "Accept": "text/html,application/xhtml+xml",
        "User-Agent": USER_AGENT,
        "Cache-Control": "no-store",
    })
    try:
        with opener(ssl_context).open(req, timeout=config["request_timeout_seconds"]) as response:
            status = response.status
            content_type = (response.headers.get("Content-Type") or "").lower()
            response.read(2048)
        latency = min(600000, round((time.monotonic() - started) * 1000))
        if status == 200 and "text/html" in content_type:
            return {"ok": True, "latency_ms": latency, "http_status": status}
        code = "unexpected_content_type" if status == 200 else f"http_{status}"
        return {"ok": False, "latency_ms": latency, "http_status": status, "error": code}
    except urllib.error.HTTPError as exc:
        latency = min(600000, round((time.monotonic() - started) * 1000))
        try:
            exc.close()
        except Exception:
            pass
        return {"ok": False, "latency_ms": latency, "http_status": int(exc.code), "error": f"http_{int(exc.code)}"}
    except Exception as exc:
        latency = min(600000, round((time.monotonic() - started) * 1000))
        return {"ok": False, "latency_ms": latency, "http_status": None, "error": classify(exc)}


def report(config: dict, observation: dict, ssl_context: ssl.SSLContext) -> None:
    data = json.dumps(observation, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    req = urllib.request.Request(config["endpoint"], data=data, method="POST", headers={
        "Authorization": "Bearer " + config["token"],
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    })
    try:
        with opener(ssl_context).open(req, timeout=config["request_timeout_seconds"]) as response:
            payload = json.loads(response.read(4096).decode("utf-8"))
            if response.status != 200 or payload.get("ok") is not True or payload.get("probe_id") != config["probe_id"]:
                raise ProbeError("report_ack")
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        try:
            exc.close()
        except Exception:
            pass
        raise ProbeError(f"report_http_{code}")
    except ProbeError:
        raise
    except Exception as exc:
        raise ProbeError("report_" + classify(exc))


def describe(label: str, config: dict, observation: dict, elapsed_ms: int) -> str:
    pid = config["probe_id"]
    if observation["ok"]:
        return f"{label} id={pid} result=ok http={observation.get('http_status')} latency_ms={observation.get('latency_ms')} total_ms={elapsed_ms}"
    return f"{label} id={pid} result=failed error={observation.get('error')} http={observation.get('http_status')} latency_ms={observation.get('latency_ms')} total_ms={elapsed_ms}"


def main() -> int:
    parser = argparse.ArgumentParser(description="YOLO external availability probe")
    parser.add_argument("--config", required=True)
    parser.add_argument("--log")
    parser.add_argument("--once", action="store_true", help="检查并上报一次；已送达即返回 0")
    args = parser.parse_args()
    log = Logger(Path(args.log) if args.log else None)
    try:
        config = read_config(Path(args.config))
    except Exception as exc:
        # Config validation messages are fixed strings above; never echo raw JSON.
        log.write("configuration invalid: " + str(exc))
        return 2
    ssl_context = ssl.create_default_context()
    log.write(f"probe started id={config['probe_id']} interval={config['interval_seconds']}s check_url={config['check_url']}")
    next_due = time.monotonic()
    while True:
        started = time.monotonic()
        observation = active_check(config, ssl_context)
        elapsed = round((time.monotonic() - started) * 1000)
        try:
            report(config, observation, ssl_context)
            log.write(describe("sample", config, observation, elapsed))
            if args.once:
                return 0
        except ProbeError as exc:
            log.write(f"report failed id={config['probe_id']} error={exc}; will retry on next interval")
            if args.once:
                return 1
        next_due += config["interval_seconds"]
        now = time.monotonic()
        if next_due <= now:
            next_due = now + config["interval_seconds"]
        time.sleep(max(0.0, next_due - time.monotonic()))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
