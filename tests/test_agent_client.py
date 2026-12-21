"""The shared session client's outbox, against a stand-in agent-session server."""

from __future__ import annotations

import asyncio
import socket
import unittest
from dataclasses import asdict, dataclass
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from discord_blue.codex_bridge.session import ThreadSession
from discord_blue.codex_bridge.rpc import RpcError, TransportError
from discord_blue.claude_channel.session import ClaudeSession
from discord_blue.agent_client import OUTBOX_LIMIT, AgentSessionClient, Json, bridge_http_session
from tests.fakes_discord_blue import TOKEN, FakeDiscordBlue


@dataclass(frozen=True)
class Connection:
    server_url: str
    token: str = TOKEN
    host_label: str = "test"
    heartbeat_seconds: float = 30
    reconnect_seconds: float = 0.05
    hello_timeout_seconds: float = 5


class DroppingClient(AgentSessionClient):
    """A client whose connection breaks while it sends the first turn_complete."""

    def __init__(self, config: Connection) -> None:
        super().__init__(config, "session-1")
        self.dropped = False

    def hello(self, *, first: bool) -> Json:
        return self.event("hello")

    async def send(self, websocket: aiohttp.ClientWebSocketResponse, message: Json) -> None:
        if message["type"] == "turn_complete" and not self.dropped:
            self.dropped = True
            raise ConnectionResetError("connection reset while sending")
        await super().send(websocket, message)


class FloodingClient(AgentSessionClient):
    """A client that queues a full outbox while its first event is still being sent."""

    def __init__(self, config: Connection) -> None:
        super().__init__(config, "session-1")
        self.flooded = False

    def hello(self, *, first: bool) -> Json:
        return self.event("hello")

    async def send(self, websocket: aiohttp.ClientWebSocketResponse, message: Json) -> None:
        if message["type"] == "status_changed" and not self.flooded:
            self.flooded = True
            for number in range(OUTBOX_LIMIT):
                self.publish("assistant_message", text=str(number))
        await super().send(websocket, message)


async def served(discord: FakeDiscordBlue) -> TestServer:
    app = web.Application()
    app.router.add_get("/agent-session/connect", discord.connect)
    return TestServer(app, host="127.0.0.1")


class OutboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_replies_stay_ordered_during_a_slow_read_and_native_error_while_pause_works(self) -> None:
        discord = FakeDiscordBlue()
        reading, release = asyncio.Event(), asyncio.Event()

        async def read(_sources: object) -> list[dict[str, str]]:
            reading.set()
            await release.wait()
            return []

        sent = []

        async def native(message: Json) -> None:
            sent.append(message["command_id"])
            if message["command_id"] == "answer":
                raise LookupError("Native subscription failed after sending")

        async with await served(discord) as server, aiohttp.ClientSession() as http:
            config = SimpleNamespace(
                **asdict(Connection(f"ws://127.0.0.1:{server.port}/agent-session/connect")), question_reader=("fixture",)
            )
            client = DroppingClient(cast(Any, config))
            with (
                patch.object(client, "question_resolutions", side_effect=read),
                patch.object(client, "run_command", side_effect=native),
            ):
                running = asyncio.create_task(client.run(http))
                try:
                    await discord.next("hello")
                    await discord.sockets[-1].send_json(
                        {**client.event("command"), "kind": "reply", "command_id": "answer", "question_sources": [{"key": "card"}]}
                    )
                    await asyncio.wait_for(reading.wait(), 5)
                    await discord.sockets[-1].send_json({**client.event("command"), "kind": "reply", "command_id": "followup"})
                    pause = await discord.control({**client.event("command"), "kind": "pause_current_turn", "command_id": "pause"})
                    self.assertEqual(pause["command_id"], "pause")
                    self.assertEqual(sent, ["pause"])
                    await discord.sockets[-1].close()
                    await discord.next("hello")
                    release.set()
                    rejected = await discord.next("command_reject")
                    self.assertTrue(rejected["delivery_unconfirmed"])
                    self.assertEqual((await discord.next("command_ack"))["command_id"], "followup")
                    duplicate = await discord.control({**client.event("command"), "kind": "reply", "command_id": "answer"})
                    self.assertEqual(duplicate, rejected)
                    self.assertEqual(sent, ["pause", "answer", "followup"])
                finally:
                    release.set()
                    await client.stop()
                    await asyncio.wait_for(running, 5)

    async def test_transport_failures_are_uncertain_but_native_refusals_are_definite(self) -> None:
        for kind, error, uncertain in (
            (ThreadSession, TransportError(), True),
            (ThreadSession, RpcError(None), False),
            (ClaudeSession, OSError(), True),
        ):
            with self.subTest(client=kind.__name__, error=type(error).__name__):
                client = cast(AgentSessionClient, object.__new__(kind))
                AgentSessionClient.__init__(client, Connection("unused"), "session-1")
                command = {**client.event("command"), "command_id": "answer", "kind": "reply", "text": "yes"}
                with patch.object(client, "run_command", new_callable=AsyncMock, side_effect=error):
                    response = await client.handle_control(command)
                assert response is not None
                self.assertEqual(bool(response.get("delivery_unconfirmed")), uncertain)

    async def test_an_event_whose_send_fails_is_delivered_after_the_reconnect(self) -> None:
        discord = FakeDiscordBlue()
        async with await served(discord) as server, aiohttp.ClientSession() as http:
            client = DroppingClient(Connection(f"ws://127.0.0.1:{server.port}/agent-session/connect"))
            running = asyncio.create_task(client.run(http))
            try:
                await discord.next("hello")
                client.publish("turn_complete", assistant_message="The final answer")
                await discord.next("hello")  # The broken send ended the connection; the client reconnected.
                delivered = await discord.next("turn_complete")
            finally:
                await client.stop()
                await asyncio.wait_for(running, 5)

        self.assertTrue(client.dropped)
        self.assertEqual(delivered["assistant_message"], "The final answer")

    async def test_events_queued_during_a_send_that_overflows_the_outbox_are_all_delivered(self) -> None:
        discord = FakeDiscordBlue()
        async with await served(discord) as server, aiohttp.ClientSession() as http:
            client = FloodingClient(Connection(f"ws://127.0.0.1:{server.port}/agent-session/connect"))
            running = asyncio.create_task(client.run(http))
            try:
                await discord.next("hello")
                client.publish("status_changed", message="Working")
                await discord.next("status_changed")
                texts = [(await discord.next("assistant_message"))["text"] for _ in range(OUTBOX_LIMIT)]
            finally:
                await client.stop()
                await asyncio.wait_for(running, 5)

        self.assertEqual(texts, [str(number) for number in range(OUTBOX_LIMIT)])


class HelloTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconnecting_resolves_the_bot_hostname_again(self) -> None:
        discord = FakeDiscordBlue()
        hostname = "bot.example.test"
        loop = asyncio.get_running_loop()
        async with await served(discord) as server, bridge_http_session() as http:
            port = server.port
            addresses = await loop.getaddrinfo(server.host, port, type=socket.SOCK_STREAM)
            client = DroppingClient(Connection(f"ws://{hostname}:{port}/agent-session/connect"))
            with patch.object(loop, "getaddrinfo", return_value=addresses) as resolve:
                running = asyncio.create_task(client.run(http))
                try:
                    await discord.next("hello")
                    await discord.sockets[0].close()
                    await discord.next("hello")
                finally:
                    await client.stop()
                    await asyncio.wait_for(running, 5)

        self.assertEqual([lookup.args[:2] for lookup in resolve.await_args_list], [(hostname, port)] * 2)

    async def test_the_reason_discord_blue_refuses_a_session_is_logged(self) -> None:
        async def refuse(request: web.Request) -> web.WebSocketResponse:
            websocket = web.WebSocketResponse()
            await websocket.prepare(request)
            await websocket.receive_json()
            await websocket.close(message=b"unable to attach Discord thread")
            return websocket

        app = web.Application()
        app.router.add_get("/agent-session/connect", refuse)
        async with TestServer(app, host="127.0.0.1") as server, aiohttp.ClientSession() as http:
            client = DroppingClient(Connection(f"ws://127.0.0.1:{server.port}/agent-session/connect"))
            with self.assertLogs("discord_blue.agent_client", "WARNING") as logs:
                running = asyncio.create_task(client.run(http))
                try:
                    while not logs.output:
                        await asyncio.sleep(0.01)
                finally:
                    await client.stop()
                    await asyncio.wait_for(running, 5)

        self.assertIn("unable to attach Discord thread", logs.output[0])
