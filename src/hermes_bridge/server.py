"""Threaded stdlib HTTP server around :class:`hermes_bridge.app.Bridge`."""
from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from .app import MAX_BODY, Bridge
from .relay import accept_key

log = logging.getLogger("hermes_bridge")


def make_handler(bridge: Bridge):
    class Handler(BaseHTTPRequestHandler):
        server_version = "hermes-bridge"
        sys_version = ""
        protocol_version = "HTTP/1.1"
        timeout = 30  # seconds per socket read: a client that stalls mid-request can't pin a thread

        def _dispatch(self, method: str) -> None:
            parts = urlsplit(self.path)
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0:  # rfile.read(-1) would read until the client closes
                return self._send(400, {"error": {"code": "bad_length", "message": "Invalid Content-Length."}})
            if length > MAX_BODY:
                return self._send(413, {"error": {"code": "body_too_large", "message": "Body too large."}})
            body = self.rfile.read(length) if length else b""
            headers = {k.lower(): v for k, v in self.headers.items()}
            pairs = parse_qsl(parts.query, keep_blank_values=bridge.cfg.mobile_scope)
            query = dict(pairs)
            if bridge.cfg.mobile_scope and len(query) != len(pairs):
                return self._send(400, {"error": {"code": "invalid_query", "message": "Duplicate query parameters are not allowed."}})
            status, payload = bridge.handle(method, parts.path, query, headers, body)
            if status == 101:
                return self._upgrade(payload, headers)
            if headers.get("upgrade"):  # a refused WebSocket upgrade: the client won't send another request
                self.close_connection = True
            self._send(status, payload)

        def _upgrade(self, relay, headers) -> None:
            """Switch to the WebSocket the bridge accepted (relay.Relay) and relay until either side closes."""
            self.close_connection = True
            try:
                self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                                  f"Sec-WebSocket-Accept: {accept_key(headers['sec-websocket-key'])}\r\n"
                                  f"Sec-WebSocket-Protocol: {relay.protocol}\r\n\r\n").encode())
                self.wfile.flush()
            except OSError:
                relay.abort()  # the phone left before the upgrade: free the gateway socket and its slot
                return
            relay.run(self.connection, self.rfile)

        def _send(self, status: int, payload) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            retry = payload.get("error", {}).get("retry_after") if isinstance(payload, dict) and isinstance(payload.get("error"), dict) else None
            if status == 429 and isinstance(retry, int):
                self.send_header("Retry-After", str(retry))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        do_GET = lambda self: self._dispatch("GET")        # noqa: E731
        do_POST = lambda self: self._dispatch("POST")      # noqa: E731
        do_PUT = lambda self: self._dispatch("PUT")        # noqa: E731
        do_DELETE = lambda self: self._dispatch("DELETE")  # noqa: E731

        def log_message(self, fmt, *args):  # never log headers (they carry the key)
            log.info("%s %s", self.command, urlsplit(self.path).path)

    return Handler


def serve(bridge: Bridge) -> None:
    httpd = ThreadingHTTPServer((bridge.cfg.host, bridge.cfg.port), make_handler(bridge))
    httpd.daemon_threads = True
    log.info("hermes-bridge listening on %s:%s -> %s", bridge.cfg.host, bridge.cfg.port, bridge.cfg.dashboard_url)
    httpd.serve_forever()
