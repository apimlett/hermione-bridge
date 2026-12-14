# hermes-bridge

A small, allowlisting management API for a self-hosted [Hermes Agent](https://github.com/NousResearch/hermes-agent)
(by Nous Research). It lets a phone app (built for [Hermes Mobile](https://github.com/suryavamsi6/hermes-app))
manage profiles, MCP servers, routines, skills, toolsets, plugins, memory and personas **without exposing
the Hermes dashboard**.

- Standard library only (Python 3.11+). No runtime dependencies. Runs on any Linux: bare metal, Docker,
  Incus/LXC, a VPS, a Raspberry Pi.
- Forwards an **allowlist** of the dashboard's own REST API (documented by Hermes under *Web Dashboard →
  REST API*). Any path not in its route table is a 404 that never reaches Hermes.
- Never forwards the dashboard's terminal/PTY, file browser, secret reveal, raw `/api/env` reads, config
  writes, backups, credentials or OAuth routes.
- Checks on startup, and every 5 minutes, that every dashboard route it uses still answers in the shape it
  expects. If one doesn't, it says so instead of guessing.

Chat doesn't go through the bridge. Chat stays on Hermes's own API server (`/v1/…`, `/p/<profile>/…`).
**The bridge is optional**: Hermes Mobile chats fine without it.

## Why it exists

Hermes's API server (port 8642) is built for chat. Management (profiles, MCP, cron jobs, plugins, skills,
memory) lives in the **web dashboard API**, which is far too powerful to put on the internet: it includes a
terminal, a file browser and secret reveal. The bridge is a narrow door into it:

- it exposes only the routes a mobile client needs, each validated;
- it has its own key, separate from your Hermes chat keys;
- it adds three things the dashboard can't do in one call: a profile list with display names and
  "has a chat key" flags, **creating a profile together with its own chat key** (written into that
  profile's `.env`, returned once), and **rotating a profile's chat key**;
- it lets a phone run **slash commands** (`/status`, `/title`, `/yolo`, `/reasoning`, `/plan`, …) with
  Hermes's own handlers, the same ones Telegram uses (see [Slash commands](#slash-commands)).

## How it fits together

```
phone ──HTTPS──▶ your proxy (Tailscale Funnel, Caddy, nginx, Cloudflare Tunnel…)
                   ├─ /        ──▶ Hermes API server   127.0.0.1:8642  (chat; per-profile API_SERVER_KEY)
                   └─ /bridge  ──▶ hermes-bridge       127.0.0.1:8765  (management; bridge key)
                                     ├─ loopback ──▶ `hermes serve`   127.0.0.1:9120  (fixed session token)
                                     └─ gateway.sock + loopback /api/ws ──▶ `hermes gateway` (slash commands)
```

The bridge needs a Hermes dashboard backend that accepts a **fixed session token**: a loopback-only
`hermes serve` started with `HERMES_DASHBOARD_SESSION_TOKEN` in its **process environment** (a line in
`~/.hermes/.env` is ignored for this variable). A dashboard bound to a LAN or public address uses browser
login instead, and the bridge refuses it with an explanation.

Two gotchas, both handled by the example units:

- **Browser login can switch on even on loopback.** If `dashboard.public_url` (or
  `HERMES_DASHBOARD_PUBLIC_URL`) names a non-loopback host, which is common when a browser dashboard sits
  behind a reverse proxy, Hermes gates *every* dashboard process behind browser login. The backend unit sets
  `HERMES_DASHBOARD_PUBLIC_URL=http://127.0.0.1:9120` for itself, which beats `config.yaml`. Keep your
  browser dashboard's public URL in `config.yaml`, **not** in `~/.hermes/.env` (Hermes loads `.env` over the
  process environment, so a value there would gate the private backend again).
- **Start order.** If you already run a browser dashboard, leave it alone and start a second, private backend
  with `--isolated`. Start it *after* your main dashboard: the first dashboard on a host owns Hermes's
  "host backend" record, and a headless one owning it makes a later `hermes dashboard` restart refuse to start.

## Quick start (any Linux, as the user that runs Hermes)

Run these where Hermes runs (the host, or inside its container), as the same user.

```bash
# 0. Get the code
git clone https://github.com/suryavamsi6/hermes-bridge.git && cd hermes-bridge
pipx install .                      # or: uv tool install .   or: pip install --user .

# 1. Secrets: a bridge key for clients, and a session token shared with the private Hermes backend.
#    Created with mode 0600, 256-bit random, never printed.
hermes-bridge init --key-file ~/.config/hermes-bridge/bridge-key \
                   --dashboard-token-file ~/.config/hermes-bridge/dashboard-token
printf 'HERMES_DASHBOARD_SESSION_TOKEN=%s\n' "$(cat ~/.config/hermes-bridge/dashboard-token)" \
  > ~/.config/hermes-bridge/backend.env && chmod 600 ~/.config/hermes-bridge/backend.env

# 2. Run the private backend and the bridge (systemd user units; see below for other ways).
mkdir -p ~/.config/systemd/user
cp examples/hermes-bridge-backend.service examples/hermes-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now hermes-bridge-backend hermes-bridge
loginctl enable-linger "$USER"      # keep user services running after you log out

# 3. Check it
hermes-bridge check                 # needs the same env as the service, or: --config examples/hermes-bridge.toml
curl http://127.0.0.1:8765/v1/health
curl -H "Authorization: Bearer $(cat ~/.config/hermes-bridge/bridge-key)" http://127.0.0.1:8765/v1/status
```

Then expose it (next section) and paste the bridge key into the app (**Settings → Connection → Hermes
bridge key**). Read it once with `cat ~/.config/hermes-bridge/bridge-key`; don't paste it into chats or issues.

The example units assume `hermes` and `hermes-bridge` are in `~/.local/bin`; adjust `ExecStart` if not
(`command -v hermes`).

## Running it other ways

**Plain Python, no install** (handy for a first try):

```bash
export HERMES_BRIDGE_KEY_FILE=~/.config/hermes-bridge/bridge-key
export HERMES_BRIDGE_DASHBOARD_TOKEN_FILE=~/.config/hermes-bridge/dashboard-token
# in one terminal: the private backend
env HERMES_DASHBOARD_SESSION_TOKEN="$(cat $HERMES_BRIDGE_DASHBOARD_TOKEN_FILE)" \
    HERMES_DASHBOARD_PUBLIC_URL=http://127.0.0.1:9120 \
    hermes serve --isolated --host 127.0.0.1 --port 9120
# in another: the bridge
PYTHONPATH=src python3 -m hermes_bridge serve
# or with uv:  uvx --from . hermes-bridge serve
```

**Docker.** The image is just Python plus this package. Run it in the same network namespace as the private
Hermes backend (for example `--network host`, or the Hermes container's namespace with
`--network container:<hermes>`), and mount the two secret files:

```bash
docker build -t hermes-bridge .
docker run -d --name hermes-bridge --network host --restart unless-stopped \
  -e HERMES_BRIDGE_LISTEN=127.0.0.1:8765 -e HERMES_BRIDGE_DASHBOARD_URL=http://127.0.0.1:9120 \
  -v ~/.config/hermes-bridge/bridge-key:/run/secrets/hermes_bridge_key:ro \
  -v ~/.config/hermes-bridge/dashboard-token:/run/secrets/hermes_dashboard_token:ro \
  hermes-bridge
```

The private `hermes serve` backend still runs wherever Hermes runs (inside the Hermes container if Hermes is
containerised), with the same session token.

**Incus / LXC containers.** Run both units inside the Hermes container as the Hermes user. Bind the bridge to
the container's address (`HERMES_BRIDGE_LISTEN=<container-ip>:8765`) and point the host's proxy at it; keep
`hermes serve` on `127.0.0.1` inside the container so it's never reachable from outside.

**NixOS** (example, adapt to your setup): a system service running as the Hermes user.

```nix
{ pkgs, ... }:
let
  hermes-bridge = pkgs.python3Packages.buildPythonApplication {
    pname = "hermes-bridge"; version = "0.4.0"; pyproject = true;
    src = pkgs.fetchFromGitHub { owner = "suryavamsi6"; repo = "hermes-bridge"; rev = "main"; hash = pkgs.lib.fakeHash; };
    build-system = [ pkgs.python3Packages.setuptools ];
  };
in {
  systemd.services.hermes-bridge = {
    description = "hermes-bridge";
    after = [ "network.target" "hermes-bridge-backend.service" ];
    wantedBy = [ "multi-user.target" ];
    environment = {
      HERMES_BRIDGE_LISTEN = "127.0.0.1:8765";
      HERMES_BRIDGE_DASHBOARD_URL = "http://127.0.0.1:9120";
      HERMES_BRIDGE_KEY_FILE = "/var/lib/hermes-bridge/bridge-key";
      HERMES_BRIDGE_DASHBOARD_TOKEN_FILE = "/var/lib/hermes-bridge/dashboard-token";
      HERMES_BRIDGE_HERMES_HOME = "/var/lib/hermes/.hermes";  # the Hermes user's home, for slash commands
    };
    serviceConfig = {
      User = "hermes";                       # the user that owns ~/.hermes
      ExecStart = "${hermes-bridge}/bin/hermes-bridge serve";
      Restart = "on-failure";
      NoNewPrivileges = true; ProtectSystem = "strict"; PrivateTmp = true;
    };
  };
  # Add a matching hermes-bridge-backend service that runs
  #   hermes serve --isolated --host 127.0.0.1 --port 9120
  # with HERMES_DASHBOARD_SESSION_TOKEN (EnvironmentFile) and HERMES_DASHBOARD_PUBLIC_URL=http://127.0.0.1:9120,
  # ordered after your browser dashboard. Generate the two secret files once with `hermes-bridge init`.
}
```

Replace `fakeHash` with the hash Nix reports on the first build. If your secrets manager (agenix, sops-nix)
already provides files, point the two `*_FILE` variables at them.

## Exposing it safely

- **Keep the bridge and the backend on loopback** (or a private container network). Put TLS in a proxy.
- **Never expose the Hermes dashboard ports (9119, 9120) publicly**, not even behind basic auth. The private
  backend on 9120 has a terminal and file access; only the bridge should talk to it.
- **Tailscale Funnel** (public HTTPS, no domain or open ports). Funnel strips the mount path:
  ```bash
  sudo tailscale funnel --bg --https=443 http://127.0.0.1:8642                       # Hermes chat API
  sudo tailscale funnel --bg --https=443 --set-path /bridge http://127.0.0.1:8765    # the bridge
  ```
  The app then uses `https://<machine>.<tailnet>.ts.net` and finds the bridge at `/bridge`. Use
  `tailscale serve` instead to keep both tailnet-only.
- **Reverse proxy with TLS** on your own domain. Caddy:
  ```caddy
  hermes.your-host.example {
    handle_path /bridge/* {
      reverse_proxy 127.0.0.1:8765
    }
    reverse_proxy 127.0.0.1:8642
  }
  ```
  nginx: `location /bridge/ { proxy_pass http://127.0.0.1:8765/; }`. If your proxy forwards the prefix
  unstripped, set `HERMES_BRIDGE_BASE_PATH=/bridge` instead.
- The bridge key is the lock on a public URL: keep it secret, and rotate it by writing a new value to the key
  file (`openssl rand -hex 32 > ~/.config/hermes-bridge/bridge-key`). Both secret files are re-read on every
  request, so no restart is needed.

## Configuration

Environment variables, or keys in a TOML file passed with `--config` (environment variables win). See
[`examples/hermes-bridge.toml`](examples/hermes-bridge.toml).

| Variable | Default | Meaning |
|---|---|---|
| `HERMES_BRIDGE_LISTEN` | `127.0.0.1:8765` | Address to listen on. Keep it private; put TLS in the proxy. |
| `HERMES_BRIDGE_DASHBOARD_URL` | `http://127.0.0.1:9120` | The loopback Hermes backend. |
| `HERMES_BRIDGE_DASHBOARD_TOKEN_FILE` | required | File holding the backend's session token (bare value or `KEY=value`, 16+ chars). |
| `HERMES_BRIDGE_KEY_FILE` | required | File holding the bridge key clients send as `Authorization: Bearer` (16+ chars). |
| `HERMES_BRIDGE_BASE_PATH` | none | Prefix to strip (e.g. `/bridge`) if the proxy doesn't. |
| `HERMES_BRIDGE_DASHBOARD_PROFILE` | `default` | Profile the backend runs as. Plugin toggles and installs only work for it (a Hermes limit). |
| `HERMES_BRIDGE_ALLOWED_PROFILES` | unset (legacy) | Comma-separated existing profile IDs. TOML: `allowed_profiles = ["default"]`. Empty means no explicit IDs, not unrestricted. |
| `HERMES_BRIDGE_NEW_PROFILE_PREFIX` | unset | Reserved new-profile namespace, e.g. `mobile-`. Either scope setting activates mobile safety controls. |
| `HERMES_BRIDGE_TIMEOUT` | `30` | Seconds per Hermes call. |
| `HERMES_BRIDGE_HERMES_HOME` | `~/.hermes` | Hermes's root home, for slash commands. Profile `<p>` is `<root>/profiles/<p>`. |
| `HERMES_BRIDGE_SHARED_CHAT` | `false` | `true` relays each profile's canonical **Bot Chat** to the app over Hermes's gateway WebSocket. It lets the bridge key run agent turns, so it's off by default. See [Shared Bot Chat](#shared-bot-chat). |
| `HERMES_BRIDGE_NEW_PROFILE_BACKEND` | unset | Sandbox every profile the bridge creates. Only `docker`. See [Sandboxed new profiles](#sandboxed-new-profiles). |
| `HERMES_BRIDGE_NEW_PROFILE_CPU` | Hermes default | CPU cores per new profile's container (0.25–64). Needs a backend. |
| `HERMES_BRIDGE_NEW_PROFILE_MEMORY_MB` | Hermes default | Memory per new profile's container (256–262144 MB). Needs a backend. |

CLI: `hermes-bridge serve` (default), `hermes-bridge init --key-file … --dashboard-token-file …` (creates
missing secret files, never prints them), `hermes-bridge check` (prints the compatibility report; exit 1 if
incompatible).

## Mobile profile scope (recommended)

The example TOML enables a server-side scope; using environment-only setup or the example
service units requires setting these explicitly in the **bridge process** environment:

```bash
HERMES_BRIDGE_ALLOWED_PROFILES=default
HERMES_BRIDGE_NEW_PROFILE_PREFIX=mobile-
```

Equivalent TOML:

```toml
allowed_profiles = ["default"]
new_profile_prefix = "mobile-"
```

With either setting present, scoped mode is enabled:

- The roster contains only explicitly allowed IDs and valid IDs in the reserved prefix
  namespace (with a nonempty suffix). Other profiles' key flags are never fetched.
- All profile endpoints, including commands and key rotation, reject other IDs with
  `403 profile_denied` **before any upstream call**, including compatibility probes.
  Path IDs are decoded and validated first; query/body `profile` overrides cannot change them.
- New profiles must have a valid prefixed ID, such as `mobile-research`. There is no silent
  renaming or cloning: `clone_from` is forbidden, even for `default` or another mobile profile.
- `POST /v1/gateway/restart` is blocked. The bridge must not restart its own gateway.
- Slash commands fail closed: only exact `/status`, exact `/help`, and `/title text` are
  permitted. `/yolo`, restart commands, unknown commands, aliases, user/plugin commands, and
  multiline/split commands are denied locally. Title text must be printable and cannot
  include `/`, `%`, `;`, `|`, `&` or backslash. The command catalog exposes only this allowlist.
- Duplicate query parameters are rejected, including percent-encoded duplicate names;
  blank profile overrides are rejected rather than silently discarded.

Reserve `mobile-` exclusively for mobile-owned profiles **before enabling the scope**: matching
existing IDs are accessible too; the bridge does not maintain a creation/ownership registry.
If you need to protect every existing profile, use `allowed_profiles = []` and choose an unused
prefix. An explicit empty environment allowlist also means no explicitly allowed IDs; it does
not disable scope. Omit the prefix to disable creation entirely. Prefixes must be 2–63
lowercase profile-ID characters, ending in `-` or `_`; invalid settings fail startup.

Omitting **both** settings preserves the original unrestricted upstream behavior for trusted
legacy clients. `dashboard_profile` is only the dashboard's plugin capability selector, **not**
an authorization boundary. This scope protects the bridge API, not the separate chat API or
arbitrary tools an agent can run: keep per-profile chat credentials and OS isolation separate.

## Sandboxed new profiles

A Hermes profile with no `terminal.backend` runs its commands directly on the host, as the user
Hermes runs as. A client that can create profiles could therefore create agents with that user's
full access. Set a sandbox policy so every profile the bridge creates gets its own container:

```toml
new_profile_backend = "docker"
new_profile_cpu = 2
new_profile_memory_mb = 4096
```

On `POST /v1/profiles`, after Hermes creates the profile, the bridge:

1. writes `terminal.backend` and the limits to the new profile's config (`PUT /api/config?profile=`);
2. reads the profile's effective config back and checks that every value landed **and** that no
   isolation-breaking terminal setting is present (`docker_volumes`, `docker_extra_args`,
   `docker_mount_cwd_to_workspace`, `docker_forward_env`, `docker_env`,
   `docker_shared_container_key`, `env_passthrough`, `credential_files`);
3. only then provisions the profile's API key.

If step 1 fails (or the dashboard stops answering) the response is `502 sandbox_failed`; if step 2
doesn't pass, `502 sandbox_unverified`. Both carry `profile_created: true`, and the profile has
**no API key**, so no client can chat with an unsandboxed agent. A successful creation returns
`profile.sandbox`; `GET /v1/status` reports the policy under `policy.new_profile_sandbox`.

While the policy is on:

- `clone_from` is refused (`403 clone_denied`). A clone carries the source's whole terminal
  section, including host mounts and passthrough settings. Sandboxed profiles start fresh.
- `POST /v1/profiles/<name>/key` for a profile with no key (or whose key status Hermes can't
  report) issues one only if the profile's effective config passes the same check. A profile in
  the creation namespace (`new_profile_prefix`) is (re)sandboxed first; any other profile is left
  unchanged and refused with `409 sandbox_required` until it's sandboxed on the server (`hermes -p
  <name> config set terminal.backend docker`). Rotating an existing key never touches config.

Independently of the policy, the bridge refuses local (`command`) MCP servers and MCP catalog
installs (`403 host_mcp_denied`) for any profile whose `terminal.backend` isn't `local`, or whose
backend it can't read. Hermes runs those MCP servers as host processes, outside the terminal
sandbox. Switching on or test-starting an existing local MCP server on such a profile is refused
too, and a profile with an enabled local MCP server fails the sandbox check, so it gets no API
key. Remote (URL) MCP servers are still allowed; note that Hermes connects to them from the host,
so a remote server can reach services the container can't.

Requirements and limits:

- Docker (or rootless Docker) must be reachable by the user Hermes runs as. The bridge verifies
  the configuration, not that Docker is running: on a host without Docker, sandboxed agents'
  tools fail at run time. Hosted backends (Modal, Daytona, Vercel) are not accepted: they run
  commands and data on someone else's infrastructure.
- The policy applies to profiles the bridge creates. Other existing profiles keep their own
  `terminal.backend`; switch them on the server.
- The container isolates the agent's terminal, file, code and browser tools. It does not isolate
  Hermes itself: the agent loop, memory, sessions and model credentials stay on the host, as
  does anything added outside the bridge, such as plugins or MCP servers configured on the server.

## API

All endpoints except `/v1/health` need `Authorization: Bearer <bridge key>`. Errors are returned as
`{"error": {"code", "message"}}`. `<p>` is a Hermes profile id (`default`, `scout`, …).

| Method & path | Hermes route used | Notes |
|---|---|---|
| `GET /v1/health` | none | Liveness; no auth. |
| `GET /v1/status` | `/api/health`, `/api/status` + read probes | Compatibility report; 503 with a reason when incompatible. |
| `GET /v1/profiles` | `GET /api/profiles`, `GET /api/env?profile=` | `id, display_name, description, model, is_default, api_key_set`. Only the `is_set` flag of `API_SERVER_KEY` is used; no values. |
| `POST /v1/profiles` | `POST /api/profiles`, `PUT /api/env?profile=` | Body `{name, description?, clone_from?, provider?, model?, soul?}`. Returns 201 with `api_key` once. |
| `POST /v1/profiles/<p>/key` | `PUT /api/env?profile=` | New key, returned once. Refused for `default`, whose key belongs to the server config. |
| `POST /v1/gateway/restart` | `POST /api/gateway/restart` | Rarely needed: multiplexed gateways read profile keys per request. |
| `GET/POST /v1/profiles/<p>/mcp` | `GET/POST /api/mcp/servers` | The list shows `env_keys` (names only). |
| `DELETE /v1/profiles/<p>/mcp/<name>` | `DELETE /api/mcp/servers/<name>` | |
| `PUT /v1/profiles/<p>/mcp/<name>/enabled` | `PUT /api/mcp/servers/<name>/enabled` | `{enabled}` |
| `POST /v1/profiles/<p>/mcp/<name>/test` | `POST /api/mcp/servers/<name>/test` | |
| `GET /v1/profiles/<p>/mcp-catalog`, `POST …/mcp-catalog/install` | `/api/mcp/catalog`, `/api/mcp/catalog/install` | `{name, env?, enable?}` |
| `GET /v1/profiles/<p>/jobs` | `GET /api/cron/jobs` | |
| `GET /v1/profiles/<p>/jobs/<id>/runs` | `GET /api/cron/jobs/<id>/runs` | `?limit=` 1–100 |
| `POST /v1/profiles/<p>/jobs/<id>/{pause,resume,trigger}` | same under `/api/cron/jobs` | |
| `GET /v1/profiles/<p>/skills`, `GET …/skills/content?name=`, `PUT …/skills/enabled` | `/api/skills`, `/api/skills/content`, `/api/skills/toggle` | `{name, enabled}` |
| `GET /v1/profiles/<p>/toolsets`, `PUT …/toolsets/<name>/enabled` | `/api/tools/toolsets` | `{enabled}` |
| `GET /v1/profiles/<p>/plugins` | `/api/dashboard/plugins/hub`, `/api/tools/toolsets` | Each plugin's `tools` come from the toolset with the same name. `toggle_supported` is shown. |
| `POST /v1/profiles/<p>/plugins/<name>/{enable,disable}` | `/api/dashboard/agent-plugins/<name>/…` | Only for the backend's own profile. Otherwise 409 with the `hermes -p <p> plugins …` command to run. |
| `GET /v1/profiles/<p>/plugin-catalog` | `/api/dashboard/plugins/catalog` | Hermes's curated plugin marketplace with installed/update state. Display fields only (no repo URLs). `install_supported` is shown. |
| `POST /v1/profiles/<p>/plugin-catalog/install` | `/api/dashboard/agent-plugins/install` | `{name}`: a catalog name only, never a git URL. Only for the backend's own profile (409 otherwise). Up to 180 s, since Hermes clones the plugin. |
| `GET /v1/profiles/<p>/memory` | `GET /api/memory` | Active provider, providers, built-in file sizes. |
| `GET/PUT /v1/profiles/<p>/memory/providers/<name>/config` | same under `/api/memory/providers` | Hermes blanks secret fields. PUT takes `{values}`. |
| `GET/PUT /v1/profiles/<p>/soul` | `GET/PUT /api/profiles/<p>/soul` | The persona (SOUL.md). PUT takes `{content}`, text up to 48 KB. |
| `GET /v1/profiles/<p>/usage?days=30` | `GET /api/analytics/usage` | Token and cost totals, per model and per day (days 1-365). |
| `GET /v1/profiles/<p>/commands` | gateway `commands.catalog` | Hermes's command list: `{commands: [{name, description, category, aliases}], plugin_commands}`. Includes your `quick_commands` ("User commands"). |
| `POST /v1/profiles/<p>/commands/run` | gateway `slash.exec` | `{session_id, command}` (e.g. `"/title Trip plans"`). Returns `{type: "exec", output}` (markdown), or `{type: "send", message}` for commands like `/plan` whose result is a prompt the client sends as the next turn. |

## Slash commands

Telegram runs commands with Hermes's messaging handlers inside `hermes gateway`. The API server the app
chats through doesn't take commands, and the dashboard backend runs the *CLI's* handlers, so the bridge goes
to the gateway, the way Hermes's own TUI and Desktop app do:

1. It opens the gateway's private control socket (`<home>/gateway.sock`, mode 0600) and asks for a
   30-second session ticket. Only a process running **as the same OS user as Hermes** can do this; the bridge
   also refuses a socket that isn't private to its user.
2. It connects to the gateway's loopback API (`ws://127.0.0.1:<random port>/api/ws`, never a non-loopback
   address) with that ticket and makes one call: `commands.catalog` or `slash.exec`. No other method can be
   sent (`hermes_bridge/gateway.py` `METHODS`). Nothing new listens on a port.

Hermes decides what each session may run. Commands run in sessions the gateway owns, which includes each
profile's **Bot Chat** (the chat the app uses by default). A session created through the API server (`api_…`)
gets `404 session_not_owned`. Commands Hermes doesn't run for a remote chat (for example `/compress`, `/undo`,
`/model`, `/new`, `/restart`) get `422 command_unsupported`, with Hermes's hint when it has one; the app does
most of those itself. If the gateway can't be reached the answer is `503 commands_unavailable` with a
`reason` (`gateway_not_running`, `gateway_not_ready`, `gateway_unsafe_socket`, `gateway_incompatible`, …), and
the rest of the bridge keeps working.

**Requirements.** Run the bridge as the user that runs `hermes gateway`, with `HERMES_BRIDGE_HERMES_HOME`
pointing at that user's Hermes home if it isn't `~/.hermes`. Read-only sandboxing (`ProtectSystem=strict`) is
fine. If the home's path is very long, Hermes puts the socket under its `TMPDIR` and leaves a
`gateway.sock.path` pointer; then the bridge must share that `/tmp` (no `PrivateTmp=true`). A named profile
works when its own gateway runs, or when the default gateway serves it (`gateway.multiplex_profiles`).

## Shared Bot Chat

Hermes's API server won't run turns in a session another client owns, so a phone chatting through it gets a
separate session from Hermes Desktop and the Webapp. Hermes's own answer is its gateway WebSocket (a
`prompt.submit` on the shared session). With `shared_chat = true` the bridge lets the app use it for each
profile's **Bot Chat**, the one conversation Desktop and the Webapp show:

- `GET /v1/profiles/<p>/bot-chat`: the Bot Chat's id (`404 bot_chat_missing` if the profile has none yet).
- `GET /v1/profiles/<p>/bot-chat/messages?limit=N`: its newest transcript rows (no attach, no write).
- `GET /v1/profiles/<p>/bot-chat/socket`: a WebSocket (subprotocol `hermes-gateway-v1`). The bridge opens the
  gateway socket as above (a ticket bound to that profile) and relays a filtered set of frames: attach to the
  Bot Chat, send text, stream its events (including turns other surfaces send, so the app can mirror them live), answer approvals and clarifications, stop and steer. Every other
  method, any other session, attachments, model or prompt overrides and rewinds are refused by the bridge.
  Questions only a desktop can answer (sudo, secrets) are declined so the agent doesn't wait.

All three need the bridge key and respect mobile scope. `shared_chat` requires `allowed_profiles`: the bridge
won't start with the relay on and no explicit allowlist, so a profile's Bot Chat (the default profile's
included) is only reachable when you list it. Your proxy must pass WebSocket upgrades (Tailscale
Serve does). Upgrades from a browser page (an `Origin` of `http(s)://…` or `null`) are refused with 403
`origin_forbidden`; the app sends a non-web origin.

**Limits.** Each socket holds a gateway connection and a bridge thread, and every gateway call mints a
one-use ticket in Hermes's ticket store, which Desktop and the Webapp share. So the bridge caps both:

| Setting (env `HERMES_BRIDGE_…`) | Default | Over the limit |
|---|---|---|
| `shared_chat_max_sockets_per_profile` (`SHARED_CHAT_MAX_SOCKETS_PER_PROFILE`) | 4 | 429 `too_many_sockets` |
| `shared_chat_max_sockets` (`SHARED_CHAT_MAX_SOCKETS`) | 16 | 429 `too_many_sockets` |
| `gateway_tickets_per_minute` (`GATEWAY_TICKETS_PER_MINUTE`), all gateway calls | 60 | 429 `rate_limited` |

Both 429s carry `retry_after` (seconds) in the error and a `Retry-After` header, and are answered before a
socket is upgraded. A phone uses one socket while a chat is open and a second during its own turn.

Design, contract and limits: [docs/prd/shared-conversation.md](docs/prd/shared-conversation.md).

## Compatibility

The bridge was written against hermes-agent release 2026.9.24 (commit `4ea8d23c`). `hermes-bridge
check` and `GET /v1/status` probe every read route it uses. Write routes can't be probed without side
effects; a changed write route surfaces as that call's own error.

## Tests

```bash
python -m unittest discover -s tests -v   # real HTTP against a fake Hermes dashboard (tests/fake_dashboard.py)
```

[Hermes Mobile](https://github.com/suryavamsi6/hermes-app) also runs its app-side client against this package
end to end (`npm test` there, with this repo checked out next to it).

## Troubleshooting

- **Slash commands say `commands_unavailable`.** Check `reason`: `gateway_not_running` means no gateway
  socket at `HERMES_BRIDGE_HERMES_HOME` (wrong home, gateway stopped, or the bridge runs as another user);
  `gateway_unsafe_socket` means the socket or its home isn't private to the bridge's user.

- **`/v1/status` says browser login / gated.** The backend isn't in session-token mode: check
  `HERMES_DASHBOARD_SESSION_TOKEN` is in its *process* env (not `~/.hermes/.env`), it's bound to 127.0.0.1,
  and `HERMES_DASHBOARD_PUBLIC_URL` isn't set to a non-loopback URL in `~/.hermes/.env`.
- **401 from the bridge.** The app's bridge key doesn't match the key file (whitespace is trimmed).
- **404 for a route you expect.** It's not on the allowlist, or the proxy didn't strip `/bridge` (set `HERMES_BRIDGE_BASE_PATH`).
- **Plugin toggle returns 409.** Hermes only toggles plugins for the backend's own profile; the response
  includes the `hermes -p <profile> plugins …` command to run instead.
- **`hermes dashboard` refuses to start after installing this.** The private backend started first and owns
  the host-backend record. Stop it, start your dashboard, then start the backend again.

## License

MIT, same as [Hermes Agent](https://github.com/NousResearch/hermes-agent). See [LICENSE.md](LICENSE.md). Not affiliated with Nous Research.
