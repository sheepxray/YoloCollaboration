#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Loopback relay for the YOLO status Worker (standard library only).

Reached only by Nginx on the Aliyun host through the existing reverse SSH
connection. Provides a path to the public Worker for networks where the
workers.dev hostname is unavailable, and relays authenticated probe reports.
It never stores credentials or accepts arbitrary upstream destinations.
"""
from __future__ import annotations

import argparse
import json
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UPSTREAM = "https://yolo-status.sheepxray.workers.dev"
MAX_REPORT_BYTES = 4096
PREFIX = "/yolo-status"
REPORT_PATH = "/monitor-ingest"


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, ssl_context, log_path):
        super().__init__(address, handler)
        self.ssl_context = ssl_context
        self.log_path = log_path

    def log(self, line: str) -> None:
        line = stamp() + " " + line.replace("\r", " ").replace("\n", " ")[:400]
        if not self.log_path:
            print(line, flush=True)
            return
        try:
            path = Path(self.log_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > 2 * 1024 * 1024:
                path.replace(path.with_suffix(path.suffix + ".old"))
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            print("relay log write failed: " + type(exc).__name__, file=sys.stderr, flush=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "YoloMonitorRelay"
    sys_version = ""

    def log_message(self, fmt, *args):
        # Suppress default stderr access logs; the service emits concise status lines.
        return

    def send_json_error(self, status: int, code: str) -> None:
        body = json.dumps({"ok": False, "error": code}, separators=(",", ":")).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def upstream_request(self, method: str, upstream_path: str, body: bytes | None = None,
                         forward_auth: bool = False) -> None:
        headers = {"User-Agent": "YoloMonitorRelay/1.0", "Accept": "*/*"}
        if method in ("GET", "HEAD"):
            headers["Accept"] = "text/html,application/json,*/*"
            headers["Cache-Control"] = "no-store"
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Accept"] = "application/json"
            if forward_auth:
                authorization = self.headers.get("Authorization", "")
                if authorization.startswith("Bearer "):
                    headers["Authorization"] = authorization
        req = urllib.request.Request(UPSTREAM + upstream_path, data=body, method=method, headers=headers)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=self.server.ssl_context)
        )
        started = time.monotonic()
        try:
            with opener.open(req, timeout=15) as upstream:
                status = upstream.status
                response_headers = upstream.headers
                payload = upstream.read(8 * 1024 * 1024)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            response_headers = exc.headers
            try:
                payload = exc.read(1024 * 1024)
            except Exception:
                payload = b"{}"
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except Exception as exc:
            reason = type(exc).__name__[:60]
            self.server.log(f"{method} {upstream_path.split('?', 1)[0]} status=502 error=upstream_{reason}")
            self.send_json_error(502, "relay_upstream_unavailable")
            return
        self.send_response(status)
        content_type = response_headers.get("Content-Type", "application/octet-stream")
        self.send_header("Content-Type", content_type)
        cache_control = response_headers.get("Cache-Control")
        if cache_control:
            self.send_header("Cache-Control", cache_control)
        else:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(payload)
        self.server.log(f"{method} {upstream_path.split('?', 1)[0]} status={status} bytes={len(payload)} ms={round((time.monotonic()-started)*1000)}")

    def relay_get(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == PREFIX:
            self.send_response(308)
            self.send_header("Location", PREFIX + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not self.path.startswith(PREFIX + "/"):
            self.send_json_error(404, "not_found")
            return
        upstream_path = self.path[len(PREFIX):]
        self.upstream_request(self.command, upstream_path)

    def do_GET(self):
        try:
            self.relay_get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self.server.log(f"GET failed error={type(exc).__name__}")
            try:
                self.send_json_error(500, "relay_internal_error")
            except Exception:
                pass

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        try:
            if self.path.split("?", 1)[0] != REPORT_PATH:
                self.send_json_error(404, "not_found")
                return
            if (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
                self.send_json_error(415, "unsupported_media_type")
                return
            raw_length = self.headers.get("Content-Length", "")
            if not raw_length.isdigit():
                self.send_json_error(411, "length_required")
                return
            length = int(raw_length)
            if length <= 0 or length > MAX_REPORT_BYTES:
                self.send_json_error(413, "payload_too_large")
                return
            if not (self.headers.get("Authorization") or "").startswith("Bearer "):
                self.send_json_error(401, "unauthorized")
                return
            body = self.rfile.read(length)
            if len(body) != length:
                self.send_json_error(400, "invalid_body")
                return
            self.upstream_request("POST", "/ingest", body, forward_auth=True)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self.server.log(f"POST failed error={type(exc).__name__}")
            try:
                self.send_json_error(500, "relay_internal_error")
            except Exception:
                pass

    def do_OPTIONS(self):
        self.send_json_error(405, "method_not_allowed")

    def do_PUT(self):
        self.send_json_error(405, "method_not_allowed")

    def do_DELETE(self):
        self.send_json_error(405, "method_not_allowed")


def main() -> int:
    parser = argparse.ArgumentParser(description="Loopback relay to YOLO status Worker")
    parser.add_argument("--listen", default="127.0.0.1:18872")
    parser.add_argument("--log")
    args = parser.parse_args()
    host, port_text = args.listen.rsplit(":", 1)
    if host != "127.0.0.1":
        raise SystemExit("relay must bind to IPv4 loopback only")
    port = int(port_text)
    if not 1024 <= port <= 65535:
        raise SystemExit("invalid loopback port")
    server = RelayServer((host, port), Handler, ssl.create_default_context(), args.log)
    server.log(f"relay started listen={host}:{port} upstream={UPSTREAM}")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
