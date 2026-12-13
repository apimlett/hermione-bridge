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

    def test_unscoped_clone_still_gets_the_sandbox(self):
        # A cloned config may carry the source's backend; the policy must win over it.
        self.bridge.cfg = replace(self.bridge.cfg, allowed_profiles=None, new_profile_prefix=None)
        self.dash.fake.config["scout"] = {"terminal": {"backend": "local"}}
        status, _ = self.create("research", clone_from="scout")
        self.assertEqual(status, 201)
        self.assertEqual(self.dash.fake.config["research"]["terminal"]["backend"], "docker")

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

    def test_status_reports_the_policy(self):
        import json
        status, body = self.bridge.handle("GET", "/v1/status", {}, {"authorization": "Bearer synthetic-test-key"}, b"")
        body = body if isinstance(body, dict) else json.loads(body)
        self.assertEqual(body["policy"]["new_profile_sandbox"], {"backend": "docker", "cpu": 2.0, "memory_mb": 4096})


if __name__ == "__main__":
    unittest.main()
