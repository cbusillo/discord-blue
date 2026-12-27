# Discord Blue

Discord Blue is a basic Discord bot plugin system built with the **discord.py**
library. It includes an agent-session bridge that connects Discord session
threads to local Codex app-server sessions and Claude Code channels.

Chris Busillo (the Director) uses Discord Blue for his own agent sessions and
is its Client.

## Run your own Discord Blue

You need Docker, your own Discord bot and server, and Git, Claude Code plus
[uv](https://docs.astral.sh/uv/getting-started/installation/) on the computer
running your sessions. No GitHub login or Launchplane is needed. The published
image is Linux AMD64; Apple Silicon needs Docker's AMD64 emulation. The commands
below select that platform explicitly.

1. In the [Discord Developer Portal](https://discord.com/developers/applications),
   create your own application and bot. Enable all three **Privileged Gateway
   Intents** on its Bot page (Presence, Server Members and Message Content).
   Install it in your server with the `bot` and `applications.commands` scopes.
   In two text channels for ordinary and spawned sessions, give it View Channel,
   Send Messages, Send Messages in Threads, Create Private Threads, Manage Threads,
   Read Message History, Embed Links, Attach Files, Add Reactions, Manage Messages
   and Manage Webhooks.
   Create an `Agent Admin` role and assign it to the people who may control
   sessions. They also need access to those channels. Enable Discord's Developer
   Mode to copy your server, channel and user IDs.

2. In a new directory, create `discord-blue.env`, make it private with
   `chmod 600 discord-blue.env`, and fill in your own values:

   ```dotenv
   DISCORD_TOKEN=YOUR_BOT_TOKEN
   AGENT_SESSION_TOKEN=YOUR_RANDOM_BRIDGE_SECRET
   DISCORD_BLUE_GUILD_ID=YOUR_SERVER_ID
   DISCORD_BLUE_BOT_CHANNEL_ID=YOUR_MAIN_TEXT_CHANNEL_ID
   DISCORD_BLUE_SPAWNED_CHANNEL_ID=YOUR_OTHER_TEXT_CHANNEL_ID
   DISCORD_BLUE_AUTO_JOIN_USER_IDS=[YOUR_USER_ID]
   ```

   Generate the bridge secret with `openssl rand -hex 32`. The two channel IDs
   must differ; use `[]` for no automatic thread invitations, then invite operators
   into private threads manually. For another role
   name, add `DISCORD_BLUE_OPERATOR_ROLE_NAME=Your Role`. Keep this file private
   and out of source control. These environment settings enable the session
   bridge without interactive setup; they must be supplied on every start.

3. Pull and start the published image:

   ```sh
   docker pull --platform linux/amd64 ghcr.io/cbusillo/discord-blue:main
   docker run -d --name discord-blue --platform linux/amd64 \
     --restart unless-stopped --stop-timeout 120 \
     --env-file discord-blue.env \
     --volume discord-blue-state:/var/lib/discord-blue \
     --publish 127.0.0.1:8787:8787 \
     ghcr.io/cbusillo/discord-blue:main
   docker logs discord-blue
   ```

   `main` follows published main-branch builds; `sha-<full commit SHA>` pins a
   build. There is no `latest` tag. The named volume keeps configuration and
   session recovery state across container replacement; keep it when updating.
   Run only one container per bot token and state volume. To update, pull again,
   run `docker stop discord-blue` and `docker rm discord-blue`, then repeat the
   run command. The bridge port is reachable only on the Docker host. From another
   computer, use an SSH tunnel such as `ssh -N -L 8787:127.0.0.1:8787 user@host`;
   do not publish the port on all interfaces.

4. On a new session computer, install the local clients. Machines already using
   [routine bridge delivery](#routine-bridge-delivery) keep that installation path
   for their launchers and marketplace instead.

   ```sh
   uv tool install --python 3.13 git+https://github.com/cbusillo/discord-blue.git
   uv tool update-shell
   claude plugin marketplace add https://github.com/cbusillo/discord-blue.git
   claude plugin install dui@discord-blue
   ```

   Open a new terminal if needed so `discord-blue-claude-channel` is on PATH.
   Create `~/.config/discord-blue/codex-bridge.token` containing only the same
   bridge secret, with mode `600`, and `~/.config/discord-blue/codex-bridge.toml`:

   ```toml
   server_url = "ws://127.0.0.1:8787/agent-session/connect"
   token_file = "~/.config/discord-blue/codex-bridge.token"
   ```

   Approve the plugin as a channel once, in Claude Code's managed settings
   (this needs an administrator password):

   ```sh
   sudo mkdir -p "/Library/Application Support/ClaudeCode/managed-settings.d"
   echo '{"channelsEnabled": true, "allowedChannelPlugins": [{"plugin": "dui", "marketplace": "discord-blue"}]}' \
     | sudo tee "/Library/Application Support/ClaudeCode/managed-settings.d/discord-blue.json"
   ```

   An approved list replaces Claude Code's default one, so add any other
   channel plugins you use to it. Start a new session with
   `claude --channels plugin:dui@discord-blue`. Send a prompt; a private
   thread should appear in your main channel. Reply there and confirm Claude
   receives it. Only configured operators can reply or answer approvals.
   [Claude session details](#claude-code-sessions-the-dui-plugin) and
   [Codex setup](#codex-bridge-runs-on-the-mac-next-to-codex) describe the clients further.

Without a real bot token, use fictional tokens and positive numeric IDs in the
env file and stop at this dry run:

```sh
docker run --rm --platform linux/amd64 --network none \
  --env-file discord-blue.env \
  ghcr.io/cbusillo/discord-blue:main \
  /app/.venv/bin/python -c 'from discord_blue.config import get_config; c = get_config(); print("Configuration loaded; bridge enabled:", c.agent_session.enabled)'
```

The anonymous state volume is discarded with the container. This checks the
entrypoint and settings without contacting Discord. Bot login,
channel permissions, thread creation and a real DUI reply remain unverified.

## Standalone LXC/systemd installation

This is the standalone source-install path supported by `discord-blue.service`.
The repository's production workflow uses Launchplane/Dokploy containers instead;
see [production deployment](#launchplanedokploy-production-deployment). Do not run
both services against the same bot token or state directory.

1. Update System Packages:

   ```bash
   apt update && apt upgrade
   apt install git curl
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

2. Create the service user:

   ```bash
   groupadd --system discord-blue
   useradd --system --home-dir /var/lib/discord-blue --create-home \
     --gid discord-blue --shell /usr/sbin/nologin discord-blue
   install -d -m 700 -o discord-blue -g discord-blue /var/lib/discord-blue/.config/discord-blue
   ```

3. Clone the Discord Blue Repository:

   ```bash
   cd /opt
   git clone https://github.com/cbusillo/discord-blue
   cd discord-blue
   ```

4. Install Dependencies with uv:

   ```bash
   export UV_PYTHON_INSTALL_DIR=/opt/discord-blue/.uv-python
   uv python install 3.13
   rm -rf .venv
   uv sync --all-groups --python 3.13
   chmod -R a+rX .uv-python .venv
   ```

5. Create or migrate the config.

   For a new install, run the bot once as the service user and complete the
   prompts:

   ```bash
   sudo -u discord-blue HOME=/var/lib/discord-blue \
     /opt/discord-blue/.venv/bin/discord-blue
   ```

   If migrating a root-based standalone install, copy its generated config instead:

   ```bash
   install -D -m 600 -o discord-blue -g discord-blue \
     /root/.config/discord-blue/config.toml \
     /var/lib/discord-blue/.config/discord-blue/config.toml
   ```

6. Set up and Start the Systemd Service:

   ```bash
   cp discord-blue.service /etc/systemd/system/
   systemctl daemon-reload
   systemctl enable discord-blue
   systemctl start discord-blue
   ```

**Note**: The systemd service runs as the `discord-blue` user and reads config
from `/var/lib/discord-blue/.config/discord-blue/config.toml`. Slash commands
sync directly to the configured home guild, so they appear immediately. Foreign
guilds receive no session/setup commands; see [CM conversation](docs/cm-conversation.md).

To enable the agent-session bridge, set the doodad extension name in the
generated config:

```toml
[discord]
loaded_doodads = ["agent_session_doodad"]

[agent_session]
enabled = true
token = "REPLACE_WITH_A_SHARED_SECRET"
# channel_id = 123456789  # optional; defaults to discord.bot_channel_id
operator_role_name = "Agent Admin"  # existing Discord role whose members may use session controls
```

Use the same secret in the local client's token file. The WebSocket rejects an
empty server token. `operator_role_name` is the current config key for the
session admin permission; it falls back to `discord.employee_role_name`. If both
are empty, nobody can reply, approve, or use session controls, and the bridge
logs a warning when it starts.

## Development

The owner's [overall DIRECTION.md](https://github.com/cbusillo/direction/blob/HEAD/DIRECTION.md)
governs this repository; there is no separate repository DIRECTION.md.
[AGENTS.md](AGENTS.md) is the only agent-instruction file and points to the
maintained execution and review procedures. Repository workflow facts and
validation commands, including setup, lint, type check and tests, live in
`qualityGate` in [.github/github.json](.github/github.json).

## Docker development

`docker compose build` builds from source using `Dockerfile` and the
local `docker-compose.yml`. For a published image, use
[Run your own Discord Blue](#run-your-own-discord-blue). The entrypoint prepares
`/var/lib/discord-blue` and drops privileges before starting Python. When migrating
from systemd, stop `discord-blue.service` first and replace the named-volume
mount with `/var/lib/discord-blue:/var/lib/discord-blue` to keep its state.
For a fresh local Compose volume, run `docker compose run --rm discord-blue`
to complete interactive setup, stop it with Ctrl-C, then `docker compose up -d`.

### Managed server runtime inputs

An isolated server can start from an empty state volume using four non-secret
lane settings delivered by Launchplane:

| Setting | Value |
| --- | --- |
| `DISCORD_BLUE_GUILD_ID` | Positive Discord guild ID |
| `DISCORD_BLUE_BOT_CHANNEL_ID` | Positive Discord bot channel ID; also the default main bridge channel |
| `DISCORD_BLUE_SPAWNED_CHANNEL_ID` | Positive spawned-session channel ID, distinct from the main channel |
| `DISCORD_BLUE_AUTO_JOIN_USER_IDS` | JSON list of positive user IDs, for example `[789, 987]`; use `[]` for none |

The managed doodads, bridge enablement, listener and operator role defaults live
in [runtime_config.py](discord_blue/runtime_config.py). Two optional lane settings
preserve an existing lane's routing and operator role:

| Setting | Value when supplied | Default when absent or empty |
| --- | --- | --- |
| `DISCORD_BLUE_OPERATOR_ROLE_NAME` | Exact existing Discord role name; whitespace-only names and the reserved `from_terminal` prompt value refuse startup | `Agent Admin` |
| `DISCORD_BLUE_AGENT_CHANNEL_ID` | Positive main bridge channel ID, distinct from the spawned-session channel | The bot channel ID |

These settings and defaults override local values in memory. Managed startup
loads the agent-session plugin only; it does not retain the missing error plugin.

`DISCORD_TOKEN` supplies `[discord].token` and `AGENT_SESSION_TOKEN` supplies
the server's `[agent_session].token`. They remain lane-managed secrets in their
existing storage; existing local credentials can also satisfy startup. Supplied
credentials trim surrounding whitespace and must be nonempty. The local bridge
client separately supports `AGENT_SESSION_TOKEN`; supplying the server's value
does not configure the client.

Any lane setting or `LAUNCHPLANE_RUNTIME_IDENTITY_JSON` enables managed mode.
All four settings are required in that mode, even with existing local state.
Missing or invalid settings, a missing Discord token, or a missing bridge token
refuse startup before interactive setup or a save. Runtime overrides stay in
memory and are excluded from subsequent TOML saves, preserving local values.
Without managed inputs, local TOML and interactive setup retain their behavior.
The local development Compose file does not deliver these inputs.

Before releasing this change, populate the four required settings and any role
or bridge-channel overrides through Launchplane's supported product-config
dry-run/apply using each lane's existing values. For production, coordinate the
reviewed settings and corrected source under the existing [admin release hold](https://github.com/cbusillo/launchplane/blob/main/docs/release-review.md#acceptance-starts-the-release)
before letting the accepted-release path resume. A settings-only checklist
change can otherwise release an older reader that ignores the overrides.
Keep the existing settings and secrets in their current storage. There
is no fallback to the old `DISCORD_BLUE_RUNTIME_CONFIG` blob; remove that old
setting only after the gated release is healthy. Preparing or merging source
does not perform this migration or authorize a deployment.

Use each lane's existing Discord guild and available channels. Changing Discord
access is a separate decision. Production uses the new settings only through a
decided, gated release.

The launcher supplies `DISCORD_BLUE_SESSION_KIND=spawned`. Codex's daemon
ingress persists it as native `threadSource=spawned`; the Codex bridge sends
`session_kind=spawned` in hello. Claude's channel reads the inherited launcher
label and sends the same field. Missing labels, including ordinary TUI sessions
and the Director-opened Supervisor, use the main session channel and add
`auto_join_user_ids`. Spawned threads never add those users, including on
reopen. A new spawned session waits for a distinct configured second channel
instead of falling back to the main channel. Existing threads retain their
parent channel; recovery, replies, approvals and cleanup support both parents.
Each parent has its own FIFO admission queue, so a thread-creation cooldown in
the spawned-session channel does not hold up Director sessions in the main channel.
For question routing, follow the [Supervisor question queue](https://github.com/cbusillo/codex-skills/blob/main/skills/supervisor/SKILL.md).
The bridge mirrors the shared daemon's Codex sessions; embedded sessions retain
their existing visibility limit.

Terminal prompts from Claude Code and Codex appear with the session operator's
guild display name and avatar, with a small “from terminal” line. The operator
is the single member in `auto_join_user_ids`, and must hold the configured
operator role. If that identity is missing or ambiguous, the bot keeps the
quoted prompt mirror. Automated launch briefs and harness notifications keep
their existing presentation. Discord replies are unchanged.

The bot needs Manage Webhooks in each session parent channel for this display.
It creates one webhook per parent and reuses it across threads and restarts.
Without that permission, or if Discord refuses the webhook, it keeps the
quoted bot mirror and logs the reason once per parent per bot run. Webhook
messages never enter the session as replies. Long prompts stay in one message
with a note that the full prompt remains in the terminal. Mentions and link
previews stay suppressed.

### Managed runtime Compose

[compose.runtime.yml](compose.runtime.yml) is the deployment entrypoint for an
isolated managed server. Select that file on the prepared provider target;
do not combine it with the local development Compose file. Launchplane selects
`LAUNCHPLANE_IMAGE_REFERENCE` as the verified `repository@sha256:digest` from the
canonical Build manifest, never a mutable tag or a local build. It also supplies
`LAUNCHPLANE_SOURCE_GIT_REF` and `LAUNCHPLANE_RUNTIME_IDENTITY_JSON` for that same
candidate and lane. Source checkout must be pinned to the reviewed completing
commit, independently of selecting the runtime image.

The Compose file explicitly passes those identity inputs, the four lane settings
and credentials described above, the two optional overrides, and
`DISCORD_BLUE_STATE_DIR`. Required inputs must be nonempty before Compose can create a
container. Set `DISCORD_BLUE_STATE_DIR` to `/var/lib/discord-blue`, matching the
image's home and the Compose-scoped named volume; a different state-dir input
refuses at the image entrypoint. Keep the volume on the testing
target; no state, credentials or project name come from production. The image's
existing entrypoint initializes that volume and drops privileges before running
the server. Runtime credential overrides stay out of saved TOML; the provider's
managed environment remains sensitive and must not be dumped to logs or evidence.
The state-dir input is retained for compatibility with Launchplane's existing
managed-input contract; it confirms the image path rather than relocating state.
The provider must select a lane-unique Compose project name before creating
resources. Invalid managed inputs remain unhealthy under the restart policy
until corrected.

The managed defaults load the agent-session bridge and listen on
`0.0.0.0:8787`. The service name is `discord-blue`. Only the
target's default network reaches its HTTP `/health` and authenticated WebSocket
`/agent-session/connect` listener; this file publishes no host port. Launchplane
owns the private TLS overlay, certificates, receiver/monitor trust, activation
and recovery, as described in its
[private transport contract](https://github.com/cbusillo/launchplane/blob/main/docs/private-testing-transport.md).
It must qualify the provider's actual converted source, network, volume and
image bindings before activation. Compose validation is not live TLS, healthy
Discord login or deployment proof. Missing credentials or invalid runtime settings
refuse startup; `/health` becomes available only after Discord readiness.

For updates, use Launchplane's reviewed artifact/source selection and gated
testing deployment, preserving this target's named state. Recover an uncertain
operation with its original key and supported readback. Roll back through the
same service path to the previous verified immutable artifact/source; preserve
the state volume. Listener-only recovery belongs to Launchplane and must preserve
this baseline. Do not use `down --volumes` on a retained lane.

The opt-in container qualification uses a disposable local image and project,
fictional credentials, the actual image entrypoint, and a stubbed Discord login:

```sh
docker build --tag discord-blue-runtime-fixture .
DISCORD_BLUE_COMPOSE_TEST_IMAGE="$(docker image inspect --format '{{.Id}}' discord-blue-runtime-fixture)" \
  uv run python -m unittest tests.test_runtime_compose -v
docker image rm discord-blue-runtime-fixture
```

It checks input refusal, in-memory delivery, non-root startup and non-persistence
without contacting Discord, reading a real token or installing a local client.
Its temporary project/state are removed afterward. Ordinary unit validation skips
this explicit artifact fixture; Build's image job runs it against the loaded
image before the required gate can pass. Publishing also pulls and qualifies the
exact pushed digest before producing the artifact manifest used by Launchplane.
Registry tags can move before that post-push check finishes; only the digest in
a successful canonical Build manifest qualifies for deployment.

When the agent-session doodad is loaded and `[agent_session].enabled` is `true`, the
same listener exposes an unauthenticated Launchplane-compatible health endpoint:

```bash
curl http://127.0.0.1:8787/health
```

`GET /health` returns JSON after the bot has reached Discord readiness and the
bridge listener has started. The payload includes the `discord-blue` service
name, package version, top-level status, Discord readiness component state, and
agent-session bridge state. The bridge reports heartbeat/reconciliation progress
and pending cleanup work, plus session-store health and its record count. Closed WebSockets are excluded from the active-session
count. A failed or stalled monitor makes the enabled bridge unhealthy; Discord
readiness alone is not sufficient for a healthy response. The protected WebSocket route
is `/agent-session/connect` and requires the configured bearer token; `/health`
does not. The health component is `agent_session`.

See [the remote session contract](docs/agent-session-protocol.md) for client
integration. Discord Blue does not launch the agent or read local rollout files;
the client provides session events and optional reconnect history.

Discord health also requires a recent heartbeat ACK processed on the current
gateway connection. Its freshness budget is twice the heartbeat interval supplied
by Discord's HELLO: one interval for the next heartbeat and one for its ACK.
Missing or expired ACK proof returns HTTP 503 even if the process is running.
Reconnection clears old proof until the new connection receives an ACK and a
READY or RESUMED event. Quiet
channels need no messages to stay healthy. The response exposes only cadence,
ACK age and a bounded reason, never gateway payloads or credentials. This uses
Discord's [gateway heartbeat protocol](https://github.com/discord/discord-api-docs/blob/main/developers/events/gateway.mdx).

Launchplane may provide deployment identity through
`LAUNCHPLANE_RUNTIME_IDENTITY_JSON`. When set to a JSON object, Discord Blue
parses it and includes it as the `runtime_identity` object in the health
payload. Missing identity is omitted for local development. Malformed or
non-object identity values are represented as bounded `runtime_identity` error
objects so the response remains parseable and non-secret. Optional
`LAUNCHPLANE_SOURCE_GIT_REF` and `LAUNCHPLANE_IMAGE_REFERENCE` values are also
echoed when present.

## Clear the bot channel

`/clear` works only in the bot channel, for people with the employee role. It
deletes in batches of up to 100 until nothing recent is left, and tells only you
how many posts went. Posts that arrive after you run the command stay.

- **Alerts:** posts from Launchplane and other services that use a webhook.
- **Bot:** Discord Blue's own posts, including session cards.
- **All:** everything, including posts from people. It first asks only you "Delete
  everything?" Cancel, or no answer within a minute, deletes nothing.

Discord allows batches only for posts less than 14 days old, so posts older than
13 days stay. Set **include_old** to delete those too, one at a time. If that takes
more than 15 minutes, Discord drops the final count, but the deleting continues.

## Session answers and dashboard

Both harnesses render final answers in a compact Components V2 card. Long
answers show a code-fence-balanced preview and an **answer.md** file with the
complete original Markdown. If Discord denies the upload, the answer uses the
existing bounded text delivery path, with a terminal notice past its cap.
Short answers need no attachment. Answers still
notify normally and cannot ping people or roles. Restart recovery recognizes
both new answer cards and older text answers, so it does not repost them.

`/session active` shows operators a private dashboard snapshot, with sessions
waiting on you first, then uncertain or failed sessions, working sessions and
completed sessions. Each attached session has an **Open thread** button.
Disconnected sessions are excluded. Status and Harness menus filter both Codex
and Claude sessions. **Waiting on you** includes sessions waiting on a
terminal check. **Previous**, **Next**, and **Refresh** update the same
private message from the live session list. Changing a filter returns to page
one; Refresh preserves the current page when it still exists. The snapshot
time shows when the list was read. Controls expire after ten minutes idle;
run `/session active` again to open a new dashboard.

[Phone layout preview](docs/assets/dui/answers-dashboard-preview.html) uses
serialized component payloads. Discord controls final typography and sizing.

## Codex bridge (runs on the Mac next to Codex)

`discord-blue-codex-bridge` attaches to the stock Codex app-server daemon as one
extra client and opens one agent session per live Codex thread. It needs no Codex
patch. Each Discord thread is named `🔷 <repo> · <label>`: the Codex thread's
name, else its first substantial prompt (short go-aheads such as "Continue"
don't count, as a name or a prompt), else a non-default git branch. Labels are
short, cut at a word boundary. Renaming the Codex thread renames the Discord
thread. The bridge mirrors user messages, turn starts, completed turns with the
final answer, interrupts and errors. From Discord you can reply (stock starts a
turn or steers the running one), pause, ask for status, answer command, file-change and permission approvals,
and answer `request_user_input` prompts. A command approval shows Codex's
command exactly as the shell will run it; one Discord cannot show whole stays
in the TUI. The bridge answers a Codex request only
after an explicit Discord decision. Approval cards offer **Approve once** and
**Deny** buttons beneath the full request; reaction controls remain supported.
The card removes its controls when a decision is sent, then shows whether the
local agent acknowledged it, the request expired, or the native terminal resolved it. The first answer wins, so the TUI can still
answer. File-change approvals show the full proposed changes, including paths,
change kinds and diffs; permissions show the full request and grant only for
the current turn. Oversized or fenced content, unknown fields, unavailable
patches and session-wide file grants stay in the TUI. A changed patch retires
its Discord prompt. MCP elicitation and other requests stay in the TUI.
Continue is not advertised.

To start a session in any repository, run `/session start` anywhere in the
server: pick a repository (type to filter the folders under `~/Developer` that
contain `.git`) and `codex` or `claude`. The bridge on the Mac starts it, and
its Discord thread opens through the session's own connection. Optional
`message` becomes the session's first prompt, so it starts working at once;
without it, type the first message in the new thread. Optional `account` picks
a named account from the bridge's `--supervisor-config` (type-ahead lists only
names, for the chosen harness). Without it, Codex starts in the bridge's
configured (or first) Codex home and Claude uses the default `~/.claude`. A
Claude account runs `claude` with that account's `CLAUDE_CONFIG_DIR`; a Codex
account starts the thread through the bridge for that account's home.
Claude starts as a background Opus session with the `dui` channel, so the
plugin must be approved in managed settings; its first message names the
thread. Only
operators can start sessions, the bridge must be running, and the repository
and account lists refresh when the bridge reconnects.

To end a session started from Discord, run `/session end` in its thread. For
Codex, the bridge stops keeping the thread loaded (interrupting a running turn
first), and Codex closes it about a minute later, which archives the Discord
thread. For Claude, the bridge runs `claude stop` for the session under the
default account and then each named Claude account. A session started in a
terminal is not ended from Discord: the command says to end it there. Only
operators can end sessions.

To start a fresh chat in the folder of an existing Codex Discord thread, run
/session new there. Stock starts a fresh thread in
that exact folder with its configured trust and permissions; the bridge mirrors it, and its first substantive prompt supplies its title. Reply in the new Discord thread to start work. The bridge keeps
its own new threads subscribed while running, so they stay available without
an open TUI. Daemon reconnects rediscover them if they remain loaded.

Configure `~/.config/discord-blue/codex-bridge.toml`:

```toml
server_url = "wss://BRIDGE_HOST/agent-session/connect"
token_file = "~/.config/discord-blue/codex-bridge.token"  # mode 600; or set AGENT_SESSION_TOKEN
# socket_path = "~/.codex/app-server-control/app-server-control.sock"  # overrides CODEX_HOME
# host_label = "Codex on Chris-Studio"
# allow_insecure_ws = false  # true permits ws:// to a trusted private host
# hello_timeout_seconds = 300  # how long to wait for Discord Blue to attach the thread
# question_reader = ["/absolute/path/to/uv", "run", "/absolute/path/to/codex-skills/skills/supervisor/scripts/oq.py", "--owner", "DIRECTOR_LOGIN"]
```

Set `server_url` to a stable DNS hostname so the Codex bridge and Claude
channels can follow a server move. Each new WebSocket connection resolves the
name through the system resolver, subject to its DNS cache and record TTL.
After changing the configured URL, reload the Codex bridge and resume each
existing Claude session once to pick it up.

Keep `hello_timeout_seconds` above the server's 15-second pending-reply interval
(default 300 seconds) so a thread-creation cooldown keeps the connection waiting.

Run it with `uv run discord-blue-codex-bridge`, or install
[the launchd template](docs/launchd/com.shinycomputers.discord-blue-codex-bridge.plist)
yourself. Behaviour and limits:

- Every loaded root thread gets a Discord thread, which stays open for as long as
  the Codex thread stays loaded, even if it sits idle for days.
- A thread is mirrored once it has a name or a first prompt. A prompt passed on
  the command line (`codex … -- "Your task"`) starts the turn a few seconds
  before stock records it, so the bridge reads a busy, unnamed thread again for
  about 15 seconds, and also joins when a thread is named. The bridge log
  records every thread it does not join, with the reason.
- For TUI-owned threads, the bridge subscribes to a thread (`thread/resume`, no config overrides, which
  can restart an idle thread cold) only while a turn runs, a prompt is pending,
  or a Discord reply arrives. It unsubscribes when the turn ends. Stock
  broadcasts status changes to every client, so the bridge rejoins when a turn
  starts, and stock replays pending approvals and questions on the join.
- Subagents are not mirrored. When a child is idle or errored, the bridge releases its
  inherited subscription so it can unload. Active children, including those
  waiting for approval or input, are left subscribed; native Codex also prevents
  active work from unloading if a turn starts while the bridge releases it.
- When the TUI closes and no other client is subscribed, stock unloads the
  thread (after `thread_unload_delay_secs`, default 60) and reports `notLoaded`.
  The bridge then ends the Discord session and Discord Blue archives its thread
  with one "Session ended" line.
- Joining does not clear a thread's goal. Each join sends the TUI client a read-only
  goal snapshot: `thread/goal/updated`, or `thread/goal/cleared` when the thread
  has no goal.
- Threads started with `--no-daemon`, `--profile` or most `-c` overrides run
  outside the daemon, so the bridge cannot see them.
- If the daemon connection drops, every session disconnects. Discord Blue keeps
  their threads open for five minutes; a session that reconnects within that time
  continues in the same thread, with a new epoch, so old Discord controls are
  rejected.
- Without an explicit `socket_path`, the bridge follows `CODEX_HOME` (default
  `~/.codex`). `CODEX_SQLITE_HOME` shares saved history, not the live app-server
  transport or the account used by the server.
- One bridge process can mirror multiple account-home daemons. Pass
  `--codex-home` once per home; these options override the configured socket.
  Each connection reconnects independently. Point only one bridge at each
  daemon. Keep the homes separate when they use different accounts, and do not
  resume the same thread in two daemons at once. The configured host label stays
  unchanged across home selection or ordering changes, so the server can find
  existing Discord threads after a restart. Account-home names are not exposed.
  An unexpected bridge failure retries with increasing delay (up to one minute),
  while the other homes keep mirroring.

### Standalone TUI launches with Discord mirroring

A `codex` TUI process is visible only when its session lives in an app-server
that the bridge connects to. Codex 0.159.3's
[daemon eligibility policy](https://github.com/openai/codex/blob/rust-v0.159.3/codex-rs/tui/src/daemon_startup.rs)
excludes overrides such as `-c model_reasoning_effort=medium` from implicit
daemon attachment, selecting an embedded runtime even when a daemon is running.
Those embedded sessions were never observable through this daemon bridge.
The bridge cannot attach to them retroactively or infer live control from
shared SQLite history.

For the **next launch**, use Codex's built-in explicit endpoint selection.
In a terminal with the intended `CODEX_HOME` already selected, start that
home's daemon if needed, then connect the TUI to it:

```sh
codex app-server daemon start
codex --remote unix:// -m gpt-6.1-sol -c model_reasoning_effort=medium -- "Your task"
```

`unix://` selects the endpoint for that `CODEX_HOME`. The server uses its own
home's credentials and configuration; do not point an account-specific client
at another account's server. Arbitrary server configuration overrides and
profiles must be configured on the intended server, rather than assuming the
remote client changes them. Model and reasoning selection are covered by the
native TUI stock test.

At the next bridge launch, select the same home (or repeat for several homes):

```sh
discord-blue-codex-bridge --codex-home "${CODEX_HOME:-$HOME/.codex}"
# Multiple homes, using placeholders for account-specific directories:
# discord-blue-codex-bridge --codex-home ~/.codex --codex-home /path/to/account-home
```

For Supervisor accounts, use the same private account configuration as its
launcher instead of copying home paths into the login item:

```sh
discord-blue-codex-bridge --supervisor-config ~/.code/skill-data/supervisor.toml
```

The bridge reads every `provider = "openai"` entry's `env.CODEX_HOME` from
`[[accounts.account]]`, including accounts currently out of capacity. It does
not run the capacity reader or open credential files. Changes to this list
take effect on the next bridge restart. `--supervisor-config` and
`--codex-home` are alternative selections; invalid or empty OpenAI mappings
fail startup rather than silently selecting a default home.
Supervisor homes are added alongside the bridge's configured/default socket,
preserving existing standalone sessions. Duplicate sockets connect only once.
Explicit `--codex-home` selections continue to override the configured socket.

For each selected home, the bridge runs `codex app-server daemon start` once
before connecting. Native start reuses an already running daemon; it does not
bootstrap or restart it. Startup failures identify the home and exit code or
error type without echoing provider output, and keep that home's reconnect
loop running independently of the others. A start command is bounded to 60
seconds. Later daemon loss uses the existing socket reconnect behavior; the
bridge does not repeatedly start daemons. Without a home selection, the
configured/default socket is preserved: standard account sockets identify a
home for native start, while custom socket paths only reconnect.

New daemons inherit the bridge's tool PATH, so set launchd's
`EnvironmentVariables.PATH` to include your installed MCP/tool executables;
the template includes common macOS locations. The bridge removes its session
token and inherited `CODEX_*`, `OPENAI_*`, and `AZURE_OPENAI_*` overrides,
then selects only the target `CODEX_HOME`. Each daemon uses that home's
credentials/configuration. For intentional provider environment overrides,
start the daemon separately with that home's intended environment before
starting the bridge; native start reuses the running daemon unchanged.
The bridge also removes `VIRTUAL_ENV` and its tool directory from PATH and
starts the command from the stable user home, so a daemon does not inherit
the bridge's Python environment or hold a task worktree open.
Other environment variables come from the bridge's launcher for the daemon's
lifetime. Put any tool or MCP environment it needs in the login item's
`EnvironmentVariables`; launchd does not load your terminal's shell profile.

These commands are future-launch setup, not a procedure to restart an active
bridge or convert running embedded sessions. Closing and resuming an existing
session on a daemon needs coordination with the Director (the person whose
direction the agents follow).
Use [routine bridge delivery](#routine-bridge-delivery) to deliver merged client
changes to both launch paths. `uv run discord-blue-codex-bridge` uses the checkout
version for development.
If launchd owns the bridge, put `--supervisor-config` and the absolute path of
the launcher's private config in its existing `ProgramArguments`, then run the
routine delivery command to reload that definition. Set `--codex-bin` to the
absolute installed Codex executable
because launchd has a minimal PATH; replace `CODEX_BIN` in the template. For
standalone use, repeat `--codex-home` instead. Do not
start an additional manual process against the same daemon.

Run the stock end-to-end test with
`CODEX_BIN=/path/to/codex uv run python -m unittest tests.test_codex_bridge_stock`.
It uses disposable app-servers and TUIs, synthetic auth and a fake model,
including the embedded-versus-explicit-remote launch case. The stock fixture
uses a foreground `app-server --listen unix://` listener; it does not test
installing or managing a daemon service.

## Claude Code sessions (the dui plugin)

This repository is also a local Claude Code plugin marketplace. Its `dui`
plugin gives each Claude Code CLI session its own Discord thread next to the
Codex sessions. Claude Code starts `discord-blue-claude-channel` once per
session as a [channel](https://code.claude.com/docs/en/channels-reference).
The thread is named `✴️ <repo> · <label>`: the session name (`-n` or
`/rename`), else the title Claude Code generates for the session (the one the
`/resume` picker shows, read from the end of the transcript), else the first
substantial typed prompt (tags such as pasted content and go-aheads such as
"continue" don't count), else a non-default git branch. Labels are short, cut at
a word boundary. It mirrors typed prompts and each turn's final answer; an answer
that another Stop hook rejects, sending Claude back to rewrite it, is never posted. A Discord reply
becomes the session's next prompt. When Claude asks to use a tool or asks you a
question, the thread shows the request and you answer it there; Claude Code
shows nothing in the terminal while the thread waits for that answer. The thread archives when the session exits.

Follow [Run your own Discord Blue](#run-your-own-discord-blue) for client
installation and the channel launch command. `/session start` with `claude`
starts a background session from Discord; see the
[Codex bridge](#codex-bridge-runs-on-the-mac-next-to-codex).

The channel reads the [Codex bridge config](#codex-bridge-runs-on-the-mac-next-to-codex)
(`server_url`, `token_file`, `allow_insecure_ws`, `hello_timeout_seconds`, `question_reader`); its host label is always
`Claude Code on <host>`. With the plugin approved in managed settings,
`--channels plugin:dui@discord-blue` loads it with no prompt, including for
`claude --bg` background sessions. Without that approval,
`--dangerously-load-development-channels plugin:dui@discord-blue` still works,
but every launch shows Claude Code's "Loading development channels" warning
and waits for Enter. A session that is already running cannot load the channel:
`/exit`, then `claude --resume <session id> --channels plugin:dui@discord-blue`.
It keeps the same session ID, name and transcript.

Behaviour and limits:

- Custom channels are a Claude Code research preview; the flags and protocol
  may change.
- The plugin loads in every session. A session started without the flag is
  still mirrored and its dialogs can be answered from Discord, but Claude Code
  drops channel messages, so the thread offers no replies and says how to
  resume with the flag.
- Discord cannot pause, interrupt or end a Claude Code turn. A reply goes to Claude Code as soon as it
  arrives; while Claude is working, Claude Code queues it like a typed prompt.
  A reply still in that queue when you run `/clear` or `/resume` can reach the
  next conversation.
- Each dialog reaches the channel as the plugin's `PermissionRequest` hook
  call before Claude Code shows it, and the call waits for a Discord answer, for
  up to a day. A worker the Supervisor launched has nobody at its terminal, so
  after two minutes without an answer its card closes and Claude Code is told
  no; the worker reports what it needed and goes on. Its cards' first line
  names the issue the worker was launched for and the command. A Discord answer becomes that call's decision, so it can only
  apply to that dialog, and a reply typed meanwhile leaves the card open. A
  command shows as a command; any other tool shows its exact input. Approve
  allows that call once with exactly the input shown; Discord never offers
  "always allow". A request Discord cannot show whole goes back to Claude Code
  at once, and the thread says which tool is waiting in the terminal.
- Claude Code decides some requests itself. No hook can approve its
  sensitive-file check, such as an edit under `~/.claude`, so Approve there is
  refused; only the terminal can allow it. With
  `permissions.denyInsteadOfPrompting` set, Claude Code denies any request
  nobody answered instead of asking in the terminal.
- Claude's questions appear as question cards. A multi-select question offers
  only its listed options in Discord; type your own answer in the terminal.
  Cancel declines the question.
- Claude Code tells no hook when you reject a request in the terminal, so the
  card stays until the turn moves on. Answering it then says it was already
  answered in the terminal and closes it.
- `/clear` or `/resume` inside a session keeps its thread but reconnects under a
  new epoch, so replies sent for the previous conversation are rejected. Discord Blue also refuses a reply written before the session last
  reconnected, and says so. A reply received while the session is still attaching
  waits briefly for reattachment, then gets a retry notice if it cannot be delivered
  ahead of the connection acknowledgment. The thread gets a notice for each switch.
- Hooks reach the channel through an MCP tool, `dui_hook_event`, which the model
  can also see. Its description says never to call it, and calls that carry a
  model tool-use ID are ignored.
- Background sessions claimed from the Claude Code daemon do not show their
  launch flags, so they are assumed to have the channel.

## Replying with context and answering together

Long-press one of the bot's answer messages in a session thread and choose
**Apps → Reply about this**. The form shows the session, a bounded excerpt of
that message, and its jump link. Your submitted reply includes that context in
the thread and goes through ordinary reply delivery. Earlier answers are marked
as earlier context. Reconnecting, deleting or changing the source answer, or
losing operator access invalidates the open form. It expires after ten minutes.
For a long answer, choose the card containing the passage you mean. The form
reserves space for the context in Discord's message limit; use an ordinary
thread reply for longer text.

A small questionnaire offers **Answer together**, with one radio group per
choice question and an optional text field only where Other is allowed. Choose
Other to send that written answer. Submit once to send all answers. Closing the
form leaves the request waiting. The existing pickers and **Send answer** stay
available, including after the form expires. Long questions or option meanings,
secret questions, too many fields, and choices beyond Discord's radio limits
use the picker instead of a shortened form. These forms require discord.py 2.7.

Reply about this works with Codex and enabled Claude channels; Claude still
holds busy replies until idle. Answer together covers Codex structured questions
and Claude's single-choice questions; a multi-select question uses its picker.
Discord controls the final appearance on a phone.

## Numbered Question cards

An answer containing a top-level bold numbered question whose first sentence ends
in a question mark, such as `**Q123.** Ship it? I recommend yes.`, puts that question in a silent **Question** card
inside the session thread. Structured relays beginning `Director question: **Q123.`
also create cards, with their bold option headings as answer buttons and the
`(recommended)` option highlighted. The bulleted question tool format uses the
nested answer bullets under **Options** for the same buttons; its other labeled
bullets stay context. Each card keeps the question
with its recommendation, cost and alternatives. Surrounding prose stays chat. Each Q number keeps one card in its session,
even on backfill or reconnection; the parent channel gets no question posts. Quoted, tabled,
indented and fenced examples do not create cards. Large context is attached as
`questions.md`. No mentions or push notifications are sent. Discord controls
unread indicators and phone rendering.

When the question offers short answers, they become buttons on its card and one
tap answers it. Write them as `- **On yes:** ...` bullets, or as a
`Recommendation:` line plus `Alternatives:` separated by semicolons, with the
short answer first and ended by a period. The recommended answer is marked and
blurple, so green only ever means sent. **Other…** (or **Answer**, when there are no short answers) opens a form
that shows the whole question above a large answer box. You can also reply in
the thread with the Q number, such as `Q123 yes, ship it`. Every route sends
that Q-prefixed reply through normal session controls. Only session operators
can answer; changed cards, re-asked questions, reconnected sessions and repeat
submissions refuse stale buttons and forms. Closing the form leaves the
question waiting. Re-asking a question updates its card, reopens it if
answered, and puts a short silent jump link at the current place in the
conversation.

Cards from one agent reply form a group, and their answers reach the agent
together in one message once every card in the group is answered. A
single-question reply sends at once. When an operator answers, the card changes as the tap or form submit itself is
acknowledged, before delivery, losing its buttons and showing one compact line
with the Q number, the question and the answer. A refused answer redraws the
card as it really is. The cards of a group change together. Its color shows where the answer is: yellow cards still need an answer,
blue cards are answered and on their way (the line names the questions still
open, such as "sends when Q2 is answered"), green cards reached the agent and say "✓ sent", red
cards were not sent, and gray cards were sent but the agent's acknowledgment can
no longer arrive because the bot restarted or the conversation ended. No copy of
the answer is posted, and cards carry no delivery reactions. A typed thread
reply, such as `Q2 round`, sends at once and takes every answer already given
on a card in that conversation with it, ahead of its own text. A thread reply or recorded decision adds a link to the card.
A numbered terminal answer such as `Q123: Wait` also settles its card. A session
answer containing `Director decision Q123: ...` or `Director decision: Q123. ...`
with a GitHub comment link marks that question answered. The link can follow in
a separate `Question:` paragraph. When that resolves the last waiting card in a group,
its held answers send through the existing reply path. A late answer control shows the saved answer and its link.
With `question_reader` configured as a command array for the installed catalog's
public `oq.py` command, both local bridges refresh cards when they are posted,
the session reconnects, and a turn finishes. Use the Director's login after
`--owner`, including for organization repositories. `uv`, `gh` and the existing
automation configuration must be available to the bridge's launch environment;
absolute executable paths help with launchd's minimal PATH. Question text must
name its source with `Original question:` or `Owning issue:` and a GitHub URL.
The catalog decides which records count as answers; the bridge sends their
original text and links to the bot. GitHub credentials stay local. A card answer gets a fresh
reader check before reaching the native session. An already resolved answer is
refused and its recorded answer is shown. If that read is unavailable, the answer
is refused with the card available for retry. You can also type `Q123: your answer`
in the session thread. Replies keep their order while these reads run in the background,
so pause and other session controls remain available. Without this optional setting, session and terminal records
still settle cards as above. Restart the local bridges after changing the setting.
Recording an answer does not prove delivery to the native session; normal reply
reactions and failure notices still report that separately. A delivered answer
shows no private confirmation; only a refusal or failure does. An unanswered question stays visible when the session
ends, with its full context and an **Unanswered** label.
A held answer survives a bot restart. If the conversation ends or is replaced
first, its card turns red and says it was not sent. An answer given before
every card from its reply is posted still waits for the rest. Older releases cannot read
the saved card records after a rollback and rebuild from Discord instead; held
answers are then lost, and ordinary thread replies still work. Existing parent cards are retired lazily
when their session reconnects or ends, or an operator uses an enabled button.
Historical cards are not rewritten in bulk. A heading or rule ends question
context; the surrounding sections remain chat.
Publication failures get a silent notice in the thread. Uncertain publication
and delivery never retry automatically.

## Routine bridge delivery

The registered Mac reconciles with the source identity served by the gated
production release every minute and at login. Testing and preview identities
cannot request delivery. It invokes the supported delivery command below with
the exact production revision, rather than delivering whichever commit is newest.
It selects that same committed revision in the registered in-place Claude hook
source, including on rollback. When the revision changes, the clean source
checkout becomes detached at the release; named branches keep their existing
tips. Dirty files, unmerged commits, other task branches and untracked-file
collisions are preserved and leave delivery pending. Nothing is reset or forced.

After this change lands, the release agent registers the Mac once from its clean
`main` checkout (use the checkout already registered as the local Claude marketplace):

```sh
uv run python scripts/reconcile_bridge_delivery.py --register \
  --registration ~/.local/share/discord-blue-bridges/mac.json \
  --checkout /path/to/discord-blue \
  --build-dir /Volumes/Developer-Artifacts/task-evidence/discord-blue/bridge-delivery/build
```

Registration prepares an immutable runtime through the existing updater without
changing either bridge launcher, then installs the
`com.shinycomputers.discord-blue-delivery` login item from that prepared source.
The scheduled reconciler and updater therefore survive source rollback.
After an acknowledged new installation, its stable automation link selects the new
prepared source on the next scheduled run. A rollback to an older release
without reconciliation code retains the existing automation runtime.
It reads the existing bridge config and token in place; it creates no credential
or inbound Mac listener. Repeating the same registration recovers an interrupted
login-item installation, preserving the existing job environment. If the hook
checkout has rolled back before this command existed, execute the script from
the prepared `source` path recorded in the registration JSON, with the original
`--checkout` and other destination arguments. Explicit re-registration restores
that prepared automation runtime, even when a newer reconciler is broken.
Observation of the same installed release leaves this recovery choice in place;
the next newly installed release advances automation normally. Existing sessions
keep running throughout registration.
For this recovery, use the recorded interpreter as well as the recorded source:
`RECORDED_RUNTIME/bin/python RECORDED_SOURCE/scripts/reconcile_bridge_delivery.py --register`
with the original registration and destination arguments. Do not create a new
virtual environment inside the prepared source.
The login item follows the accepted release's production identity using the
existing authenticated server connection origin. It does not call Launchplane,
promote a release, or change server settings.

`GET /agent-session/delivery` with the existing bridge bearer token reports the
target and each registered Mac's receipt. With no legacy runtime identity,
delivery uses the exact source commit recorded inside the main Build image.
Launchplane-next keeps testing credentials separate and exposes the bridge port
to the Studio only from production. Published preview images carry no delivery
commit. `/health` separately reports
`components.local_delivery` as pending or delivered. Server health does not
stand in for client delivery. A missing Mac, failed update, unavailable target,
or unverified startup remains pending. The next scheduled reconciliation
retries when the Mac returns. The local receipt and bounded failure messages
are beside the registration; `reconciliation.log` holds the login item's output.
An acknowledged delivery records the exact launcher revision, the hook artifact's
SHA-256, and the running Codex bridge's PID and source revision. A lost receipt
acknowledgement is reposted after verification without another bridge reload.
The bridge writes its PID/source startup receipt atomically after configuration
validation. Delivery verifies this file against the current job and installed
runtime; growing, rotating or deleting the log cannot erase this proof. A failed
receipt write leaves delivery pending and lets the bridge continue running.
An ordinary bridge restart refreshes the observed PID without a reload. Missing
startup evidence for an already installed/running revision never triggers a
reload loop. Failed installer attempts for the same revision wait at least
15 minutes before another install. A successful installer with unverified startup
is observed again without another install, regardless of elapsed time; use the
documented manual delivery command to reconcile an interrupted or uncertain
attempt if observation cannot settle it. Receipts distinguish `source_unavailable`,
`startup_unverified` and `delivery_failed`.
An interrupted attempt can resume after the same 15-minute delay only when the
existing installer's lock is free. New hooks are selected after the target
launchers are installed or already verified, so a failed build leaves the old
hook/channel pair together. A manual delivery or lost acknowledgement may leave
automation on its older working source until the next actual installation.
Testing and preview identities report `local_delivery: not_applicable`.

To retire a Mac's receipt, unload only its delivery login item with
`launchctl bootout gui/$(id -u)/com.shinycomputers.discord-blue-delivery`, then
send an authenticated `DELETE /agent-session/delivery` with its `host_id`.
This forgets delivery tracking and leaves all bridge credentials and sessions
alone. A still-running reconciler registers itself again on its next pass.

For a supported manual reconciliation, the release agent may still run this
command from a clean, committed checkout after verifying the selected revision:

```sh
uv run python scripts/deliver_bridges.py \
  --checkout /path/to/discord-blue \
  --revision FULL_RELEASED_COMMIT \
  --build-dir /Volumes/Developer-Artifacts/task-evidence/discord-blue/bridge-delivery/build
```

This is the supported delivery step for **both** local clients in every DUI
release. Server deployment alone does not deliver the bridges. Chris does not
build/install a wheel or restart a bridge. This command does not release or
configure the Discord server; those operations retain their Launchplane gates.

The command fetches `origin/main` and refuses uncommitted changes or a revision
outside its history. Without `--revision` it selects HEAD. It snapshots committed files and installs using the lockfile
into `~/.local/share/discord-blue-bridges/<revision>/venv`. Neither running
runtimes nor token/config files are modified. Rollback uses the same command
from a clean checkout at the previous release revision.

Both `~/.local/bin/discord-blue-*` launchers select that runtime. The existing
DUI plugin uses the Claude launcher through PATH, so the next ordinary session
gets the release; active Claude sessions finish on their previous runtime.
The older `uv tool` install is superseded. Retain it while old Claude sessions
use it, and do not run `uv tool install`, `upgrade` or `uninstall discord-blue`:
those commands can replace these launchers. Use this delivery command instead.

For Codex, the command points the existing login item at the stable launcher,
preserving its other arguments and environment. Every delivery unloads that
job with a bounded `launchctl bootout --wait`, then bootstraps its disk definition.
This also applies argument/environment edits and recovers interrupted updates. Open Discord controls
expire and sessions reconnect with new epochs during the brief interruption.
Codex's native daemons run in separate process groups; their TUIs keep running.
The existing login item must be recognized as
`com.shinycomputers.discord-blue-codex-bridge` in the signed-in user's GUI domain.
An unloaded recognized job is bootstrapped automatically, including recovery
from interrupted delivery. A reload failure reports incomplete delivery.

The command prints the selected revision and a reload receipt. That is not
proof that startup completed. The release agent checks the new job PID and its `Bridge source <version> <revision>` startup log line,
and verifies the next Claude launch's startup line. Both installed commands
also support a credential-free revision check:

```sh
~/.local/bin/discord-blue-codex-bridge --version
~/.local/bin/discord-blue-claude-channel --version
```

Retain previous runtimes until no active session uses them. Repeating delivery
replaces the Codex bridge again; it does not restart active Claude sessions.

## Launchplane/Dokploy production deployment

Launchplane's gated path and Dokploy are the only production release route. The
product workflow validates the repo and publishes an immutable GHCR image; it
does not request production deployment. Testing and release qualification remain
tracked in [launchplane#2792](https://github.com/cbusillo/launchplane/issues/2792).

A push to `main`, including a PR merge, runs the canonical
[Build workflow](.github/workflows/build.yml). It validates, builds and publishes
the image, then uploads `artifact-manifest-<run_attempt>` binding the source
commit to the immutable registry digest. Launchplane reads that successful push
run under its [artifact provenance contract](https://github.com/cbusillo/launchplane/blob/main/docs/artifact-provenance.md).
On a push to `main`, the `publish-production` job also names the pushed digest
in its `Production image sha256:…` step so Launchplane can verify the run
anonymously.
For a same-repository pull request to `main` by a person or the project’s
Shiny Code App, Build publishes the tested merge under `pr-<number>`. The manifest names the head as
`source_commit` and records the merge commit and tree under `test_merge`.
This leaves the main tags and build cache alone. Forks, other bots,
other base branches and train pushes only validate and build.
Manual Build runs on `main` publish, but are not release provenance.

Main pushes feed Launchplane's testing reconciliation only; they do not request
production deployment. The [publication reader](.github/workflows/main.yml)
retains its bounded read of the successful canonical Build and current-attempt
manifest for the exact commit, without calling Launchplane.
When retrying a main Build, use **Re-run all jobs** so the latest run attempt
uploads its own manifest. Re-running only failed jobs can leave the latest
attempt without the manifest required by Launchplane. Rebuilding republishes
the SHA tag; release qualification must use the latest attempt's digest.
The read-only publication wait uses a GitHub-hosted runner so it cannot occupy
the self-hosted runners needed by Build. The required `ci-gate` proves validation
and image build; it does not prove a production release.
Consult the [overall direction](https://github.com/cbusillo/direction/blob/HEAD/DIRECTION.md)
for release authority before production work.

Process replacement uses the existing shared HOME volume. A kernel file lock
is held from before configuration loads until process exit. A successor waits
before it can connect to Discord, write state, or bind the bridge. This requires
every replacement to use the same volume on the same host; it is not a
cross-host leader election mechanism. The lock file must not be removed while
either process is running.

On graceful shutdown, the gateway reader stops and received callbacks drain.
The bridge closes admission, finishes native attachments, payloads and conversation
replies within the shutdown deadline, then finishes bounded cleanup and store
flush. It saves a private,
atomic checkpoint only after cleanup succeeds. The socket closes without
invalidating its Discord session. Startup sends no Connected or Loaded-command
notice.

Each startup reads and deletes the checkpoint before using it; deletion
failure prevents replay. Checkpoints older than one minute are ignored. No
Launchplane predecessor-identity contract is needed. Rolling back to a release
without replay skips catch-up for that transition.

Every Gateway connection, including reconnects, retries and this resume, dials
`gateway.discord.gg` rather than the regional host Discord names in READY, so a
network that allows only the main gateway keeps the bot online. The override is
checked against one discord.py version; on any other version the bot refuses to
start until its reconnect path is re-read and the pin raised.

The successor rebuilds the SDK cache and resumes the
Gateway session. Replies and approval reactions wait for the matching native
session and request. Changed epochs cannot inherit old replies or approval
authority. Native clients resend their pending requests; the bot retains only
session and message routing IDs, then rebuilds prompt cards and stable controls
from those fresh requests. Request contents, partial answers, views and native
command state are not serialized.

`components.discord.handover` reports resume progress and outstanding replay
counts. Catch-up requires RESUMED, startup and replay completion, alongside
heartbeat and store health. Missing, expired or unusable checkpoints start with
IDENTIFY, recording that earlier work could not be replayed. Unplanned recovery
can become healthy once Discord and the bridge recover. A failed planned resume
or cache rebuild also falls back to IDENTIFY but remains failed catch-up, as
does a replay error. A fresh IDENTIFY does not qualify that planned handover.

The CM conversation retains unacknowledged input, reply
deduplication and observed-message context, bound to its configured destination
and native epoch. Reconnection flushes older pending input before new sends. Native waits
are bounded, with one CM reconnect budget for the catch-up backlog; an offline
action counts as handled after the person receives a
notice that it was not delivered and should be retried. During replay, expired
slash commands, components and modals receive a retry notice before any native
side effect. Predecessor modal submissions and controls awaiting prompt reconstruction also ask for a retry. Autocomplete is
discarded; Discord asks again as the person types.

Container startup executes Python directly after dropping privileges, so the
stop signal reaches the bot. The repository's Compose and systemd definitions
allow two minutes for shutdown. A Dokploy application target needs its effective
stop grace qualified through its existing gated setup path as well; the product
Compose setting does not configure that application target. Deployment and
rollback qualification must prove that native work settles, state flushes and
the continuation is saved before the provider ends the process.

The first installation over an older image has no usable checkpoint. An unclean
kill, missing shared state, session expiry or provider stop timeout can also
prevent catch-up. Use the existing gated release and rollback paths. The first
normal release after replay was enabled supplies the single-owner, catch-up and
no-red-flip proof on [launchplane#5352](https://github.com/cbusillo/launchplane/issues/5352).

- CI proves the Docker image builds for every PR and push with read-only permissions.
- Only the publishing job has GHCR package-write permission.
- Build publishes both a digest and a commit tag from
  [the shared image metadata](scripts/image_metadata.py); its artifact manifest
  records the immutable digest for Launchplane.
- The required `ci-gate` context fails closed unless both application
  validation and the container image build succeed, plus publishing on runs that
  publish an image, including its manifest upload.
- The production LXC keeps `/var/lib/discord-blue` as the durable state mount.
- The bridge saves session recovery hints in `$HOME/agent-sessions.json`
  (`/var/lib/discord-blue/agent-sessions.json` in the container). One writer
  atomically replaces the file. Shutdown closes sockets and keeps live threads
  and their notifications open. On startup, stored sessions receive at least
  five minutes to reconnect; a confirmed session end still archives immediately.
  Missing or corrupt state falls back to Discord discovery. See the
  [restart behavior](docs/agent-session-protocol.md#disconnect-cleanup-and-recovery) for recovery limits.
- Dokploy pulls a versioned image and replaces the container.
- Launchplane owns the deploy record, Dokploy mutation, and rollback decision.
- This repo keeps source, image build inputs, tests, and smoke-check guidance.

GitHub Actions runs on repo-scoped self-hosted runners; the `runs-on` labels in
[the build workflow](.github/workflows/build.yml) are the source of truth.

## Icon artwork

The retained [charcoal-and-orange DUI icon](docs/assets/dui-icon.png) is original
artwork: paired conversation bubbles and terminal chevrons. It is designed for
Discord's circular avatar crop and checked at 32, 40 and 128 pixels.
It is not applied to the bot or server. Session thread names use standard emoji:
Claude uses the orange eight-pointed star (✴️), and Codex uses the blue diamond (🔷).

## Session details and activity

New threads open with one small line naming the harness, folder and branch,
such as `Claude Code · discord-blue · main`. Host, full path, session ID and PID
are not shown; `/session status` shows them privately to operators. The session's
identity is kept in Discord component ids that are never displayed, so discovery
and recovery survive a lost local store. Older threads keep their tap-to-reveal
**Session details** card, and older text markers remain recognized. Routine parent connection announcements are no longer
posted. Use `/session active` and **Open thread** to find sessions you can access.
Configured users already in a thread are not added again; completed session
cleanup still removes members, archives and locks the thread.

A new thread briefly settles its initial name before renaming, so a title learned
just after connection can replace the temporary name in one edit. Later changes
to capitalization, spacing or trailing sentence punctuation do not rename it,
including any fallback branch label.
While a Codex or Claude session works, its thread shows Discord's own
"Doug is typing…" indicator at the bottom, refreshed every few seconds and
stopped before the answer posts. There is no status card.

Answered Director question cards keep the chosen answer and a **Read question**
button. It opens the full question privately, including its context and options;
oversized questions include a complete Markdown attachment.

Both local bridges write posted question card URLs to
`~/.local/share/discord-blue-bridges/question-receipts/<session-id>.json`, mapping
each Q number to its Discord message URL. Session IDs are URL-escaped in filenames.
The server refreshes this receipt snapshot after card publication and on reconnect,
using its existing question records. The Supervisor can read the file and pass a
card URL to `oq.py --ack QUESTION_URL --delivery-url CARD_URL`; the receipt records
presentation, never a decision. Update both the server and local bridge for this
behavior. Older bridges continue without a receipt file.

Anything that needs you is its own message: Question cards, approvals, terminal-action requests and
errors. `/session status` shows the latest status detail, and `/session pause`
replaces the old card's reactions.
Routine session closure keeps the existing archive/reopen lifecycle, without a
session-ended post. A status card left by an older release is deleted when its
session reconnects or closes; historical answers stay.

A spawned session omits an automated launch brief only when its client marks
that exact input with native launch provenance. `/session status` says where to read the full input in the native
terminal. Later human terminal input remains visible. Existing, resumed or uncertain inputs keep their mirrors. Codex proves the
first turn from native pagination. Claude matches the explicit CLI launch brief against the first hook input, with a
new transcript not yet created by Claude, or a fully read transcript containing no prior prompt.
Resumed launches, disabled session persistence and unreadable or long transcripts keep
the input visible. Claude scheduled wakeups also stay out of the conversation and
thread labels when the current hook's prompt ID matches a native transcript record
marked as scheduled system input. Human input with the same words stays visible.
Claude writes transcript records asynchronously, so identified input waits locally
until its own transcript record appears, normally within moments, before its mirror
and fallback label are decided. A typed answer such as `Q12: Wait` reaches its card
then, not at Claude's next tool call. If the record has not appeared by the next
native hook or permission event, that event decides. The agent starts immediately;
visible input still precedes its answer. Missing IDs or provenance still unavailable
at that next event keep the input visible.
On clean exit, pending input is decided and queued before session closure, within
the existing bounded shutdown. A crash or unavailable connection can still lose
unsent mirrors; the native transcript remains the record. The DUI
plugin and local Claude channel must both be updated, and active Claude sessions
must resume with the updated plugin/channel to use this behavior. For a locally
installed marketplace, `claude plugin list --json` reports `readFromFolder` as the
plugin source for the next session; an old cache `installPath` alone does not mean
that source is stale. Confirm the source includes the new hook fields before rollover.
This display choice
does not change input delivery to either agent.

Assistant answers remain separate so thread-history recovery can
recognize them after a restart. Masked Markdown links (`[label](https://example.com)`)
and bare URLs stay in the answer's text display. A link read from a tool result
or written only in intermediate commentary must be repeated in the completed
answer to appear in Discord; tool results and intermediate commentary are not
mirrored. Long answers have one Answer heading and continue inline across ordered
cards, with code fences reopened on each card. Ordinary long answers
stay inline. Huge output uses an `answer.md` attachment and shows all
bold Q-number question sections inline, with nearby recommendation and option blocks within a bounded excerpt per question.
Every later question still appears. Oversized context continues in the full answer. If there are no numbered
questions, the first chunk stays inline. If attachments are unavailable, the
inline content remains readable and the complete answer stays in the terminal.
Only the first card notifies. If delivery stops between cards, reconnect backfill
reposts the answer so its tail is not lost; the delivered prefix may repeat.

Typing runs as one background task per working session. It stops between
requests rather than cancelling one, so a slow or failed typing request never
holds native heartbeats, and it ends when the session stops working,
disconnects or closes. A paused turn, a question or a terminal approval stops
typing.

## Security reporting

Use the repository's [security policy](https://github.com/cbusillo/discord-blue/security/policy) to report a vulnerability.

Say how the bot runs (container or systemd). Omit Discord user and server IDs,
session transcripts, and host names.

### Supported versions

Security fixes target the current `main` branch. There are no separate
supported release lines.

### Scope

Relevant reports include:

- someone without access sending input to, or reading output from, a
  connected agent session;
- bot tokens or other credentials leaking into logs, messages, or state
  files;
- plugins or bridge messages running code or commands they should not; and
- the Docker image, systemd unit, or GitHub Actions supply chain.

Problems in Discord or in discord.py should go to those projects.
