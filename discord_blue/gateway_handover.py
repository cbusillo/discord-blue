from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
import fcntl
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from typing import Any, TYPE_CHECKING, cast

import aiohttp
import discord
from discord.gateway import DiscordWebSocket
from discord.ui.view import BaseView

if TYPE_CHECKING:
    from discord_blue.plugs.discord_plug import BlueBot


_STATE_LOCKS: dict[Path, int] = {}
SHUTDOWN_TIMEOUT_SECONDS = 90.0
CHECKPOINT_MAX_AGE_SECONDS = 60.0
RESUME_TIMEOUT_SECONDS = 30.0
INTERACTION_REPLAY_BUDGET_SECONDS = 2.0
# Client.connect redials READY's regional resume_gateway_url on every reconnect and retry, and Launchplane's bot egress
# allows only discord.com and gateway.discord.gg. Re-read Client.connect and DiscordWebSocket.from_client before raising.
MAIN_GATEWAY_CHECKED_DISCORD_PY = "2.7.1"
EXPIRED_INTERACTION_NOTICE = "That control expired. Please try again."
logger = logging.getLogger(__name__)


def hold_state_lock() -> None:
    path = Path.home() / ".discord-blue-owner.lock"
    if path in _STATE_LOCKS:
        return
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
    except BaseException:
        os.close(descriptor)
        raise
    _STATE_LOCKS[path] = descriptor


@dataclass(frozen=True)
class GatewayContinuation:
    bot_id: int
    session_id: str
    sequence: int
    agents: dict[str, Any]
    conversation: dict[str, Any] | None = None
    saved_at: float = field(default_factory=time.time)

    @classmethod
    def read(cls, path: Path, bot_id: int) -> GatewayContinuation:
        value = json.loads(path.read_text())
        if (
            not 0 <= time.time() - value["saved_at"] <= CHECKPOINT_MAX_AGE_SECONDS
            or value["bot_id"] != bot_id
            or not isinstance(value["session_id"], str)
            or not value["session_id"]
            or type(value["sequence"]) is not int
            or value["sequence"] < 0
            or not isinstance(value.get("agents", {}), dict)
            or not isinstance(value.get("conversation"), (dict, type(None)))
        ):
            raise ValueError("Invalid gateway continuation")
        return cls(
            bot_id,
            value["session_id"],
            value["sequence"],
            value.get("agents", {}),
            value.get("conversation"),
            value["saved_at"],
        )

    def save(self, path: Path) -> None:
        # Releases before cbusillo/discord-blue#443 require "gateway"; keep it until none is a rollback target.
        legacy = {"gateway": str(DiscordWebSocket.DEFAULT_GATEWAY)}
        write_handover(path, {**self.__dict__, **legacy, "saved_at": time.time()})


def write_handover(path: Path, value: object) -> None:
    descriptor, name = tempfile.mkstemp(prefix=".gateway-handover-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w") as output:
            json.dump(value, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        parent = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def use_first_connection(bot: BlueBot, socket: DiscordWebSocket) -> Iterator[None]:
    descriptor = vars(DiscordWebSocket)["from_client"]
    original = DiscordWebSocket.from_client

    async def resume(_cls: type[DiscordWebSocket], client: discord.Client, **kwargs: object) -> DiscordWebSocket:
        if client is bot:
            DiscordWebSocket.from_client = descriptor  # type: ignore[method-assign]
            return socket
        factory = cast(Callable[..., Awaitable[DiscordWebSocket]], original)
        return await factory(client, **kwargs)

    adapter = classmethod(resume)
    DiscordWebSocket.from_client = adapter  # type: ignore[method-assign, assignment]
    try:
        yield
    finally:
        if vars(DiscordWebSocket)["from_client"] is adapter:
            DiscordWebSocket.from_client = descriptor  # type: ignore[method-assign]


@contextmanager
def dial_main_gateway() -> Iterator[None]:
    if discord.__version__ != MAIN_GATEWAY_CHECKED_DISCORD_PY:
        raise RuntimeError(f"discord.py {discord.__version__} is unchecked: re-read its reconnect path, then raise the pin")
    descriptor = vars(DiscordWebSocket)["from_client"]
    original = cast(Callable[..., Awaitable[DiscordWebSocket]], DiscordWebSocket.from_client)

    async def dial(_cls: type[DiscordWebSocket], client: discord.Client, **kwargs: object) -> DiscordWebSocket:
        return await original(client, **{**kwargs, "gateway": None})

    adapter = classmethod(dial)
    DiscordWebSocket.from_client = adapter  # type: ignore[method-assign, assignment]
    try:
        yield
    finally:
        if vars(DiscordWebSocket)["from_client"] is adapter:
            DiscordWebSocket.from_client = descriptor  # type: ignore[method-assign]


class GatewayHandover:
    def __init__(self, bot: BlueBot, close_client: Callable[[], Awaitable[None]]) -> None:
        self.bot = bot
        self.close_client = close_client
        self.path = Path.home() / ".discord-blue-handover.json"
        self.status = "initial"
        self.connect_task: asyncio.Task[None] | None = None
        self.gateway_task: asyncio.Task[None] | None = None
        self.shutdown: asyncio.Task[None] | None = None
        self.shutdown_deadline: float | None = None
        self.events: set[asyncio.Task[Any]] = set()
        self.replay: set[asyncio.Task[Any]] = set()
        self.startup: set[asyncio.Task[Any]] = set()
        self.startup_caller: asyncio.Task[Any] | None = None
        self.buffer: list[tuple[str, Callable[[Any], None], Any]] = []
        self.buffering = False
        self.parsing_replay = False
        self.started = False
        self.agents: dict[str, Any] = {}
        self.conversation: dict[str, Any] | None = None
        self._close_callers: set[asyncio.Task[Any]] = set()
        self._parsers: dict[str, Any] | None = None
        self._previous_factory: Any = None
        self.resumed_event = asyncio.Event()

    def evidence(self) -> dict[str, object]:
        caught_up = self.status == "replayed" and not self.replay
        return {
            "status": "caught_up" if caught_up else self.status,
            "pending_events": len(self.replay),
            "buffered_events": len(self.buffer),
        }

    def healthy(self) -> bool:
        return self.status in {"initial", "unreplayed"} or self.evidence()["status"] == "caught_up"

    def take_checkpoint(self, bot_id: int) -> GatewayContinuation | None:
        continuation = None
        try:
            continuation = GatewayContinuation.read(self.path, bot_id)
        except FileNotFoundError:
            self.status = "unreplayed"
            logger.info("No Gateway checkpoint; earlier work cannot be replayed")
        except (OSError, ValueError, KeyError, TypeError):
            self.status = "unreplayed"
            logger.warning("Gateway checkpoint unavailable or expired; earlier work cannot be replayed")
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            self.status = "unreplayed"
            logger.warning("Unable to take Gateway checkpoint; earlier work cannot be replayed", exc_info=True)
            return None
        return continuation

    async def start(self, token: str, *, reconnect: bool) -> None:
        with dial_main_gateway():
            await self.serve(token, reconnect=reconnect)

    async def serve(self, token: str, *, reconnect: bool) -> None:
        hold_state_lock()
        self.started = True
        await self.bot.login(token)
        user = self.bot.user
        assert user is not None
        continuation = self.take_checkpoint(user.id)
        loop = asyncio.get_running_loop()
        self._previous_factory = loop.get_task_factory()
        factory = self.task_factory
        loop.set_task_factory(factory)
        with self.interaction_errors():
            try:
                if continuation is not None:
                    self.status = "resuming"
                    self.agents = continuation.agents
                    self.conversation = continuation.conversation
                    try:
                        async with asyncio.timeout(RESUME_TIMEOUT_SECONDS):
                            await self.warm_cache()
                    except (discord.DiscordException, OSError, aiohttp.ClientError, TimeoutError):
                        logger.warning("Gateway cache unavailable; earlier work cannot be replayed", exc_info=True)
                        continuation = None
                        self.status = "failed"
                if continuation is not None:
                    connection = self.connect_resumed(continuation, reconnect=reconnect)
                else:
                    connection = self.bot.connect(reconnect=reconnect)
                connect_task = asyncio.create_task(connection)
                self.connect_task = connect_task
                await connect_task
            except asyncio.CancelledError:
                if self.shutdown is None:
                    raise
            finally:
                try:
                    await self.close()
                finally:
                    if loop.get_task_factory() is factory:
                        loop.set_task_factory(self._previous_factory)

    async def connect_resumed(self, continuation: GatewayContinuation, *, reconnect: bool) -> None:
        connecting: asyncio.Task[None] | None = None
        resumed: asyncio.Task[bool] | None = None
        try:
            async with asyncio.timeout(RESUME_TIMEOUT_SECONDS):
                self.buffer_parsers()
                socket = await DiscordWebSocket.from_client(
                    self.bot,
                    resume=True,
                    session=continuation.session_id,
                    sequence=continuation.sequence,
                )
                self.bot.ws = socket
                with use_first_connection(self.bot, socket):
                    connecting = asyncio.create_task(self.bot.connect(reconnect=reconnect))
                    self.gateway_task = connecting
                    resumed = asyncio.create_task(self.resumed_event.wait())
                    await asyncio.wait({connecting, resumed}, return_when=asyncio.FIRST_COMPLETED)
                    if not self.resumed_event.is_set() and connecting.done():
                        connecting.result()
        except (discord.DiscordException, OSError, aiohttp.ClientError, TimeoutError):
            logger.warning("Gateway resume unavailable; reconnecting with IDENTIFY, earlier work cannot be replayed", exc_info=True)
            if connecting is not None:
                connecting.cancel()
                await asyncio.gather(connecting, return_exceptions=True)
            if self.bot.ws is not None and self.bot.ws.open:
                await self.bot.ws.close()
            self.restore_parsers()
            self.buffer.clear()
            self.status = "failed"
            await self.bot.connect(reconnect=reconnect)
        else:
            await connecting
        finally:
            if resumed is not None:
                resumed.cancel()
                with suppress(asyncio.CancelledError):
                    await resumed
            if connecting is not None and not connecting.done():
                connecting.cancel()
                with suppress(asyncio.CancelledError):
                    await connecting

    def task_factory(
        self, loop: asyncio.AbstractEventLoop, coroutine: Coroutine[Any, Any, Any], **kwargs: object
    ) -> asyncio.Task[Any]:
        previous_factory = self._previous_factory
        task = (
            previous_factory(loop, coroutine, **kwargs)
            if previous_factory is not None
            else cast(Callable[..., asyncio.Task[Any]], asyncio.Task)(coroutine, loop=loop, **kwargs)
        )
        parent = asyncio.current_task(loop=loop)
        if parent is not None and parent in {self.connect_task, self.gateway_task, self.startup_caller}:
            if parent is self.connect_task and self.buffering:
                return task
            self.track(task, self.events)
            if self.parsing_replay:
                self.track(task, self.replay)
            elif parent is self.startup_caller:
                self.track(task, self.startup)
        return task

    @staticmethod
    def track(task: asyncio.Task[Any], *groups: set[asyncio.Task[Any]]) -> None:
        for group in groups:
            if task not in group:
                group.add(task)
                task.add_done_callback(group.discard)

    def buffer_parsers(self) -> None:
        parsers = dict(self.bot._connection.parsers)
        self._parsers = parsers
        self.buffering = True

        def hold(name: str, parser: Callable[[Any], None]) -> Callable[[Any], None]:
            def append(payload: dict[str, Any]) -> None:
                self.buffer.append((name, parser, payload))

            return append

        self.bot._connection.parsers.update(
            {name: parser if name in {"RESUMED", "READY"} else hold(name, parser) for name, parser in parsers.items()}
        )

    def restore_parsers(self) -> None:
        if self._parsers is not None:
            self.bot._connection.parsers.clear()
            self.bot._connection.parsers.update(self._parsers)
            self._parsers = None
        self.buffering = False

    def observe(self, event: dict[str, Any]) -> None:
        if not self.started:
            return
        if self.status == "resuming" and event.get("op") == DiscordWebSocket.INVALIDATE_SESSION and event.get("d") is False:
            self.status = "failed"
            self.restore_parsers()
            self.buffer.clear()
            self.resumed_event.set()
        if event.get("op") == 0 and event.get("t") == "READY":
            if self.status == "resuming":
                self.status = "failed"
                self.restore_parsers()
                self.buffer.clear()
            self.resumed_event.set()
        if event.get("op") == 0 and event.get("t") == "RESUMED":
            self.resumed_event.set()

    async def resumed(self) -> None:
        if not self.buffering:
            return
        self.buffering = False
        try:
            self.startup_caller = asyncio.current_task()
            self.bot._handle_ready()
            self.bot.dispatch("ready")
            if self.startup:
                await asyncio.gather(*tuple(self.startup))
            self.parsing_replay = True
            for name, parser, payload in self.buffer:
                if name == "INTERACTION_CREATE" and self.reject_interaction(payload):
                    continue
                parser(payload)
            self.buffer.clear()
        except Exception:
            self.status = "failed"
            logger.warning("Gateway resume failed with %s buffered events; catch-up is unconfirmed", len(self.buffer), exc_info=True)
            self.buffer.clear()
            raise
        finally:
            self.parsing_replay = False
            self.restore_parsers()
            self.startup_caller = None
            self.resumed_event.set()
        self.status = "replayed" if self.status != "failed" else "failed"
        self.bot.dispatch("handover_replayed")

    def reject_interaction(self, payload: dict[str, Any]) -> bool:
        kind = payload["type"]
        if kind == discord.InteractionType.autocomplete.value:
            return True
        channel_id = int(payload.get("channel", {}).get("id", payload.get("channel_id", 0)))
        created_at = discord.utils.snowflake_time(int(payload["id"])).timestamp()
        rejected = (
            kind == discord.InteractionType.modal_submit.value or time.time() - created_at >= INTERACTION_REPLAY_BUDGET_SECONDS
        )
        from discord_blue.doodads.agent_session_doodad import AgentSessionDoodad

        cog = self.bot.get_cog("AgentSessionDoodad")
        if kind == discord.InteractionType.component.value and isinstance(cog, AgentSessionDoodad):
            message_id = int(payload.get("message", {}).get("id", 0))
            rejected = rejected or any(
                cog.bridge.handover.has_prompt(channel_id, message_id, kind=prompt_kind) for prompt_kind in ("approvals", "inputs")
            )
        if rejected and int(payload.get("guild_id", 0)) == self.bot.config.discord.guild_id:
            self.track(asyncio.create_task(self.retry_interaction(channel_id)), self.events, self.replay)
        return rejected

    async def retry_interaction(self, channel_id: int) -> None:
        channel = self.bot.get_channel(channel_id)
        destination = channel if isinstance(channel, discord.abc.Messageable) else self.bot.get_partial_messageable(channel_id)
        try:
            await destination.send(EXPIRED_INTERACTION_NOTICE, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            self.status = "failed"
            logger.warning("Unable to post expired-control retry notice", exc_info=True)

    async def interaction_error(self, interaction: discord.Interaction, error: Exception) -> bool:
        if interaction.client is not self.bot or asyncio.current_task() not in self.replay:
            return False
        original = error.original if isinstance(error, discord.app_commands.CommandInvokeError) else error
        if isinstance(original, discord.NotFound) and original.code == 10062:
            if interaction.channel_id is not None:
                await self.retry_interaction(interaction.channel_id)
            return True
        if not isinstance(error, discord.app_commands.CheckFailure):
            self.status = "failed"
        return False

    @contextmanager
    def interaction_errors(self) -> Iterator[None]:
        view_error = BaseView.on_error

        async def on_view_error(
            view: BaseView, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]
        ) -> None:
            if not await self.interaction_error(interaction, error):
                await view_error(view, interaction, error, item)

        BaseView.on_error = on_view_error  # type: ignore[method-assign]
        try:
            yield
        finally:
            if BaseView.on_error is on_view_error:
                BaseView.on_error = view_error  # type: ignore[method-assign]

    async def warm_cache(self) -> None:
        user = self.bot.user
        assert user is not None
        async for summary in self.bot.fetch_guilds(limit=None):
            guild = await self.bot.fetch_guild(summary.id)
            self.bot._connection._add_guild(guild)
            guild._add_member(await guild.fetch_member(user.id))
            for channel in await guild.fetch_channels():
                guild._add_channel(channel)
            for thread in await guild.active_threads():
                guild._add_thread(thread)
        self.bot.destination_guild = await self.bot.blue_guild()
        self.bot.bot_channel = await self.bot.blue_bot_channel(self.bot.destination_guild)
        from discord_blue.doodads.agent_session_doodad import AgentSessionDoodad

        cog = self.bot.get_cog("AgentSessionDoodad")
        if isinstance(cog, AgentSessionDoodad):
            try:
                cog.bridge.handover.load(self.agents)
            except (ValueError, KeyError, TypeError, OverflowError, OSError):
                self.status = "failed"
            try:
                cog.bridge.conversations.restore(self.conversation)
            except (ValueError, KeyError, TypeError, OverflowError, OSError):
                self.status = "failed"
            await cog.start_bridge()
            for record in cog.bridge.store.records.values():
                if record.status == "closed":
                    continue
                if self.bot.get_channel(record.thread_id) is None:
                    try:
                        restored = await self.bot.fetch_channel(record.thread_id)
                    except discord.NotFound:
                        continue
                    if isinstance(restored, discord.Thread):
                        restored.guild._add_thread(restored)

    async def close(self) -> None:
        caller = asyncio.current_task()
        if caller in self.events:
            assert caller is not None
            self._close_callers.add(caller)
            if self.startup_caller is not None:
                self._close_callers.add(self.startup_caller)
        shutdown = self.shutdown
        if shutdown is None:
            if self.shutdown_deadline is None:
                self.shutdown_deadline = asyncio.get_running_loop().time() + SHUTDOWN_TIMEOUT_SECONDS
            shutdown = asyncio.create_task(self.finish())
            self.shutdown = shutdown
        await asyncio.shield(shutdown)

    async def finish(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = self.shutdown_deadline
        if deadline is None:
            deadline = loop.time() + SHUTDOWN_TIMEOUT_SECONDS
            self.shutdown_deadline = deadline
        connect_task = self.connect_task
        if connect_task is not None and not connect_task.done():
            connect_task.cancel()
            with suppress(asyncio.CancelledError):
                await connect_task
        complete = True
        while pending := {task for task in self.events if not task.done() and task not in self._close_callers}:
            _done, remaining = await asyncio.wait(pending, timeout=max(0, deadline - loop.time()))
            if remaining:
                complete = False
                break
        complete = complete and not self.buffer
        socket = self.bot.ws
        from discord_blue.doodads.agent_session_doodad import AgentSessionDoodad

        cog = self.bot.get_cog("AgentSessionDoodad")
        if isinstance(cog, AgentSessionDoodad):
            cog.bridge.handover.snapshot = None
        continuation = None
        user = self.bot.user
        if socket is not None and user is not None and socket.session_id and socket.sequence is not None:
            continuation = GatewayContinuation(user.id, socket.session_id, socket.sequence, {})
            if socket.open:
                closing = asyncio.create_task(socket.close())
                _done, remaining = await asyncio.wait({closing}, timeout=max(0, deadline - loop.time()))
                complete = complete and not remaining
        self.restore_parsers()
        await self.close_client()
        if isinstance(cog, AgentSessionDoodad):
            snapshot = cog.bridge.handover.snapshot
            complete = complete and snapshot is not None and cog.bridge.store.error is None
            if continuation is not None and snapshot is not None:
                continuation = replace(continuation, agents=snapshot["agents"], conversation=snapshot["conversation"])
        if complete and continuation is not None and loop.time() < deadline:
            continuation.save(self.path)
