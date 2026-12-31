"""Real session clients and the real bridge when the line between them stops carrying anything, or only looks that way."""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
import unittest
from collections.abc import AsyncIterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import patch

from discord_blue import agent_client
from discord_blue.agent_client import AgentSessionClient, bridge_http_session
from discord_blue.claude_channel.session import ClaudeSession, Identity
from discord_blue.codex_bridge.bridge import CodexBridge
from discord_blue.codex_bridge.config import BridgeConfig
from discord_blue.doodads.agent_session import bridge as bridge_module
from tests.fake_discord import BOT_ID, FakeDiscord, FakeThreadState, Hold
from tests.test_attach_scenarios import HOST, TOKEN, Json, Scenario, hello_for, marker, scenario, until
from tests.test_codex_bridge import FakeRpc, thread

HEARTBEAT = 0.5


class Line:
    """A TCP relay to the bridge. Once silent, it keeps every connection open, takes new ones, and forwards nothing."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.silent = False
        self.dead: set[asyncio.Task[None]] = set()
        self.open: set[asyncio.Task[None]] = set()
        self.writers: list[asyncio.StreamWriter] = []

    def go_silent(self) -> None:
        self.silent = True
        self.dead |= self.open

    def restore(self) -> None:
        self.silent = False

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self.open.add(task)
        self.writers.append(writer)
        if self.silent:
            self.dead.add(task)
            await asyncio.Event().wait()
        up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self.port)
        self.writers.append(up_writer)

        async def forward(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
            while data := await source.read(65536):
                if task in self.dead:
                    break
                target.write(data)
            if task in self.dead:
                await asyncio.Event().wait()
            target.close()

        with contextlib.suppress(ConnectionError):
            await asyncio.gather(forward(reader, up_writer), forward(up_reader, writer))

    @contextlib.asynccontextmanager
    async def serving(self) -> AsyncIterator[str]:
        server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        try:
            yield f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/agent-session/connect"
        finally:
            server.close()
            for task in self.open:
                task.cancel()
            await asyncio.gather(*self.open, return_exceptions=True)
            for writer in self.writers:
                writer.close()


async def discard(_method: str, _params: Json) -> None:
    return None


@contextlib.asynccontextmanager
async def sessions(url: str) -> AsyncIterator[dict[str, AgentSessionClient]]:
    """One Claude and one Codex session, each run by its own real client."""
    config = BridgeConfig(url, TOKEN, Path("/unused"), HOST, heartbeat_seconds=HEARTBEAT, reconnect_seconds=0.05)
    with (
        tempfile.TemporaryDirectory() as home,
        patch.dict(os.environ, {"HOME": home}),  # The clients save question receipts there.
        patch.object(agent_client, "CONNECT_TIMEOUT_SECONDS", 0.5),
    ):
        async with bridge_http_session() as http:
            claude = ClaudeSession(config, Identity(session_id="claude", cwd="/w/claude", branch="main", pid=1), discard)
            task = asyncio.create_task(claude.run(http))
            codex = CodexBridge(replace(config, host_label="Codex on test"))
            codex.rpc, codex.http = FakeRpc(thread("codex")), http
            await codex.discover()
            try:
                yield {"claude": claude, "codex": codex.sessions["codex"]}
            finally:
                await claude.stop()
                await asyncio.wait_for(task, 5)
                await codex.detach_all()


def attached(running: Scenario) -> dict[str, tuple[int | None, str]]:
    """The thread and epoch of each session with an acknowledged, open connection."""
    return {
        session_id: (session.thread_id, session.session_epoch)
        for session_id, session in running.bridge.sessions.by_session.items()
        if session.acknowledged and not session.websocket.closed and session.grace_task is None
    }


def said(state: FakeThreadState, text: str) -> bool:
    return any(text in str(message) for message in state.messages)


class SilentConnectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # The bridge pings twice per client heartbeat, as in production.
        pings = patch.object(bridge_module, "HELLO_PENDING_INTERVAL_SECONDS", HEARTBEAT / 2)
        pings.start()
        self.addCleanup(pings.stop)

    async def test_quiet_sessions_return_to_their_threads_after_the_line_goes_silent(self) -> None:
        for given_up in (False, True):
            with self.subTest(bot_gave_the_sessions_up=given_up):
                await self.silence_the_line(given_up=given_up)

    async def silence_the_line(self, *, given_up: bool) -> None:
        fake = FakeDiscord(latency=0.002)
        fake.add_thread("claude", marker=marker(hello_for("claude")), members={BOT_ID})
        async with scenario(fake) as running:
            line = Line(int(running.url.split(":")[2].split("/")[0]))
            async with line.serving() as url, sessions(url) as clients:
                self.assertTrue(await until(lambda: len(attached(running)) == 2, 5))
                before = attached(running)
                connections = {name: client.websocket for name, client in clients.items()}
                await asyncio.sleep(HEARTBEAT * 4)
                self.assertEqual({name: client.websocket for name, client in clients.items()}, connections)

                old = {name: session.websocket for name, session in running.bridge.sessions.by_session.items()}
                line.go_silent()
                noticed = await until(lambda: all(client.websocket is not connections[name] for name, client in clients.items()), 10)
                self.assertTrue(noticed, "a client never noticed the silence")
                # A reconnect of each client is now stuck on the silent line.
                self.assertTrue(await until(lambda: len(line.dead) >= 4, 10))
                if given_up:
                    running.bridge.bot.config.agent_session.heartbeat_timeout_seconds = 0
                    await running.bridge.close_timed_out_sessions()
                    self.assertEqual(attached(running), {})
                line.restore()

                def returned() -> bool:
                    current = running.bridge.sessions.by_session
                    return len(attached(running)) == 2 and all(current[name].websocket is not old[name] for name in clients)

                self.assertTrue(await until(returned, 10), "a session never came back")
                self.assertEqual(attached(running), before)
                for name, client in clients.items():
                    client.publish("turn_complete", assistant_message=f"{name} after the silence")
                    state = next(state for state in fake.threads.values() if state.id == before[name][0])
                    self.assertTrue(await until(partial(said, state, f"{name} after the silence"), 5))
                self.assertEqual(running.archived, [])

    async def test_a_first_attach_slower_than_the_heartbeat_is_not_cut_off(self) -> None:
        fake = FakeDiscord()
        create = Hold("POST", "/channels/{channel}/threads")
        fake.holds.append(create)
        async with scenario(fake) as running, sessions(running.url) as clients:
            try:
                self.assertTrue(await until(lambda: len(running.bridge.sessions.by_session) == 2, 5))
                first = {name: client.websocket for name, client in clients.items()}
                await asyncio.sleep(HEARTBEAT * 4)
            finally:
                create.released.set()
            self.assertTrue(await until(lambda: len(attached(running)) == 2, 5))
            self.assertEqual({name: client.websocket for name, client in clients.items()}, first)

    async def test_prompts_sent_while_discord_holds_the_bot_up_are_all_posted(self) -> None:
        fake = FakeDiscord()
        state = fake.add_thread("claude", marker=marker(hello_for("claude")), members={BOT_ID})
        post = Hold("POST", "/channels/{channel}/messages")
        async with scenario(fake) as running, sessions(running.url) as clients:
            self.assertTrue(await until(lambda: len(attached(running)) == 2, 5))
            connection = clients["claude"].websocket
            fake.holds.append(post)
            try:
                clients["claude"].publish("user_message", message="first prompt")
                clients["claude"].publish("user_message", message="second prompt")
                await asyncio.sleep(HEARTBEAT * 4)
                self.assertFalse(said(state, "first prompt"))
            finally:
                post.released.set()
            self.assertTrue(await until(lambda: said(state, "second prompt"), 5), "a prompt already sent was lost")
            self.assertTrue(said(state, "first prompt"))
            self.assertIs(clients["claude"].websocket, connection)
