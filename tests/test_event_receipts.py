"""The real Claude session client against a server that confirms what it stored, and one that predates that."""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
from aiohttp import web

from discord_blue.agent_client import EVENT_RECEIPTS, Json
from discord_blue.claude_channel.session import ClaudeSession, Identity
from discord_blue.codex_bridge.config import BridgeConfig
from tests.test_attach_scenarios import until

IDENTITY = Identity(session_id="session", cwd="/w", branch=None, pid=1)


class Server:
    """Stores each new line and confirms it, as Launchplane does. What it stored survives a restart."""

    def __init__(self, *, offers_receipts: bool = True) -> None:
        self.offers_receipts = offers_receipts
        self.received: list[Json] = []
        self.stored: list[Json] = []
        self.last: dict[tuple[str, str], int] = {}
        # Drop the connection once on the first event with this text, before or after storing it, and never confirm it.
        self.drop_on: str | None = None
        self.store_before_dropping = False
        # Cleared, the server holds its confirmations, or its answer to a new connection.
        self.confirming = asyncio.Event()
        self.confirming.set()
        self.accepting = asyncio.Event()
        self.accepting.set()
        self.port = 0
        self.runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/agent-session/connect", self.connect)
        runner = self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.port).start()
        self.port = runner.addresses[0][1]

    async def stop(self) -> None:
        assert self.runner is not None
        await self.runner.cleanup()

    async def connect(self, request: web.Request) -> web.WebSocketResponse:
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        hello = await websocket.receive_json()
        await self.accepting.wait()
        receipts = self.offers_receipts and EVENT_RECEIPTS in hello["client_features"]
        await websocket.send_json({"type": "hello_ack", "thread_id": 1, "features": [EVENT_RECEIPTS] if receipts else []})
        key = hello["session_id"], hello["event_stream"]
        async for frame in websocket:
            event = frame.json()
            if event["type"] == "heartbeat" or event["session_epoch"] != hello["session_epoch"]:
                continue
            self.received.append(event)
            if not receipts:
                continue
            dropping = self.drop_on is not None and self.drop_on in str(event)
            if (not dropping or self.store_before_dropping) and event["event_seq"] > self.last.get(key, 0):
                self.last[key] = event["event_seq"]
                self.stored.append(event)
            if dropping:
                self.drop_on = None
                transport = request.transport
                assert transport is not None
                transport.abort()
                break
            await self.confirming.wait()
            identity = {name: hello[name] for name in ("session_id", "session_epoch")}
            await websocket.send_json({"type": "event_ack", **identity, "event_seq": self.last[key]})
        return websocket

    def lines(self) -> list[str]:
        return [event["message"] for event in self.stored if event["type"] == "user_message"]


async def discard(_method: str, _params: Json) -> None:
    return None


@asynccontextmanager
async def connected(server: Server) -> AsyncIterator[ClaudeSession]:
    await server.start()
    config = BridgeConfig(
        f"ws://127.0.0.1:{server.port}/agent-session/connect", "token", Path("/unused"), "test", reconnect_seconds=0.05
    )
    async with aiohttp.ClientSession() as http:
        client = ClaudeSession(config, IDENTITY, discard)
        running = asyncio.create_task(client.run(http))
        try:
            yield client
        finally:
            await client.stop()
            await asyncio.wait_for(running, 5)
            await server.stop()


def say(client: ClaudeSession, *lines: str) -> None:
    for line in lines:
        client.publish("user_message", message=line)


class EventReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_line_whose_connection_drops_right_after_the_send_arrives_once(self) -> None:
        for stored in (False, True):  # Lost on the way, or stored with only its confirmation lost: then it is repeated.
            with self.subTest(stored=stored):
                server = Server()
                server.drop_on, server.store_before_dropping = "two", stored
                async with connected(server) as client:
                    say(client, "one", "two", "three")
                    self.assertTrue(await until(lambda: not client.outbox, 5), "a line was never confirmed")
                self.assertEqual(server.lines(), ["one", "two", "three"])
                self.assertEqual(sum("two" in str(event) for event in server.received), 2)

    async def test_lines_said_while_the_server_restarts_arrive_once_and_in_order(self) -> None:
        server = Server()
        async with connected(server) as client:
            server.confirming.clear()
            say(client, "before")
            self.assertTrue(await until(lambda: len(server.stored) == 1, 5))
            await server.stop()  # It stored the line and never got to confirm it.
            server.confirming.set()
            say(client, "during", "still during")
            await asyncio.sleep(0.2)
            await server.start()
            say(client, "after")
            self.assertTrue(await until(lambda: not client.outbox, 5))
        self.assertEqual(server.lines(), ["before", "during", "still during", "after"])

    async def test_a_line_repeated_after_clear_is_still_the_same_line(self) -> None:
        server = Server()
        server.drop_on, server.store_before_dropping = "one", True
        async with connected(server) as client:
            self.assertTrue(await until(lambda: client.server_features is not None, 5))
            server.accepting.clear()
            client.publish("status_changed", message="Turn started")
            say(client, "one")
            self.assertTrue(await until(lambda: server.drop_on is None, 5))
            await client.switch_conversation(None)
            self.assertEqual(client.status_snapshot()["session_epoch"], client.epoch)
            server.accepting.set()
            self.assertTrue(await until(lambda: not client.outbox, 5))
        self.assertEqual(server.lines(), ["one"])
        first, repeat = (event for event in server.received if event["type"] == "user_message")
        self.assertNotEqual(first["session_epoch"], repeat["session_epoch"])

    async def test_an_open_prompt_is_shown_again_after_a_reconnect(self) -> None:
        server = Server()
        async with connected(server) as client:
            client.on_server_features = lambda: None  # type: ignore[method-assign]  # The prompt has no terminal dialog here.
            client.prompts["key"] = client.event("approval_request", approval_id="approval")
            client.enqueue(client.prompts["key"])
            self.assertTrue(await until(lambda: not client.outbox, 5))
            server.drop_on = "drop"
            say(client, "drop")
            self.assertTrue(await until(lambda: len(server.stored) == 3 and not client.outbox, 5))
        self.assertEqual([event["type"] for event in server.stored], ["approval_request", "user_message", "approval_request"])

    async def test_exiting_waits_until_the_last_lines_are_confirmed(self) -> None:
        server = Server()
        async with connected(server) as client:
            self.assertTrue(await until(lambda: client.server_features is not None, 5))
            server.confirming.clear()
            say(client, "last words")
            ending = asyncio.create_task(client.end())
            await asyncio.sleep(0.2)
            self.assertFalse(ending.done(), "it left before its last lines were confirmed")
            server.confirming.set()
            await ending
            self.assertFalse(client.outbox)
        self.assertEqual([event["type"] for event in server.stored], ["user_message", "session_end"])

    async def test_a_server_without_receipts_sees_what_it_always_saw(self) -> None:
        server = Server(offers_receipts=False)
        async with connected(server) as client:
            say(client, "one", "two")
            self.assertTrue(await until(lambda: len(server.received) == 2, 5))
            self.assertTrue(await until(lambda: not client.outbox, 5), "it waits for a confirmation nobody sends")
        self.assertEqual(server.received, [client.event("user_message", message=line) for line in ("one", "two")])


if __name__ == "__main__":
    unittest.main()
