"""The shared Bot Chat relay: the phone's chat IS each profile's canonical "Bot Chat" session.

Hermes's API server refuses to run turns in a session another surface owns (409 permission_denied,
user-guide/features/api-server.md, "API sessions are their own sessions") and points such clients at
the gateway WebSocket (``prompt.submit`` on the shared session). Desktop, the Webapp and the TUI all
speak that protocol (``hermes-gateway-v1``, tui_gateway/contracts). This module lets the phone speak it
too, without exposing the gateway:

- The phone dials ``/v1/profiles/<p>/bot-chat/socket`` on the bridge with its bridge key.
- The bridge opens the gateway socket the way any local client does (gateway.py: control socket
  ``session-ticket``, ``interactive`` purpose, bound to that one profile) and resolves the profile's
  canonical chat by its exact title (``session.list {title: "Bot Chat", include_hidden: true}``, the
  lookup Desktop's bots plugin uses).
- Every frame is filtered (:class:`BotChatScope`): only the chat verbs, only on that session, and
  ``prompt.submit`` carries text only. Server->client requests (sudo, secret, batch clarify, desktop
  UI bridges) are declined here with -32601 so the agent fails fast; approvals and clarifications
  arrive as ``approval.request`` / ``clarify.request`` events and are answered with
  ``approval.respond`` / ``clarify.respond`` (gateway/session_pending_controls.py).

Standard library only. The phone side is a minimal RFC 6455 server (masked client frames required).
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import secrets
import socket
import struct
import threading
import time
from typing import Any, Callable, Optional

log = logging.getLogger("hermes_bridge")

WS_PROTOCOL = "hermes-gateway-v1"
BOT_CHAT_TITLE = "Bot Chat"
MAX_PHONE_MESSAGE = 1024 * 1024
MAX_PHONE_FRAGMENTS = 256  # frames per message; empty fragments would otherwise grow memory past the byte cap
PHONE_IDLE_SECONDS = 75   # no frame at all (pongs count) for this long: the phone is gone
PHONE_PING_SECONDS = 25   # keeps Android, Tailscale and the proxy from idling the socket out
MAX_PENDING = 256         # phone requests awaiting the gateway's answer on one socket
PENDING_SECONDS = 120     # an unanswered request is forgotten after this long (the app gives up at 20 s)
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# What the phone may send: method -> (allowed param keys, required keys). Everything else is refused
# here and never reaches Hermes. Key sets follow tui_gateway/contracts/canonical_sessions.py and
# canonical.py; they are deliberately narrower (no attachments: their paths are server paths; no
# model/prompt overrides; no rewind/truncation; no end_reason, which would close the conversation).
CLIENT_METHODS: dict[str, tuple[frozenset, frozenset]] = {
    "ping": (frozenset(), frozenset()),
    "gateway.ping": (frozenset(), frozenset()),
    "runtime.describe": (frozenset(), frozenset()),
    "client.capabilities": (frozenset({"client"}), frozenset({"client"})),
    "session.resume": (frozenset({"session_id", "title", "omit_messages", "display_projection"}), frozenset()),
    "session.transcript": (frozenset({"session_id", "cursor", "limit", "order"}), frozenset({"session_id"})),
    "session.events.since": (frozenset({"session_id", "last_sequence", "last_seen", "replay_epoch"}), frozenset({"session_id"})),
    "session.detach": (frozenset({"session_id", "subscription_id"}), frozenset({"session_id", "subscription_id"})),
    "prompt.submit": (frozenset({"session_id", "text", "submission_id"}), frozenset({"session_id", "text", "submission_id"})),
    "prompt.receipt": (frozenset({"session_id", "admission_id", "include_result"}), frozenset({"session_id", "admission_id"})),
    "session.interrupt": (frozenset({"session_id", "execution_generation", "hold_queue"}), frozenset({"session_id", "execution_generation"})),
    "session.steer": (frozenset({"session_id", "execution_generation", "text"}), frozenset({"session_id", "execution_generation", "text"})),
    "approval.respond": (frozenset({"session_id", "execution_generation", "prompt_id", "choice"}),
                         frozenset({"session_id", "execution_generation", "prompt_id", "choice"})),
    "clarify.respond": (frozenset({"session_id", "execution_generation", "prompt_id", "answer"}),
                        frozenset({"session_id", "execution_generation", "prompt_id", "answer"})),
}
_TEXT_LIMITS = {"text": 256 * 1024, "answer": 16 * 1024, "choice": 32, "submission_id": 255, "prompt_id": 255,
                "admission_id": 255, "subscription_id": 255, "replay_epoch": 255, "cursor": 4096, "order": 16}
# Connection-level events the phone needs; any other event without the Bot Chat's id is dropped.
GLOBAL_EVENTS = frozenset({"gateway.ready"})
# Session events relayed for the Bot Chat (tui_gateway/contracts/events.py and the authority's
# approval.request / clarify.request / *.settled, gateway/session_pending_controls.py). Others (session
# inventory with the system prompt, previews, terminals, pets, ...) stay on the server.
SESSION_EVENTS = frozenset({
    "message.start", "message.delta", "message.interim", "message.complete", "reasoning.available",
    "tool.start", "tool.complete", "tool.generating", "status.update", "error", "notice", "session.title",
    "session.replay_gap", "approval.request", "approval.settled", "approval.cancelled", "clarify.request",
    "clarify.settled", "todo.updated", "session.usage", "session.info"})
# ``session.info`` is how a viewer learns whose turn is whose: the owner publishes the pending admission
# rows on every admission and settlement (gateway/session_authority.py ``_publish_pending``), each with the
# submitting connection's ``input_id`` and ``client`` label. The classic CLI uses exactly these rows to
# paint another surface's turn under "── continued on Desktop ──" (hermes_cli/gateway_tools_notify.py
# ``viewer_turn_event``). The same event type also carries the session inventory
# (``publish_local_session_info``: system prompt, tools, cwd, credential hint), so only these keys pass.
_INFO_KEYS = ("stored_session_id", "pending", "running", "execution_generation", "queue_held", "revision",
              "desktop_protocol", "title")
_PENDING_KEYS = ("admission_id", "input_id", "text", "status", "outcome", "execution_generation", "sequence",
                 "client", "automation", "display_kind", "steering")


def _pending(rows: Any) -> list:
    return [{k: row[k] for k in _PENDING_KEYS if k in row} for row in rows if isinstance(row, dict)] \
        if isinstance(rows, list) else []


def _session_info(payload: Any) -> dict:
    out = {k: payload[k] for k in _INFO_KEYS if isinstance(payload, dict) and k in payload}
    if "pending" in out:
        out["pending"] = _pending(out["pending"])
    return out


def _trim_event(params: dict) -> dict:
    if params.get("type") == "session.info":
        return {**params, "payload": _session_info(params.get("payload"))}
    return params
# The snapshot fields a resume/events reply keeps; ``info`` is cut to its labels (the full inventory
# carries the system prompt, tool and MCP lists, cwd and a credential hint), and the server->client
# requests the phone never answers (``open_requests``, ``pending_connection``) are dropped.
_SNAPSHOT_INFO = ("desktop_protocol", "title", "model", "provider")
_SNAPSHOT_DROP = ("open_requests", "pending_connection")


def _error(rid: Any, code: int, reason: str, detail: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": reason, "data": {"reason": reason, "detail": detail}}}


class BotChatScope:
    """Frame policy for one phone connection: one profile, its Bot Chat's lineage ids.

    ``client_frame`` / ``gateway_frame`` return a verdict tuple: ``("forward", frame)``,
    ``("reply", frame_for_the_phone)``, ``("decline", frame_for_the_gateway)`` or ``("drop", None)``.
    """

    def __init__(self, profile: str, session_ids: set[str]):
        self.profile = profile
        self.session_ids = set(session_ids)
        # bridge-owned request id -> (phone's id, method, when sent), awaiting the gateway's answer. The
        # gateway only ever sees bridge ids, so a late answer to an expired request can't be matched to
        # a newer request that reused the phone's id (and skip that method's snapshot filtering).
        self._pending: dict[str, tuple[Any, str, float]] = {}
        self._next = 0
        self._lock = threading.Lock()
        self.clock = time.monotonic

    # ---- phone -> gateway
    def client_frame(self, frame: Any) -> tuple[str, Optional[dict]]:
        if not isinstance(frame, dict):
            return "drop", None
        rid = frame.get("id")
        if "method" not in frame:
            # An answer to a server->client request: the bridge declines those itself (gateway_frame),
            # so nothing from the phone settles one.
            return "drop", None
        method, params = frame.get("method"), frame.get("params", {})
        if not isinstance(rid, (str, int)) or isinstance(rid, bool) or (isinstance(rid, str) and not 0 < len(rid) <= 128):
            return "reply", _error(rid if isinstance(rid, (str, int)) else None, 4003, "bridge_denied", "Every request needs an id.")
        if not isinstance(method, str) or method not in CLIENT_METHODS:
            return "reply", _error(rid, -32601, "bridge_denied", f"The mobile bridge doesn't relay {str(method)[:64]!r}.")
        if not isinstance(params, dict):
            return "reply", _error(rid, 4003, "bridge_denied", "params must be an object.")
        allowed, required = CLIENT_METHODS[method]
        if set(params) - allowed or required - set(params):
            return "reply", _error(rid, 4003, "bridge_denied",
                                   f"{method} accepts only {', '.join(sorted(allowed)) or 'no parameters'} here.")
        problem = self._value_problem(method, params)
        if problem:
            return "reply", _error(rid, 4003, "bridge_denied", problem)
        if not self._in_scope(method, params):
            return "reply", _error(rid, 4003, "not_bot_chat", "The phone may only use this profile's Bot Chat.")
        with self._lock:
            now = self.clock()
            for stale in [k for k, (_, _, at) in self._pending.items() if now - at > PENDING_SECONDS]:
                del self._pending[stale]  # never answered: forget it so it can't wedge the socket
            if any(phone_id == rid for phone_id, _, _ in self._pending.values()):
                return "reply", _error(rid, 4003, "bridge_denied", "That request id is already in flight; use a new one.")
            if len(self._pending) >= MAX_PENDING:
                return "reply", _error(rid, 4003, "bridge_denied", "Too many requests in flight.")
            self._next += 1
            bridge_id = f"phone-{self._next}"
            self._pending[bridge_id] = (rid, method, now)
        return "forward", {"jsonrpc": "2.0", "id": bridge_id, "method": method, "params": params}

    def _value_problem(self, method: str, params: dict) -> Optional[str]:
        for key, value in params.items():
            if key in ("execution_generation", "last_sequence", "last_seen", "limit"):
                if type(value) is not int or value < 0:
                    return f"{key} must be a whole number."
            elif key in ("hold_queue", "include_result", "omit_messages", "display_projection"):
                if type(value) is not bool:
                    return f"{key} must be true or false."
            elif key == "client":
                if (not isinstance(value, dict) or set(value) - {"name", "version", "kind"}
                        or not isinstance(value.get("name"), str)
                        or not all(isinstance(v, str) and len(v) <= 64 for v in value.values())):
                    return "client must be {name, version?, kind?}."
            elif not isinstance(value, str) or (key != "session_id" and len(value) > _TEXT_LIMITS.get(key, 512)):
                return f"{key} must be a string within its size limit."
        if method == "prompt.submit" and not (params["text"].strip() and params["submission_id"]):
            return "prompt.submit needs text and a submission_id."
        return None

    def _in_scope(self, method: str, params: dict) -> bool:
        if method == "session.resume" and "title" in params:
            return params["title"] == BOT_CHAT_TITLE and not params.get("session_id")
        if "session_id" in params or method in ("session.resume",):
            return params.get("session_id") in self.session_ids
        return True

    # ---- gateway -> phone
    def gateway_frame(self, frame: Any) -> tuple[str, Optional[dict]]:
        if not isinstance(frame, dict):
            return "drop", None
        method = frame.get("method")
        if method is not None and "id" in frame:
            # A server->client request (sudo, secret, batch clarify, a desktop UI bridge): the phone
            # answers none of them. Declining fails the agent's wait at once (docs: programmatic-integration,
            # "Respond with a JSON-RPC error (-32601) for a method your host does not implement").
            return "decline", {"jsonrpc": "2.0", "id": frame["id"],
                               "error": {"code": -32601, "message": "not handled by the mobile client"}}
        if method == "event":
            params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
            sid = params.get("session_id")
            kind = params.get("type")
            if sid in self.session_ids and kind in SESSION_EVENTS:
                return "forward", {**frame, "params": _trim_event(params)}
            if not sid and kind in GLOBAL_EVENTS:
                return "forward", frame
            return "drop", None
        if method is not None:
            return "drop", None
        rid = frame.get("id")
        with self._lock:
            entry = self._pending.pop(rid, None) if isinstance(rid, str) else None
        if entry is None:
            return "drop", None  # the bridge's own lookup, an expired request, or nothing the phone asked for
        phone_id, asked, _ = entry
        frame = {**frame, "id": phone_id}
        result = frame.get("result")
        if asked in ("session.resume", "session.events.since") and isinstance(result, dict):
            # The owner resolves a lineage to its current tip (compression rotates it): learn it, since
            # it was reached from an id already in scope.
            for key in ("session_id", "stored_session_id"):
                if isinstance(result.get(key), str) and result[key]:
                    self.session_ids.add(result[key])
            result = {k: v for k, v in result.items() if k not in _SNAPSHOT_DROP}
            if isinstance(result.get("info"), dict):
                result["info"] = {k: result["info"][k] for k in _SNAPSHOT_INFO if k in result["info"]}
            if "pending" in result:
                result["pending"] = _pending(result["pending"])
            if asked == "session.events.since" and isinstance(result.get("events"), list):
                result["events"] = [_trim_event(e) for e in result["events"]
                                    if isinstance(e, dict) and e.get("type") in SESSION_EVENTS]
            frame = {**frame, "result": result}
        return "forward", frame


# ---------------------------------------------------------------------- phone-side WebSocket
def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()


def handshake_problem(headers: dict[str, str]) -> Optional[str]:
    """Why an upgrade request can't be accepted, or None. ``headers`` keys are lower-case."""
    if headers.get("upgrade", "").lower() != "websocket" or "upgrade" not in headers.get("connection", "").lower():
        return "upgrade_required"
    origin = headers.get("origin", "").strip().lower()
    if origin == "null" or origin.startswith(("http://", "https://")):
        # A browser page (any web origin, or an opaque one). Browsers can't send the bearer header on a
        # WebSocket, but refuse them outright anyway. The app names itself with a non-web origin:
        # React Native on Android adds a default https Origin unless one is given (WebSocketModule).
        return "origin_forbidden"
    if headers.get("sec-websocket-version") != "13":
        return "bad_websocket_version"
    try:
        if len(base64.b64decode(headers.get("sec-websocket-key", ""), validate=True)) != 16:
            return "bad_websocket_key"
    except ValueError:
        return "bad_websocket_key"
    offered = [p.strip() for p in headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
    if offered != [WS_PROTOCOL]:
        return "protocol_required"
    return None


class Closed(Exception):
    pass


class _Framed:
    """RFC 6455 framing over a blocking socket. ``masked``: this side masks what it sends (a client)."""

    def __init__(self, sock: socket.socket, reader=None, *, masked: bool, max_message: int):
        self.sock = sock
        self.reader = reader  # a buffered file over sock (the HTTP server's rfile), or None
        self.masked = masked
        self.max_message = max_message
        self._lock = threading.Lock()
        self.closed = False

    def _read(self, n: int) -> bytes:
        if self.reader is not None:
            data = self.reader.read(n)
            if data is None or len(data) < n:
                raise Closed()
            return data
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise Closed()
            buf.extend(chunk)
        return bytes(buf)

    def send(self, opcode: int, payload: bytes) -> None:
        n = len(payload)
        bit = 0x80 if self.masked else 0
        head = bytes([0x80 | opcode]) + (bytes([bit | n]) if n < 126 else bytes([bit | 126]) + struct.pack("!H", n)
                                          if n < 65536 else bytes([bit | 127]) + struct.pack("!Q", n))
        if self.masked:
            mask = secrets.token_bytes(4)
            payload = mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._lock:
            if self.closed and opcode != 0x8:
                raise Closed()
            self.sock.sendall(head + payload)

    def send_json(self, obj: Any) -> None:
        self.send(0x1, json.dumps(obj).encode())

    def read_message(self) -> bytes:
        parts, total = [], 0
        while True:
            b0, b1 = self._read(2)
            opcode, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            is_masked = bool(b1 & 0x80)
            if is_masked == self.masked:  # a server reads masked frames, a client unmasked ones
                raise Closed()
            if opcode >= 0x8 and (n > 125 or not b0 & 0x80):
                raise Closed()
            if opcode < 0x8 and (total + n > self.max_message or len(parts) >= MAX_PHONE_FRAGMENTS):
                raise Closed()
            mask = self._read(4) if is_masked else None
            payload = self._read(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise Closed()
            if opcode == 0x9:
                with contextlib.suppress(OSError, Closed):
                    self.send(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            total += n
            parts.append(payload)
            if b0 & 0x80:
                return b"".join(parts)

    def close(self, code: int = 1000) -> None:
        with self._lock:
            if self.closed:
                return
            self.closed = True
        with contextlib.suppress(OSError):
            self.send(0x8, struct.pack("!H", code))
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)


class ClientSocket(_Framed):
    """A minimal client for an already-upgraded socket (tests, tools)."""

    def __init__(self, sock: socket.socket):
        super().__init__(sock, masked=True, max_message=16 * 1024 * 1024)

    def recv_json(self, timeout: Optional[float] = None) -> Any:
        self.sock.settimeout(timeout)
        return json.loads(self.read_message())

    def close(self, code: int = 1000) -> None:
        super().close(code)
        self.sock.close()


class Relay:
    """One phone connection relayed to one gateway socket under a :class:`BotChatScope`."""

    def __init__(self, scope: BotChatScope, upstream, on_close: Optional[Callable[[], None]] = None):
        self.scope = scope
        self.upstream = upstream  # gateway._WebSocket, already persisted
        self.protocol = WS_PROTOCOL
        self._done = threading.Event()
        self._on_close = on_close
        self._released = threading.Lock()

    def abort(self) -> None:
        """Close the gateway side and free the socket's slot (the upgrade failed, or the relay ended)."""
        self._done.set()
        try:
            with contextlib.suppress(OSError):
                self.upstream.close()
        finally:
            if self._on_close is not None and self._released.acquire(blocking=False):
                self._on_close()

    def run(self, sock: socket.socket, reader) -> None:
        phone = _Framed(sock, reader, masked=False, max_message=MAX_PHONE_MESSAGE)
        sock.settimeout(PHONE_IDLE_SECONDS)
        down = threading.Thread(target=self._downstream, args=(phone,), daemon=True)
        down.start()
        keepalive = threading.Thread(target=self._keepalive, args=(phone,), daemon=True)
        keepalive.start()
        try:
            self._upstream_pump(phone)
        finally:
            self._done.set()
            phone.close()
            self.abort()
            down.join(timeout=5)
            log.info("bot chat relay for profile %s closed", self.scope.profile)

    def _upstream_pump(self, phone: _Framed) -> None:
        while not self._done.is_set():
            try:
                raw = phone.read_message()
            except (Closed, OSError, socket.timeout):
                return
            try:
                frame = json.loads(raw)
            except ValueError:
                continue
            verdict, out = self.scope.client_frame(frame)
            try:
                if verdict == "forward":
                    self.upstream.send_text(json.dumps(out).encode())
                elif verdict == "reply":
                    phone.send_json(out)
            except (Closed, OSError):
                return

    def _downstream(self, phone: _Framed) -> None:
        from .gateway import GatewayUnavailable
        try:
            while not self._done.is_set():
                raw = self.upstream.read_message()
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                verdict, out = self.scope.gateway_frame(frame)
                if verdict == "forward":
                    phone.send_json(out)
                elif verdict == "decline":
                    self.upstream.send_text(json.dumps(out).encode())
        except (GatewayUnavailable, Closed, OSError):
            pass
        finally:
            self._done.set()
            phone.close(1011 if not phone.closed else 1000)

    def _keepalive(self, phone: _Framed) -> None:
        while not self._done.wait(PHONE_PING_SECONDS):
            try:
                phone.send(0x9, b"")
            except (Closed, OSError):
                return
