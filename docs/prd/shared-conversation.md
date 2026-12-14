# PRD: one shared conversation per bot (canonical)

Status: **implemented on `feat/shared-conversation`, fixture-tested only.** Not deployed, not verified against a live Hermes or on a device. The Android brief is in the app repository at `docs/prd/shared-conversation.md`.

## Problem

Each bot's chat on the phone should be the same Hermes conversation that Hermes Desktop and the Webapp show: the profile's canonical **Bot Chat**. Today the app sends turns through the API server's Runs API (`/v1/runs`). The API server refuses to run turns in a session another surface owns, so the app falls back to a separate api_server session (`<name> · Hermes Mobile`) and the phone and Desktop show different histories.

Hermes documents both halves of this:

- API sessions are their own sessions; binding a session owned by another surface is refused with HTTP 409 `permission_denied`, and "to work on a chat from another surface, attach through the gateway WebSocket (a `prompt.submit` on the shared session)" (hermes-agent `user-guide/features/api-server.md`, section "API sessions are their own sessions", around line 502).
- The gateway owns a session, so one conversation can be open on several surfaces and a turn from any of them joins one history (`user-guide/sessions.mdx`, "One Session on Several Surfaces", line 262; `user-guide/desktop.md` line 102: "every client sees one conversation and one queue").
- Each agent has one permanent Bot Chat, identified by the exact title `Bot Chat` (`user-guide/bot-mode.md` lines 30 and 224).

## Decision

The phone speaks Hermes's own gateway protocol (`hermes-gateway-v1`) to the profile's Bot Chat. The bridge is the transport and the security boundary: it opens the gateway socket the way a local Hermes client does and relays a filtered set of frames.

```
phone ──WSS (bridge key)──▶ bridge /v1/profiles/<p>/bot-chat/socket
                              │  control socket: session-ticket (interactive, bound to <p>)
                              └─▶ gateway loopback /api/ws  (hermes-gateway-v1)
                                    session.resume / prompt.submit / events / approval.respond …
```

### Why not dial the gateway Webapp directly from the phone

Verified in the installed source (hermes-agent 1.0.3):

- A remote client authenticates to the Webapp with a sign-in, then mints a 30-second one-use ticket (`POST /api/auth/ws-ticket`, `hermes_cli/dashboard_auth/routes.py:686`) and dials `/api/ws` with the subprotocols `hermes-gateway-v1, hermes-gateway-ticket.<ticket>` (`hermes_cli/web_server_boundary.py:224-251`). A remote ticket always goes to the Webapp's gate; native grants are loopback-only (`gateway/run_api.py:629-631`; `tests/gateway/test_webapp_ws_originless_remote_ticket.py` covers an Origin-less mobile client).
- The bearer a native app may hold comes from the RFC 8252 flow `/auth/native/authorize` + `/auth/native/token` (`hermes_cli/dashboard_auth/routes.py:381,708`; `guides/desktop-native-signin.md`), whose redirect must be a loopback `http://127.0.0.1:<port>` URL (`routes.py:334-366`), or from a deployment session token (`HERMES_DASHBOARD_SESSION_TOKEN`, `user-guide/features/webapp-auth.md` line 252). Browser cookies are refused as standalone bearers (`webapp-auth.md` line 509).
- Either credential signs the phone in **as the owner of the whole host**: every profile, config and `.env`, the host terminal (`webapp-auth.md` line 93, "Everyone who signs in acts as you"; the dashboard gate gives its socket `profile_scope: host`, `hermes_cli/web_routers/chat_ws.py:707-710`). That is far more than the mobile scope the bridge enforces today (allowed profiles, `mobile-` namespace, no restarts).
- A deployment token or a password-provider native sign-in would also need server configuration changes.

The relay needs no Hermes configuration change, no new exposure (the bridge is already served tailnet-only) and no new credential, and keeps the per-profile mobile scope. It uses the documented local-client mechanism: the control socket's `session-ticket` verb, purpose `interactive`, bound to one profile (`developer-guide/gateway-internals.md` line 659; `gateway/runtime_bootstrap.py:9-20`), which the bridge already uses for slash commands (`src/hermes_bridge/gateway.py`). A profile-bound ticket can't act on another profile: frames naming one are refused `profile_mismatch` (`gateway/session_controls.py:237-263`).

If Hermes later offers a scoped remote credential for mobile clients, the app can dial the gateway directly: it already speaks `hermes-gateway-v1`, so only the socket URL and credential change.

### Why not the API server's peer Bot Chat path

`hermes peer dm/run` reach a Bot Chat through `/api/sessions/{id}/chat` and `/v1/runs` by admitting the turn as a bot delivery (`gateway/platforms/api_server_bot_chat.py:135`). That is agent-to-agent messaging: it returns a receipt, not the live stream, and it doesn't give the phone the chat's approvals and clarifications. The docs point other surfaces at the gateway WebSocket instead.

## Contract

### Gateway protocol used (hermes-agent 1.0.3, verified in source)

All JSON-RPC 2.0 on one WebSocket.

| Need | Method or frame | Source |
|---|---|---|
| Find the Bot Chat | `session.list {title: "Bot Chat", include_hidden: true}` → `{sessions: [{session_id, id, resolved_id, title, message_count, running}]}` (empty when none) | `gateway/session_controls.py:674-719`; Desktop does the same lookup (`apps/desktop/src/plugins/hermes-bots/canonical-chat.ts:414`) |
| History without attaching | `session.transcript {session_id, order: "latest", limit ≤ 500}` → `{rows: [{row_kind, role, text, timestamp, …}], next_cursor, reset}` | `gateway/session_stored_reads.py` (no agent, no subscription, no write) |
| Attach | `session.resume {session_id}` or `{title: "Bot Chat"}` → snapshot `{session_id, messages, running, execution_generation, prompts, pending, replay_epoch, last_sequence, subscription_id, queue_held}` | `gateway/session_controls.py:752-862` |
| Send | `prompt.submit {session_id, text, submission_id}` → admission `{admission_id, status, execution_generation}`; needs an attached viewer; a repeated `submission_id` is the same admission | `session_controls.py:920-1033`, `tui_gateway/contracts/canonical_sessions.py` |
| Stream | `{method: "event", params: {type, session_id, payload, seq, replay_epoch, admission_id?, execution_generation?}}`: `message.start/delta/interim/complete`, `tool.start/complete`, `reasoning.available`, `status.update`, … | `gateway/session_events.py:159-199`, `tui_gateway/contracts/events.py` |
| Approvals, clarifications | events `approval.request` / `clarify.request` `{kind, prompt_id, execution_generation, choices, command?, question?}`; settled by `approval.settled` / `clarify.settled` / `approval.cancelled`; answered with `approval.respond {session_id, execution_generation, prompt_id, choice}` / `clarify.respond {…, answer}`; the snapshot's `prompts` lists the open ones | `gateway/session_pending_controls.py:19-112`, `session_controls.py:1143-1153` |
| Stop, steer | `session.interrupt {session_id, execution_generation, hold_queue?}`; `session.steer {session_id, execution_generation, text}` | `session_controls.py:1109-1120`, `programmatic-integration.md` line 135 |
| Reconnect | `session.events.since {session_id, last_sequence, replay_epoch}` → `{events, snapshot_required}`, then `session.resume`, then `prompt.receipt {session_id, admission_id, include_result}` | `session_controls.py:901-918`, `tui_gateway/contracts/canonical.py` |
| Attribution | `client.capabilities {client: {name}}`: a label for "continued on …" lines, grants nothing | `tui_gateway/contracts/liveness.py:99-113` |

Server→client requests (`sudo`, `secret`, batch `clarify`, Desktop UI bridges) are JSON-RPC requests, not events (`programmatic-integration.md` lines 143-156). The phone answers none of them.

### Bridge routes (Hermione additions; `shared_chat` must be on)

| Route | Result |
|---|---|
| `GET /v1/profiles/<p>/bot-chat` | `{session_id, id, title, message_count, running, transport: "hermes-gateway-v1", socket}`. `id` is the lineage root (stable across compaction); `session_id` is the current segment. 404 `bot_chat_missing`, 404 `shared_chat_disabled`, 503 `chat_unavailable`, 429 `rate_limited`. |
| `GET /v1/profiles/<p>/bot-chat/messages?limit=1..500` | `{session_id, messages: [{role, content, timestamp}], more}`: user and assistant rows of the newest transcript page, oldest first. |
| `GET /v1/profiles/<p>/bot-chat/socket` (WebSocket upgrade, subprotocol `hermes-gateway-v1`) | The relay. 401/403 (key, mobile scope), 403 `origin_forbidden` (a browser `Origin`: `http(s)://…` or `null`), 400/426 (handshake) and 429 `too_many_sockets` / `rate_limited` are answered before Hermes is contacted (a 429 also carries `retry_after` and `Retry-After`). |

All three need the bridge key and pass the mobile-scope profile check. An older bridge answers 404 `not_found`. `shared_chat = true` without `allowed_profiles` is a configuration error: the bridge won't start, so no profile's Bot Chat (the default profile's included) is reachable unless it is listed.

**Limits** (configurable; README "Shared Bot Chat"): at most `shared_chat_max_sockets_per_profile` (default 4) relay sockets per profile and `shared_chat_max_sockets` (16) overall; at most `gateway_tickets_per_minute` (60) gateway tickets minted per minute across sockets, Bot Chat reads and slash commands. Hermes's ticket store is shared with Desktop and the Webapp (`gateway/runtime_bootstrap.py` `TicketStore`: 1024 entries, 30 s), so a phone (or a stolen bridge key) can't crowd them out. A slot is freed when its relay ends, including when the phone leaves before the upgrade completes.

### What the relay lets through (`src/hermes_bridge/relay.py`)

Phone → Hermes, each method with a closed parameter set: `ping`, `gateway.ping`, `runtime.describe`, `client.capabilities` (label only), `session.resume`, `session.transcript`, `session.events.since`, `session.detach` (no `end_reason`), `prompt.submit` (`session_id`, `text`, `submission_id` only: no attachments, model or prompt overrides, rewinds, hidden turns), `prompt.receipt`, `session.interrupt`, `session.steer`, `approval.respond`, `clarify.respond`. Every session-addressed call must name the Bot Chat (its id, its root id, or a lineage tip Hermes returned for it); `session.resume` may also use the exact title. Anything else is answered by the bridge with an error and never reaches Hermes. The phone's JSON-RPC responses are dropped. A request id may not be reused while it is in flight (the gateway's one answer could settle only one of them), at most 256 requests may be in flight per socket, and a request the gateway never answers is forgotten after 120 s, so unanswered requests can't wedge the socket. The bridge forwards each request under its own id and restores the phone's id on the answer, so a late answer to a forgotten request is dropped instead of answering a newer request that reused the id. A phone message is capped at 1 MB and 256 frames; a write to Hermes that makes no progress for 30 s ends the relay, and closing never waits on a stuck write.

Hermes → phone: events of the Bot Chat whose type is a chat event (message, tool, reasoning, status, approval and clarify, replay gap, title, todo, usage, and `session.info`), plus `gateway.ready`; responses to the phone's own requests. `session.info` is trimmed to `stored_session_id, pending, running, execution_generation, queue_held, revision, desktop_protocol, title`, and each pending row to `admission_id, input_id, text, status, outcome, execution_generation, sequence, client, automation, display_kind, steering`: the same event type also carries the session inventory (`publish_local_session_info`: system prompt, tool and MCP lists, working directory, credential hint), which never leaves the host. Resume and replay results keep only `info.{desktop_protocol, title, model, provider}`, get the same pending-row trim, have replayed `session.info` frames trimmed the same way, and drop `open_requests` and `pending_connection`. Server→client requests are declined by the bridge with -32601, as the docs ask of a host without a handler, so the agent fails fast instead of waiting. `client.capabilities` may carry `{name, version?, kind?}` (the app sends `kind: "mobile"`, a kind Hermes knows: `tui_gateway/contracts/common.py:272-281`).

### Live mirroring (turns from Desktop, the Webapp, the CLI)

While a profile's Bot Chat is open on the phone and the app is in the foreground, the app keeps one relay socket attached to it (`src/bot-chat-mirror.ts` in the app). It uses the gateway's own multi-surface mechanism, the one the classic CLI uses for its `── continued on Desktop ──` lines (`hermes_cli/gateway_tools_notify.py:15-18`; `viewer_turn_event` at :248-288; the surface names at :291-298). No new event is invented:

- **Fanout.** Every attached viewer gets every frame of the session (`gateway/session_events.py:27-31` `SessionEvents.fanout`; `publish` at :159-176).
- **Turn identity.** Execution frames carry the turn's `admission_id` and `execution_generation`: the claim's execution stamp (`gateway/session_authority.py:1596-1603`), applied by `SessionEvents.publish`.
- **Whose turn.** On every admission and settlement the owner publishes the pending rows in a `session.info` event (`gateway/session_authority.py:557-592` `_publish_pending`, called from `_admitted` at :912-918). Each row (`gateway/session_contract.py:66-80` `PendingAdmission`; built at `session_authority.py:542-555`) has the submitting connection's `input_id` (its `prompt.submit` `submission_id`; `gateway/session_controls.py` `submit`) and its `client` label. A turn is another surface's when its row isn't one of the phone's own submissions (the CLI's `mark_own` / `own_inputs`, `hermes_cli/gateway_connection.py:149-182`). The phone marks its own submission id before sending, so its own turns are never mirrored, even when their row arrives before `prompt.submit` returns. A frame that arrives before its row is held until the row does.
- **Display.** The mirrored turn appears as a user bubble labelled "Continued on Desktop" (or Webapp, TUI, Mobile, or the client's name), then the streamed reply: deltas, tool steps, reasoning, interim notes, approvals and clarifications, completion or error. Automation and hidden turns show the reply without a user bubble.
- **Approvals.** An approval or clarification raised by a Desktop-started turn can be answered on the phone: `approval.respond` / `clarify.respond` go over the mirror's socket with the prompt's `prompt_id` and `execution_generation`. Answering it anywhere settles it everywhere (`approval.settled`). Stop on the phone interrupts the running turn, whoever started it, as Desktop's Stop does.
- **Joining a running turn.** When the phone attaches while another surface's turn is running (snapshot `running`, a `started` pending row), the phone shows that turn, replays its frames so far from the gateway's replay ring (`session.events.since`, at most 400 frames back; `tui_gateway/event_replay.py:30-36` keeps 512 events or 4 MB per session), and restores its open prompts from the snapshot. This is deliberately more than the CLI, which never half-paints a turn already running at attach.
- **Reconnects.** After a network drop or a return from the background, the mirror asks `session.events.since` from the last sequence number it saw, then re-attaches with `session.resume` on the same id (the order the gateway's catch-up expects: `gateway/session_events.py:201-213`). Live frames that arrive before the replay is applied are held until it is, so a newer frame can't hide replayed ones. Frames are deduplicated by sequence number and turns by admission id. If the gateway can no longer replay the gap (`snapshot_required`), or sends `session.replay_gap`, the app reloads history and keeps any still-running mirrored turn after it. A turn that ended while the phone was away takes its stored form from history.
- **Stale ids.** The app keeps the Bot Chat's lineage root (the lookup's `id`) and resumes by it; Hermes resolves a root to the current segment (`session_controls.py` `resume`: `lineage.tip`), and the relay accepts it because the socket's lookup returns it. A reconnect first tries the segment it last saw (for catch-up). When the relay answers `not_bot_chat` (a compaction moved the segment, or Desktop's `/new` replaced the chat), the app resumes by the root and reloads history; if the root is refused too, it drops its cached id and looks the Bot Chat up again (`GET /bot-chat`). A refusal after that fresh lookup is permanent: the mirror stops and says so in the chat, and a turn fails with the reason. Neither retries a refusal.
- **History is the record.** When a mirrored turn completes, the app re-reads history quietly. Rows from the shared chat carry their transcript `id` (`row_id`, `gateway/session_stored_reads.py:283`), which the app uses as the turn id, so a reload maps each message to the same row.

### App mapping

- `runId` in the app is the Hermes **admission id**. Approval and clarification cards use `prompt_id` and `execution_generation`, the same fields the app's existing `pending_controls` handling keys on, so the cards, the choice narrowing and the settle-on-disappear logic are reused unchanged.
- A turn the phone sends follows its own admission's events on its own socket. Turns other surfaces start reach the phone live through the mirror (above). The phone's own turns are never mirrored.
- Reconnect replays missed events by sequence (`session.events.since` before `session.resume`, live frames held until the replay is applied), restores open prompts from the snapshot, then reads the admission receipt; a turn whose outcome is unknown is shown as needing recovery and never resubmitted. A resend after a lost receipt reuses the same `submission_id`, so the message is stored once.
- Every attach (mirror, turn, a short-lived attach for an answer) sends `omit_messages: true`: history comes from the bridge's transcript read.
- The app's sockets and bridge reads send the Cloudflare Access service-token headers when they are configured, as the rest of the bridge client does, and the sockets send `Origin: android-app://hermione` (React Native on Android otherwise adds a default `https` origin, which the bridge refuses as a browser's).

## Security boundary

- **New power for the bridge key.** With `shared_chat` on, the bridge key can run agent turns (with the profile's tools) in the allowed profiles' Bot Chats. Before, only per-profile API keys could. That's why the flag defaults to off.
- Scope is enforced twice: the bridge's mobile scope (allowed profiles, `mobile-` namespace) before anything else, and Hermes's own profile-bound ticket. The relay can't be enabled without an explicit `allowed_profiles`.
- Browser pages can't use the relay: a WebSocket from a page can't send the bearer header, and an upgrade with a web `Origin` is refused anyway.
- Resource use is capped: concurrent relay sockets per profile and overall, and gateway tickets per minute (see Limits above).
- The phone never holds a Hermes credential. The gateway ticket is minted per connection, used once and never leaves the host.
- Approvals still need an explicit answer. The relay can't widen them: `choice` must be one the prompt lists (Hermes refuses others with `invalid_params`).
- Exposure is unchanged: the bridge stays tailnet-only behind the existing proxy route. The gateway Webapp is not exposed further. No Funnel.

## Migration of existing phone history

The api_server sessions the phone created (`<name> · Hermes Mobile`) stay on the server untouched and **read-only from the phone**: they remain under *Topics & sessions*, where the app already doesn't chat. Nothing is merged, renamed or archived automatically. Once the shared chat is active for a profile, the phone opens the Bot Chat and never creates another phone session for it: a missing Bot Chat or an unreachable gateway is shown as an error instead of silently forking again.

## Going live (needs the operator's approval; nothing below has been done)

1. Merge both branches.
2. Move the running bridge's checkout to the merged commit.
3. Set `shared_chat = true` (or `HERMES_BRIDGE_SHARED_CHAT=true`) in the private bridge config, with `allowed_profiles` listing the profiles whose Bot Chat the phone may use (the bridge refuses to start otherwise; check the limits' defaults suit the host), and restart **only the bridge** user unit (never the gateway).
4. Check that the existing proxy route for the bridge passes WebSocket upgrades (Tailscale Serve proxies them; no route change is expected).
5. Build and install an APK from the app branch.
6. Acceptance: one harmless turn from the phone that appears live in Desktop's Bot Chat (and not twice on the phone); with the chat open on the phone, one harmless turn from Desktop that appears live on the phone (prompt, streaming reply, tools, final reply); one approval raised by a Desktop turn answered on the phone; one Stop; opening the phone chat while a Desktop turn is running; and a reconnect after backgrounding and after toggling the network.

No Hermes configuration, credential, profile or Serve route change is needed.

## Open questions and known limits

- **Bot Chat creation.** The phone doesn't create a missing Bot Chat. Desktop's creation does more than a titled `session.create` (hidden, eager title, adoption rules; `canonical-chat.ts:645`). For now the app explains how to create it.
- **Mirroring needs the chat open and the app in the foreground.** A closed or backgrounded app holds no socket. On return it catches up from the replay ring, or from history when the gap is too old. Mirroring a closed chat would need background delivery (see the backlog item on notifications in the background).
- **Joining a long-running turn.** If more than 400 frames, or more than the ring holds, passed before the phone attached, the turn's earlier progress isn't shown: its prompt, its open approvals and everything from the attach onward are. Its final reply always arrives.
- **Two sockets during a phone turn.** The phone's own turn runs on its own socket beside the mirror's (so a phone uses up to two of its profile's relay slots). Merging them is a follow-up; it would cut one ticket and one subscription per turn.
- **Stop and the held queue.** A Stop sends `hold_queue: true` whenever the snapshot mentions `queue_held`; whether the phone should hold the queue for turns other surfaces queued is a follow-up.
- **Images and files.** `prompt.submit` attachments are server paths. The shared chat sends text only and says so; an upload path (for example `image.attach_bytes`) would need its own review.
- **Lineage rotation mid-connection.** After a compression the Bot Chat's tip id changes. The relay learns tips from resume and replay replies; a connection that never resumes again stays on the old id until it reconnects (then the app re-attaches by the root, above).
- **Shared-chat command target.** Slash commands run in the Bot Chat's current segment: the app looks it up (`GET /bot-chat` `session_id`) before each command, since the id it keeps is the root.
- **`/new`.** On Desktop, `/new` compacts the Bot Chat instead of forking it. The phone disables `/new` in shared mode rather than create a separate chat.
- **Phones without a chat key.** Profiles the phone has no API key for are still shown as "Set up chat", although the shared chat doesn't need one. Models, routines and sessions still use the API server.
- **Notifications in the background.** Unchanged: a closed app still can't hold the socket. See the background-delivery backlog item.

## Verification so far

Fake gateway and fake bridge only (`tests/test_shared_chat.py`, the app's `test/poc-shared-chat*.test.mjs` and `test/poc-mirror-turns.test.mjs`). The fake gateway emits another surface's turn (`FakeGateway.push_foreign_turn`: its pending row in `session.info` with inventory keys that must be stripped, then its execution frames and an approval) to every attached viewer and keeps a replay ring for `session.events.since`. The review fixes (root-id resume and re-lookup, permanent refusals, catch-up order with interleaved live frames, `omit_messages`, Cloudflare Access headers, socket and ticket limits, allowlist requirement, request-id handling, browser origins) each have a test that fails on the code before them. Read-only probes of the live gateway confirmed the shapes of `runtime.describe`, `session.list {title}` and `session.transcript`, that one gateway serves the default and mobile profiles, and that each of those profiles has a Bot Chat. No prompt was sent, no session was attached, nothing was written. That Hermes resolves a root id to the current segment on `session.resume` is read from source, not observed live.
