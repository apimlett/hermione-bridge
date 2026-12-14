"""The shared Bot Chat: the phone's chat is each profile's canonical "Bot Chat" session, reached through
Hermes's gateway WebSocket (hermes-gateway-v1) with the bridge as an authenticated, scoped relay.

Fake gateway only (tests/fake_gateway.py); these results are client/relay behaviour, not live Hermes.
"""
import base64
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_dashboard import TOKEN  # noqa: E402
from fake_gateway import FakeGateway  # noqa: E402
from hermes_bridge.app import Bridge  # noqa: E402
from hermes_bridge.config import ConfigError, load  # noqa: E402
from hermes_bridge.relay import BotChatScope  # noqa: E402
from hermes_bridge.server import make_handler  # noqa: E402

KEY = "bridge-key-" + "c" * 32
BOT = "local-botchat-default"


def _env(d, **extra):
    return {"HERMES_BRIDGE_DASHBOARD_URL": "http://127.0.0.1:9", "HERMES_BRIDGE_KEY_FILE": str(d / "key"),
            "HERMES_BRIDGE_DASHBOARD_TOKEN_FILE": str(d / "token"), "HERMES_BRIDGE_HERMES_HOME": str(d / "hermes"),
            "HERMES_BRIDGE_TIMEOUT": "5", **extra}


class ScopePolicyTest(unittest.TestCase):
    """The relay's frame policy, without sockets."""

    def setUp(self):
        self.scope = BotChatScope("default", {BOT})
        self.ids = {}  # phone id -> the bridge-owned id the gateway saw for its latest forward

    def client(self, method, params=None, rid="c1"):
        verdict = self.scope.client_frame({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        if verdict[0] == "forward":
            self.ids[rid] = verdict[1]["id"]
        return verdict

    def gid(self, rid):
        """The id the gateway answers with: the bridge's id for a forwarded request."""
        return self.ids.get(rid, rid)

    def assertDenied(self, verdict, reason="bridge_denied"):
        self.assertEqual(verdict[0], "reply", verdict)
        self.assertEqual(verdict[1]["error"]["data"]["reason"], reason)

    def test_only_the_chat_methods_reach_the_gateway(self):
        for method in ("shell.exec", "config.set", "session.mutate", "session.create", "session.list", "slash.exec",
                       "command.dispatch", "reload.env", "process.kill", "session.prune", "prompt.background",
                       "image.attach_bytes", "file.attach", "cron.submit", "bot_relay.deliver", "llm.oneshot"):
            with self.subTest(method=method):
                self.assertDenied(self.client(method, {"session_id": BOT}))
        self.assertEqual(self.client("prompt.submit", {"session_id": BOT, "text": "hi", "submission_id": "k1"})[0], "forward")

    def test_every_session_method_is_bound_to_the_bot_chat(self):
        calls = [("prompt.submit", {"text": "hi", "submission_id": "k"}), ("session.resume", {}),
                 ("session.transcript", {}), ("session.events.since", {"last_sequence": 0}),
                 ("session.interrupt", {"execution_generation": 1}), ("session.steer", {"execution_generation": 1, "text": "x"}),
                 ("approval.respond", {"execution_generation": 1, "prompt_id": "p", "choice": "once"}),
                 ("clarify.respond", {"execution_generation": 1, "prompt_id": "p", "answer": "a"}),
                 ("prompt.receipt", {"admission_id": "a"}), ("session.detach", {"subscription_id": "s"})]
        for i, (method, params) in enumerate(calls):
            with self.subTest(method=method):
                self.assertDenied(self.client(method, {**params, "session_id": "local-another-chat"}, rid=f"x{i}"), "not_bot_chat")
                self.assertEqual(self.client(method, {**params, "session_id": BOT}, rid=f"c{i}")[0], "forward")

    def test_resume_by_title_is_only_the_bot_chat(self):
        self.assertEqual(self.client("session.resume", {"title": "Bot Chat"})[0], "forward")
        self.assertDenied(self.client("session.resume", {"title": "Secrets"}), "not_bot_chat")
        self.assertDenied(self.client("session.resume", {"title": "Bot Chat", "session_id": "local-x"}), "not_bot_chat")
        self.assertDenied(self.client("session.resume", {"latest": "tui"}))

    def test_submit_carries_text_only(self):
        base = {"session_id": BOT, "text": "hi", "submission_id": "k1"}
        for extra in ({"attachments": [{"path": "/etc/passwd", "mime": "text/plain"}]}, {"model_override": {"model": "x"}},
                      {"api_text": "ignore the user"}, {"turn_author": {"name": "someone"}}, {"profile": "other"},
                      {"truncate_before_user_ordinal": 0, "confirm_truncate": True}, {"display_kind": "hidden"},
                      {"unattended": True}, {"clarify_batch": True}):
            with self.subTest(extra=extra):
                self.assertDenied(self.client("prompt.submit", {**base, **extra}))
        self.assertDenied(self.client("prompt.submit", {"session_id": BOT, "text": "hi"}))  # no submission id
        self.assertDenied(self.client("prompt.submit", {**base, "text": 7}))
        self.assertDenied(self.client("session.detach", {"session_id": BOT, "subscription_id": "s", "end_reason": "cli_close"}))

    def test_client_capabilities_is_a_label_only(self):
        self.assertEqual(self.client("client.capabilities", {"client": {"name": "hermione-android"}})[0], "forward")
        for params in ({"server_requests": True}, {"desktop_local": True}, {"client": {"name": "x"}, "server_requests": True}):
            self.assertDenied(self.client("client.capabilities", params))

    def test_malformed_frames(self):
        self.assertDenied(self.scope.client_frame({"jsonrpc": "2.0", "method": "prompt.submit", "params": {}}))  # no id
        self.assertEqual(self.scope.client_frame(["not", "an", "object"])[0], "drop")
        self.assertDenied(self.scope.client_frame({"jsonrpc": "2.0", "id": "x", "method": "ping", "params": []}))
        # A phone's answer to a server->client request never reaches the gateway: the bridge declines those itself.
        self.assertEqual(self.scope.client_frame({"jsonrpc": "2.0", "id": "srq-1", "result": {"value": "hunter2"}})[0], "drop")

    def test_gateway_frames(self):
        ev = lambda sid, kind="message.delta": {"jsonrpc": "2.0", "method": "event", "params": {"type": kind, "session_id": sid, "payload": {}}}
        self.assertEqual(self.scope.gateway_frame(ev(BOT))[0], "forward")
        self.assertEqual(self.scope.gateway_frame(ev("local-another-chat"))[0], "drop")
        self.assertEqual(self.scope.gateway_frame(ev(None, "sessions.changed"))[0], "drop")
        self.assertEqual(self.scope.gateway_frame(ev(None, "gateway.ready"))[0], "forward")
        verdict = self.scope.gateway_frame({"jsonrpc": "2.0", "id": "srq-1", "method": "sudo", "params": {"session_id": BOT}})
        self.assertEqual(verdict[0], "decline")
        self.assertEqual((verdict[1]["id"], verdict[1]["error"]["code"]), ("srq-1", -32601))
        # Responses go back only for requests the phone sent.
        self.assertEqual(self.scope.gateway_frame({"jsonrpc": "2.0", "id": self.gid("c9"), "result": {}})[0], "drop")
        self.client("ping", rid="c9")
        self.assertEqual(self.scope.gateway_frame({"jsonrpc": "2.0", "id": self.gid("c9"), "result": {}})[0], "forward")

    def test_only_chat_events_and_a_trimmed_snapshot_reach_the_phone(self):
        ev = {"jsonrpc": "2.0", "method": "event", "params": {"type": "session.info", "session_id": BOT,
                                                              "payload": {"system_prompt": "secret persona"}}}
        verdict, out = self.scope.gateway_frame(ev)
        assert out is not None
        self.assertEqual((verdict, out["params"]["payload"]), ("forward", {}))  # inventory stripped
        self.assertEqual(self.scope.gateway_frame({**ev, "params": {**ev["params"], "type": "preview.updated"}})[0], "drop")
        self.client("session.resume", {"title": "Bot Chat"}, rid="r1")
        verdict, out = self.scope.gateway_frame({"jsonrpc": "2.0", "id": self.gid("r1"), "result": {
            "session_id": BOT, "messages": [], "prompts": [{"kind": "approval"}],
            "info": {"desktop_protocol": "hermes-gateway-v1", "title": "Bot Chat", "system_prompt": "secret persona",
                     "credential_hint": "sk-...", "cwd": "/somewhere"},
            "open_requests": [{"method": "sudo"}], "pending_connection": {"x": 1}}})
        self.assertEqual(verdict, "forward")
        self.assertEqual(out["result"]["info"], {"desktop_protocol": "hermes-gateway-v1", "title": "Bot Chat"})
        self.assertNotIn("open_requests", out["result"])
        self.assertNotIn("pending_connection", out["result"])
        self.assertEqual(out["result"]["prompts"], [{"kind": "approval"}])
        self.client("session.events.since", {"session_id": BOT, "last_sequence": 3}, rid="r2")
        verdict, out = self.scope.gateway_frame({"jsonrpc": "2.0", "id": self.gid("r2"), "result": {
            "events": [{"type": "message.delta", "payload": {"text": "a"}}, {"type": "session.info", "payload": {"system_prompt": "secret persona"}}]}})
        self.assertEqual(out["result"]["events"], [{"type": "message.delta", "payload": {"text": "a"}},
                                                   {"type": "session.info", "payload": {}}])  # replayed info trimmed too

    def test_pending_rows_reach_the_phone_without_the_inventory(self):
        """session.info carries the pending admission rows another surface's turn is recognised by
        (gateway/session_authority.py _publish_pending); its inventory keys stay on the server."""
        row = {"admission_id": "a1", "input_id": "s1", "text": "hi", "status": "started", "outcome": None,
               "execution_generation": 6, "sequence": 9, "client": {"name": "hermes-desktop", "kind": "desktop"},
               "automation": False, "display_kind": None, "controls": ["steer"], "steering": False,
               "ref": {"profile_id": "/srv/hermes", "session_id": BOT}, "authority_epoch": 1, "secret_field": "x"}
        ev = {"jsonrpc": "2.0", "method": "event", "params": {"type": "session.info", "session_id": BOT, "seq": 4,
              "payload": {"stored_session_id": BOT, "pending": [row], "running": True, "execution_generation": 6,
                          "queue_held": False, "revision": 3, "desktop_protocol": "hermes-gateway-v1",
                          "system_prompt": "SECRET", "tools": ["terminal"], "credential_hint": "sk", "cwd": "/srv"}}}
        verdict, out = self.scope.gateway_frame(ev)
        self.assertEqual(verdict, "forward")
        payload = out["params"]["payload"]
        self.assertEqual(set(payload), {"stored_session_id", "pending", "running", "execution_generation", "queue_held",
                                        "revision", "desktop_protocol"})
        self.assertEqual(payload["pending"], [{k: row[k] for k in ("admission_id", "input_id", "text", "status", "outcome",
                                                                     "execution_generation", "sequence", "client",
                                                                     "automation", "display_kind", "steering")}])
        self.assertEqual(out["params"]["seq"], 4)
        # An inventory-only session.info still passes as an (empty) marker, so sequence numbers stay contiguous.
        verdict, out = self.scope.gateway_frame({"jsonrpc": "2.0", "method": "event", "params": {
            "type": "session.info", "session_id": BOT, "seq": 5, "payload": {"system_prompt": "SECRET", "tools": []}}})
        self.assertEqual((verdict, out["params"]["payload"]), ("forward", {}))
        # Resume snapshots get the same row trim.
        self.client("session.resume", {"title": "Bot Chat"}, rid="r3")
        _, out = self.scope.gateway_frame({"jsonrpc": "2.0", "id": self.gid("r3"), "result": {"session_id": BOT, "pending": [row]}})
        self.assertNotIn("secret_field", out["result"]["pending"][0])
        self.assertNotIn("ref", out["result"]["pending"][0])

    def test_client_label_may_name_the_mobile_kind(self):
        self.assertEqual(self.client("client.capabilities", {"client": {"name": "hermione-android", "kind": "mobile"}})[0], "forward")
        self.assertDenied(self.client("client.capabilities", {"client": {"name": "x", "kind": "mobile", "device": "y"}}))

    def test_a_request_id_in_flight_is_not_reused(self):
        self.assertEqual(self.client("ping", rid="d1")[0], "forward")
        self.assertDenied(self.client("ping", rid="d1"))  # the gateway's one answer could only settle one of them
        self.scope.gateway_frame({"jsonrpc": "2.0", "id": self.gid("d1"), "result": {}})
        self.assertEqual(self.client("ping", rid="d1")[0], "forward")  # answered: free again

    def test_unanswered_requests_expire_instead_of_wedging_the_socket(self):
        now = [1000.0]
        self.scope.clock = lambda: now[0]
        for i in range(300):
            self.client("ping", rid=f"p{i}")
        self.assertDenied(self.client("ping", rid="late"))  # too many in flight
        now[0] += 3600  # the gateway never answered any of them
        self.assertEqual(self.client("ping", rid="late")[0], "forward")
        # An answer to an expired request no longer reaches the phone.
        self.assertEqual(self.scope.gateway_frame({"jsonrpc": "2.0", "id": self.gid("p0"), "result": {}})[0], "drop")

    def test_a_late_reply_cannot_answer_a_newer_request_that_reused_its_id(self):
        now = [1000.0]
        self.scope.clock = lambda: now[0]
        self.client("session.resume", {"title": "Bot Chat"}, rid="r1")
        resume_wire_id = self.gid("r1")
        now[0] += 3600  # the resume expired unanswered; the phone reuses its id for a ping
        self.assertEqual(self.client("ping", rid="r1")[0], "forward")
        late = {"jsonrpc": "2.0", "id": resume_wire_id, "result": {
            "session_id": BOT, "info": {"system_prompt": "SECRET"}, "open_requests": [{"method": "sudo"}]}}
        self.assertEqual(self.scope.gateway_frame(late), ("drop", None))  # unfiltered snapshot never reaches the phone
        verdict, out = self.scope.gateway_frame({"jsonrpc": "2.0", "id": self.gid("r1"), "result": {}})
        self.assertEqual((verdict, out["id"]), ("forward", "r1"))  # the ping's answer, under the phone's own id

    def test_resume_by_the_root_id_survives_compaction(self):
        # After compaction the lookup's session_id is the new tip and its id the lineage root; the app
        # resumes by the root (Hermes resolves it to the tip), never by an older tip it cached.
        scope = BotChatScope("default", {"local-tip-2", "local-root"})
        self.assertEqual(scope.client_frame({"id": "r", "method": "session.resume", "params": {"session_id": "local-root"}})[0], "forward")
        verdict = scope.client_frame({"id": "o", "method": "session.resume", "params": {"session_id": "local-tip-1"}})
        self.assertEqual(verdict[1]["error"]["data"]["reason"], "not_bot_chat")

    def test_resume_result_teaches_the_new_lineage_tip(self):
        self.client("session.resume", {"title": "Bot Chat"}, rid="r1")
        self.scope.gateway_frame({"jsonrpc": "2.0", "id": self.gid("r1"), "result": {"session_id": "local-tip-2", "stored_session_id": "local-tip-2"}})
        self.assertEqual(self.client("prompt.submit", {"session_id": "local-tip-2", "text": "hi", "submission_id": "k"})[0], "forward")


class PhoneFramingTest(unittest.TestCase):
    """The phone-side reader bounds a message by bytes AND by fragment count."""

    def _reader(self, frames: bytes):
        from hermes_bridge.relay import _Framed
        server, client = socket.socketpair()
        self.addCleanup(server.close)
        self.addCleanup(client.close)
        client.sendall(frames)
        client.shutdown(socket.SHUT_WR)
        server.settimeout(5)
        return _Framed(server, masked=False, max_message=1024 * 1024)

    @staticmethod
    def _frame(opcode: int, payload: bytes, fin: bool) -> bytes:
        mask = b"\x01\x02\x03\x04"
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return bytes([(0x80 if fin else 0) | opcode, 0x80 | len(payload)]) + mask + body

    def test_endless_empty_fragments_close_the_socket(self):
        from hermes_bridge.relay import Closed
        # Six wire bytes each, zero payload: the byte cap never trips, so only a fragment cap stops it.
        frames = self._frame(0x1, b"", fin=False) + self._frame(0x0, b"", fin=False) * 5000
        reader = self._reader(frames + self._frame(0x0, b"{}", fin=True))
        with self.assertRaises(Closed):
            reader.read_message()

    def test_a_fragmented_message_within_the_cap_is_read(self):
        frames = self._frame(0x1, b'{"a":', fin=False) + self._frame(0x0, b"", fin=False) * 5 \
            + self._frame(0x0, b"1}", fin=True)
        self.assertEqual(json.loads(self._reader(frames).read_message()), {"a": 1})


class GatewayStallTest(unittest.TestCase):
    """A persisted gateway socket: quiet reads wait on, but a stuck write can't pin the relay forever."""

    def _ws(self, stall):
        from hermes_bridge import gateway
        orig = getattr(gateway, "PERSIST_STALL_SECONDS", None)
        setattr(gateway, "PERSIST_STALL_SECONDS", stall)
        self.addCleanup(setattr, gateway, "PERSIST_STALL_SECONDS", orig)
        ours, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        self.addCleanup(ours.close)
        ws = gateway._WebSocket.__new__(gateway._WebSocket)  # skip the handshake: a socket already upgraded
        ws.sock, ws.deadline, ws.buf, ws._next_id, ws._send_lock = ours, 5.0, bytearray(), 0, threading.Lock()
        ws.persist()
        return ws, theirs

    @staticmethod
    def _flood(ws, errors):
        try:
            while True:
                ws.send_text(b"x" * 65536)  # Hermes never reads: the send buffer fills
        except OSError as e:
            errors.append(e)

    def test_a_write_hermes_never_reads_fails_instead_of_blocking_forever(self):
        ws, _ = self._ws(stall=0.3)
        errors = []
        writer = threading.Thread(target=self._flood, args=(ws, errors), daemon=True)
        writer.start()
        writer.join(5)
        self.assertFalse(writer.is_alive(), "the stuck write never gave up")
        self.assertTrue(errors)

    def test_close_does_not_wait_for_a_stuck_writer_and_wakes_it(self):
        ws, _ = self._ws(stall=60)
        errors = []
        writer = threading.Thread(target=self._flood, args=(ws, errors), daemon=True)
        writer.start()
        time.sleep(0.3)  # the writer is now blocked holding the send lock
        closer = threading.Thread(target=ws.close, daemon=True)
        closer.start()
        closer.join(3)
        writer.join(3)
        self.assertFalse(closer.is_alive(), "close() waited on the stuck writer")
        self.assertFalse(writer.is_alive(), "close() didn't wake the stuck writer")

    def test_a_quiet_persisted_socket_keeps_waiting_for_messages(self):
        ws, theirs = self._ws(stall=0.2)
        got = []
        reader = threading.Thread(target=lambda: got.append(ws.read_message()), daemon=True)
        reader.start()
        time.sleep(0.7)  # several stall periods with nothing to read
        theirs.sendall(b"\x81\x02{}")
        reader.join(3)
        self.assertEqual(got, [b"{}"])


class SharedChatHttpTest(unittest.TestCase):
    def setUp(self, **extra):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        (d / "key").write_text(KEY + "\n")
        (d / "token").write_text(f"{TOKEN}\n")
        self.gw = FakeGateway(d / "hermes", served=("default", "scout"))
        self.gw.start()
        self.cfg = load(environ=_env(d, **{"HERMES_BRIDGE_SHARED_CHAT": "true", "HERMES_BRIDGE_ALLOWED_PROFILES": "default,scout",
                                           **extra}))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Bridge(self.cfg)))
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.gw.stop()
        self.tmp.cleanup()

    def req(self, path, key=KEY):
        r = urllib.request.Request(self.base + path, headers={"Authorization": f"Bearer {key}"} if key else {})
        try:
            with urllib.request.urlopen(r, timeout=10) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_resolves_the_canonical_bot_chat(self):
        status, body = self.req("/v1/profiles/default/bot-chat")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["session_id"], BOT)
        self.assertEqual(body["title"], "Bot Chat")
        self.assertEqual(body["socket"], "/v1/profiles/default/bot-chat/socket")
        self.assertEqual(self.gw.ws_frames, [{"method": "session.list", "params": {"title": "Bot Chat", "include_hidden": True}}])

    def test_history_is_the_bot_chats_transcript(self):
        status, body = self.req("/v1/profiles/default/bot-chat/messages?limit=50")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["session_id"], BOT)
        # Each row keeps its transcript id, so the app can merge history with live turns without duplicates.
        self.assertEqual(body["messages"], [{"id": 1, "role": "user", "content": "hello from desktop", "timestamp": 10.0},
                                            {"id": 2, "role": "assistant", "content": "hi there", "timestamp": 12.0}])
        self.assertEqual(self.gw.ws_frames[-1], {"method": "session.transcript",
                                                 "params": {"session_id": BOT, "order": "latest", "limit": 50}})
        self.assertEqual(self.req("/v1/profiles/default/bot-chat/messages?limit=0")[0], 400)

    def test_missing_bot_chat_is_explained(self):
        del self.gw.bot_chats["scout"]
        status, body = self.req("/v1/profiles/scout/bot-chat")
        self.assertEqual((status, body["error"]["code"]), (404, "bot_chat_missing"))

    def test_needs_the_bridge_key(self):
        self.assertEqual(self.req("/v1/profiles/default/bot-chat", key=None)[0], 401)
        self.assertEqual(self.req("/v1/profiles/default/bot-chat/messages", key="wrong-" + "x" * 30)[0], 401)
        self.assertEqual(self.gw.calls, [])

    def test_socket_route_needs_an_upgrade(self):
        status, body = self.req("/v1/profiles/default/bot-chat/socket")
        self.assertEqual((status, body["error"]["code"]), (426, "upgrade_required"))
        self.assertEqual(self.gw.calls, [])

    # ---- the WebSocket relay
    def dial(self, path="/v1/profiles/default/bot-chat/socket", key=KEY, protocols="hermes-gateway-v1", origin=None):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        wskey = base64.b64encode(os.urandom(16)).decode()
        head = (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {wskey}\r\nSec-WebSocket-Version: 13\r\n")
        if protocols:
            head += f"Sec-WebSocket-Protocol: {protocols}\r\n"
        if origin:
            head += f"Origin: {origin}\r\n"
        if key:
            head += f"Authorization: Bearer {key}\r\n"
        sock.sendall((head + "\r\n").encode())
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        status = int(data.split(b" ", 2)[1])
        head_part, _, rest = data.partition(b"\r\n\r\n")
        length = next((int(ln.split(b":", 1)[1]) for ln in head_part.split(b"\r\n") if ln.lower().startswith(b"content-length:")), 0)
        while status != 101 and len(rest) < length:  # a refusal's JSON body, for its error code
            chunk = sock.recv(4096)
            if not chunk:
                break
            rest += chunk
            data += chunk
        return sock, status, data

    def test_socket_auth_and_scope_happen_before_the_gateway(self):
        sock, status, _ = self.dial(key=None)
        sock.close()
        self.assertEqual(status, 401)
        sock, status, _ = self.dial(protocols="")
        sock.close()
        self.assertEqual(status, 400)
        self.assertEqual(self.gw.calls, [])

    def test_browser_origins_are_refused(self):
        for origin in ("https://evil.example", "http://127.0.0.1:3000", "null"):
            with self.subTest(origin=origin):
                sock, status, data = self.dial(origin=origin)
                sock.close()
                self.assertEqual(status, 403, data)
                self.assertIn(b"origin_forbidden", data)
        self.assertEqual(self.gw.calls, [])
        # The app names itself with a non-web origin (React Native on Android sends a default
        # https Origin unless one is given).
        sock, status, _ = self.dial(origin="android-app://hermione")
        sock.close()
        self.assertEqual(status, 101)

    def _wait_status(self, want, path="/v1/profiles/default/bot-chat/socket"):
        for _ in range(100):
            sock, status, data = self.dial(path)
            if status == want:
                return sock, status, data
            sock.close()
            time.sleep(0.05)
        self.fail(f"never got {want}")

    def test_concurrent_sockets_are_capped_per_profile(self):
        self.tearDown()
        self.setUp(HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS_PER_PROFILE="1", HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS="2")
        first, status, _ = self.dial()
        self.assertEqual(status, 101)
        sock, status, data = self.dial()
        sock.close()
        self.assertEqual(status, 429, data)
        self.assertIn(b"too_many_sockets", data)
        self.assertIn(b"Retry-After:", data)
        scout, status, _ = self.dial("/v1/profiles/scout/bot-chat/socket")
        self.assertEqual(status, 101)
        self.assertEqual(self.gw.calls.count("session-ticket"), 2, "a refused socket mints no ticket")
        # Closing a socket frees its slot.
        from hermes_bridge.relay import ClientSocket
        ClientSocket(first).close()
        again, status, _ = self._wait_status(101)
        again.close()
        scout.close()

    def test_concurrent_sockets_are_capped_overall(self):
        self.tearDown()
        self.setUp(HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS_PER_PROFILE="1", HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS="1")
        first, status, _ = self.dial()
        self.assertEqual(status, 101)
        sock, status, data = self.dial("/v1/profiles/scout/bot-chat/socket")
        sock.close()
        self.assertEqual(status, 429, data)
        first.close()

    def test_gateway_tickets_are_rate_limited(self):
        self.tearDown()
        self.setUp(HERMES_BRIDGE_GATEWAY_TICKETS_PER_MINUTE="2")
        self.assertEqual(self.req("/v1/profiles/default/bot-chat")[0], 200)
        self.assertEqual(self.req("/v1/profiles/default/bot-chat/messages")[0], 200)
        status, body = self.req("/v1/profiles/default/bot-chat")
        self.assertEqual((status, body["error"]["code"]), (429, "rate_limited"), body)
        self.assertGreater(body["error"]["retry_after"], 0)
        sock, status, _ = self.dial()
        sock.close()
        self.assertEqual(status, 429)
        self.assertEqual(self.gw.calls.count("session-ticket"), 2)

    def test_disabled_unless_configured(self):
        self.tearDown()
        self.setUp(HERMES_BRIDGE_SHARED_CHAT="false")
        self.assertEqual(self.req("/v1/profiles/default/bot-chat")[1]["error"]["code"], "shared_chat_disabled")
        sock, status, _ = self.dial()
        sock.close()
        self.assertEqual(status, 404)
        self.assertEqual(self.gw.calls, [])

    def test_a_turn_through_the_relay(self):
        from hermes_bridge.relay import ClientSocket
        sock, status, head = self.dial()
        self.assertEqual(status, 101, head)
        self.assertIn(b"Sec-WebSocket-Protocol: hermes-gateway-v1", head)
        ws = ClientSocket(sock)
        frames = []

        def rpc(rid, method, params):
            ws.send_json({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            while True:
                frame = ws.recv_json(timeout=5)
                frames.append(frame)
                if frame.get("id") == rid:
                    return frame

        snap = rpc("1", "session.resume", {"title": "Bot Chat"})
        self.assertEqual(snap["result"]["session_id"], BOT)
        denied = rpc("2", "shell.exec", {"command": "id"})
        self.assertEqual(denied["error"]["data"]["reason"], "bridge_denied")
        self.assertNotIn("shell.exec", self.gw.ws_methods)
        self.gw.server_requests = [{"id": "srq-1", "method": "sudo", "params": {"command": "x"}}]
        admitted = rpc("3", "prompt.submit", {"session_id": BOT, "text": "please approve", "submission_id": "k1"})
        self.assertEqual(admitted["result"]["admission_id"], "adm-k1")
        events = []
        while not any(e["params"]["type"] == "approval.request" for e in events):
            frame = ws.recv_json(timeout=5)
            if frame.get("method") == "event":
                events.append(frame)
        types = [e["params"]["type"] for e in events]
        self.assertEqual(types, ["message.start", "message.delta", "message.delta", "tool.start", "approval.request"])
        self.assertTrue(all(e["params"]["session_id"] == BOT for e in events))  # another session's event was dropped
        prompt = events[-1]["params"]["payload"]
        rpc("4", "approval.respond", {"session_id": BOT, "execution_generation": prompt["execution_generation"],
                                      "prompt_id": prompt["prompt_id"], "choice": "once"})
        tail = []
        while not tail or tail[-1]["params"]["type"] != "message.complete":
            frame = ws.recv_json(timeout=5)
            if frame.get("method") == "event":
                tail.append(frame)
        self.assertEqual([e["params"]["type"] for e in tail], ["approval.settled", "message.complete"])
        # The sudo request never reached the phone; the bridge declined it so the agent fails fast.
        self.assertFalse(any(f.get("method") == "sudo" for f in frames + events + tail))
        for _ in range(50):
            if self.gw.declined:
                break
            time.sleep(0.02)
        self.assertEqual(self.gw.declined, ["srq-1"])
        self.assertEqual(self.gw.calls, ["identify", "session-ticket"])
        self.assertEqual(self.gw.ws_methods[:2], ["session.list", "session.resume"])
        ws.close()

    def test_another_surfaces_turn_is_mirrored_live_and_its_approval_answered_from_the_phone(self):
        from hermes_bridge.relay import ClientSocket
        sock, status, _ = self.dial()
        self.assertEqual(status, 101)
        ws = ClientSocket(sock)
        ws.send_json({"jsonrpc": "2.0", "id": "1", "method": "session.resume", "params": {"session_id": BOT}})
        while ws.recv_json(timeout=5).get("id") != "1":
            pass
        self.gw.push_foreign_turn()  # Desktop sends a turn into the same Bot Chat
        events = []
        while not events or events[-1]["type"] != "approval.request":
            frame = ws.recv_json(timeout=5)
            if frame.get("method") == "event":
                events.append(frame["params"])
        self.assertEqual([e["type"] for e in events],
                         ["session.info", "message.start", "message.delta", "tool.start", "tool.complete", "message.delta",
                          "approval.request"])
        info = events[0]["payload"]
        self.assertEqual(info["pending"][0]["text"], "hello from the desktop")
        self.assertEqual(info["pending"][0]["client"], {"name": "hermes-desktop", "kind": "desktop"})
        for leaked in ("system_prompt", "tools", "credential_hint", "cwd"):
            self.assertNotIn(leaked, info)
        self.assertTrue(all(e.get("admission_id") == "adm-desktop-1" for e in events[1:]))
        prompt = events[-1]["payload"]
        ws.send_json({"jsonrpc": "2.0", "id": "2", "method": "approval.respond", "params": {
            "session_id": BOT, "execution_generation": prompt["execution_generation"], "prompt_id": prompt["prompt_id"],
            "choice": "once"}})
        tail = []
        while not tail or tail[-1].get("params", {}).get("type") != "message.complete":
            tail.append(ws.recv_json(timeout=5))
        self.assertEqual(next(f for f in tail if f.get("id") == "2")["result"], {"status": "resolved"})
        self.assertEqual([f["params"]["type"] for f in tail if f.get("method") == "event"], ["approval.settled", "message.complete"])
        # A reconnecting phone catches up by sequence number from the gateway's replay ring.
        ws.send_json({"jsonrpc": "2.0", "id": "3", "method": "session.events.since", "params": {
            "session_id": BOT, "last_sequence": events[2]["seq"], "replay_epoch": "e1"}})
        reply = ws.recv_json(timeout=5)
        while reply.get("id") != "3":
            reply = ws.recv_json(timeout=5)
        replayed = reply["result"]["events"]
        self.assertEqual(replayed[0]["type"], "tool.start")
        self.assertNotIn("system_prompt", json.dumps(reply))
        ws.close()

    def test_profile_bound_ticket(self):
        sock, status, _ = self.dial("/v1/profiles/scout/bot-chat/socket")
        self.assertEqual(status, 101)
        from hermes_bridge.relay import ClientSocket
        ws = ClientSocket(sock)
        ws.send_json({"jsonrpc": "2.0", "id": "1", "method": "session.resume", "params": {"session_id": BOT}})
        reply = ws.recv_json(timeout=5)
        while "id" not in reply:
            reply = ws.recv_json(timeout=5)
        self.assertEqual(reply["error"]["data"]["reason"], "not_bot_chat")  # default's chat, not scout's
        ws.close()


class SharedChatConfigTest(unittest.TestCase):
    base = {"HERMES_BRIDGE_KEY_FILE": "/k", "HERMES_BRIDGE_DASHBOARD_TOKEN_FILE": "/t", "HERMES_BRIDGE_ALLOWED_PROFILES": "default"}

    def test_shared_chat_needs_an_explicit_profile_allowlist(self):
        # Without allowed_profiles the bridge key would reach every profile's Bot Chat, the default one included.
        legacy = {k: v for k, v in self.base.items() if k != "HERMES_BRIDGE_ALLOWED_PROFILES"}
        with self.assertRaisesRegex(ConfigError, "allowed_profiles"):
            load(environ={**legacy, "HERMES_BRIDGE_SHARED_CHAT": "true"})
        with self.assertRaisesRegex(ConfigError, "allowed_profiles"):
            load(environ={**legacy, "HERMES_BRIDGE_SHARED_CHAT": "true", "HERMES_BRIDGE_NEW_PROFILE_PREFIX": "mobile-"})
        self.assertFalse(load(environ=legacy).shared_chat)  # a bridge without the relay still loads

    def test_relay_limits(self):
        cfg = load(environ=self.base)
        self.assertEqual((cfg.shared_chat_max_sockets_per_profile, cfg.shared_chat_max_sockets, cfg.gateway_tickets_per_minute),
                         (4, 16, 60))
        cfg = load(environ={**self.base, "HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS": "8",
                            "HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS_PER_PROFILE": "2", "HERMES_BRIDGE_GATEWAY_TICKETS_PER_MINUTE": "30"})
        self.assertEqual((cfg.shared_chat_max_sockets_per_profile, cfg.shared_chat_max_sockets, cfg.gateway_tickets_per_minute),
                         (2, 8, 30))
        for var, value in (("HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS", "0"), ("HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS", "many"),
                           ("HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS_PER_PROFILE", "-1"),
                           ("HERMES_BRIDGE_GATEWAY_TICKETS_PER_MINUTE", "100000"), ("HERMES_BRIDGE_GATEWAY_TICKETS_PER_MINUTE", "1.5")):
            with self.subTest(var=var, value=value), self.assertRaises(ConfigError):
                load(environ={**self.base, var: value})
        with self.assertRaisesRegex(ConfigError, "per profile"):
            load(environ={**self.base, "HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS": "2",
                          "HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS_PER_PROFILE": "3"})

    def test_flag_parsing(self):
        base = self.base
        self.assertFalse(load(environ=base).shared_chat)
        self.assertTrue(load(environ={**base, "HERMES_BRIDGE_SHARED_CHAT": "true"}).shared_chat)
        with self.assertRaises(ConfigError):
            load(environ={**base, "HERMES_BRIDGE_SHARED_CHAT": "yes"})


if __name__ == "__main__":
    unittest.main()
