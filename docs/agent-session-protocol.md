# Remote agent session contract

Discord Blue projects agent sessions into Discord threads. The agent harness
manages its process, session state, model calls, approval enforcement, and command
execution. Local clients in this repository connect Codex app-server sessions and
Claude Code channels to the bot. The server does not launch agent processes or
inspect local transcripts; the Claude client reads its own session transcript.
It can only ask the Mac's launcher to start one (see [Session launcher](#session-launcher)).

## Connection and identity

Connect to `/agent-session/connect` using a WebSocket with
`Authorization: Bearer <configured token>`. Empty server tokens deny access.
Use TLS or a trusted private transport for deployment. `/health` needs no token.

The existing `question_receipts` message can include `question_sources`: card
key, Q number, revision and explicitly named owning issue or original question
URL. A local client with `question_reader` configured refreshes those sources
through the public catalog command in the background and returns `question_states`
with resolved entries, their original `answer` text and `decision_url`. Session
identity, epoch and the unchanged card source must match before the bot applies
the existing answered transition. Receipts refresh after posting, reconnect and
turn completion. No additional capability, polling timer or bot GitHub credential
is required.

Card-generated `reply` commands carry the same `question_sources`. The local
client reads them afresh before native delivery. If any question is already
resolved it returns `command_reject` with the recorded resolutions and answer;
the bot redraws the cards and shows the refusal. An unavailable or ambiguous read
also rejects that reply and restores the card's Waiting state for retry. The
refusal offers a typed `Q123: answer` thread reply as a fallback. Ordinary thread
replies have no such field. All replies use one ordered worker; pause, status and
approvals remain available during reads. An unexpected native-send failure sets
`delivery_unconfirmed` on the rejection and retains that outcome for duplicate
command IDs. The bot shows those answers as unconfirmed rather than not delivered.
Resolving the last waiting member of a group releases its held answers through
the existing reply path, after the entire resolution batch is applied.
Clients without this configuration retain the existing reply behavior.

The client sends JSON text messages. Start each connection with:

```json
{
  "type": "hello",
  "session_id": "stable-agent-thread-id",
  "session_epoch": "current-session-instance-id",
  "host_label": "Codex on example-host",
  "cwd": "/workspace/example",
  "branch": "feature/example",
  "pid": 123,
  "session_kind": "spawned",
  "assistant_message": "Optional last completed assistant answer",
  "origin": {
    "kind": "launchplane",
    "request_id": "opaque-work-request-id",
    "repository": "example/project",
    "issue_number": 42,
    "issue_url": "https://github.com/example/project/issues/42"
  }
}
```

`session_kind` is an explicit launcher label. Only `spawned` selects
`agent_session.spawned_channel_id` and suppresses adding configured users.
Every other label, or none, selects the main session channel and adds configured
users. The local clients send `director` only when the launcher said so, and
`unknown` when it said nothing they know. The label never changes an existing thread's parent. Both configured
channels share discovery and recovery. Legacy notifications remain in
their actual parent; new connections post no parent announcement. A new spawned thread requires a distinct second channel.
The second channel ID comes from Launchplane-managed runtime configuration.

`origin`, `assistant_message`, `title`, and `harness` are optional. `title` is a short
human-readable task name used in the Discord thread name. It is not part of
reconnect matching. `harness` names the agent (`claude` or `codex`); Discord
shows its icon first in the thread name, `<icon> <repo> · <title>`, capped at
100 characters. Without a title the name uses a non-default git branch, and
otherwise just the repository. When another live session would have the same
name, the branch and then a short session ID tell them apart. Origins whose kind
is `launchplane` or `agent_session` use `Auto <repo>#<issue>` when
`origin.repository` is set; without it, they use the folder name from `cwd`.
The issue suffix is omitted when no issue number is supplied. These base names
omit the task title and branch, but collisions can add the branch or short
session ID as above. They include the harness icon when supplied. Every `hello`
requests the current thread name. Cosmetic changes to capitalization, whitespace
or trailing sentence punctuation do not rename it; new tokened threads wait
briefly to settle their first useful title. Older servers ignore
`harness`. Omit `origin` for an interactive
session without an automation request. `session_id` must be stable across
reconnections; `session_epoch` identifies the current running session instance.
Clients may advertise `"client_features": ["hello_pending"]` in `hello`. While attachment
is queued, the server sends `hello_pending` every 15 seconds with the session ID,
epoch, and `"message": "Waiting for a thread"`. Each matching reply renews the
client's hello inactivity deadline. Events stay queued until `hello_ack`; a
silent server still times out. Configure `hello_timeout_seconds` above the
15-second pending interval (the default is 300 seconds). Older clients receive only the final ack and
retain their existing deadline, so update the local bridges for long bursts.

Thread creations share the bridge's FIFO attach queue. A `RateLimited` on
`create_thread` keeps the attach and socket alive and retries creation after
Discord's `retry_after`, with the same creation token. Announcements are not
retried as creations. Shutdown wakes a cooldown wait without cancelling a
Discord request. The queue retains the existing attach and cleanup ownership
guards. Reuse, notifications, and backfill still share this admission queue.

The server responds with `{"type":"hello_ack","thread_id":12345,"features":["command_text"]}`
after attaching the Discord thread. `features` lists what the server supports
beyond the base protocol; a client must not rely on a feature the server did not
list, since an older server ignores it and omits `features`. Wait for this acknowledgement before publishing
other events. Send `heartbeat` at an interval shorter than the configured timeout
(default 120 seconds); the timeout counts from `hello_ack`, so a slow attach is
never dropped as silent. The bridge sends a WebSocket ping every 15 seconds,
also while it waits for Discord. The local clients send their own after about 30
seconds without incoming data and reconnect if nothing arrives in the next 15,
which is how they notice a line that went silent without closing. A disconnect,
a heartbeat timeout or a `hello_ack` the client stopped waiting for starts a
five-minute grace period: the thread is left
exactly as it is (no archive, member change or notice), and a reconnect with the
same `session_id` inside it resumes the thread directly. When the grace period
expires, the bridge posts one "Session ended" line and archives and locks the
thread. A client whose session is really over sends
`{"type":"session_end","session_id":...,"session_epoch":...}` before closing, and
the thread closes the same way at once. Older servers ignore `session_end`.
Reconnect discovery includes archived private threads that the bot has left,
and reattachment restores its membership. The bot needs Discord’s
`Manage Threads` and `Read Message History` permissions for private-thread
recovery. Existing session metadata must still match before a thread is reused.
If Discord denies access to all private archives, discovery falls back to private
archives the bot has joined. Discovery keeps one index of both configured channels' threads
for every session: it lists every page once and reads each thread's opening
messages once, and a restart's reconnects share one scan. A listing page or read
that fails or is rate limited leaves the index incomplete. The attach refreshes
it a few times (after 0.5, 1, 2 and 4 seconds), and if it is still incomplete the
connection closes without `hello_ack`. A new thread is created only when a
complete index has no match. A new thread is named with a short creation token,
`<name> [k3f9x2]`, until its first rename. Before anything is posted in it, other
empty threads the bot opened under the same token are archived and locked, since
discord.py retries a create that failed with a 5xx and Discord may have made the
first one anyway. A check that cannot finish is retried by maintenance. A matching
thread that turns out to have been
deleted is dropped from the index, and the attach resolves again. Failure to
reopen or rejoin a matching thread closes the connection without `hello_ack`; it
does not create a replacement thread.
If reopening succeeds but joining fails, the thread can remain open without an
attached session until a successful retry or startup cleanup.
Cleanup and reattachment are serialized per session ID so old disconnect cleanup
cannot close a reattached session; unrelated sessions can still attach.
Each session has at most one attach running, and it outlives the connections that
wait for it. A `hello` for a session whose attach is already running joins it
rather than starting over, and waits for the same session's cleanup rather than
being refused. When the attach finishes, only the newest connection gets
`hello_ack`; an older one still waiting is closed. If every waiting connection
has left by then, the session keeps its thread through the disconnect grace
period, so the next `hello` resumes it without searching again. `hello_ack` is
sent once the thread is open and usable: events sent right after it reach the
thread even before Discord's gateway reports the thread reopened.
Heartbeat sweeps skip sessions whose lifecycle lock is busy and try them again on
the next sweep, allowing other stale sessions to be cleaned up.

### Disconnect cleanup and recovery

Sessions no longer post a status card; a working session shows Discord's typing
indicator instead. The store keeps a status-card message ID that an older
release saved, only for the same validated thread, until that bot-authored card
is deleted on reconnect or closure. Typing and that deletion run in the
background, so neither holds native heartbeats or a reconnect.
A reused thread with uncertain input provenance keeps its input visible.

A native client drop stops typing during its reconnect grace, and bridge
shutdown saves grace before disconnecting. Reattachment shows unconfirmed state
in `/session status` until a native event arrives. Routine closure sends no
session-ended notice; answers and failure events remain in the transcript. The
stored legacy `disconnect_notice` cleanup step now deletes an older release's
card, preserving restart and residual-step recovery.


The bridge persists bound session IDs, thread and notification IDs, the session
marker, lifecycle state, UTC grace deadlines and remaining cleanup steps in `$HOME/agent-sessions.json`.
The production container's HOME is its existing `/var/lib/discord-blue` mount.
One ordered writer per state path coalesces snapshots and replaces them atomically
after fsync; a reload waits for the previous writer to finish. Records contain
recovery hints, not approval decisions, credentials, or replayable commands.
Missing or corrupt state logs a fallback to discovery and is refilled by attaches.
A write failure appears as an unhealthy store in `/health`.
So does a crashed writer or a write stalled beyond the maintenance interval.
Pending snapshots coalesce in memory, including while the volume is stalled.
Maintenance retries a failed snapshot. Attach and shutdown bound their wait for
the writer; a write already running finishes without cancellation.

The private gateway checkpoint retains the Discord session and sequence,
same-epoch attachment time and prompt message routing IDs. Native clients resend
pending requests on reconnect, so request contents, views, partial answers and
command state are rebuilt rather than serialized. Saved IDs alone never
authorize an action: the native session must reattach and resend its pending
request before an old approval reaction can run. Stable control IDs are derived
from that native request's identity.

The checkpoint also retains external conversation input, reply deduplication
and observed-message context, bound to its destination and native epoch. It
can contain private conversation text; keep it on the private HOME volume and
out of logs and exported health evidence. Startup consumes it before replay,
refuses replay when deletion fails, and ignores records older than one minute.

Server shutdown keeps live threads, members and notifications intact and closes
only their WebSockets. On startup, live, attaching and grace records receive
at least a fresh disconnect-grace window (five minutes), preserving a longer
stored deadline. Sweeps and thread workers leave these threads and notifications
alone. A returning session fetches its thread and checks the parent, bot owner,
and opening marker before reusing it. Missing notifications stay absent.
A deleted or mismatched hint falls back to the existing discovery rules.
A hint Discord refuses with Forbidden also falls back; transient read errors
fail the attach without treating the thread as absent.
Expired startup records and interrupted closing records pass through the normal
cleanup workers, with current ownership checked again; closed records are pruned
after 30 days. Unrecorded threads retain the existing startup bootstrap hold.
Recovery reads are bounded and failures are isolated per record. Completed close
steps stay complete across recovery; exhausted cleanup follows the existing retry
limit instead of repeatedly reopening a thread and posting another end notice.

An older image ignores the file on rollback. Persistence covers bound
threads; a crash before the binding record is saved still uses discovery and the
existing creation-token reconciliation.

The connection handler unregisters its session in a finalization path, including
when a late `hello_ack` or event handler fails. Registry removal checks the actual
connection object, so an older connection cannot unregister its replacement.
Closed WebSockets disappear from `/session active` and the health endpoint's
active-session count while cleanup finishes.

Every change to a session thread (reopen, join, member changes, the "Session
ended" notice, archive, leave and rename) goes through that thread's worker. It
sends one request at a time and never cancels one: Discord applies a request
whether or not the bridge is still waiting, and cancelling a discord.py request
during a global rate limit leaves every later request waiting forever. Callers
say whether they want the thread open or closed; after each request the worker
checks again, so a reattach that asks for the thread open while its old archive
is still in flight gets it reopened once that archive lands. Opening comes before
closing, and a rename is sent only when nothing else is pending. A rate limit
longer than 30 seconds is not slept through inside discord.py: the rename is
tried again once Discord allows it. At most four thread requests run at once
across all threads.

WebSocket close, notification cleanup, and thread cleanup have independent wait
budgets: one second for the socket, two seconds for notification cleanup, and
six seconds for thread cleanup. These bound how long teardown waits, not the
requests themselves. A request still running when a wait ends finishes later,
and the shared retry record drops each step as it lands, so a retry never repeats
one. A failed notice or member removal does not stop the archive and leave.
A failed notification operation does not prevent thread cleanup, and a failed
or slow session does not terminate the heartbeat monitor.

Failed Discord cleanup is retained for periodic retry in a bounded, deduplicated
in-memory queue (256 records, up to five retry attempts). Maintenance first runs
after a 20-second startup delay, then every five minutes. For the first ten minutes after a
start, it removes no thread or notification that no session has claimed, because
sessions from before the start may still be reconnecting; it also leaves them
alone while any attach is running. Successful steps are removed
from the shared retry record immediately, so cancellation retains only unfinished
work. Busy attachments, and threads whose worker is still sending a request, defer
retries without consuming their attempt budget;
discovery leaves archived, locked threads alone. Queue overflow and exhausted
retries produce warnings; periodic
orphan discovery provides recovery after records are dropped or the service
restarts. Reconciliation checks
current session/thread ownership before modifying an artifact, preserving threads
adopted by a reconnect. Periodic discovery also recovers orphaned bot-authored
session notifications and threads after a restart; this does not broaden the
reconnect metadata-matching rules or delete conversation history. Background
progress and pending cleanup state are visible in `/health`, with warnings for
failed operations. A dead or stalled monitor is reported as unhealthy.

Reconnect with the same session identity and metadata. New threads open with one
small line naming the harness, folder and branch. The session start marker is
kept as salted hashes in three component ids that Discord never displays: two
for the marker without its PID (for PID-tolerant matching) and one for the full
marker (for exact matching). Host, path, session and PID stay off the reading
path; `/session status` remains operator-only and private. Discovery and orphan
cleanup recognize these ids, the earlier spoiler container and old text markers. An unread
candidate still blocks duplicate creation. Parent announcements are not required.
Thread recovery matches persisted session markers; a changed PID can be tolerated only for one matching
stable session ID. The optional assistant snapshot backfills a thread only when
it has no assistant message. The server recognises its own assistant messages by
an invisible trailing marker, which it removes from every other message it
posts, or by the `**Assistant**` label older messages carry. It converts
Markdown tables outside code fences into bullet lists unless that would make
them much longer, and posts at most ten messages per answer. Before posting
user messages, the bridge removes
injected system-reminder blocks, renders task notifications without internal
IDs, output-file paths or usage metadata, and unwraps channel and agent-message envelopes. Agent
reports keep their text, including any model-output authority warning. This
applies to known envelopes at the start of a line; ordinary XML, inline tag
examples and fenced code are preserved. Completed assistant answers and Codex
reconnect snapshots preserve literal tags: Claude supplies `last_assistant_message`
from its Stop hook, and Codex supplies `agentMessage` items, so those fields are
assistant-authored text rather than injected input. The user-message payload has
no equivalent origin distinction; identical bare-tag explanations in that input
remain ambiguous and are treated as envelopes. It is not a transcript replay protocol. A new chat
gets a new session ID. The client must reject controls for stale epochs and avoid
executing a repeated command ID twice.

### Client capabilities

A client may include `capabilities` in `hello`: an array of accepted outbound
action names from the Server controls table, plus `approval_decision`. Omission
preserves the legacy full control surface; `[]` allows no remote actions. A
present field must be an array of at most 32 strings, each at most 64 characters.
Malformed values (including null) close the connection before thread lookup.
Unknown strings are ignored, duplicates collapse, and `hello_ack` echoes the
recognized list when capabilities were supplied. Legacy acknowledgements omit it.

Capabilities apply to the current connection. They describe supported features;
they do not grant authorization or replace session admin permission and identity checks.
Discord filters actionable controls, preserves status indicators and local
`/session status`, and checks every outbound action again at dispatch. Unsupported
thread replies are handled with a visible notice and no queued reaction or
command. Unsupported approval/input events produce a generic native-TUI notice
without rendering their payloads or collecting answers. Stale controls cannot
bypass a restricted connection. Connection failures are reported as unconfirmed
delivery; check the native TUI before retrying.

## Client events

Clients opt into question delivery receipts with `"question_receipts"` in
`hello.client_features`. After `hello_ack` and after publishing a Director question
card, the server sends `{"type":"question_receipts", "session_id":"...",
"session_epoch":"...", "receipts":{"Q123":"https://discord.com/channels/..."}}`.
This is a snapshot derived from the session's existing posted question records,
including earlier epochs; unconfirmed posts and legacy parent-channel cards are
excluded. Clients ignore mismatched session IDs or epochs and atomically replace
the local receipt file documented in the README. It contains URLs only, without
question text or answers. A failed send is refreshed on reconnect. This event does
not start a native turn or acknowledge presentation on the Supervisor's behalf.

All session events carry `session_id` and `session_epoch`. Field shapes live in
[protocol.py](../discord_blue/doodads/agent_session/protocol.py).
The bridge ignores events before `hello`, from a replaced connection, or with
an ID or epoch that differs from the connection's current session.

| Type                          | Additional fields / behavior                                                                                                                                                                                                                                                                                                                                                                                           |
| ----------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `heartbeat`                   | Keeps the connected session alive.                                                                                                                                                                                                                                                                                                                                                                                     |
| `user_message`                | `message`: text entered in the local session.                                                                                                                                                                                                                                                                                                                                                                          |
| `status_changed`              | `message`: status text; `assistant_message` is optional.                                                                                                                                                                                                                                                                                                                                                               |
| `turn_complete`               | `message`, `assistant_message`: completed answer mirrored to Discord.                                                                                                                                                                                                                                                                                                                                                  |
| `error`                       | `message`: user-visible error.                                                                                                                                                                                                                                                                                                                                                                                         |
| `command_ack`                 | `command_id`: accepted for execution, not proof of completion.                                                                                                                                                                                                                                                                                                                                                         |
| `command_reject`              | `command_id`, `reason`: command could not be accepted.                                                                                                                                                                                                                                                                                                                                                                 |
| `approval_request`            | `approval_id`, `call_id`, `turn_id`, `command` (argv list), `cwd`, optional `reason`, optional `command_text` (only when `hello_ack` lists it): the command exactly as the shell runs it. Discord shows `command_text` verbatim instead of the re-quoted argv, and keeps the request in the native TUI when it is longer than 1,600 characters, contains a code fence, or does not fit one message with its directory. |
| `approval_decision_ack`       | `approval_id`: decision submission acknowledged; Discord does not assert the winning outcome.                                                                                                                                                                                                                                                                                                                          |
| `approval_resolved`           | `approval_id`: retire matching approval with neutral Resolved text.                                                                                                                                                                                                                                                                                                                                                    |
| `request_user_input_resolved` | `call_id`, `turn_id`: retire the exact matching input prompt with neutral Resolved text.                                                                                                                                                                                                                                                                                                                               |
| `approval_decision_reject`    | `approval_id`, `reason`: decision expired or rejected.                                                                                                                                                                                                                                                                                                                                                                 |
| `request_user_input`          | `call_id`, `turn_id`, `questions`: question objects described below.                                                                                                                                                                                                                                                                                                                                                   |
| `title_changed`               | `title`: a title learned after `hello`, such as a new name or prompt; the thread is renamed in the background. Discord allows about two renames per thread in ten minutes, so the server renames only when the name changes, keeps only the latest pending name, and waits for the window to reopen.                                                                                                                   |
| `notice`                      | `message`: plain text posted in the thread, such as why controls are unavailable.                                                                                                                                                                                                                                                                                                                                      |

`user_message` may include `typed_by`: `human` when the harness's own record
names a person as the author, another value when it names anything else. A
client leaves it out while it can't tell. Discord Blue ignores it; Launchplane
counts only a `human` line as the Director's.

`user_message` may include `input_origin: "launch_brief"`. The server suppresses
that exact input mirror only for an explicitly spawned session. Older clients
and unmarked inputs remain visible. Codex marks the initial native user item
only when its complete first-turn page proves launch provenance. Claude marks
the first hook input only when it matches the explicit CLI launch brief, with a new transcript
not yet created by Claude or a fully read transcript containing no prior user or assistant record.
Resumed launches and disabled session persistence do not supply launch provenance. Neither the thread's
age nor the session's background label alone hides an input. Full input remains
in the native terminal. The marker affects display only, never agent delivery.

Clients use `notice` for a new terminal-only action request. Routine waiting or
unconfirmed status edits the card without posting a second request. Errors keep
their own new message.

Older bridges ignore these unknown resolution, title and notice events.

Resolution events are additive: clients may send them when another subscriber
answers a shared request. No outcome or actor is inferred. Matching requires the
current session epoch and request identity; unknown IDs, stale epochs and duplicate
resolution events are no-ops. Request IDs must be unique within a session epoch;
a replacement prompt uses a new call/approval ID. The server processes inbound
frames serially so request registration precedes its following resolution event.
Prompt UI edits serialize with retirement, and retired input commands cannot
repaint newer prompts when delayed acknowledgements arrive. Capability names
continue to describe accepted outbound actions, not incoming event support.

Question objects carry `id`, `header`, `question`, `isOther`, `isSecret`,
`options` (objects with `label` and `description`), and optionally
`multiSelect`, only to servers that list the multi_select feature; a
multi-select answer lists every chosen label. Do not send secrets through
Discord; the existing form is not a secret-entry channel. The Discord form
uses the same Components V2 cards as session status. Each question has a named
picker or a write-answer form. Selecting an option updates the card; **Send
answer** sends all answers together. **Cancel** returns an empty answer set.
Option labels are returned in full even when Discord shortens their display.
Full questions and shortened menu labels/descriptions stay visible on the card;
prompts whose full text and selection feedback exceed Discord's message budget
stay in the native TUI with a notice that says so.
Other, when enabled, uses a separate form button and does not consume a picker
option. Unsupported question counts, duplicate/empty IDs or more than 25 options
stay in the native TUI rather than hiding controls. The renderer owns the question
limit in `MAX_INPUT_QUESTIONS`. A normal thread reply starts or steers a turn; it
does not answer a pending picker. Use the form for free text. Claude questions
continue to stay in the Claude terminal because its channel has no answer path.

## Server controls

A command has `type: "command"`, `command_id`, `session_id`, `session_epoch`,
`kind`, optional `text`, and `issued_by` (Discord user ID). Supported kinds:

| Kind                          | Client action                                                                                           |
| ----------------------------- | ------------------------------------------------------------------------------------------------------- |
| `reply`                       | Deliver `text` to the active session.                                                                   |
| `pause_current_turn`          | Interrupt the current turn.                                                                             |
| `new_session`                 | Start a fresh chat in the same working directory.                                                       |
| `end_session`                 | End a session the client started itself; reject one owned by a terminal.                               |
| `status_request`              | Publish current session status.                                                                         |
| `request_user_input_response` | Resolve `call_id` / `turn_id` using `response.answers`, mapping question IDs to `{"answers":["text"]}`. |

Discord binds each question view to its session epoch, call ID, turn ID, and
Discord message. Replaced views and already-submitted prompts cannot send another
answer or restore a retired prompt through a stale modal. Submit and Cancel
reserve the same prompt before delivery so concurrent clicks send at most once.

Cancellation of a question produces an empty answers object. The client decides
how cancellation resolves its pending tool request. Acknowledge only after local
acceptance; reject unsupported or stale requests with a reason. Keep execution
completion separate from command acceptance.

Approvals use a separate message: `type: "approval_decision"`, `approval_id`,
`session_id`, `session_epoch`, and `decision` (`approved` or `denied`). The
agent retains final approval authority and acknowledges or rejects the decision.
Discord checks session admin permission using the current config key
`agent_session.operator_role_name`, falling back to `discord.employee_role_name`.
When both are empty, nobody holds session admin permission: every decision is
refused, and the bridge logs a warning at startup.

## Launchplane provenance

For a client integrating Launchplane automation, map `AGENT_SESSION_ORIGIN` to
`origin.kind`, and `AGENT_SESSION_REQUEST_ID`,
`AGENT_SESSION_REPOSITORY`, `AGENT_SESSION_ISSUE_NUMBER`, and
`AGENT_SESSION_ISSUE_URL` to their corresponding fields. Launchplane emits
`AGENT_SESSION_ORIGIN=launchplane` and `AGENT_SESSION_SOURCE=agent-session`.
Request IDs are opaque and may retain historical prefixes.
The bundled Codex bridge and Claude channel do not populate `origin` from these
environment variables.

## Integration acceptance

Use real Codex and Claude Code sessions to verify hello acknowledgement, mirrored
output, and reconnect without duplicate threads or repeated command execution.
Exercise only each client's advertised controls: Codex supports reply, pause,
status, command/file-change/turn-scoped permission approvals, new sessions and user input; the Claude channel supports status,
tool approvals (`approval_kind` `tool` when the server lists `tool_content`) and user input, plus replies when the
channel is enabled. New-session is supported by Codex only. The Server
controls table describes the protocol surface, not a promise that every client
implements it. Unit/transport tests validate the server and local clients; live
integration acceptance is separate.


### Full-content approvals

Servers advertising the additive hello_ack feature approval_content accept
approval_request with approval_kind (file_change or permissions) and
content_text instead of command/command_text. content_text is a complete JSON
snapshot, shown inside one code fence with no truncation. It includes the
request's thread, turn and item identities plus all file changes or permission
scope. Permissions approval grants for this turn only. Requests that exceed
Discord's message limit, contain a code fence, or have unknown scope stay in
the native TUI without approve/deny reactions. Older servers are never sent
these prompts. The existing approval_decision, acknowledgement and resolution
messages bind to an opaque approval_id for that exact snapshot and session
epoch. A changed patch invalidates the old prompt.

Servers that also advertise tool_content accept approval_kind tool: a JSON
snapshot of one Claude Code tool call, `{"tool": name, "input": {...}}`, shown
the same way. Approving allows that call once with exactly that input.

The operator flow and Codex-specific behavior for `new_session` are maintained
in the [Codex bridge guide](../README.md#codex-bridge-runs-on-the-mac-next-to-codex).

## Session launcher

The Codex bridge also keeps one connection to `/agent-session/launcher`, with
the same bearer token, so `/session start` can start a session on the Mac. It
creates no thread itself: the new session connects through its own normal
client and gets its thread as usual. The first launcher connected keeps the
slot: a second one is closed with code 4001 after its hello and tries again
every 60 seconds, so it takes over once the first leaves.

After connecting, the Mac sends:

```json
{"type": "launcher_hello", "host_label": "Codex on Mac", "repositories": ["discord-blue"], "harnesses": ["codex", "claude"], "accounts": [{"name": "claude-info", "harness": "claude"}]}
```

`repositories` are the names of the direct children of `~/Developer` that
contain `.git`, read on every connection. `accounts` lists only the names and
harnesses of the `anthropic` and `openai` entries in the bridge's
`--supervisor-config`, never their homes; it is empty without one. The bot
offers repositories and accounts for autocomplete and sends only listed names,
plus an optional `account` and an optional `message` of at most 4000
characters:

```json
{"type": "launch", "launch_id": "<hex>", "repository": "discord-blue", "harness": "claude", "account": "claude-info", "message": "Fix the login bug"}
```

The Mac maps the name to a folder it found itself, never a path from the bot,
and answers:

```json
{"type": "launch_result", "launch_id": "<hex>", "ok": true, "message": "backgrounded · 4622a28e · discord-blue (idle — send a prompt to start)"}
```

`codex` starts a thread through the current app-server connection for the
account's home, or the default one (the same path as `new_session`), then
sends `message` as its first turn the way a Discord reply is sent. `claude`
runs `claude --bg --model opus --channels plugin:dui@discord-blue`, followed by
`--` and `message` when given, in the folder, with the account's
`CLAUDE_CONFIG_DIR` (none for the default `~/.claude`), and reports its first
output line. The bot waits 60 seconds for a result.

`/session end` in a Claude Code thread sends the session ID the bot already
holds:

```json
{"type": "end", "end_id": "<hex>", "session_id": "<claude session id>"}
```

The Mac runs `claude stop <first 8 characters>` under the default account and
then each named Claude account until one stops it, and answers
`{"type": "end_result", "end_id": "<hex>", "ok": false, "message": "..."}`. When
no account knows the session, it was started in a terminal and the message says
to end it there. Codex threads are ended with the `end_session` command instead.

## Event receipts

A client that lists `event_receipts` in `client_features` also sends
`event_stream` in `hello`: an ID it makes once when it starts and keeps across
reconnects and epochs. When the server lists `event_receipts` in `hello_ack`,
every event the client queues carries `event_seq`, counting up from 1 within that
stream. `hello`, heartbeats and command answers sent directly have none. Unless
both sides list the feature, nothing here applies. Discord Blue's own server does
not offer it.

```json
{"type": "event_ack", "session_id": "...", "session_epoch": "...", "event_seq": 41}
```

**What the client does.** It sends without waiting, and keeps each event until it
is confirmed. After a reconnect it sends the unconfirmed ones again, in order and
with their numbers. A prompt still waiting for an answer is a new event with a new
number, so the server shows it again. After `/clear` or `/resume` a repeated event
carries the new epoch and its old number. The client ignores a confirmation above
the last number it sent on the current connection.

**What the server does.** It handles events in the order they arrive, and stores
each one together with its number, as the last one for that session ID and stream.
It confirms only after that. `event_ack` means that everything received up to that
number is stored, so a server may confirm several at once, but always confirms the
last one, and `session_end` before it closes. A number it already has is ignored
and confirmed again. An event it has no use for is confirmed too. Numbers can be
missing, also at the start; the server never waits for one. The confirmation
carries the identity of the connection it is sent on.

**What can still be lost or doubled.** The queue is in memory and holds 256
events; beyond that the oldest is dropped, and what is unconfirmed when the client
exits is lost. On exit the Claude client waits up to two seconds for its numbered
`session_end` to be confirmed. The Codex client sends `session_end` directly,
without a number and without waiting. If a server stops offering receipts between
two connections, unconfirmed events are sent once more without numbers, so one can
show twice.

## External CM conversation capability

The authenticated `/agent-session/conversation` WebSocket shares the existing
listener and bearer check, but never creates a session thread. See
[CM configuration and operation](cm-conversation.md). A normal session hello on
`/agent-session/connect` cannot attach the configured conversation session.

Its first message is `hello` with the explicitly configured `session_id`, a
nonempty `session_epoch`, `conversation: "cell_mechanic"`, `mirror: false` and
`capabilities: ["conversation_input"]`. `hello_ack` advertises
`external_conversation` and the bound `guild_id`/`channel_id`. Clients must
refuse a server missing that feature. The separate URL prevents an older server
from silently treating this as an ordinary mirrored hello.

Server input is `command` with `kind: "conversation_input"`, `command_id`,
session identity and an `envelope` containing untrusted text plus verified
Discord provenance; `allowed: true` and empty `authority` describe conversation
admission, never approval authority. `command_ack` retires transport delivery,
not a confirmed answer or completed work. Clients reject all other command
kinds and approval decisions. Same-epoch reconnects replay pending delivery;
new epochs discard it. Client hooks/status/title/final answers are ignored.

Explicit output uses `conversation_reply` with the active identity, `reply_id`
and bounded nonempty `text`, with no selectable destination. Its
`conversation_reply_ack` includes the identity and reply ID, and an `error`
when Discord did not confirm full delivery. Retries reuse the ID and text.
`heartbeat` maintains the socket; `session_end` closes this binding.
