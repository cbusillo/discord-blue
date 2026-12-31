"""The client side of one Discord Blue agent session, shared by the local bridges.

A client owns one session identity (``session_id`` plus a per-process
``session_epoch``), queues events in a bounded outbox, and keeps one WebSocket to
the agent-session server: hello and hello_ack, heartbeats, controls, and
reconnects with the same identity. A server that offers event receipts confirms
what it stored; until then an event stays queued and is sent again. Subclasses
supply the hello fields and execute controls; ``Rejected`` carries a reason that
is safe to show in Discord.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import OrderedDict, deque
from contextlib import suppress
from pathlib import Path
from typing import Any, ClassVar, Protocol
from urllib.parse import quote

import aiohttp

from discord_blue.question_resolutions import read_resolutions
from discord_blue.release_delivery import save_json

Json = dict[str, Any]
logger = logging.getLogger(__name__)

EVENT_RECEIPTS = "event_receipts"
PROMPT_EVENTS = {"approval_request", "request_user_input"}
STATUS_EVENTS = {"status_changed", "turn_complete", "error"}
OUTBOX_LIMIT = 256
COMMAND_MEMORY = 1024
# Exiting should not hang on an unreachable server; without session_end the thread closes after its grace period.
SESSION_END_TIMEOUT_SECONDS = 2
CONNECT_TIMEOUT_SECONDS = 20
CLOSED_MESSAGES = {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED}


def bridge_http_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(use_dns_cache=False),
        # sock_read bounds the WebSocket upgrade; aiohttp lifts it once the connection is open.
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=CONNECT_TIMEOUT_SECONDS, sock_read=CONNECT_TIMEOUT_SECONDS),
    )


class ConnectionConfig(Protocol):
    @property
    def server_url(self) -> str: ...
    @property
    def token(self) -> str: ...
    @property
    def host_label(self) -> str: ...
    @property
    def heartbeat_seconds(self) -> float: ...
    @property
    def reconnect_seconds(self) -> float: ...
    @property
    def hello_timeout_seconds(self) -> float: ...


DEFERRED = object()


class Rejected(Exception):
    """A control that was not executed, with a reason safe to show in Discord."""


class HelloRefused(Exception):
    """Discord Blue closed the connection instead of acknowledging the hello; carries its close code and reason."""

    def __init__(self, code: int | None, reason: str) -> None:
        super().__init__(f"code {code}: {reason or 'no reason given'}")
        self.reason = reason


class AgentSessionClient:
    capabilities: ClassVar[list[str]] = []
    # Errors a command may raise besides Rejected; `failure_reason` turns them into Discord text.
    command_errors: ClassVar[tuple[type[Exception], ...]] = ()

    def __init__(self, config: ConnectionConfig, session_id: str) -> None:
        self.config = config
        self.session_id = session_id
        self.epoch = uuid.uuid4().hex
        # Events not yet sent or, with event receipts, not yet confirmed, in the order of their event_seq.
        self.outbox: deque[Json] = deque()
        self.last_seq = 0
        # What event_seq counts within: it outlives an epoch, so a line sent again after /clear is still the same line.
        self.stream = uuid.uuid4().hex
        self.wakeup = asyncio.Event()
        self.stopped = asyncio.Event()
        self.websocket: aiohttp.ClientWebSocketResponse | None = None
        # Prompts still waiting on an answer, replayed once after every reconnect.
        self.prompts: dict[Any, Json] = {}
        self.commands: OrderedDict[str, Json] = OrderedDict()
        self.last_status: Json | None = None
        # Features the connected Discord Blue listed in hello_ack; None until one answers.
        self.server_features: frozenset[str] | None = None
        # Why there is no connection, in words for a person; None while there is one or the first is still being made.
        self.problem: str | None = None
        self.resolution_task: asyncio.Task[None] | None = None
        self.pending_resolution_sources: object = None
        self.replies: asyncio.Queue[Json] = asyncio.Queue()
        self.reply_task: asyncio.Task[None] | None = None

    # Events to Discord

    def event(self, kind: str, **fields: object) -> Json:
        return {"type": kind, "session_id": self.session_id, "session_epoch": self.epoch, **fields}

    def publish(self, kind: str, **fields: object) -> None:
        event = self.event(kind, **fields)
        if kind in STATUS_EVENTS:
            self.last_status = event
        self.enqueue(event)

    def enqueue(self, event: Json) -> None:
        if len(self.outbox) >= OUTBOX_LIMIT:
            logger.warning("Dropping the oldest queued event for session %s", self.session_id)
            self.outbox.popleft()
        self.outbox.append(self.numbered(event))
        self.wakeup.set()

    def numbered(self, event: Json) -> Json:
        self.last_seq += 1
        return {**event, "event_seq": self.last_seq}

    def mark_delivered(self, event_seq: int) -> None:
        """Forget every queued event up to this number."""
        while self.outbox and self.outbox[0]["event_seq"] <= event_seq:
            self.outbox.popleft()

    def hello(self, *, first: bool) -> Json:
        raise NotImplementedError

    def on_server_features(self) -> None:
        """Called after each hello_ack, before pending prompts are replayed, to drop what this server cannot show."""

    # Controls from Discord

    async def handle_control(self, message: Json) -> Json | None:
        if message.get("type") == "question_receipts":
            if self.is_current(message) and isinstance(receipts := message.get("receipts"), dict):
                try:
                    await asyncio.to_thread(save_json, self.question_receipts_path, receipts)
                except OSError:
                    logger.warning("Unable to write Question receipts for session %s", self.session_id, exc_info=True)
                if getattr(self.config, "question_reader", ()) and message.get("question_sources"):
                    self.pending_resolution_sources = message["question_sources"]
                    if self.resolution_task is None or self.resolution_task.done():
                        self.resolution_task = asyncio.create_task(self.refresh_questions())
            return None
        if message.get("type") == "approval_decision":
            return await self.approval_decision(message)
        if message.get("type") != "command":
            return None
        command_id = message.get("command_id")
        if not self.is_current(message):
            return self.event("command_reject", command_id=command_id, reason="Stale session; the command was not executed.")
        if not isinstance(command_id, str) or not command_id:
            return self.event("command_reject", command_id=command_id, reason="Invalid command ID.")
        if command_id in self.commands:
            return self.commands[command_id]
        self.commands[command_id] = self.event("command_reject", command_id=command_id, reason="Command already in progress.")
        native_started = False
        try:
            if message.get("kind") == "reply" and message.get("question_sources") and getattr(self.config, "question_reader", ()):
                try:
                    resolutions = await self.question_resolutions(message["question_sources"])
                except (OSError, ValueError, TimeoutError) as exc:
                    logger.warning("Question check unavailable (%s): %s", type(exc).__name__, exc)
                    response = self.event(
                        "command_reject",
                        command_id=command_id,
                        question_read_failed=True,
                        reason="The recorded answer could not be checked. Held answers send with your next thread message; "
                        "you can also type the question number and your answer there.",
                    )
                    self.remember(command_id, response)
                    return response
                if not self.is_current(message):
                    raise Rejected("The conversation changed while checking the recorded answer. Open its current card.")
                if resolutions:
                    response = self.event(
                        "command_reject",
                        command_id=command_id,
                        resolutions=resolutions,
                        reason=f"Already answered: {resolutions[0]['answer'][:1500]} {resolutions[0]['decision_url']}",
                    )
                    self.remember(command_id, response)
                    return response
            native_started = True
            if await self.run_command(message) is DEFERRED:
                return None  # The subclass answers later with finish_command.
            response = self.event("command_ack", command_id=command_id)
        except Rejected as exc:
            response = self.event("command_reject", command_id=command_id, reason=str(exc))
        except self.command_errors as exc:
            response = self.event("command_reject", command_id=command_id, reason=self.failure_reason(exc))
        except (Exception, asyncio.CancelledError) as exc:
            logger.warning("Command interrupted (%s); native delivery started=%s", type(exc).__name__, native_started)
            response = self.event(
                "command_reject",
                command_id=command_id,
                delivery_unconfirmed=native_started,
                question_read_failed=not native_started,
                reason=(
                    "Delivery could not be confirmed. Check the native TUI before sending again."
                    if native_started
                    else "The answer was not sent. Retry its card or type a reply in the thread."
                ),
            )
            if isinstance(exc, asyncio.CancelledError):
                self.remember(command_id, response)
                self.enqueue(response)
                raise
        self.remember(command_id, response)
        return response

    async def question_resolutions(self, sources: object, *, strict: bool = True) -> list[dict[str, str]]:
        reader = getattr(self.config, "question_reader", ())
        if not isinstance(reader, tuple) or not reader:
            raise ValueError("No catalog question reader is configured")
        return await read_resolutions(reader, sources, strict=strict)

    async def refresh_questions(self) -> None:
        while self.pending_resolution_sources:
            epoch = self.epoch
            sources, self.pending_resolution_sources = self.pending_resolution_sources, None
            try:
                resolutions = await self.question_resolutions(sources, strict=False)
            except (OSError, ValueError, TimeoutError) as error:
                logger.warning("Question refresh unavailable (%s)", type(error).__name__)
                continue
            if self.epoch != epoch:
                continue
            if resolutions:
                self.enqueue(self.event("question_states", resolutions=resolutions))

    def remember(self, command_id: str, response: Json) -> None:
        self.commands[command_id] = response
        while len(self.commands) > COMMAND_MEMORY:
            self.commands.popitem(last=False)

    def finish_command(self, command_id: str, response: Json) -> None:
        """Answer a command whose run_command returned DEFERRED."""
        self.remember(command_id, response)
        self.enqueue(response)

    def is_current(self, message: Json) -> bool:
        return message.get("session_id") == self.session_id and message.get("session_epoch") == self.epoch

    @property
    def question_receipts_path(self) -> Path:
        return Path.home() / ".local/share/discord-blue-bridges/question-receipts" / f"{quote(self.session_id, safe='')}.json"

    async def run_command(self, message: Json) -> object:
        """Execute a command; return DEFERRED to acknowledge or reject it later with finish_command."""
        raise NotImplementedError

    def failure_reason(self, exc: Exception) -> str:
        return str(exc)

    async def approval_decision(self, message: Json) -> Json:
        reason = "This client does not accept approval decisions."
        return self.event("approval_decision_reject", approval_id=str(message.get("approval_id") or ""), reason=reason)

    def status_snapshot(self) -> Json:
        return dict(self.last_status or self.event("status_changed", message="Connected"))

    # Connection

    async def send(self, websocket: aiohttp.ClientWebSocketResponse, message: Json) -> None:
        async with asyncio.timeout(15):
            await websocket.send_json(message)

    async def run(self, http: aiohttp.ClientSession) -> None:
        headers = {"Authorization": f"Bearer {self.config.token}"}
        first = True
        while not self.stopped.is_set():
            epoch = self.epoch
            try:
                async with http.ws_connect(
                    self.config.server_url, headers=headers, heartbeat=self.config.heartbeat_seconds, max_msg_size=1024 * 1024
                ) as websocket:
                    self.websocket = websocket
                    offered = ["hello_pending", "question_receipts", EVENT_RECEIPTS]
                    await self.send(websocket, {**self.hello(first=first), "client_features": offered, "event_stream": self.stream})
                    while True:
                        # A pending reply renews the inactivity deadline, rather than restarting the connection.
                        # A silent or older server still times out normally; queued events wait until hello_ack.
                        async with asyncio.timeout(self.config.hello_timeout_seconds):
                            reply = await websocket.receive()
                        if reply.type in CLOSED_MESSAGES:
                            raise HelloRefused(websocket.close_code, str(reply.extra or "")[:200])
                        ack = json.loads(reply.data) if reply.type is aiohttp.WSMsgType.TEXT else None
                        if isinstance(ack, dict) and ack.get("type") == "hello_pending" and self.is_current(ack):
                            logger.info("Agent session %s waiting for a thread", self.session_id)
                            continue
                        if not isinstance(ack, dict) or ack.get("type") != "hello_ack":
                            raise ValueError("Discord Blue did not acknowledge the session")
                        break
                    features = ack.get("features")
                    self.server_features = (
                        frozenset(f for f in features if isinstance(f, str)) if isinstance(features, list) else frozenset()
                    )
                    self.on_server_features()
                    self.problem = None
                    first = False
                    # Prompts retire on disconnect and on every status event, so replay queued history
                    # first and then each still-pending prompt once, as a new event: the server is to show it again.
                    queued = (event for event in self.outbox if event["type"] not in PROMPT_EVENTS)
                    self.outbox = deque([*queued, *map(self.numbered, self.prompts.values())])
                    self.wakeup.set()
                    await self.serve(websocket)
                    if self.epoch == epoch:  # Otherwise the client closed it itself, to go on in a new epoch.
                        self.problem = "the connection was lost."
            except aiohttp.WSServerHandshakeError as exc:
                logger.error("Discord Blue refused session %s (HTTP %s); check server_url and token", self.session_id, exc.status)
                is_the_key = exc.status in {401, 403}
                self.problem = "the server doesn't accept its key." if is_the_key else f"the server answers with HTTP {exc.status}."
            except HelloRefused as exc:
                logger.warning("Discord Blue closed session %s before acknowledging it (%s)", self.session_id, exc)
                if self.epoch == epoch:
                    self.problem = exc.reason or "the server refused this session."
            except (aiohttp.ClientError, TimeoutError, OSError, ValueError, TypeError) as exc:
                logger.warning("Discord Blue connection for session %s ended: %s", self.session_id, type(exc).__name__)
                self.problem = "the server doesn't answer."
            finally:
                self.websocket = None
            try:
                await asyncio.wait_for(self.stopped.wait(), self.config.reconnect_seconds)
            except TimeoutError:
                pass

    async def serve(self, websocket: aiohttp.ClientWebSocketResponse) -> None:
        receipts = EVENT_RECEIPTS in (self.server_features or ())
        sent = 0  # The last number sent on this connection.

        async def deliver() -> None:
            nonlocal sent
            while True:
                await self.wakeup.wait()
                self.wakeup.clear()
                # An event leaves the queue only once confirmed, or once sent to a server without receipts; a closed
                # socket or a failed send keeps it for the next connection.
                while not websocket.closed and (event := next((e for e in self.outbox if e["event_seq"] > sent), None)):
                    sent = event["event_seq"]
                    if receipts:
                        await self.send(websocket, event)
                    else:
                        await self.send(websocket, {key: value for key, value in event.items() if key != "event_seq"})
                        self.mark_delivered(sent)

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(self.config.heartbeat_seconds)
                await self.send(websocket, self.event("heartbeat"))

        if self.reply_task is None or self.reply_task.done():
            self.reply_task = asyncio.create_task(self.answer_replies())

        async def controls() -> None:
            async for frame in websocket:
                if frame.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    message = json.loads(frame.data)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if message.get("type") == "event_ack":
                    confirmed = message.get("event_seq")
                    if receipts and self.is_current(message) and type(confirmed) is int and confirmed <= sent:
                        self.mark_delivered(confirmed)
                elif message.get("type") == "command" and message.get("kind") == "reply":
                    self.replies.put_nowait(message)
                elif (response := await self.handle_control(message)) is not None:
                    await self.send(websocket, response)

        tasks = [asyncio.create_task(fn()) for fn in (deliver, heartbeat, controls)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def answer_replies(self) -> None:
        while True:
            message = await self.replies.get()
            if (response := await self.handle_control(message)) is not None:
                self.enqueue(response)

    async def stop(self) -> None:
        self.stopped.set()
        tasks = [task for task in (self.resolution_task, self.reply_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.websocket is not None:
            await self.websocket.close()

    async def end(self) -> None:
        """The session itself is over, not just this connection: Discord Blue closes its thread now, not after a grace period."""
        websocket = self.websocket
        if websocket is not None and not websocket.closed:
            with suppress(Exception):
                async with asyncio.timeout(SESSION_END_TIMEOUT_SECONDS):
                    await websocket.send_json(self.event("session_end"))
        await self.stop()
