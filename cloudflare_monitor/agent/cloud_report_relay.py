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
import asyncio
import ipaddress
import json
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UPSTREAM = "https://yolo-status.sheepxray.workers.dev"
MAX_REPORT_BYTES = 4096
PREFIX = "/yolo-status"
REPORT_PATH = "/monitor-ingest"
MAX_UPSTREAM_BYTES = 8 * 1024 * 1024


def http3_request(url: str, addresses: list[str], method: str, headers: dict[str, str],
                  body: bytes | None, timeout: float, vendor: str | None) -> tuple[int, dict[str, str], bytes]:
    """Exchange one HTTP request with the fixed HTTPS origin over QUIC/HTTP3.

    The relay sits on hosts where ordinary HTTPS to workers.dev is reset or
    times out. aioquic is loaded only for this opt-in transport, so the
    original standard-library relay remains available for direct deployments.
    """
    if vendor and vendor not in sys.path:
        sys.path.insert(0, vendor)
    from aioquic.asyncio import QuicConnectionProtocol, connect
    from aioquic.h3.connection import H3Connection
    from aioquic.h3.events import DataReceived, HeadersReceived
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.events import ProtocolNegotiated

    target = urllib.parse.urlsplit(url)
    if target.scheme != "https" or not target.hostname:
        raise ValueError("HTTP/3 upstream must be an HTTPS URL")
    port = target.port or 443
    authority = target.hostname if port == 443 else f"{target.hostname}:{port}"
    path = urllib.parse.urlunsplit(("", "", target.path or "/", target.query, ""))
    request_headers = [
        (key.lower().encode("ascii"), value.encode("utf-8"))
        for key, value in headers.items()
        if key.lower() not in ("host", "connection", "transfer-encoding", "content-length")
    ]

    class Exchange(QuicConnectionProtocol):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._http = None
            self._status = 0
            self._headers: dict[str, str] = {}
            self._body = bytearray()
            self._done = asyncio.get_running_loop().create_future()

        def quic_event_received(self, event):
            if isinstance(event, ProtocolNegotiated):
                self._http = H3Connection(self._quic)
            if self._http is None:
                return
            for h3_event in self._http.handle_event(event):
                if isinstance(h3_event, HeadersReceived):
                    for key, value in h3_event.headers:
                        if key == b":status":
                            self._status = int(value)
                        elif not key.startswith(b":"):
                            self._headers[key.decode("ascii").lower()] = value.decode("latin-1")
                    if h3_event.stream_ended and not self._done.done():
                        self._done.set_result(None)
                elif isinstance(h3_event, DataReceived):
                    if len(self._body) + len(h3_event.data) > MAX_UPSTREAM_BYTES:
                        if not self._done.done():
                            self._done.set_exception(ValueError("upstream response too large"))
                        return
                    self._body.extend(h3_event.data)
                    if h3_event.stream_ended and not self._done.done():
                        self._done.set_result(None)

        async def request(self):
            stream_id = self._quic.get_next_available_stream_id()
            self._http.send_headers(stream_id, [
                (b":method", method.encode("ascii")),
                (b":scheme", b"https"),
                (b":authority", authority.encode("ascii")),
                (b":path", path.encode("ascii")),
            ] + request_headers, end_stream=body is None)
            if body is not None:
                self._http.send_data(stream_id, body, end_stream=True)
            self.transmit()
            await self._done
            return self._status, self._headers, bytes(self._body)

    async def attempt(address: str):
        configuration = QuicConfiguration(
            is_client=True,
            server_name=target.hostname,
            alpn_protocols=["h3"],
            verify_mode=ssl.CERT_REQUIRED,
        )
        async with connect(address, port, configuration=configuration, create_protocol=Exchange,
                           wait_connected=True) as exchange:
            return await exchange.request()

    async def run():
        last_error = None
        for address in addresses:
            try:
                return await attempt(address)
            except Exception as exc:
                last_error = exc
        raise last_error

    return asyncio.run(asyncio.wait_for(run(), timeout))


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, ssl_context, log_path, transport="https",
                 http3_addresses=(), vendor=None):
        super().__init__(address, handler)
        self.ssl_context = ssl_context
        self.log_path = log_path
        self.transport = transport
        self.http3_addresses = list(http3_addresses)
        self.vendor = vendor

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
        started = time.monotonic()
        try:
            if self.server.transport == "http3":
                status, response_headers, payload = http3_request(
                    UPSTREAM + upstream_path, self.server.http3_addresses, method, headers, body, 15,
                    self.server.vendor)
            else:
                req = urllib.request.Request(UPSTREAM + upstream_path, data=body, method=method, headers=headers)
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=self.server.ssl_context)
                )
                try:
                    with opener.open(req, timeout=15) as upstream:
                        status = upstream.status
                        response_headers = upstream.headers
                        payload = upstream.read(MAX_UPSTREAM_BYTES)
                except urllib.error.HTTPError as exc:
                    status = int(exc.code)
                    response_headers = exc.headers
                    try:
                        payload = exc.read(MAX_UPSTREAM_BYTES)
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
        # urllib headers are case-insensitive; the HTTP/3 client stores lowercase names.
        content_type = (response_headers.get("Content-Type")
                        or response_headers.get("content-type") or "application/octet-stream")
        self.send_header("Content-Type", content_type)
        cache_control = response_headers.get("Cache-Control") or response_headers.get("cache-control")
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
    parser.add_argument("--transport", choices=("https", "http3"), default="https")
    parser.add_argument("--http3-addresses", nargs="+", default=[])
    parser.add_argument("--vendor", help="optional directory containing aioquic")
    args = parser.parse_args()
    host, port_text = args.listen.rsplit(":", 1)
    if host != "127.0.0.1":
        raise SystemExit("relay must bind to IPv4 loopback only")
    port = int(port_text)
    if not 1024 <= port <= 65535:
        raise SystemExit("invalid loopback port")
    addresses = []
    for value in args.http3_addresses:
        parsed = ipaddress.ip_address(value)
        if parsed.version != 4 or str(parsed) not in addresses:
            if parsed.version != 4:
                raise SystemExit("HTTP/3 upstream addresses must be IPv4")
            addresses.append(str(parsed))
    if not 1 <= len(addresses) <= 8:
        raise SystemExit("provide 1–8 HTTP/3 upstream addresses")
    if args.transport == "http3" and not args.vendor:
        raise SystemExit("--vendor is required for HTTP/3")
    server = RelayServer((host, port), Handler, ssl.create_default_context(), args.log,
                         args.transport, addresses, args.vendor)
    server.log(f"relay started listen={host}:{port} upstream={UPSTREAM} transport={args.transport}")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
