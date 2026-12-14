"""Route table and handlers. Everything the bridge can reach upstream is listed in ROUTES below;
any other path is a 404 that never touches the dashboard (no generic proxying).

Slash commands go to Hermes's gateway instead (gateway.py), and only as commands.catalog and
slash.exec. With ``shared_chat`` on, each profile's canonical "Bot Chat" is also reachable: read-only
lookups and history, and a filtered WebSocket relay to Hermes's gateway (relay.py). Never forwarded:
terminal/PTY, files, /api/env reads (only API_SERVER_KEY's is_set flag is read internally),
/api/env/reveal, config writes, backups, credentials, webhooks, OAuth.
"""
from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import threading
import time
from typing import Any, Callable, Optional

from . import TESTED_HERMES, __version__
from .config import Config, ConfigError
from .gateway import Gateway, GatewayRateLimited, GatewayRefused, GatewayUnavailable
from .relay import BOT_CHAT_TITLE, BotChatScope, Relay, handshake_problem
from .upstream import Dashboard, UpstreamResponse, UpstreamUnreachable, quote

log = logging.getLogger("hermes_bridge")

PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")  # hermes_constants.PROFILE_ID_RE
NAME_RE = r"[^/]{1,200}"
MAX_BODY = 64 * 1024
PROBE_TIMEOUT = 5.0  # compat probes: a hung dashboard must not stall every request for the full timeout


class HttpError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


Result = tuple[int, Any]

# Read-only probes that prove the dashboard speaks the API this bridge was written against.
# (path, expected top-level shape: "list" or the key that must be present)
COMPAT_PROBES: list[tuple[str, str]] = [
    ("/api/profiles", "profiles"),
    ("/api/mcp/servers", "servers"),
    ("/api/cron/jobs", "list"),
    ("/api/skills", "list"),
    ("/api/tools/toolsets", "list"),
    ("/api/dashboard/plugins/hub", "plugins"),
    ("/api/memory", "providers"),
]


class Bridge:
    def __init__(self, cfg: Config, dashboard: Optional[Dashboard] = None, gateway: Optional[Gateway] = None):
        self.cfg = cfg
        self.dash = dashboard or Dashboard(cfg.dashboard_url, cfg.dashboard_token, cfg.timeout)
        self.gateway = gateway or Gateway(cfg.hermes_home, cfg.timeout, cfg.gateway_tickets_per_minute)
        self._relays: dict[str, int] = {}  # open relay sockets per profile
        self._relay_lock = threading.Lock()
        self._compat: Optional[tuple[float, dict]] = None
        self._compat_lock = threading.Lock()
        self.routes: list[tuple[str, re.Pattern, Callable[..., Result], bool, bool]] = []
        r = self._route
        r("GET", r"/v1/health", self.health, auth=False)
        r("GET", r"/v1/status", self.status, gate=False)  # reports the compat result itself
        r("GET", r"/v1/profiles", self.list_profiles)
        r("POST", r"/v1/profiles", self.create_profile)
        r("POST", rf"/v1/profiles/(?P<p>{NAME_RE})/key", self.rotate_key)
        r("POST", r"/v1/gateway/restart", self.restart_gateway)
        P = rf"/v1/profiles/(?P<p>{NAME_RE})"
        r("GET", P + r"/workers", self.workers, gate=False)
        r("GET", P + r"/mcp", self.mcp_list)
        r("POST", P + r"/mcp", self.mcp_add)
        r("DELETE", P + rf"/mcp/(?P<name>{NAME_RE})", self.mcp_remove)
        r("PUT", P + rf"/mcp/(?P<name>{NAME_RE})/enabled", self.mcp_enabled)
        r("POST", P + rf"/mcp/(?P<name>{NAME_RE})/test", self.mcp_test)
        r("GET", P + r"/mcp-catalog", self.mcp_catalog)
        r("POST", P + r"/mcp-catalog/install", self.mcp_catalog_install)
        r("GET", P + r"/jobs", self.jobs_list)
        r("GET", P + rf"/jobs/(?P<job>{NAME_RE})/runs", self.job_runs)
        r("POST", P + rf"/jobs/(?P<job>{NAME_RE})/(?P<action>pause|resume|trigger)", self.job_action)
        r("GET", P + r"/skills", self.skills_list)
        r("GET", P + r"/skills/content", self.skill_content)
        r("PUT", P + r"/skills/enabled", self.skill_toggle)
        r("GET", P + r"/toolsets", self.toolsets_list)
        r("PUT", P + rf"/toolsets/(?P<name>{NAME_RE})/enabled", self.toolset_toggle)
        r("GET", P + r"/plugins", self.plugins_list)
        r("POST", P + r"/plugins/(?P<name>.{1,200})/(?P<action>enable|disable)", self.plugin_toggle)
        r("GET", P + r"/plugin-catalog", self.plugins_catalog)
        r("POST", P + r"/plugin-catalog/install", self.plugin_catalog_install)
        r("GET", P + r"/memory", self.memory_status)
        r("GET", P + rf"/memory/providers/(?P<name>{NAME_RE})/config", self.memory_config_get)
        r("PUT", P + rf"/memory/providers/(?P<name>{NAME_RE})/config", self.memory_config_put)
        r("GET", P + r"/soul", self.soul_get)
        r("PUT", P + r"/soul", self.soul_put)
        r("GET", P + r"/usage", self.usage)
        # Hermes's own command handlers, through the gateway that owns the profile's chats (not the
        # dashboard), so these don't depend on the dashboard compatibility probes.
        r("GET", P + r"/commands", self.commands_catalog, gate=False)
        r("POST", P + r"/commands/run", self.commands_run, gate=False)
        # The shared conversation: the profile's canonical Bot Chat, the same session Desktop and the
        # Webapp show, through Hermes's gateway (not the dashboard, not the API server).
        r("GET", P + r"/bot-chat", self.bot_chat, gate=False)
        r("GET", P + r"/bot-chat/messages", self.bot_chat_messages, gate=False)
        r("GET", P + r"/bot-chat/socket", self.bot_chat_socket, gate=False)

    def _route(self, method: str, pattern: str, fn: Callable[..., Result], auth: bool = True, gate: bool = True) -> None:
        self.routes.append((method, re.compile("^" + pattern + "$"), fn, auth, gate and auth))

    # ------------------------------------------------------------------ dispatch
    def handle(self, method: str, path: str, query: dict[str, str], headers: dict[str, str],
               body: bytes) -> Result:
        try:
            return self._handle(method, path, query, headers, body)
        except HttpError as e:
            return e.status, {"error": {"code": e.code, "message": e.message, **e.extra}}
        except UpstreamUnreachable as e:
            # Details (internal URLs, socket errors) go to the log, not to the client.
            log.warning("dashboard unreachable: %s", e)
            return 502, {"error": {"code": "dashboard_unreachable", "message": "The Hermes dashboard didn't answer. Check that it's running."}}
        except ConfigError as e:
            log.error("configuration error: %s", e)
            return 500, {"error": {"code": "bridge_misconfigured", "message": "hermes-bridge is misconfigured; see its log on the server."}}

    def _handle(self, method, path, query, headers, body) -> Result:
        if self.cfg.base_path and (path == self.cfg.base_path or path.startswith(self.cfg.base_path + "/")):
            path = path[len(self.cfg.base_path):] or "/"
        allowed = False
        for m, pattern, fn, auth, gate in self.routes:
            match = pattern.match(path)
            if not match:
                continue
            allowed = True
            if m != method:
                continue
            if auth:
                self._authorize(headers)
            params = {k: _unquote(v) for k, v in match.groupdict().items()}
            for v in params.values():
                if any(seg in (".", "..") for seg in v.split("/")) or any(ord(c) < 32 for c in v):
                    raise HttpError(400, "invalid_path", "Path parameters may not contain '.', '..' or control characters.")
            if "p" in params and not PROFILE_ID_RE.match(params["p"]):
                raise HttpError(400, "invalid_profile", "Profile ids are lowercase letters, digits, '-' and '_'.")
            if "p" in params and not self._profile_allowed(params["p"]):
                raise HttpError(403, "profile_denied", "This profile is outside the mobile bridge scope.")
            if self.cfg.mobile_scope and fn == self.restart_gateway:
                raise HttpError(403, "restart_denied", "Gateway restart is disabled for the mobile bridge.")
            parsed_body = _json_body(body) if method in ("POST", "PUT") else None
            if self.cfg.mobile_scope:
                for source in (query, parsed_body or {}):
                    if "clone_from" in source:
                        raise HttpError(403, "clone_denied", "Profile cloning is disabled for the mobile bridge.")
                    if "profile" in source and source["profile"] != params.get("p"):
                        raise HttpError(403, "profile_denied", "Profile overrides are not allowed; use the scoped profile path.")
            if self.cfg.mobile_scope and fn == self.create_profile:
                assert parsed_body is not None
                name = parsed_body.get("name")
                prefix = self.cfg.new_profile_prefix
                if (not isinstance(name, str) or not PROFILE_ID_RE.fullmatch(name)
                        or not prefix or not name.startswith(prefix) or len(name) <= len(prefix)):
                    raise HttpError(403, "profile_denied", "New profiles must use the configured mobile prefix and a nonempty suffix.")
            if gate:
                self._ensure_compatible()
            return fn(query=query, body=parsed_body, headers=headers, **params)
        if allowed:
            raise HttpError(405, "method_not_allowed", f"{method} is not allowed on {path}")
        raise HttpError(404, "not_found", "No such bridge endpoint.")

    def _profile_allowed(self, profile: str) -> bool:
        if not self.cfg.mobile_scope:
            return True
        if not isinstance(profile, str) or not PROFILE_ID_RE.fullmatch(profile):
            return False
        return (profile in (self.cfg.allowed_profiles or ())
                or bool(self.cfg.new_profile_prefix and profile.startswith(self.cfg.new_profile_prefix)
                        and len(profile) > len(self.cfg.new_profile_prefix)))

    def _authorize(self, headers: dict[str, str]) -> None:
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token or not hmac.compare_digest(token.encode(), self.cfg.bridge_key().encode()):
            time.sleep(0.25)  # blunt online guessing a little; the key itself is 256 bits
            raise HttpError(401, "unauthorized", "Missing or wrong bridge key.")

    # ------------------------------------------------------------------ compat
    def compat(self, force: bool = False) -> dict:
        with self._compat_lock:
            now = time.monotonic()
            if self._compat and not force:
                at, result = self._compat
                if now - at < (300 if result["ok"] else 10):
                    return result
            result = self._probe()
            self._compat = (now, result)
            if not result["ok"]:
                log.error("Hermes dashboard API check failed: %s", result["message"])
            return result

    def _probe(self) -> dict:
        try:
            health = self.dash.request("GET", "/api/health", auth=False, timeout=PROBE_TIMEOUT)
        except UpstreamUnreachable as e:
            return {"ok": False, "code": "dashboard_unreachable", "message": str(e), "checks": []}
        if health.status != 200 or not isinstance(health.body, dict) or health.body.get("ok") is not True:
            return _incompatible("/api/health", health, "is this a Hermes dashboard backend?")
        if health.body.get("auth_required"):
            return {"ok": False, "code": "dashboard_gated", "checks": [], "message":
                    "The Hermes backend the bridge talks to is in browser-login mode, so the bridge's session "
                    "token is refused. Hermes turns that mode on when the backend is bound to a non-loopback "
                    "address, or when dashboard.public_url / HERMES_DASHBOARD_PUBLIC_URL names a non-loopback "
                    "host (even for a backend on 127.0.0.1). Fix: run the bridge's backend as `hermes serve "
                    "--host 127.0.0.1` with HERMES_DASHBOARD_SESSION_TOKEN and "
                    "HERMES_DASHBOARD_PUBLIC_URL=http://127.0.0.1:<port> in its process environment, and keep "
                    "HERMES_DASHBOARD_PUBLIC_URL out of ~/.hermes/.env (that file overrides the process "
                    "environment; put the LAN address in config.yaml dashboard.public_url instead)."}
        status = self.dash.request("GET", "/api/status", auth=False, timeout=PROBE_TIMEOUT)
        hermes = {"version": health.body.get("version"), "commit": health.body.get("commit"),
                  "release_date": status.body.get("release_date") if isinstance(status.body, dict) else None}
        checks = []
        for path, shape in COMPAT_PROBES:
            resp = self.dash.request("GET", path, timeout=PROBE_TIMEOUT)
            if resp.status in (401, 403):
                return {"ok": False, "code": "dashboard_token_rejected", "hermes": hermes, "checks": checks,
                        "message": "The dashboard backend rejected the bridge's session token. The token file must "
                                   "hold the same value the backend was started with (HERMES_DASHBOARD_SESSION_TOKEN)."}
            good = resp.status == 200 and (isinstance(resp.body, list) if shape == "list"
                                           else isinstance(resp.body, dict) and shape in resp.body)
            checks.append({"path": path, "ok": good, "status": resp.status})
            if not good:
                return {**_incompatible(path, resp, "expected " + ("a list" if shape == "list" else f"a '{shape}' field")),
                        "hermes": hermes, "checks": checks}
        older = (hermes["release_date"] or "") < TESTED_HERMES["release_date"] if hermes["release_date"] else False
        return {"ok": True, "hermes": hermes, "tested_against": TESTED_HERMES, "checks": checks,
                "warning": ("This Hermes is older than the release the bridge was tested against." if older else None)}

    def _ensure_compatible(self) -> None:
        result = self.compat()
        if not result["ok"]:
            raise HttpError(503, result.get("code", "dashboard_incompatible"), result["message"])

    # ------------------------------------------------------------------ helpers
    def _call(self, method: str, path: str, *, ok=(200, 201), **kw) -> Any:
        resp = self.dash.request(method, path, **kw)
        if resp.status in ok:
            return resp.body
        raise _upstream_error(resp)

    # ------------------------------------------------------------------ endpoints
    def workers(self, p, **_) -> Result:
        if not getattr(self.cfg, "worker_observability", False):
            return 200, {"capability": "disabled", "workers": [], "hasMore": False, "push": "blocked"}
        from .workers import snapshot
        return 200, snapshot(self.cfg.hermes_home, p)

    def health(self, **_) -> Result:
        return 200, {"ok": True, "service": "hermes-bridge", "version": __version__}

    def status(self, **_) -> Result:
        result = self.compat(force=True)
        return (200 if result["ok"] else 503), {"bridge": {"version": __version__}, **result,
                                                "policy": {"new_profile_sandbox": self.cfg.new_profile_sandbox}}

    def list_profiles(self, **_) -> Result:
        body = self._call("GET", "/api/profiles")
        out = []
        for p in body.get("profiles", []):
            name = p.get("name")
            if not name or not self._profile_allowed(name):
                continue
            out.append({
                "id": name, "display_name": p.get("display_name") or name,
                "description": p.get("description") or "", "is_default": bool(p.get("is_default")),
                "model": p.get("model"), "provider": p.get("provider"),
                "gateway_running": bool(p.get("gateway_running")), "skill_count": p.get("skill_count"),
                "api_key_set": self._api_key_set(name)})
        return 200, {"profiles": out}

    def _api_key_set(self, profile: str) -> Optional[bool]:
        """Whether the profile's .env has API_SERVER_KEY. Reads /api/env internally and keeps
        only the boolean; values (even redacted previews) never leave this function."""
        resp = self.dash.request("GET", "/api/env", query={"profile": profile})
        if resp.status != 200 or not isinstance(resp.body, dict):
            return None
        row = resp.body.get("API_SERVER_KEY")
        return bool(row.get("is_set")) if isinstance(row, dict) else False

    def create_profile(self, body: dict, **_) -> Result:
        name = str(body.get("name") or "").strip()
        if not PROFILE_ID_RE.match(name) or name == "default":
            raise HttpError(400, "invalid_profile", "Pick a lowercase id: letters, digits, '-' or '_' (not 'default').")
        payload = _pick(body, {"description": str, "clone_from": str, "provider": str, "model": str, "soul": str})
        if self.cfg.new_profile_sandbox and payload.get("clone_from"):
            # A clone carries the source's whole terminal section (mounts, extra docker args, env
            # and credential passthrough), which can undo the sandbox. Start sandboxed profiles fresh.
            raise HttpError(403, "clone_denied", "Cloning is disabled while new profiles are sandboxed; create a fresh profile.")
        payload["name"] = name
        created = self._call("POST", "/api/profiles", body=payload)
        sandbox = self._apply_sandbox(name)
        key = secrets.token_hex(32)
        resp = self.dash.request("PUT", "/api/env", query={"profile": name},
                                 body={"key": "API_SERVER_KEY", "value": key, "profile": name})
        if resp.status != 200:
            err = _upstream_error(resp)
            raise HttpError(502, "key_provision_failed",
                            f"Profile '{name}' was created, but writing its API key failed: {err.message}. "
                            "Retry with POST /v1/profiles/{name}/key.", profile_created=True)
        return 201, {"profile": {"id": name, "display_name": name, "description": payload.get("description", ""),
                                 "model_set": created.get("model_set"), "model_error": created.get("model_error"),
                                 **({"sandbox": sandbox} if sandbox else {})},
                     "api_key": key,
                     "note": "Shown once. Store it in the app; the bridge cannot show it again."}

    # Terminal settings that can undo a container's isolation (host mounts, raw docker flags, host
    # env and credential passthrough, a container shared with another profile). A sandboxed profile
    # must have them at their isolating defaults; a missing key means Hermes's default.
    _ISOLATING_DEFAULTS = {"docker_volumes": [], "docker_extra_args": [], "docker_mount_cwd_to_workspace": False,
                           "docker_forward_env": [], "docker_env": {}, "docker_shared_container_key": "",
                           "env_passthrough": [], "credential_files": []}

    def _policy_terminal(self) -> dict:
        policy = self.cfg.new_profile_sandbox or {}
        terminal = {"backend": policy.get("backend")}
        if policy.get("cpu") is not None:
            terminal["container_cpu"] = policy["cpu"]
        if policy.get("memory_mb") is not None:
            terminal["container_memory"] = policy["memory_mb"]
        return terminal

    def _sandbox_ok(self, name: str) -> bool:
        """Whether the profile's *effective* config (defaults merged: Hermes may strip a saved value
        equal to its default) carries the policy and no isolation-breaking terminal setting. Only
        the terminal section is read; the rest of the config (which can hold credentials) is dropped."""
        back = self.dash.request("GET", "/api/config", query={"profile": name})
        saved = back.body.get("terminal") if back.status == 200 and isinstance(back.body, dict) else None
        if not isinstance(saved, dict):
            return False
        if any(saved.get(k) != v for k, v in self._policy_terminal().items()):
            return False
        if not all(saved.get(k) in (None, v) for k, v in self._ISOLATING_DEFAULTS.items()):
            return False
        # An enabled local (stdio) MCP server runs on the host whatever the terminal backend is.
        hosts = self._host_mcp_servers(name, enabled_only=True)
        return hosts is not None and not hosts  # unreadable list counts as unsafe

    def _host_mcp_servers(self, p: str, enabled_only: bool = False) -> Optional[set]:
        """Names of the profile's MCP servers that Hermes would run on the host (anything not
        reached over a URL). None when the list can't be read, which callers treat as unsafe."""
        resp = self.dash.request("GET", "/api/mcp/servers", query={"profile": p})
        servers = resp.body.get("servers") if resp.status == 200 and isinstance(resp.body, dict) else None
        if not isinstance(servers, list):
            return None
        return {s.get("name") for s in servers if isinstance(s, dict) and s.get("transport") != "http"
                and (not enabled_only or s.get("enabled", True) is not False)}

    def _apply_sandbox(self, name: str) -> Optional[dict]:
        """Give a profile the configured terminal sandbox, then verify it from the effective config.

        Runs before the profile's API key exists, so a profile whose sandbox did not land is
        never usable from a client: without this, Hermes runs its commands directly on the host."""
        policy = self.cfg.new_profile_sandbox
        if not policy:
            return None
        failed = (f"Profile '{name}' exists, but setting its {policy['backend']} sandbox failed: {{}}. It has no API key "
                  "and can't be used until the sandbox is set on the server.")
        try:
            resp = self.dash.request("PUT", "/api/config", query={"profile": name},
                                     body={"config": {"terminal": self._policy_terminal()}, "profile": name})
            if resp.status != 200:
                raise HttpError(502, "sandbox_failed", failed.format(_upstream_error(resp).message), profile_created=True)
            ok = self._sandbox_ok(name)
        except UpstreamUnreachable:
            raise HttpError(502, "sandbox_failed", failed.format("the Hermes dashboard didn't answer"),
                            profile_created=True) from None
        if not ok:
            raise HttpError(502, "sandbox_unverified",
                            f"Profile '{name}' exists, but its {policy['backend']} sandbox could not be confirmed "
                            "(the setting didn't land, or the profile has terminal settings that weaken isolation). "
                            "It has no API key and can't be used until the sandbox is checked on the server.",
                            profile_created=True)
        return dict(policy)

    def _in_new_namespace(self, p: str) -> bool:
        prefix = self.cfg.new_profile_prefix
        return bool(prefix and p.startswith(prefix) and len(p) > len(prefix))

    def rotate_key(self, p: str, **_) -> Result:
        if p == "default":
            raise HttpError(409, "default_key_managed",
                            "The default profile's API key is the server's main API_SERVER_KEY; change it on the server.")
        self._require_profile(p)
        if self.cfg.new_profile_sandbox and self._api_key_set(p) is not True:
            # A first key (or one whose status Hermes couldn't report), e.g. after a creation whose
            # sandbox failed: never issue it to an unsandboxed profile. Profiles in the bridge's own
            # creation namespace are (re)sandboxed; any other profile is left untouched and refused.
            try:
                ok = self._sandbox_ok(p)
            except UpstreamUnreachable:
                ok = False
            if not ok:
                if not self._in_new_namespace(p):
                    raise HttpError(409, "sandbox_required",
                                    f"Profile '{p}' has no API key and isn't sandboxed. The bridge only changes the "
                                    "sandbox of profiles it creates; set it on the server, then retry.")
                self._apply_sandbox(p)
        key = secrets.token_hex(32)
        self._call("PUT", "/api/env", query={"profile": p}, body={"key": "API_SERVER_KEY", "value": key, "profile": p})
        return 200, {"profile": p, "api_key": key,
                     "note": "Shown once. Any other client using the old key for this profile must be updated."}

    def _require_profile(self, p: str) -> None:
        names = {x.get("name") for x in self._call("GET", "/api/profiles").get("profiles", [])}
        if p not in names:
            raise HttpError(404, "unknown_profile", f"No Hermes profile named '{p}'.")

    def restart_gateway(self, **_) -> Result:
        return 202, self._call("POST", "/api/gateway/restart")

    # MCP
    def mcp_list(self, p: str, **_) -> Result:
        body = self._call("GET", "/api/mcp/servers", query={"profile": p})
        servers = []
        for s in body.get("servers", []):
            s = dict(s)
            env = s.pop("env", None) or {}
            s["env_keys"] = sorted(env) if isinstance(env, dict) else []  # names only, never values
            servers.append(s)
        return 200, {"servers": servers}

    def _terminal_isolated(self, p: str) -> bool:
        """Whether the profile's tools run somewhere other than this host (terminal.backend is not
        local). Unknown counts as isolated, so host-process requests fail closed."""
        try:
            resp = self.dash.request("GET", "/api/config", query={"profile": p})
        except UpstreamUnreachable:
            return True
        terminal = resp.body.get("terminal") if resp.status == 200 and isinstance(resp.body, dict) else None
        return not (isinstance(terminal, dict) and terminal.get("backend") == "local")

    def _refuse_host_mcp(self, p: str, what: str) -> None:
        # Hermes runs stdio MCP servers as host processes (tools/mcp/connection.py), not inside the
        # profile's terminal sandbox, so adding one to a sandboxed profile would undo its isolation.
        if self._terminal_isolated(p):
            raise HttpError(403, "host_mcp_denied",
                            f"Profile '{p}' runs its tools in a sandbox, and {what} would run on the host outside it. "
                            "Add a remote (URL) MCP server instead, or add this one on the server deliberately.")

    def mcp_add(self, p: str, body: dict, **_) -> Result:
        payload = _pick(body, {"name": str, "url": str, "command": str, "args": list, "env": dict,
                               "auth": str, "bearer_token": str})
        if not payload.get("name"):
            raise HttpError(400, "invalid_body", "name is required")
        if payload.get("command") or not payload.get("url"):
            self._refuse_host_mcp(p, "a local (command) MCP server")
        payload["profile"] = p
        res = self._call("POST", "/api/mcp/servers", query={"profile": p}, body=payload)
        if isinstance(res, dict):
            res.pop("env", None)
        return 201, res

    def mcp_remove(self, p: str, name: str, **_) -> Result:
        return 200, self._call("DELETE", f"/api/mcp/servers/{quote(name)}", query={"profile": p})

    def _refuse_host_mcp_server(self, p: str, name: str) -> None:
        # Switching on or test-starting an existing local server would run it on the host, outside
        # the profile's sandbox (it may predate the sandbox, or have been added on the server).
        if not self._terminal_isolated(p):
            return
        try:
            host = self._host_mcp_servers(p)
        except UpstreamUnreachable:
            host = None
        if host is None or name in host:
            raise HttpError(403, "host_mcp_denied",
                            f"Profile '{p}' runs its tools in a sandbox, and MCP server '{name}' would run on the "
                            "host outside it. Change it on the server deliberately if that's intended.")

    def mcp_enabled(self, p: str, name: str, body: dict, **_) -> Result:
        enabled = _bool(body, "enabled")
        if enabled:
            self._refuse_host_mcp_server(p, name)
        return 200, self._call("PUT", f"/api/mcp/servers/{quote(name)}/enabled", query={"profile": p},
                               body={"enabled": enabled, "profile": p})

    def mcp_test(self, p: str, name: str, **_) -> Result:
        self._refuse_host_mcp_server(p, name)
        return 200, self._call("POST", f"/api/mcp/servers/{quote(name)}/test", query={"profile": p})

    def mcp_catalog(self, p: str, **_) -> Result:
        return 200, self._call("GET", "/api/mcp/catalog", query={"profile": p})

    def mcp_catalog_install(self, p: str, body: dict, **_) -> Result:
        payload = _pick(body, {"name": str, "env": dict, "enable": bool})
        if not payload.get("name"):
            raise HttpError(400, "invalid_body", "name is required")
        # Catalog entries are typically local (command) servers; the bridge can't confirm otherwise.
        self._refuse_host_mcp(p, "a catalog MCP server")
        payload["profile"] = p
        return 200, self._call("POST", "/api/mcp/catalog/install", query={"profile": p}, body=payload)

    # Cron
    def jobs_list(self, p: str, **_) -> Result:
        return 200, {"jobs": self._call("GET", "/api/cron/jobs", query={"profile": p})}

    def job_runs(self, p: str, job: str, query: dict, **_) -> Result:
        limit = query.get("limit", "20")
        limit = limit if limit.isdigit() and 0 < int(limit) <= 100 else "20"
        return 200, self._call("GET", f"/api/cron/jobs/{quote(job)}/runs", query={"profile": p, "limit": limit})

    def job_action(self, p: str, job: str, action: str, **_) -> Result:
        return 200, self._call("POST", f"/api/cron/jobs/{quote(job)}/{action}", query={"profile": p})

    # Skills / toolsets
    def skills_list(self, p: str, **_) -> Result:
        return 200, {"skills": self._call("GET", "/api/skills", query={"profile": p})}

    def skill_content(self, p: str, query: dict, **_) -> Result:
        name = query.get("name", "")
        if not name:
            raise HttpError(400, "invalid_query", "name is required")
        return 200, self._call("GET", "/api/skills/content", query={"name": name, "profile": p})

    def skill_toggle(self, p: str, body: dict, **_) -> Result:
        name = str(body.get("name") or "")
        if not name:
            raise HttpError(400, "invalid_body", "name is required")
        return 200, self._call("PUT", "/api/skills/toggle", query={"profile": p},
                               body={"name": name, "enabled": _bool(body, "enabled"), "profile": p})

    def toolsets_list(self, p: str, **_) -> Result:
        return 200, {"toolsets": self._call("GET", "/api/tools/toolsets", query={"profile": p})}

    def toolset_toggle(self, p: str, name: str, body: dict, **_) -> Result:
        return 200, self._call("PUT", f"/api/tools/toolsets/{quote(name)}", query={"profile": p},
                               body={"enabled": _bool(body, "enabled"), "profile": p})

    # Plugins
    def plugins_list(self, p: str, **_) -> Result:
        hub = self._call("GET", "/api/dashboard/plugins/hub", query={"profile": p})
        toolsets = self._call("GET", "/api/tools/toolsets", query={"profile": p})
        tools_by_name = {t.get("name"): t.get("tools") or [] for t in toolsets if isinstance(t, dict)}
        plugins = []
        for row in hub.get("plugins", []):
            name = row.get("name", "")
            plugins.append({
                "name": name, "version": row.get("version"), "description": row.get("description") or "",
                "source": row.get("source"), "runtime_status": row.get("runtime_status"),
                "enabled": row.get("runtime_status") == "enabled", "auth_required": bool(row.get("auth_required")),
                # Hermes exposes tools per toolset, not per plugin; a toolset named like the plugin is its tools.
                "tools": tools_by_name.get(name) or tools_by_name.get(name.rsplit("/", 1)[-1]) or []})
        return 200, {"plugins": plugins, "toggle_supported": p == self.cfg.dashboard_profile,
                     "providers": hub.get("providers") or {}}

    def plugin_toggle(self, p: str, name: str, action: str, **_) -> Result:
        if p != self.cfg.dashboard_profile:
            raise HttpError(409, "plugin_toggle_unsupported",
                            f"Hermes's dashboard API turns plugins on and off only for the profile it runs as "
                            f"('{self.cfg.dashboard_profile}'). On the server run: hermes -p {p} plugins {action} {name}")
        return 200, self._call("POST", f"/api/dashboard/agent-plugins/{quote(name, safe='/')}/{action}")

    # Plugin marketplace (Hermes's curated catalog). Installs go by catalog name only, so the bridge
    # never forwards an arbitrary git URL; Hermes resolves the repo and its pinned commit itself.
    _CATALOG_FIELDS = ("name", "title", "description", "maintainer", "tier", "category", "version", "docs_url",
                       "image", "installed", "update_available", "runtime_status", "capability_summary")

    def plugins_catalog(self, p: str, **_) -> Result:
        body = self._call("GET", "/api/dashboard/plugins/catalog")
        entries = []
        for e in body.get("entries", []) if isinstance(body, dict) else []:
            if not isinstance(e, dict):
                continue
            row = {k: e.get(k) for k in self._CATALOG_FIELDS}
            caps = e.get("capabilities") if isinstance(e.get("capabilities"), dict) else {}
            row["requires_env"] = list(caps.get("requires_env") or [])
            row["provides_tools"] = list(caps.get("provides_tools") or [])
            entries.append(row)
        return 200, {"entries": entries, "install_supported": p == self.cfg.dashboard_profile}

    def plugin_catalog_install(self, p: str, body: dict, **_) -> Result:
        name = str(body.get("name") or "")
        if not re.fullmatch(r"[a-z0-9_-]{1,64}", name):
            raise HttpError(400, "invalid_body", "name must be a catalog name ([a-z0-9_-], up to 64 characters)")
        if p != self.cfg.dashboard_profile:
            raise HttpError(409, "plugin_install_unsupported",
                            f"Hermes's dashboard API installs plugins only for the profile it runs as "
                            f"('{self.cfg.dashboard_profile}'). On the server run: hermes -p {p} plugins install {name}")
        # Install clones the plugin's repo, so allow it far longer than an ordinary call.
        return 200, self._call("POST", "/api/dashboard/agent-plugins/install", timeout=max(self.cfg.timeout, 180.0),
                               body={"identifier": "", "catalog_name": name, "enable": True, "force": False})

    # Memory
    def memory_status(self, p: str, **_) -> Result:
        return 200, self._call("GET", "/api/memory", query={"profile": p})

    def memory_config_get(self, p: str, name: str, **_) -> Result:
        return 200, self._call("GET", f"/api/memory/providers/{quote(name)}/config", query={"profile": p})

    def memory_config_put(self, p: str, name: str, body: dict, **_) -> Result:
        values = body.get("values")
        if not isinstance(values, dict):
            raise HttpError(400, "invalid_body", "values must be an object")
        return 200, self._call("PUT", f"/api/memory/providers/{quote(name)}/config", query={"profile": p},
                               body={"values": values})

    # The profile's persona (SOUL.md) via the dashboard's /api/profiles/{name}/soul. Writes are
    # size-capped and must be text; the dashboard writes atomically.
    def soul_get(self, p: str, **_) -> Result:
        self._require_profile(p)
        body = self._call("GET", f"/api/profiles/{quote(p)}/soul")
        return 200, {"content": str(body.get("content") or ""), "exists": bool(body.get("exists"))}

    def soul_put(self, p: str, body: dict, **_) -> Result:
        content = body.get("content")
        if not isinstance(content, str):
            raise HttpError(400, "invalid_body", "content must be a string")
        if len(content.encode("utf-8")) > SOUL_MAX_BYTES:
            raise HttpError(413, "too_large", f"SOUL.md is limited to {SOUL_MAX_BYTES // 1024} KB.")
        self._require_profile(p)
        self._call("PUT", f"/api/profiles/{quote(p)}/soul", body={"content": content})
        return 200, {"ok": True}


    # Token and cost totals for a profile (dashboard /api/analytics/usage). Only the totals and the
    # per-model and per-day rows are passed on.
    def usage(self, p: str, query: dict, **_) -> Result:
        try:
            days = max(1, min(365, int(query.get("days") or 30)))
        except ValueError:
            raise HttpError(400, "invalid_days", "days must be a number from 1 to 365")
        body = self._call("GET", "/api/analytics/usage", query={"profile": p, "days": days})
        return 200, {"days": days, "totals": body.get("totals") or {}, "by_model": body.get("by_model") or [],
                     "daily": body.get("daily") or []}

    # Slash commands, run by Hermes's own handlers (the ones Telegram uses) in the gateway that owns
    # the session. Only commands.catalog and slash.exec are sent; Hermes decides what a session may
    # run and refuses the rest (unsupported_command, with a hint when Hermes has one).
    def _gateway(self, p: str, method: str, params: dict) -> Any:
        try:
            return self.gateway.call(p, method, params)
        except GatewayRateLimited as e:
            raise _rate_limited(e) from None
        except GatewayUnavailable as e:
            log.warning("gateway unavailable for profile %s: %s (%s)", p, e.code, e)
            raise HttpError(503, "commands_unavailable", str(e), reason=e.code) from None
        except GatewayRefused as e:
            status, code, message = _COMMAND_REFUSALS.get(e.reason, (502, f"hermes_{e.reason}", f"Hermes refused the command ({e.reason})."))
            extra = {"detail": e.detail} if e.detail else {}
            raise HttpError(status, code, message + (f" {e.detail}" if e.detail else ""), reason=e.reason, **extra) from None

    def commands_catalog(self, p: str, **_) -> Result:
        body = self._gateway(p, "commands.catalog", {})
        body = body if isinstance(body, dict) else {}
        aliases: dict[str, list[str]] = {}
        for alias, canon in (body.get("canon") or {}).items():
            if isinstance(alias, str) and isinstance(canon, str) and alias != canon:
                aliases.setdefault(canon, []).append(alias.lstrip("/"))
        commands, seen = [], set()
        for cat in body.get("categories") or []:
            if not isinstance(cat, dict):
                continue
            for pair in cat.get("pairs") or []:
                if not (isinstance(pair, list) and len(pair) == 2 and all(isinstance(x, str) for x in pair)):
                    continue
                name = pair[0].lstrip("/")
                if name in seen:
                    continue
                seen.add(name)
                commands.append({"name": name, "description": pair[1][:300], "category": str(cat.get("name") or ""),
                                 "aliases": sorted(aliases.get(pair[0], []))})
        plugins = [n.lstrip("/") for n in (body.get("plugin_commands") or {}) if isinstance(n, str)]
        if self.cfg.mobile_scope:
            commands = [{**c, "aliases": []} for c in commands if c["name"] in ("status", "help", "title")]
            plugins = []
        return 200, {"commands": commands, "plugin_commands": plugins}

    def commands_run(self, p: str, body: dict, **_) -> Result:
        session_id, command = body.get("session_id"), body.get("command")
        if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
            raise HttpError(400, "invalid_body", "session_id must be a Hermes session id")
        if (not isinstance(command, str) or not command.startswith("/") or len(command) > 4000
                or any(ord(c) < 32 and c not in "\n\t" for c in command)):
            raise HttpError(400, "invalid_body", "command must be a slash command like /status (up to 4000 characters)")
        if set(body) - {"session_id", "command"}:
            raise HttpError(400, "invalid_body", "Only session_id and command are accepted.")
        if self.cfg.mobile_scope:
            # Fail closed: unknown/plugin/user aliases can invoke arbitrary handlers. Only a
            # small non-escalating command surface is available to a scoped mobile key.
            simple = command in ("/status", "/help")
            title = (command.startswith("/title ") and bool(command[7:].strip())
                     and all(c.isprintable() and c not in "/%;|&\\" for c in command[7:]))
            if not (simple or title):
                raise HttpError(403, "command_denied", "Mobile commands are limited to /status, /help and single-line /title text.")
        result = self._gateway(p, "slash.exec", {"session_id": session_id, "command": command})
        result = result if isinstance(result, dict) else {}
        if result.get("type") == "send" and isinstance(result.get("message"), str):
            return 200, {"type": "send", "message": result["message"]}
        return 200, {"type": "exec", "output": str(result.get("output") or "")}


    # ------------------------------------------------------------------ shared Bot Chat
    def _shared_chat_enabled(self) -> None:
        if not self.cfg.shared_chat:
            raise HttpError(404, "shared_chat_disabled",
                            "This bridge doesn't relay the shared Bot Chat (shared_chat is off); the app keeps "
                            "using the API server.")

    @staticmethod
    def _bot_chat_row(listing: Any) -> dict:
        rows = listing.get("sessions") if isinstance(listing, dict) else None
        for row in rows or []:
            if isinstance(row, dict) and isinstance(row.get("session_id"), str) and row.get("title") == BOT_CHAT_TITLE:
                return row
        raise HttpError(404, "bot_chat_missing",
                        "This profile has no Bot Chat yet. Open the agent once in Hermes Desktop or the Webapp "
                        "(or run `hermes -p <profile> chat -c \"Bot Chat\" --create-if-missing` on the server).")

    def _gateway_read(self, p: str, calls: list) -> list:
        try:
            return self.gateway.read(p, calls)
        except GatewayRateLimited as e:
            raise _rate_limited(e) from None
        except GatewayUnavailable as e:
            log.warning("gateway unavailable for profile %s: %s (%s)", p, e.code, e)
            raise HttpError(503, "chat_unavailable", str(e), reason=e.code) from None
        except GatewayRefused as e:
            raise HttpError(502, f"hermes_{e.reason}", f"Hermes refused the request ({e.reason}).", reason=e.reason) from None

    _LOOKUP = ("session.list", {"title": BOT_CHAT_TITLE, "include_hidden": True})

    def bot_chat(self, p: str, **_) -> Result:
        self._shared_chat_enabled()
        row = self._bot_chat_row(self._gateway_read(p, [self._LOOKUP])[0])
        return 200, {"session_id": row["session_id"], "id": row.get("id") or row["session_id"], "title": BOT_CHAT_TITLE,
                     "message_count": row.get("message_count"), "running": bool(row.get("running")),
                     "transport": "hermes-gateway-v1", "socket": f"/v1/profiles/{p}/bot-chat/socket"}

    def bot_chat_messages(self, p: str, query: dict, **_) -> Result:
        """The newest ``limit`` transcript rows (``session.transcript`` order latest: no attach, no
        write), oldest first, as {role, content, timestamp} for user and assistant rows only."""
        self._shared_chat_enabled()
        raw = query.get("limit", "200")
        if not raw.isdigit() or not 1 <= int(raw) <= 500:
            raise HttpError(400, "invalid_limit", "limit must be a number from 1 to 500")
        rows: dict = {}

        def transcript(listing):
            rows["chat"] = self._bot_chat_row(listing)
            return {"session_id": rows["chat"]["session_id"], "order": "latest", "limit": int(raw)}
        _, page = self._gateway_read(p, [self._LOOKUP, ("session.transcript", transcript)])
        items = page.get("rows") if isinstance(page, dict) else None
        out = []
        for row in items or []:
            if (not isinstance(row, dict) or row.get("row_kind", "message") != "message"
                    or row.get("role") not in ("user", "assistant") or not isinstance(row.get("text"), str)):
                continue
            out.append({**({"id": row["row_id"]} if isinstance(row.get("row_id"), (int, str)) else {}),
                        "role": row["role"], "content": row["text"], "timestamp": row.get("timestamp")})
        out.sort(key=lambda m: m["timestamp"] if isinstance(m["timestamp"], (int, float)) else 0)
        return 200, {"session_id": rows["chat"]["session_id"], "messages": out,
                     "more": bool(isinstance(page, dict) and page.get("next_cursor"))}

    def bot_chat_socket(self, p: str, headers: dict, **_) -> Result:
        """Upgrade to the relay (server.py writes the 101 and runs it). Auth, profile scope and the
        handshake are checked before Hermes's gateway is touched."""
        self._shared_chat_enabled()
        problem = handshake_problem(headers)
        if problem == "upgrade_required":
            raise HttpError(426, "upgrade_required", "This endpoint is a WebSocket (hermes-gateway-v1).")
        if problem == "origin_forbidden":
            raise HttpError(403, "origin_forbidden", "Browsers can't open the Bot Chat relay; it's for the app.")
        if problem:
            raise HttpError(400, problem, "Send a WebSocket upgrade offering exactly the hermes-gateway-v1 protocol.")
        release = self._claim_relay(p)
        try:
            upstream = self.gateway.open(p)
        except GatewayRateLimited as e:
            release()
            raise _rate_limited(e) from None
        except GatewayUnavailable as e:
            release()
            log.warning("gateway unavailable for profile %s: %s (%s)", p, e.code, e)
            raise HttpError(503, "chat_unavailable", str(e), reason=e.code) from None
        except BaseException:
            release()
            raise
        try:
            row = self._bot_chat_row(upstream.rpc(*self._LOOKUP))
        except GatewayRefused as e:
            upstream.close()
            release()
            raise HttpError(502, f"hermes_{e.reason}", f"Hermes refused the lookup ({e.reason}).") from None
        except GatewayUnavailable as e:
            upstream.close()
            release()
            raise HttpError(503, "chat_unavailable", str(e), reason=e.code) from None
        except BaseException:
            upstream.close()
            release()
            raise
        upstream.persist()
        ids = {row["session_id"]} | ({row["id"]} if isinstance(row.get("id"), str) else set())
        return 101, Relay(BotChatScope(p, ids), upstream, on_close=release)

    def _claim_relay(self, p: str) -> Callable[[], None]:
        """A slot for one relay socket (released when it closes), or 429 when the profile or the bridge is full."""
        with self._relay_lock:
            if sum(self._relays.values()) >= self.cfg.shared_chat_max_sockets:
                raise HttpError(429, "too_many_sockets", "The bridge has as many Bot Chat connections open as it allows; "
                                "close one or try again shortly.", retry_after=5)
            if self._relays.get(p, 0) >= self.cfg.shared_chat_max_sockets_per_profile:
                raise HttpError(429, "too_many_sockets", "This bot has as many Bot Chat connections open as the bridge "
                                "allows; close one or try again shortly.", retry_after=5)
            self._relays[p] = self._relays.get(p, 0) + 1
        done = threading.Lock()

        def release() -> None:
            if not done.acquire(blocking=False):
                return
            with self._relay_lock:
                left = self._relays.get(p, 0) - 1
                if left > 0:
                    self._relays[p] = left
                else:
                    self._relays.pop(p, None)
        return release


def _rate_limited(e: GatewayRateLimited) -> HttpError:
    log.warning("gateway ticket budget spent; refusing for %ss", e.retry_after)
    return HttpError(429, "rate_limited", str(e), retry_after=e.retry_after)


SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$")
_COMMAND_REFUSALS = {
    "unsupported_command": (422, "command_unsupported", "Hermes doesn't run this command for this chat."),
    "not_found": (404, "session_not_owned",
                  "Hermes's gateway doesn't run commands for this session. It runs them in the bot's Bot Chat; "
                  "sessions made through the API server aren't owned by the gateway."),
    "permission_denied": (403, "command_denied", "Hermes didn't allow this command here."),
    "session_busy": (409, "session_busy", "The bot is busy with a reply; try again when it's done."),
    "invalid_params": (400, "invalid_command", "Hermes couldn't read that command."),
    "profile_mismatch": (404, "session_not_owned", "That session belongs to another profile."),
}

SOUL_MAX_BYTES = 48 * 1024  # under MAX_BODY, leaving room for JSON escaping


# ---------------------------------------------------------------------- small helpers
def _incompatible(path: str, resp: UpstreamResponse, why: str) -> dict:
    return {"ok": False, "code": "dashboard_incompatible", "checks": [],
            "message": f"Hermes dashboard API mismatch at {path} (HTTP {resp.status}; {why}). hermes-bridge "
                       f"{__version__} was tested against hermes-agent {TESTED_HERMES['release_date']} "
                       f"({TESTED_HERMES['commit']}); update the bridge or Hermes."}


def _upstream_error(resp: UpstreamResponse) -> HttpError:
    detail = resp.body.get("detail") if isinstance(resp.body, dict) else None
    if isinstance(detail, list):  # FastAPI validation errors
        detail = "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
    message = str(detail or (resp.body.get("error") if isinstance(resp.body, dict) else "") or f"HTTP {resp.status}")
    if resp.status in (401, 403):
        return HttpError(502, "dashboard_token_rejected", "The Hermes dashboard rejected the bridge's session token.")
    status = resp.status if 400 <= resp.status < 500 else 502
    return HttpError(status, f"hermes_{resp.status}", message)


def _json_body(raw: bytes) -> dict:
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise HttpError(400, "invalid_json", "Body must be JSON.") from None
    if not isinstance(body, dict):
        raise HttpError(400, "invalid_json", "Body must be a JSON object.")
    return body


def _pick(body: dict, fields: dict[str, type]) -> dict:
    out = {}
    for key, typ in fields.items():
        if key in body and body[key] is not None:
            if not isinstance(body[key], typ) or (typ is int and isinstance(body[key], bool)):
                raise HttpError(400, "invalid_body", f"{key} must be {typ.__name__}")
            out[key] = body[key]
    return out


def _bool(body: dict, key: str) -> bool:
    if not isinstance(body.get(key), bool):
        raise HttpError(400, "invalid_body", f"{key} must be true or false")
    return body[key]


def _unquote(s: str) -> str:
    from urllib.parse import unquote
    return unquote(s)
