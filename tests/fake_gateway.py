"""A fake Hermes gateway: the private control socket (identify, session-ticket) and the loopback
/api/ws JSON-RPC endpoint with ticket subprotocols, enough for hermes_bridge.gateway."""
import base64
import hashlib
import json
import os
import socket
import socketserver
import struct
import threading
from pathlib import Path

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
LOCAL = "local-0123456789abcdef"
CATALOG = {
    "pairs": [["/status", "Show session info"]],
    "canon": {"/status": "/status", "/new": "/new", "/reset": "/new", "/q": "/queue", "/queue": "/queue"},
    "categories": [
        {"name": "Session", "pairs": [["/new", "Start a new session (usage: /new [name])"], ["/queue", "Queue a prompt"]]},
        {"name": "Info", "pairs": [["/status", "Show session info"], ["/new", "duplicate is dropped"], "not-a-pair"]},
        {"name": "User commands", "pairs": [["/deploy", "Run deploy.sh"]]},
    ],
    "skills": {"/arxiv": {}}, "plugin_commands": {"/weather": {}},
}


class FakeGateway:
    def __init__(self, root: Path, served=("default",)):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.instance = "inst-1"
        self.tickets, self.calls, self.ws_methods = set(), [], []
        self.state = "ready"
        self.served = served
        self.api_origin = None
        self.refuse = {}  # command -> (reason, detail)
        # Session-authority surface for the shared Bot Chat (shapes from gateway/session_controls.py):
        # each served profile's canonical "Bot Chat" id; delete a key to simulate a profile without one.
        self.bot_chats = {p: f"local-botchat-{p}" for p in served}
        self.ticket_profiles = {}
        self.ws_frames = []  # every request frame the gateway received (method + params)
        self.declined = []   # ids of server->client requests a client answered with an error
        self.server_requests = []  # server->client requests to send right after the next prompt.submit
        # Every attached connection, so another surface's turn (push_foreign_turn) reaches each viewer
        # of the session, as the gateway's event fanout does (gateway/session_events.py).
        self.conns = []
        self.foreign = None  # (session_id, generation, admission_id) of another surface's running turn
        self.seq = 100
        self.ring = []  # every session event pushed by push_foreign_turn, for session.events.since

    def homes(self):
        return [self.root if p == "default" else self.root / "profiles" / p for p in self.served]

    def start(self):
        fake = self

        class WS(socketserver.BaseRequestHandler):
            def handle(self):
                fake._ws(self.request)

        self.http = socketserver.ThreadingTCPServer(("127.0.0.1", 0), WS)
        self.http.daemon_threads = True
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.api_origin = f"http://127.0.0.1:{self.http.server_address[1]}"
        path = self.root / "gateway.sock"
        old = os.umask(0o177)
        try:
            self.ctl = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.ctl.bind(str(path))
        finally:
            os.umask(old)
        self.ctl.listen(8)
        threading.Thread(target=self._control_loop, daemon=True).start()

    def stop(self):
        self.http.shutdown()
        self.http.server_close()
        self.ctl.close()
        (self.root / "gateway.sock").unlink(missing_ok=True)

    # ---- control socket
    def _control_loop(self):
        while True:
            try:
                conn, _ = self.ctl.accept()
            except OSError:
                return
            with conn:
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                req = json.loads(data)
                self.calls.append(req["verb"])
                if req["verb"] == "identify":
                    res = {"kind": "hermes-gateway", "instance_id": self.instance, "runtime_protocol": 1, "state": self.state,
                           "api_origin": self.api_origin, "capabilities": ["session-authority-v1"],
                           "served_profiles": [{"profile_id": str(h), "home": str(h)} for h in self.homes()]}
                elif req["verb"] == "session-ticket":
                    p = req["params"]
                    assert p["instance_id"] == self.instance and p["purpose"] == "interactive", p
                    ticket = f"t{len(self.tickets) + len(self.ticket_profiles)}"
                    self.tickets.add(ticket)
                    self.ticket_profiles[ticket] = p["profile_id"]
                    res = {"ticket": ticket, "instance_id": self.instance, "profile_id": p["profile_id"], "expires_in_seconds": 30}
                else:
                    conn.sendall(json.dumps({"ok": False, "id": req.get("id")}).encode() + b"\n")
                    continue
                conn.sendall(json.dumps({"ok": True, "id": req.get("id"), "result": res}).encode() + b"\n")

    # ---- websocket
    def _ws(self, sock):
        data = b""
        while b"\r\n\r\n" not in data:
            data += sock.recv(4096)
        lines = data.decode().split("\r\n")
        headers = {k.lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)}
        protos = [p.strip() for p in headers.get("sec-websocket-protocol", "").split(",")]
        tickets = [p[len("hermes-gateway-ticket."):] for p in protos if p.startswith("hermes-gateway-ticket.")]
        if "hermes-gateway-v1" not in protos or len(tickets) != 1 or tickets[0] not in self.tickets:
            sock.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        self.tickets.discard(tickets[0])  # single use
        conn = {"profile": self._profile_of(self.ticket_profiles.get(tickets[0])), "subscribed": set(), "turn": None,
                "sock": sock, "lock": threading.Lock()}
        self.conns.append(conn)
        accept = base64.b64encode(hashlib.sha1((headers["sec-websocket-key"] + GUID).encode()).digest()).decode()
        sock.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\nSec-WebSocket-Protocol: hermes-gateway-v1\r\n\r\n").encode())
        _send(sock, json.dumps({"jsonrpc": "2.0", "method": "event", "params": {"type": "gateway.ready"}}))
        _send(sock, b"", opcode=0x9)  # a ping the client must answer
        while True:
            msg = _recv(sock)
            if msg is None:
                return
            req = json.loads(msg)
            if "method" not in req:  # a client's answer to a server->client request
                if "error" in req:
                    self.declined.append(req.get("id"))
                continue
            self.ws_methods.append(req["method"])
            self.ws_frames.append({"method": req["method"], "params": req.get("params")})
            conn["after"] = []
            answer = self._session_answer(conn, req["method"], req.get("params") or {})
            if answer is None:
                answer = self._answer(req["method"], req["params"])
            with conn["lock"]:
                _send(sock, json.dumps({"jsonrpc": "2.0", "method": "event", "params": {"type": "noise"}}))
                _send(sock, json.dumps({"jsonrpc": "2.0", "id": req["id"], **answer}), split=True)
                for frame in conn["after"]:
                    _send(sock, json.dumps(frame))
            for frame in conn.pop("broadcast", []):
                self._broadcast(conn["profile"], frame)

    def _broadcast(self, profile, params):
        """One session event to every connection of *profile* attached to the session (the fanout)."""
        frame = json.dumps({"jsonrpc": "2.0", "method": "event", "params": params})
        for conn in list(self.conns):
            if conn["profile"] == profile and params.get("session_id") in conn["subscribed"]:
                try:
                    with conn["lock"]:
                        _send(conn["sock"], frame)
                except OSError:
                    pass

    def _stamped(self, kind, payload, sid, **stamp):
        self.seq += 1
        params = {"type": kind, "session_id": sid, "payload": payload, "replay_epoch": "e1", "seq": self.seq, **stamp}
        self.ring.append(params)
        return params

    def push_foreign_turn(self, profile="default", text="hello from the desktop", approval=True, finish=False):
        """Another surface (Desktop) sends a turn into the profile's Bot Chat: its pending row is published
        (session.info, gateway/session_authority.py _publish_pending, with the inventory keys a
        publish_local_session_info frame also carries), then its execution frames stream, stamped with
        its admission id and generation (SessionEvents.publish)."""
        sid, gen, adm = self.bot_chats[profile], 6, "adm-desktop-1"
        self.foreign = (sid, gen, adm)
        self.foreign_open = {"pending": [], "prompts": []}
        stamp = {"execution_generation": gen, "admission_id": adm, "authority_epoch": 1}
        row = {"admission_id": adm, "input_id": "desktop-sub-1", "text": text, "status": "started", "outcome": None,
               "execution_generation": gen, "sequence": 9, "authority_epoch": 1, "ref": {"profile_id": "p", "session_id": sid},
               "controls": [], "steering": False, "client": {"name": "hermes-desktop", "kind": "desktop"},
               "automation": False, "display_kind": None}
        frames = [self._stamped("session.info", {"stored_session_id": sid, "pending": [row], "running": True,
                                                 "execution_generation": gen, "revision": 3, "queue_held": False,
                                                 "desktop_protocol": "hermes-gateway-v1", "system_prompt": "SECRET PERSONA",
                                                 "tools": ["terminal"], "credential_hint": "sk-...", "cwd": "/srv/x"}, sid),
                  self._stamped("message.start", {"turn_id": "turn-d1"}, sid, **stamp),
                  self._stamped("message.delta", {"text": "Desk", "turn_id": "turn-d1"}, sid, **stamp),
                  self._stamped("tool.start", {"tool_id": "d1", "name": "terminal", "preview": "make"}, sid, **stamp),
                  self._stamped("tool.complete", {"tool_id": "d1", "name": "terminal", "summary": "ok"}, sid, **stamp),
                  self._stamped("message.delta", {"text": "top", "turn_id": "turn-d1"}, sid, **stamp)]
        if approval:
            frames.append(self._stamped("approval.request", {"kind": "approval", "prompt_id": "p-desk",
                                                             "execution_generation": gen, "command": "make deploy",
                                                             "description": "", "choices": ["once", "deny"]}, sid, **stamp))
        self.foreign_open = {"pending": [{k: v for k, v in row.items()}], "prompts": [
            {"kind": "approval", "prompt_id": "p-desk", "execution_generation": gen, "command": "make deploy",
             "description": "", "choices": ["once", "deny"]}] if approval else []}
        if finish:
            self.foreign, self.foreign_open = None, {"pending": [], "prompts": []}
            frames.append(self._stamped("message.complete", {"text": "Desktop", "status": "complete"}, sid, **stamp))
        for params in frames:
            self._broadcast(profile, params)

    def _profile_of(self, profile_id):
        for name, home in zip(self.served, self.homes()):
            if str(home) == profile_id:
                return name
        return None

    # The canonical session surface, enough for the shared Bot Chat: title lookup, stored transcript,
    # attach (resume), admission (prompt.submit) with streamed events, approvals and interrupt.
    def _session_answer(self, conn, method, params):
        def refuse(reason):
            return {"error": {"code": 4001, "message": reason, "data": {"reason": reason}}}

        def event(kind, payload, sid, seq=None, **stamp):  # sequenced like every other session frame
            return {"jsonrpc": "2.0", "method": "event", "params": self._stamped(kind, payload, sid, **stamp)}

        bot = self.bot_chats.get(conn["profile"])
        if method == "session.list":
            if params.get("title") != "Bot Chat":
                return {"result": {"sessions": [], "scope": "live"}}
            rows = [{"session_id": bot, "id": bot, "resolved_id": bot, "title": "Bot Chat", "root_title": "Bot Chat",
                     "source": "local", "started_at": 1.0, "message_count": 3, "running": False}] if bot else []
            return {"result": {"sessions": rows, "scope": "stored"}}
        if method == "session.transcript":
            if params.get("session_id") != bot:
                return refuse("not_found")
            rows = [{"row_kind": "message", "role": "user", "text": "hello from desktop", "timestamp": 10.0, "row_id": 1},
                    {"row_kind": "message", "role": "tool", "name": "terminal", "timestamp": 11.0},
                    {"row_kind": "message", "role": "assistant", "text": "hi there", "timestamp": 12.0, "row_id": 2},
                    {"row_kind": "compaction", "role": "user", "text": "[handoff]", "timestamp": 13.0}]
            return {"result": {"session_id": bot, "rows": rows, "next_cursor": None, "reset": False}}
        if method == "session.resume":
            target = bot if params.get("title") == "Bot Chat" else params.get("session_id")
            if not target or target != bot:
                return refuse("not_found")
            conn["subscribed"].add(target)
            live = getattr(self, "foreign_open", None) or {"pending": [], "prompts": []}
            return {"result": {"session_id": target, "stored_session_id": target, "messages": [
                {"role": "user", "text": "hello from desktop", "timestamp": 10.0}], "message_count": 1,
                "running": bool(self.foreign), "authority_epoch": 1, "replay_epoch": "e1", "last_sequence": self.seq,
                "subscription_id": "sub-1", "revision": 1, "execution_generation": self.foreign[1] if self.foreign else 4,
                "pending": live["pending"], "prompts": live["prompts"], "info": {"desktop_protocol": "hermes-gateway-v1"}}}
        if method == "prompt.submit":
            sid = params.get("session_id")
            if sid not in conn["subscribed"]:
                return refuse("permission_denied")
            gen, adm = 5, "adm-" + str(params.get("submission_id"))
            conn["turn"] = (sid, gen, adm)
            stamp = {"execution_generation": gen, "admission_id": adm}
            after = [event("message.start", {}, sid, seq=1, **stamp),
                     event("message.delta", {"text": "Hel"}, sid, seq=2, **stamp),
                     event("message.delta", {"text": "lo"}, sid, seq=3, **stamp),
                     event("tool.start", {"tool_id": "t1", "name": "terminal", "preview": "ls"}, sid, seq=4, **stamp),
                     event("message.delta", {"text": "x"}, "local-some-other-session", seq=1)]
            for request in self.server_requests:
                after.append({"jsonrpc": "2.0", "id": request["id"], "method": request["method"],
                              "params": {"session_id": sid, **request.get("params", {})}})
            if "approve" in str(params.get("text")):
                after.append(event("approval.request", {"kind": "approval", "prompt_id": "p-1", "execution_generation": gen,
                                                        "command": "rm -rf build", "description": "", "choices": ["once", "deny"]},
                                   sid, seq=5, **stamp))
            else:
                after.append(event("message.complete", {"text": "Hello", "status": "complete"}, sid, seq=5, **stamp))
            conn["after"] = after
            return {"result": {"admission_id": adm, "ref": {"profile_id": "p", "session_id": sid}, "sequence": 1,
                               "status": "started", "outcome": None, "authority_epoch": 1, "execution_generation": gen}}
        if method in ("approval.respond", "clarify.respond") and self.foreign \
                and params.get("execution_generation") == self.foreign[1]:
            sid, gen, adm = self.foreign
            stamp = {"execution_generation": gen, "admission_id": adm}
            conn["broadcast"] = [self._stamped(method.split(".")[0] + ".settled", {"prompt_id": params.get("prompt_id"),
                                                                                  "execution_generation": gen}, sid, **stamp),
                                 self._stamped("message.complete", {"text": "Desktop done", "status": "complete"}, sid, **stamp)]
            self.foreign, self.foreign_open = None, {"pending": [], "prompts": []}
            return {"result": {"status": "resolved"}}
        if method == "session.events.since":
            last = params.get("last_sequence", 0)
            if params.get("replay_epoch") not in (None, "e1"):
                return {"result": {"events": [], "snapshot_required": True, "truncated": True, "replay_epoch": "e1",
                                   "latest_seq": self.seq}}
            return {"result": {"events": [e for e in self.ring if e["seq"] > last], "snapshot_required": False,
                               "truncated": False, "replay_epoch": "e1", "latest_seq": self.seq}}
        if method in ("approval.respond", "clarify.respond"):
            if not conn["turn"] or params.get("execution_generation") != conn["turn"][1]:
                return refuse("stale_generation")
            sid, gen, adm = conn["turn"]
            stamp = {"execution_generation": gen, "admission_id": adm}
            conn["after"] = [event(method.split(".")[0] + ".settled", {"prompt_id": params.get("prompt_id"),
                                                                      "execution_generation": gen}, sid, seq=6, **stamp),
                             event("message.complete", {"text": "Hello, done", "status": "complete"}, sid, seq=7, **stamp)]
            return {"result": {"status": "resolved"}}
        if method == "session.interrupt":
            if not conn["turn"]:
                return refuse("stale_generation")
            sid, gen, adm = conn["turn"]
            conn["after"] = [event("message.complete", {"text": "", "status": "interrupted"}, sid, seq=8,
                                   execution_generation=gen, admission_id=adm)]
            return {"result": {"ref": {"profile_id": "p", "session_id": sid}, "instance_id": self.instance,
                               "authority_epoch": 1, "revision": 2, "execution_generation": gen, "execution_state": "idle"}}
        if method in ("ping", "gateway.ping"):
            return {"result": {"pong": True}}
        if method == "client.capabilities":
            return {"result": {}}
        return None

    def _answer(self, method, params):
        if method == "commands.catalog":
            return {"result": CATALOG}
        if method == "slash.exec":
            cmd = params["command"]
            name = cmd.split()[0].lstrip("/")
            if params["session_id"] != LOCAL:
                return {"error": {"code": 4001, "message": "not_found", "data": {"reason": "not_found"}}}
            if name in self.refuse:
                reason, detail = self.refuse[name]
                return {"error": {"code": 4001, "message": reason, "data": {"reason": reason, **({"detail": detail} if detail else {})}}}
            if name == "plan":
                return {"result": {"type": "send", "message": "[/plan] plan it: " + cmd[6:]}}
            return {"result": {"type": "exec", "output": f"ran {cmd}" + ("x" * 70000 if name == "big" else "")}}
        return {"error": {"code": 4001, "message": "unknown_method", "data": {"reason": "unknown_method"}}}


def _send(sock, payload, opcode=0x1, split=False):
    payload = payload.encode() if isinstance(payload, str) else payload
    chunks = [payload[: len(payload) // 2], payload[len(payload) // 2:]] if split and len(payload) > 1 else [payload]
    for i, chunk in enumerate(chunks):
        op = opcode if i == 0 else 0x0
        fin = 0x80 if i == len(chunks) - 1 else 0
        n = len(chunk)
        head = bytes([fin | op]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack("!H", n) if n < 65536 else bytes([127]) + struct.pack("!Q", n))
        sock.sendall(head + chunk)


def _recv(sock):
    def take(n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf += chunk
        return buf
    try:
        while True:
            b0, b1 = take(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", take(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", take(8))[0]
            assert b1 & 0x80, "client frames must be masked"
            mask = take(4)
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(take(n)))
            op = b0 & 0x0F
            if op == 0x8:
                return None
            if op == 0xA:
                continue
            return payload.decode()
    except (EOFError, OSError):
        return None
