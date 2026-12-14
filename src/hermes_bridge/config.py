"""Settings from environment variables, optionally overlaid on a TOML file (env wins)."""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

ENV = {
    "listen": "HERMES_BRIDGE_LISTEN",
    "dashboard_url": "HERMES_BRIDGE_DASHBOARD_URL",
    "dashboard_token_file": "HERMES_BRIDGE_DASHBOARD_TOKEN_FILE",
    "key_file": "HERMES_BRIDGE_KEY_FILE",
    "base_path": "HERMES_BRIDGE_BASE_PATH",
    "dashboard_profile": "HERMES_BRIDGE_DASHBOARD_PROFILE",
    "allowed_profiles": "HERMES_BRIDGE_ALLOWED_PROFILES",
    "new_profile_prefix": "HERMES_BRIDGE_NEW_PROFILE_PREFIX",
    "timeout": "HERMES_BRIDGE_TIMEOUT",
    "hermes_home": "HERMES_BRIDGE_HERMES_HOME",
    "worker_observability": "HERMES_BRIDGE_WORKER_OBSERVABILITY",
    "shared_chat": "HERMES_BRIDGE_SHARED_CHAT",
    "shared_chat_max_sockets": "HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS",
    "shared_chat_max_sockets_per_profile": "HERMES_BRIDGE_SHARED_CHAT_MAX_SOCKETS_PER_PROFILE",
    "gateway_tickets_per_minute": "HERMES_BRIDGE_GATEWAY_TICKETS_PER_MINUTE",
    "new_profile_backend": "HERMES_BRIDGE_NEW_PROFILE_BACKEND",
    "new_profile_cpu": "HERMES_BRIDGE_NEW_PROFILE_CPU",
    "new_profile_memory_mb": "HERMES_BRIDGE_NEW_PROFILE_MEMORY_MB",
}

# Terminal backends the new-profile sandbox policy may set. Only host-local isolation: hosted
# sandboxes (modal, daytona, vercel_sandbox) run the agent's commands and data on someone else's
# infrastructure, and "local" is the unsandboxed default the policy exists to avoid.
SANDBOX_BACKENDS = ("docker",)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    dashboard_url: str
    dashboard_token_file: Path
    key_file: Path
    base_path: str = ""          # e.g. "/bridge" when a proxy forwards the prefix unstripped
    dashboard_profile: str = "default"  # the profile the dashboard backend was launched as
    timeout: float = 30.0
    hermes_home: Path = Path("~/.hermes")  # Hermes's root home (profiles live in <root>/profiles/<name>)

    allowed_profiles: tuple[str, ...] | None = None
    new_profile_prefix: str | None = None
    worker_observability: bool = False
    # Relay each profile's canonical "Bot Chat" over Hermes's gateway WebSocket (relay.py). Off by
    # default: it lets the bridge key run agent turns, which it otherwise cannot.
    shared_chat: bool = False
    # Relay limits. Each relay socket holds a gateway connection and a bridge thread; every gateway
    # call (relay socket, Bot Chat read, slash command) mints a one-use ticket in Hermes's TicketStore,
    # which every local client shares (1024 entries, 30 s; gateway/runtime_bootstrap.py).
    shared_chat_max_sockets: int = 16
    shared_chat_max_sockets_per_profile: int = 4
    gateway_tickets_per_minute: int = 60

    # New-profile sandbox policy. Hermes runs a profile with no terminal.backend directly on the
    # host as the Hermes user; when set, every profile the bridge creates gets this backend and
    # these limits before its API key is provisioned. None = leave Hermes's default.
    new_profile_backend: str | None = None
    new_profile_cpu: float | None = None
    new_profile_memory_mb: int | None = None

    def __post_init__(self) -> None:
        if type(self.worker_observability) is not bool:
            raise ConfigError("worker_observability must be a boolean")
        if type(self.shared_chat) is not bool:
            raise ConfigError("shared_chat must be a boolean")
        if self.shared_chat and self.allowed_profiles is None:
            # Without an explicit allowlist the bridge key would reach every profile's Bot Chat,
            # the default profile's included.
            raise ConfigError("shared_chat needs mobile scope with allowed_profiles set (list the profiles whose "
                              "Bot Chat the app may use; [] allows only new_profile_prefix profiles)")
        for name, upper in (("shared_chat_max_sockets", 256), ("shared_chat_max_sockets_per_profile", 64),
                            ("gateway_tickets_per_minute", 600)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= upper:
                raise ConfigError(f"{name} must be a whole number from 1 to {upper}")
        if self.shared_chat_max_sockets_per_profile > self.shared_chat_max_sockets:
            raise ConfigError("shared_chat_max_sockets_per_profile can't exceed shared_chat_max_sockets "
                              "(the per profile limit is part of the overall one)")
        if self.new_profile_backend is not None and self.new_profile_backend not in SANDBOX_BACKENDS:
            raise ConfigError(f"new_profile_backend must be one of {', '.join(SANDBOX_BACKENDS)} "
                              f"(got {self.new_profile_backend!r})")
        if self.new_profile_backend is None and (self.new_profile_cpu is not None or self.new_profile_memory_mb is not None):
            raise ConfigError("new_profile_cpu / new_profile_memory_mb need new_profile_backend")
        if self.new_profile_cpu is not None and not (0.25 <= self.new_profile_cpu <= 64):
            raise ConfigError("new_profile_cpu must be between 0.25 and 64")
        if self.new_profile_memory_mb is not None and not (256 <= self.new_profile_memory_mb <= 262144):
            raise ConfigError("new_profile_memory_mb must be between 256 and 262144")
        if self.allowed_profiles is not None:
            if (not isinstance(self.allowed_profiles, tuple)
                    or any(not isinstance(p, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", p)
                           or p == "all" for p in self.allowed_profiles)):
                raise ConfigError("allowed_profiles must contain valid profile ids (not 'all')")
        if self.new_profile_prefix is not None:
            if (not isinstance(self.new_profile_prefix, str)
                    or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,61}[-_]", self.new_profile_prefix)):
                raise ConfigError("new_profile_prefix must be a lowercase profile prefix ending in '-' or '_' (2-63 characters)")

    @property
    def mobile_scope(self) -> bool:
        return self.allowed_profiles is not None or self.new_profile_prefix is not None

    @property
    def new_profile_sandbox(self) -> dict | None:
        """The policy as written to and reported for new profiles, or None when unset."""
        if self.new_profile_backend is None:
            return None
        return {"backend": self.new_profile_backend, "cpu": self.new_profile_cpu, "memory_mb": self.new_profile_memory_mb}

    def dashboard_token(self) -> str:
        return _read_secret(self.dashboard_token_file, "dashboard token")

    def bridge_key(self) -> str:
        return _read_secret(self.key_file, "bridge key")


def _read_secret(path: Path, what: str) -> str:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError(f"cannot read the {what} file {path}: {exc.strerror}") from None
    # Accept either a bare value or a single KEY=value line (env-file style).
    if "=" in value and "\n" not in value:
        value = value.split("=", 1)[1].strip()
    if len(value) < 16:
        raise ConfigError(f"the {what} in {path} is missing or shorter than 16 characters")
    return value


def load(config_file: str | None = None, environ: dict | None = None) -> Config:
    env = os.environ if environ is None else environ
    raw: dict = {}
    if config_file:
        with open(config_file, "rb") as fh:
            raw = tomllib.load(fh)
    for key, var in ENV.items():
        if var in env and (key in ("allowed_profiles", "new_profile_prefix", "worker_observability", "shared_chat") or env[var]):
            raw[key] = env[var]
    for key, kind in (("new_profile_cpu", float), ("new_profile_memory_mb", int)):
        if key in raw:
            value = raw[key]
            try:
                if isinstance(value, bool):
                    raise ValueError
                number = float(value)
                if kind is int and not number.is_integer():
                    raise ValueError
                raw[key] = kind(number)
            except (TypeError, ValueError):
                raise ConfigError(f"{key} must be {'a whole' if kind is int else 'a'} number, got {value!r}") from None
    for key in ("shared_chat_max_sockets", "shared_chat_max_sockets_per_profile", "gateway_tickets_per_minute"):
        if key in raw:
            value = raw[key]
            if isinstance(value, str) and value.strip().isdigit():
                value = int(value)
            if type(value) is not int:
                raise ConfigError(f"{key} must be a whole number, got {value!r}")
            raw[key] = value
    if "new_profile_backend" in raw and not (isinstance(raw["new_profile_backend"], str) and raw["new_profile_backend"]):
        raise ConfigError(f"new_profile_backend must be a backend name, got {raw['new_profile_backend']!r}")
    flags = {}
    for flag in ("worker_observability", "shared_chat"):
        value = raw.get(flag, False)
        if isinstance(value, str) and value in ("true", "false"):
            value = value == "true"
        if type(value) is not bool:
            raise ConfigError(f"{flag} must be true or false")
        flags[flag] = value
    listen = str(raw.get("listen", "127.0.0.1:8765"))
    host, _, port = listen.rpartition(":")
    if not host or not port.isdigit():
        raise ConfigError(f"listen must be HOST:PORT, got {listen!r}")
    for required in ("dashboard_token_file", "key_file"):
        if not raw.get(required):
            raise ConfigError(f"{required} is required (env {ENV[required]})")
    base = str(raw.get("base_path", "")).rstrip("/")
    if base and not base.startswith("/"):
        raise ConfigError("base_path must start with '/'")
    return Config(
        host=host.strip("[]"), port=int(port),
        dashboard_url=str(raw.get("dashboard_url", "http://127.0.0.1:9120")).rstrip("/"),
        dashboard_token_file=Path(raw["dashboard_token_file"]), key_file=Path(raw["key_file"]),
        allowed_profiles=(tuple(x.strip(" ") for x in raw["allowed_profiles"].split(",") if x.strip(" "))
                          if isinstance(raw.get("allowed_profiles"), str)
                          else tuple(raw["allowed_profiles"]) if "allowed_profiles" in raw else None),
        new_profile_prefix=raw.get("new_profile_prefix"),
        worker_observability=flags["worker_observability"], shared_chat=flags["shared_chat"],
        **{k: raw[k] for k in ("shared_chat_max_sockets", "shared_chat_max_sockets_per_profile", "gateway_tickets_per_minute")
           if k in raw},
        base_path=base, dashboard_profile=str(raw.get("dashboard_profile", "default")),
        timeout=float(raw.get("timeout", 30)),
        hermes_home=Path(str(raw.get("hermes_home", "~/.hermes"))).expanduser(),
        new_profile_backend=raw.get("new_profile_backend"),
        new_profile_cpu=raw.get("new_profile_cpu"), new_profile_memory_mb=raw.get("new_profile_memory_mb"))
