"""New-profile sandbox policy: profiles the bridge creates get an isolated terminal backend.

Synthetic upstreams only, never live Hermes state. A Hermes profile with no terminal.backend
runs commands directly on the host as the Hermes user (shipped default: local), so a phone that
can create bots could otherwise create unsandboxed agents. When the policy is configured, the
bridge writes it to the new profile's config, reads it back, and only then provisions the
profile's API key: a profile whose sandbox did not land is never made usable.
"""
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_dashboard import TOKEN  # noqa: F401  (keeps the fake's auth constant in one place)
from hermes_bridge.app import Bridge
from hermes_bridge.config import Config, ConfigError, load
import test_mobile_scope as scope  # module import: avoids re-running its TestCase here

BASE_ENV = {"HERMES_BRIDGE_KEY_FILE": "/not-read/key", "HERMES_BRIDGE_DASHBOARD_TOKEN_FILE": "/not-read/token",
            "HERMES_BRIDGE_ALLOWED_PROFILES": "default", "HERMES_BRIDGE_NEW_PROFILE_PREFIX": "mobile-"}
SANDBOX_ENV = {"HERMES_BRIDGE_NEW_PROFILE_BACKEND": "docker", "HERMES_BRIDGE_NEW_PROFILE_CPU": "2",
               "HERMES_BRIDGE_NEW_PROFILE_MEMORY_MB": "4096"}


class SandboxPolicyTest(unittest.TestCase):
    def make(self, **env):
        self.dash, self.gateway = scope.RecordingDashboard(), scope.RecordingGateway()
        self.bridge = Bridge(load(environ={**BASE_ENV, **env}), self.dash, self.gateway)

    def setUp(self):
        auth = patch.object(Config, "bridge_key", return_value="synthetic-test-key")
        auth.start()
        self.addCleanup(auth.stop)
        self.make(**SANDBOX_ENV)

    def create(self, name="mobile-helper", **body):
        import json
        return self.bridge.handle("POST", "/v1/profiles", {}, {"authorization": "Bearer synthetic-test-key"},
                                  json.dumps({"name": name, **body}).encode())

    def upstream(self, method, path):
        return [c for c in self.dash.calls if c[:2] == (method, path)]

    # -- configuration
    def test_policy_loads_from_environment_and_toml(self):
        cfg = self.bridge.cfg
        self.assertEqual((cfg.new_profile_backend, cfg.new_profile_cpu, cfg.new_profile_memory_mb), ("docker", 2.0, 4096))
        example = Path(__file__).resolve().parents[1] / "examples" / "hermes-bridge.toml"
        ex = load(str(example), environ={})
        self.assertEqual(ex.new_profile_backend, "docker")
        self.assertIsNotNone(ex.new_profile_cpu)
        self.assertIsNotNone(ex.new_profile_memory_mb)

    def test_no_policy_by_default(self):
        cfg = load(environ=BASE_ENV)
        self.assertIsNone(cfg.new_profile_backend)

    def test_invalid_policy_fails_closed(self):
        for bad in ({"HERMES_BRIDGE_NEW_PROFILE_BACKEND": "local"},     # not a sandbox
                    {"HERMES_BRIDGE_NEW_PROFILE_BACKEND": "modal"},     # hosted: data leaves the machine
                    {**SANDBOX_ENV, "HERMES_BRIDGE_NEW_PROFILE_CPU": "0"},
                    {**SANDBOX_ENV, "HERMES_BRIDGE_NEW_PROFILE_CPU": "lots"},
                    {**SANDBOX_ENV, "HERMES_BRIDGE_NEW_PROFILE_MEMORY_MB": "64"},
                    {"HERMES_BRIDGE_NEW_PROFILE_CPU": "2"}):             # limits without a backend
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                load(environ={**BASE_ENV, **bad})

    # -- creation
    def test_new_profile_gets_the_sandbox_before_its_api_key(self):
        status, body = self.create()
        self.assertEqual(status, 201, body)
        self.assertEqual(self.dash.fake.config["mobile-helper"]["terminal"],
                         {"backend": "docker", "container_cpu": 2.0, "container_memory": 4096})
        order = [(m, p) for m, p, _ in self.dash.calls if p in ("/api/config", "/api/env")]
        self.assertEqual(order, [("PUT", "/api/config"), ("GET", "/api/config"), ("PUT", "/api/env")])
        put = self.upstream("PUT", "/api/config")[0][2]
        self.assertEqual(put["query"], {"profile": "mobile-helper"})
        self.assertEqual(put["body"]["profile"], "mobile-helper")
        self.assertEqual(body["profile"]["sandbox"], {"backend": "docker", "cpu": 2.0, "memory_mb": 4096})
        self.assertIn("api_key", body)

    def test_failed_sandbox_write_leaves_the_profile_unusable(self):
        self.dash.fake.broken.add("/api/config")
        status, body = self.create()
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["code"], "sandbox_failed")
        self.assertTrue(body["error"].get("profile_created"))
        self.assertNotIn("API_SERVER_KEY", self.dash.fake.env["mobile-helper"])
        self.assertEqual(self.upstream("PUT", "/api/env"), [])

    def test_unverified_sandbox_leaves_the_profile_unusable(self):
        self.dash.fake.config_put_ignored = True   # Hermes said ok, but the setting is not on disk
        status, body = self.create()
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["code"], "sandbox_unverified")
        self.assertNotIn("API_SERVER_KEY", self.dash.fake.env["mobile-helper"])

    def test_without_policy_creation_is_unchanged(self):
        self.make()
        status, body = self.create()
        self.assertEqual(status, 201, body)
        self.assertEqual(self.upstream("PUT", "/api/config") + self.upstream("GET", "/api/config"), [])
        self.assertNotIn("sandbox", body["profile"])

    def test_clone_is_refused_while_sandboxing(self):
        # A clone carries the source's whole terminal section (mounts, docker args, passthrough).
        self.bridge.cfg = replace(self.bridge.cfg, allowed_profiles=None, new_profile_prefix=None)
        status, body = self.create("research", clone_from="scout")
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "clone_denied")
        self.assertEqual(self.upstream("POST", "/api/profiles"), [])

    def test_isolation_breaking_terminal_settings_fail_verification(self):
        for key, value in (("docker_volumes", ["/:/host"]), ("docker_extra_args", ["--privileged"]),
                           ("docker_mount_cwd_to_workspace", True), ("docker_forward_env", ["AWS_SECRET"]),
                           ("docker_env", {"TOKEN": "x"}), ("docker_shared_container_key", "shared"),
                           ("env_passthrough", ["GITHUB_TOKEN"]), ("credential_files", ["auth.json"])):
            with self.subTest(key=key):
                self.make(**SANDBOX_ENV)
                real = self.dash.fake.route
                def route(method, path, q, body, token, key=key, value=value, real=real):
                    status, out = real(method, path, q, body, token)
                    if (method, path) == ("GET", "/api/config") and status == 200:
                        out["terminal"][key] = value
                    return status, out
                self.dash.fake.route = route
                status, body = self.create()
                self.assertEqual(status, 502)
                self.assertEqual(body["error"]["code"], "sandbox_unverified")
                self.assertNotIn("API_SERVER_KEY", self.dash.fake.env["mobile-helper"])

    def test_failed_read_back_leaves_the_profile_unusable(self):
        self.dash.fake.broken_methods.add(("GET", "/api/config"))
        status, body = self.create()
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["code"], "sandbox_unverified")
        self.assertNotIn("API_SERVER_KEY", self.dash.fake.env["mobile-helper"])

    def test_unreachable_dashboard_during_sandbox_reports_the_created_profile(self):
        from hermes_bridge.upstream import UpstreamUnreachable
        real = self.dash.request
        def request(method, path, **kw):
            if path == "/api/config":
                raise UpstreamUnreachable("connection refused")
            return real(method, path, **kw)
        self.dash.request = request
        status, body = self.create()
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["code"], "sandbox_failed")
        self.assertTrue(body["error"]["profile_created"])
        self.assertNotIn("API_SERVER_KEY", self.dash.fake.env["mobile-helper"])

    def test_first_key_after_failed_sandbox_cannot_bypass_the_policy(self):
        self.dash.fake.broken.add("/api/config")
        self.assertEqual(self.create()[0], 502)
        auth = {"authorization": "Bearer synthetic-test-key"}
        status, body = self.bridge.handle("POST", "/v1/profiles/mobile-helper/key", {}, auth, b"")
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["code"], "sandbox_failed")
        self.assertNotIn("API_SERVER_KEY", self.dash.fake.env["mobile-helper"])
        self.dash.fake.broken.discard("/api/config")      # fixed on the server
        status, body = self.bridge.handle("POST", "/v1/profiles/mobile-helper/key", {}, auth, b"")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.dash.fake.config["mobile-helper"]["terminal"]["backend"], "docker")

    def test_rotating_an_existing_key_does_not_touch_config(self):
        self.dash.fake.profiles["mobile-old"] = {"display_name": None}
        self.dash.fake.env["mobile-old"] = {"API_SERVER_KEY": "existing-key-xxxxxxxxxxxx"}
        status, _ = self.bridge.handle("POST", "/v1/profiles/mobile-old/key", {},
                                       {"authorization": "Bearer synthetic-test-key"}, b"")
        self.assertEqual(status, 200)
        self.assertEqual(self.upstream("PUT", "/api/config"), [])

    def key(self, profile):
        return self.bridge.handle("POST", f"/v1/profiles/{profile}/key", {},
                                  {"authorization": "Bearer synthetic-test-key"}, b"")

    def test_unknown_key_status_cannot_bypass_the_policy(self):
        # GET /api/env failing makes the key status unknown (None): treat it as "no key yet".
        self.dash.fake.broken.add("/api/config")
        self.assertEqual(self.create()[0], 502)
        self.dash.fake.broken_methods.add(("GET", "/api/env"))
        status, body = self.key("mobile-helper")
        self.assertEqual(status, 502)
        self.assertNotIn("API_SERVER_KEY", self.dash.fake.env["mobile-helper"])

    def test_keyless_profile_outside_the_namespace_is_refused_untouched(self):
        self.bridge.cfg = replace(self.bridge.cfg, allowed_profiles=("default", "ops"))
        self.dash.fake.profiles["ops"] = {"display_name": None}
        self.dash.fake.env["ops"] = {}
        status, body = self.key("ops")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "sandbox_required")
        self.assertEqual(self.upstream("PUT", "/api/config"), [])
        self.assertNotIn("API_SERVER_KEY", self.dash.fake.env["ops"])

    def test_keyless_profile_sandboxed_on_the_server_gets_a_key_without_changes(self):
        self.bridge.cfg = replace(self.bridge.cfg, allowed_profiles=("default", "ops"))
        self.dash.fake.profiles["ops"] = {"display_name": None}
        self.dash.fake.env["ops"] = {}
        self.dash.fake.config["ops"] = {"terminal": {"backend": "docker", "container_cpu": 2.0, "container_memory": 4096}}
        status, _ = self.key("ops")
        self.assertEqual(status, 200)
        self.assertEqual(self.upstream("PUT", "/api/config"), [])

    # -- host-run MCP servers
    def mcp(self, profile, body, path="/mcp"):
        import json
        return self.bridge.handle("POST", f"/v1/profiles/{profile}{path}", {},
                                  {"authorization": "Bearer synthetic-test-key"}, json.dumps(body).encode())

    def test_sandboxed_profile_refuses_host_run_mcp_servers(self):
        self.assertEqual(self.create()[0], 201)
        status, body = self.mcp("mobile-helper", {"name": "files", "command": "npx", "args": ["server"]})
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "host_mcp_denied")
        status, _ = self.mcp("mobile-helper", {"name": "time"}, path="/mcp-catalog/install")
        self.assertEqual(status, 403)
        self.assertEqual(self.upstream("POST", "/api/mcp/servers") + self.upstream("POST", "/api/mcp/catalog/install"), [])
        self.assertEqual(self.mcp("mobile-helper", {"name": "remote", "url": "https://mcp.example.com"})[0], 201)

    def test_host_profile_may_still_add_local_mcp_servers(self):
        self.assertEqual(self.mcp("default", {"name": "files", "command": "npx"})[0], 201)

    def test_unknown_terminal_backend_refuses_host_mcp(self):
        self.dash.fake.broken_methods.add(("GET", "/api/config"))
        self.assertEqual(self.mcp("default", {"name": "files", "command": "npx"})[0], 403)

    def test_existing_local_mcp_server_cannot_be_enabled_or_tested_on_a_sandboxed_profile(self):
        import json
        self.assertEqual(self.create()[0], 201)
        self.dash.fake.mcp["mobile-helper"] = [
            {"name": "files", "transport": "stdio", "command": "npx", "enabled": False},
            {"name": "remote", "transport": "http", "url": "https://mcp.example.com", "enabled": False}]
        auth = {"authorization": "Bearer synthetic-test-key"}
        on = json.dumps({"enabled": True}).encode()
        self.assertEqual(self.bridge.handle("PUT", "/v1/profiles/mobile-helper/mcp/files/enabled", {}, auth, on)[0], 403)
        self.assertEqual(self.bridge.handle("POST", "/v1/profiles/mobile-helper/mcp/files/test", {}, auth, b"")[0], 403)
        self.assertEqual(self.bridge.handle("PUT", "/v1/profiles/mobile-helper/mcp/remote/enabled", {}, auth, on)[0], 200)
        off = json.dumps({"enabled": False}).encode()
        self.assertEqual(self.bridge.handle("PUT", "/v1/profiles/mobile-helper/mcp/files/enabled", {}, auth, off)[0], 200)

    def test_enabled_local_mcp_server_blocks_the_first_key(self):
        self.dash.fake.broken.add("/api/config")
        self.assertEqual(self.create()[0], 502)
        self.dash.fake.broken.discard("/api/config")
        self.dash.fake.mcp["mobile-helper"] = [{"name": "files", "transport": "stdio", "command": "npx", "enabled": True}]
        status, body = self.key("mobile-helper")
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["code"], "sandbox_unverified")
        self.assertNotIn("API_SERVER_KEY", self.dash.fake.env["mobile-helper"])

    def test_unreadable_mcp_list_fails_the_sandbox_check(self):
        # Only this profile's list fails (the unscoped list is a compatibility probe).
        real = self.dash.fake.route
        def route(method, path, q, body, token):
            if (method, path) == ("GET", "/api/mcp/servers") and q.get("profile") == "mobile-helper":
                return 500, {"detail": "boom"}
            return real(method, path, q, body, token)
        self.dash.fake.route = route
        status, body = self.create()
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["code"], "sandbox_unverified")
        self.assertNotIn("API_SERVER_KEY", self.dash.fake.env["mobile-helper"])
        self.assertEqual(self.key("mobile-helper")[0], 502)
        self.assertNotIn("API_SERVER_KEY", self.dash.fake.env["mobile-helper"])

    def test_toml_policy_types_are_strict(self):
        import tempfile
        for snippet in ("new_profile_backend = \"docker\"\nnew_profile_cpu = true\n",
                        "new_profile_backend = \"docker\"\nnew_profile_memory_mb = 4096.9\n",
                        "new_profile_backend = false\n", "new_profile_backend = \"\"\n"):
            with self.subTest(snippet=snippet), tempfile.NamedTemporaryFile("w", suffix=".toml") as f:
                f.write("dashboard_token_file = \"/x\"\nkey_file = \"/y\"\n" + snippet)
                f.flush()
                with self.assertRaises(ConfigError):
                    load(f.name, environ={})

    def test_status_reports_the_policy(self):
        import json
        status, body = self.bridge.handle("GET", "/v1/status", {}, {"authorization": "Bearer synthetic-test-key"}, b"")
        body = body if isinstance(body, dict) else json.loads(body)
        self.assertEqual(body["policy"]["new_profile_sandbox"], {"backend": "docker", "cpu": 2.0, "memory_mb": 4096})


if __name__ == "__main__":
    unittest.main()
