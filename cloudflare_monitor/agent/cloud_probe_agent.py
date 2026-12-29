#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""YOLO external-monitor reporter. Standard library for the default HTTPS transport.

Each loop executes an actual HTTP check, then reports that result (success or
failure) to the Cloudflare Worker. The bearer token is read from the local
config and is never placed in logs or command-line arguments.

An optional ``"transport": "http3"`` uses the aioquic dependency (vendored on
hosts where TCP/SNI to workers.dev is blocked, but UDP/443 works). The local
HTTP check still uses the standard library.
"""
from __future__ import annotations

import argparse
import http.client
import ipaddress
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
    transport = raw.get("transport", "https")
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
    http3_addresses = []
    if transport not in ("https", "http3"):
        raise ValueError("transport 需为 https 或 http3")
    if transport == "http3":
        if not endpoint.startswith("https://"):
            raise ValueError("http3 上报端点必须是 https://…/ingest")
        addresses = raw.get("http3_addresses")
        if not isinstance(addresses, list) or not 1 <= len(addresses) <= 8:
            raise ValueError("http3_addresses 需为 1–8 个固定 IP 地址")
        for address in addresses:
            try:
                parsed_address = str(ipaddress.ip_address(address))
            except ValueError as exc:
                raise ValueError("http3_addresses 含无效 IP 地址") from exc
            if parsed_address not in http3_addresses:
                http3_addresses.append(parsed_address)
    return {"endpoint": endpoint, "token": token, "probe_id": probe_id, "check_url": check_url,
            "tcp_port": tcp_target,
            "interval_seconds": interval, "request_timeout_seconds": timeout,
            "transport": transport, "http3_addresses": http3_addresses}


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
    if config.get("transport") == "http3":
        status, body = _report_http3(config, data)
        _accept_report(config, status, body)
        return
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


def _http3_exchange(endpoint: str, addresses: list[str], data: bytes, headers: list[tuple[str, str]],
                    server_name: str, timeout: float):
    """POST over QUIC/HTTP3, connecting to a pinned Cloudflare anycast address.

    The certificate is still verified against the endpoint hostname (SNI).
    aioquic is imported lazily so probes using the ordinary HTTPS transport
    keep their standard-library-only runtime.
    """
    import asyncio
    import ssl as _ssl
    vendor = Path(__file__).resolve().parent / "vendor"
    if vendor.is_dir() and str(vendor) not in sys.path:
        sys.path.insert(0, str(vendor))
    from aioquic.asyncio import QuicConnectionProtocol, connect
    from aioquic.h3.connection import H3Connection
    from aioquic.h3.events import DataReceived, HeadersReceived
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.events import ProtocolNegotiated

    target = urllib.parse.urlsplit(endpoint)
    port = target.port or 443
    path = urllib.parse.urlunsplit(("", "", target.path or "/", target.query, ""))

    class Exchange(QuicConnectionProtocol):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._http = None
            self._status = None
            self._body = bytearray()
            self._done = asyncio.get_running_loop().create_future()

        def quic_event_received(self, event):
            if isinstance(event, ProtocolNegotiated):
                self._http = H3Connection(self._quic)
            if self._http is not None:
                for h3_event in self._http.handle_event(event):
                    if isinstance(h3_event, HeadersReceived):
                        for key, value in h3_event.headers:
                            if key == b":status" and self._status is None:
                                try:
                                    self._status = int(value)
                                except ValueError:
                                    self._status = 0
                        if h3_event.stream_ended and not self._done.done():
                            self._done.set_result(None)
                    elif isinstance(h3_event, DataReceived):
                        if len(self._body) + len(h3_event.data) <= 4096:
                            self._body.extend(h3_event.data)
                        else:
                            # Never buffer an unexpectedly large response.
                            self._status = 0
                        if h3_event.stream_ended and not self._done.done():
                            self._done.set_result(None)

        async def post(self):
            stream_id = self._quic.get_next_available_stream_id()
            self._http.send_headers(stream_id, [
                (b":method", b"POST"),
                (b":scheme", b"https"),
                (b":authority", server_name.encode("ascii")),
                (b":path", path.encode("ascii")),
            ] + [(key.lower().encode("ascii"), value.encode("utf-8")) for key, value in headers], end_stream=False)
            self._http.send_data(stream_id, data, end_stream=True)
            self.transmit()
            await self._done
            return self._status or 0, bytes(self._body)

    async def attempt(address: str):
        configuration = QuicConfiguration(
            is_client=True,
            server_name=server_name,
            alpn_protocols=["h3"],
            verify_mode=_ssl.CERT_REQUIRED,
        )
        async with connect(address, port, configuration=configuration, create_protocol=Exchange,
                           wait_connected=True) as exchange:
            return await exchange.post()

    async def run():
        last_exc = None
        for address in addresses:
            try:
                return await attempt(address)
            except Exception as exc:
                last_exc = exc
        raise last_exc

    # One overall deadline covers handshake, request and response across retries.
    deadline = asyncio.wait_for(run(), timeout)
    return asyncio.run(deadline)


def _report_http3(config: dict, data: bytes) -> tuple[int, bytes]:
    target = urllib.parse.urlsplit(config["endpoint"])
    headers = [
        ("authorization", "Bearer " + config["token"]),
        ("content-type", "application/json"),
        ("accept", "application/json"),
        ("user-agent", USER_AGENT),
        ("content-length", str(len(data))),
    ]
    try:
        return _http3_exchange(config["endpoint"], config["http3_addresses"], data, headers,
                               target.hostname, config["request_timeout_seconds"])
    except Exception as exc:
        raise ProbeError("report_" + classify(exc))


def _accept_report(config: dict, status: int, body: bytes) -> None:
    if status != 200:
        raise ProbeError(f"report_http_{status}")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProbeError("report_protocol_error") from exc
    if not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("probe_id") != config["probe_id"]:
        raise ProbeError("report_ack")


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
    log.write(f"probe started id={config['probe_id']} interval={config['interval_seconds']}s check_url={config['check_url']} transport={config.get('transport', 'https')}")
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
