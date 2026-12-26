"""A fake Discord REST API that the real discord.py HTTP client talks to.

It holds a guild's parent channel, its threads (public or private, archived,
locked, deleted), their messages and members, and serves the routes the
agent-session bridge uses. Requests take a configurable latency and apply at the
end of it, whether or not the client is still waiting: a request cancelled on
the client side still lands, as it does on Discord. Faults are scripted per
route: rate limits (route or global, with `retry_after`) and 5xx responses,
optionally after the request already took effect. A hold keeps matching
requests waiting until the test releases them. Every state change is reported
to a gateway listener after a delay, like a gateway event.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

from aiohttp import web
from discord.utils import snowflake_time

Json = dict[str, Any]
BOT_ID = 999
GUILD_ID = 1
PARENT_ID = 2
EPOCH = datetime(2026, 9, 1, tzinfo=UTC)


@dataclass
class FakeMessage:
    id: int
    channel_id: int
    content: str
    author_id: int = BOT_ID
    # (emoji, user ID) for each reaction on the message.
    reactions: list[tuple[str, int]] = field(default_factory=list)
    components: list[Json] = field(default_factory=list)
    flags: int = 0
    webhook_id: int | None = None

    def payload(self) -> Json:
        stamp = snowflake_time(self.id).isoformat()
        author = {"id": str(self.author_id), "username": "bot", "discriminator": "0", "avatar": None}
        return {
            "id": str(self.id),
            "channel_id": str(self.channel_id),
            "author": author,
            "content": self.content,
            "components": self.components,
            "flags": self.flags,
            "timestamp": stamp,
            "edited_timestamp": None,
            "tts": False,
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
            "attachments": [],
            "embeds": [],
            "pinned": False,
            "type": 0,
            **({"webhook_id": str(self.webhook_id)} if self.webhook_id is not None else {}),
        }


@dataclass
class FakeThreadState:
    id: int
    name: str
    private: bool = True
    archived: bool = False
    locked: bool = False
    members: set[int] = field(default_factory=set)
    messages: list[FakeMessage] = field(default_factory=list)
    archived_at: int = 0

    def payload(self) -> Json:
        return {
            "id": str(self.id),
            "type": 12 if self.private else 11,
            "guild_id": str(GUILD_ID),
            "parent_id": str(PARENT_ID),
            "owner_id": str(BOT_ID),
            "name": self.name,
            "member_count": len(self.members),
            "message_count": len(self.messages),
            "thread_metadata": {
                "archived": self.archived,
                "locked": self.locked,
                "auto_archive_duration": 1440,
                "archive_timestamp": (EPOCH + timedelta(seconds=self.archived_at)).isoformat(),
            },
        }


@dataclass
class Fault:
    """Answer the next `times` matching requests with `status`; `applied` lets the request take effect first.

    `match` picks requests by route IDs, `body` by their JSON body (only renames, say).
    """

    method: str
    route: str
    times: int = 1
    status: int = 502
    retry_after: float = 0.0
    is_global: bool = False
    applied: bool = False
    match: Callable[[dict[str, str]], bool] = lambda _ids: True
    body: Callable[[Json], bool] = lambda _body: True


@dataclass
class Hold:
    """Keep matching requests waiting, without taking effect, until `released` is set; `landed` is set once one has."""

    method: str
    route: str
    match: Callable[[dict[str, str]], bool] = lambda _ids: True
    released: asyncio.Event = field(default_factory=asyncio.Event)
    landed: asyncio.Event = field(default_factory=asyncio.Event)


# Adding a reaction. Discord rate-limits these per channel, so a bot's reactions show one at a time.
ADD_REACTION = ("PUT", "/channels/{channel}/messages/{message}/reactions/{emoji}/{user}")


def respond(payload: object, status: int) -> web.Response:
    # discord.py parses a body as JSON only when Content-Type is exactly application/json, with no charset.
    return web.Response(body=json.dumps(payload).encode(), status=status, headers={"Content-Type": "application/json"})


class FakeDiscord:
    def __init__(self, *, latency: float = 0.0, gateway_delay: float = 0.02, rate_limit_reset_after: float = 1.0) -> None:
        self.latency = latency
        self.rate_limit_reset_after = rate_limit_reset_after
        self.route_latency: dict[tuple[str, str], float] = {}
        # Extra latency for requests whose JSON body matches, e.g. only archive edits: (method, route, match, seconds).
        self.body_latency: list[tuple[str, str, Callable[[Json], bool], float]] = []
        self.gateway_delay = gateway_delay
        self.threads: dict[int, FakeThreadState] = {}
        self.deleted: set[int] = set()
        self.parent_messages: list[FakeMessage] = []
        self.faults: list[Fault] = []
        self.holds: list[Hold] = []
        self.requests: list[tuple[str, str]] = []
        # Each interaction's response (the JSON body of its callback), by interaction ID.
        self.interaction_responses: dict[int, Json] = {}
        self.followups_by_token: dict[str, list[Json]] = {}
        self.listeners: list[Callable[[FakeThreadState, bool], None]] = []
        self.ids = itertools.count(10_000)
        self.clock = itertools.count(1)

    # Scenario setup

    def add_thread(
        self,
        name: str,
        *,
        marker: str | None = None,
        private: bool = True,
        archived: bool = False,
        locked: bool = False,
        members: set[int] | None = None,
    ) -> FakeThreadState:
        thread = FakeThreadState(
            id=next(self.ids), name=name, private=private, archived=archived, locked=locked, members=set(members or ())
        )
        if thread.archived:
            thread.archived_at = next(self.clock)
        if marker is not None:
            thread.messages.append(FakeMessage(next(self.ids), thread.id, marker))
        self.threads[thread.id] = thread
        return thread

    def delete_thread(self, thread_id: int) -> None:
        self.deleted.add(thread_id)
        self.threads.pop(thread_id, None)

    # Server

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("*", "/api/v10/{path:.*}", self.handle)
        return app

    ROUTES: tuple[tuple[str, str], ...] = (
        ("GET", "/users/@me"),
        ("POST", "/interactions/{interaction}/{token}/callback"),
        ("POST", "/webhooks/{application}/{token}"),
        ("GET", "/guilds/{guild}/threads/active"),
        ("GET", "/channels/{channel}/threads/archived/public"),
        ("GET", "/channels/{channel}/threads/archived/private"),
        ("GET", "/channels/{channel}/users/@me/threads/archived/private"),
        ("POST", "/channels/{channel}/threads"),
        ("PUT", "/channels/{channel}/messages/{message}/reactions/{emoji}/{user}"),
        ("DELETE", "/channels/{channel}/messages/{message}/reactions/{emoji}/{user}"),
        ("DELETE", "/channels/{channel}/messages/{message}/reactions"),
        ("GET", "/channels/{channel}/messages/{message}"),
        ("PATCH", "/channels/{channel}/messages/{message}"),
        ("DELETE", "/channels/{channel}/messages/{message}"),
        ("GET", "/channels/{channel}/messages"),
        ("POST", "/channels/{channel}/messages"),
        ("POST", "/channels/{channel}/messages/bulk-delete"),
        ("POST", "/channels/{channel}/typing"),
        ("GET", "/channels/{channel}/thread-members"),
        ("PUT", "/channels/{channel}/thread-members/{member}"),
        ("DELETE", "/channels/{channel}/thread-members/{member}"),
        ("GET", "/channels/{channel}"),
        ("PATCH", "/channels/{channel}"),
    )

    def resolve(self, method: str, path: str) -> tuple[str, dict[str, str]]:
        for route_method, template in self.ROUTES:
            if route_method != method:
                continue
            pattern = "^" + re.sub(r"\{(\w+)}", r"(?P<\1>[^/]+)", template) + "$"
            if matched := re.match(pattern, path):
                return template, matched.groupdict()
        raise web.HTTPNotFound(text=f"unsupported route {method} /{path}")

    async def handle(self, request: web.Request) -> web.Response:
        path = "/" + request.match_info["path"]
        template, ids = self.resolve(request.method, path)
        self.requests.append((request.method, template))
        body: Json = await request.json() if request.can_read_body else {}
        # Shielded: a request whose client stops waiting still takes effect, as on Discord.
        work = asyncio.create_task(self.process(request.method, template, ids, dict(request.query), body))
        return await asyncio.shield(work)

    async def process(self, method: str, template: str, ids: dict[str, str], query: dict[str, str], body: Json) -> web.Response:
        delay = self.route_latency.get((method, template), self.latency)
        delay += sum(extra for m, r, match, extra in self.body_latency if m == method and r == template and match(body))
        await asyncio.sleep(delay)
        held = [h for h in self.holds if h.method == method and h.route == template and h.match(ids)]
        for hold in held:
            await hold.released.wait()
        response = self.answer(method, template, ids, query, body)
        for hold in held:
            hold.landed.set()
        return response

    def answer(self, method: str, template: str, ids: dict[str, str], query: dict[str, str], body: Json) -> web.Response:
        fault = next((f for f in self.faults if f.method == method and f.route == template and f.match(ids) and f.body(body)), None)
        if fault is not None:
            fault.times -= 1
            if fault.times <= 0:
                self.faults.remove(fault)
            if fault.applied:
                self.apply(method, template, ids, query, body)
            if fault.status == 429:
                limit = {"message": "You are being rate limited.", "retry_after": fault.retry_after, "global": fault.is_global}
                # Without a Via header discord.py takes a 429 for a Cloudflare ban and gives up.
                response = respond(limit, 429)
                response.headers["Via"] = "1.1 google"
                return response
            return respond({"message": "fault", "code": 0}, fault.status)
        status, payload = self.apply(method, template, ids, query, body)
        response = web.Response(status=204) if status == 204 else respond(payload, status)
        # Discord's bucket headers; without them discord.py assumes one request at a time per bucket.
        response.headers.update(
            {
                "X-RateLimit-Limit": "50",
                "X-RateLimit-Remaining": "49",
                "X-RateLimit-Reset-After": str(self.rate_limit_reset_after),
                "X-RateLimit-Bucket": f"{method}:{template}",
            }
        )
        return response

    def apply(self, method: str, template: str, ids: dict[str, str], query: dict[str, str], body: Json) -> tuple[int, Any]:
        channel_id = int(ids["channel"]) if "channel" in ids else None
        thread = self.threads.get(channel_id) if channel_id is not None else None
        if template == "/channels/{channel}/typing":
            return 204, None
        if channel_id is not None and channel_id != PARENT_ID and thread is None:
            return 404, {"message": "Unknown Channel", "code": 10003}
        if template == "/interactions/{interaction}/{token}/callback":
            self.interaction_responses[int(ids["interaction"])] = body
            interaction = {
                "id": ids["interaction"],
                "type": 2,
                "response_message_ephemeral": bool(body["data"].get("flags", 0) & 64),
            }
            return 200, {"interaction": interaction}
        if template == "/webhooks/{application}/{token}":
            self.followups_by_token.setdefault(ids["token"], []).append(body)
            return 200, FakeMessage(next(self.ids), PARENT_ID, str(body.get("content") or "")).payload()
        if template == "/users/@me":
            return 200, {"id": str(BOT_ID), "username": "bot", "discriminator": "0", "avatar": None, "bot": True}
        if template == "/guilds/{guild}/threads/active":
            active = [t.payload() for t in self.threads.values() if not t.archived]
            return 200, {"threads": active, "members": []}
        if template.startswith("/channels/{channel}") and "archived" in template:
            return 200, self.archived_page(template, query)
        if template == "/channels/{channel}/threads":
            created = self.add_thread(str(body.get("name") or "thread"), private=body.get("type", 12) == 12)
            created.members.add(BOT_ID)
            self.notify(created)
            return 201, created.payload()
        messages = self.parent_messages if thread is None else thread.messages
        if template == "/channels/{channel}/messages/bulk-delete":
            chosen = {int(message) for message in body["messages"]}
            messages[:] = [message for message in messages if message.id not in chosen]
            return 204, None
        if template == "/channels/{channel}/messages" and method == "POST":
            if body.get("flags", 0) & (1 << 15) and body.get("content"):
                return 400, {"message": "Content is unavailable on Components V2 messages", "code": 50035}
            message = FakeMessage(next(self.ids), channel_id or PARENT_ID, str(body.get("content") or ""))
            message.components = body.get("components", [])
            message.flags = body.get("flags", 0)
            messages.append(message)
            if thread is not None and thread.archived and not thread.locked:
                thread.archived = False  # Posting reopens an archived, unlocked thread.
                self.notify(thread)
            return 200, message.payload()
        if template == "/channels/{channel}/messages":
            return 200, self.history(messages, query)
        if template.startswith("/channels/{channel}/messages/{message}/reactions"):
            reacted = next((m for m in messages if m.id == int(ids["message"])), None)
            if reacted is None:
                return 404, {"message": "Unknown Message", "code": 10008}
            if "emoji" not in ids:
                reacted.reactions.clear()
                return 204, None
            reaction = (unquote(ids["emoji"]), BOT_ID if ids["user"] == "@me" else int(ids["user"]))
            if method == "PUT" and reaction not in reacted.reactions:
                reacted.reactions.append(reaction)
            elif method == "DELETE" and reaction in reacted.reactions:
                reacted.reactions.remove(reaction)
            return 204, None
        if template == "/channels/{channel}/messages/{message}":
            found = next((m for m in messages if m.id == int(ids["message"])), None)
            if found is None:
                return 404, {"message": "Unknown Message", "code": 10008}
            if method == "DELETE":
                messages.remove(found)
                return 204, None
            if method == "PATCH" and found.flags & (1 << 15) and body.get("content"):
                return 400, {"message": "Content is unavailable on Components V2 messages", "code": 50035}
            if method == "PATCH" and "content" in body:
                found.content = str(body["content"] or "")
            if method == "PATCH" and "components" in body:
                found.components = body["components"]
            if method == "PATCH" and "flags" in body:
                found.flags = body["flags"]
            return 200, found.payload()
        if thread is None:
            return 200, {"id": str(PARENT_ID), "type": 0, "guild_id": str(GUILD_ID), "name": "agent-sessions"}
        if template == "/channels/{channel}/thread-members/{member}":
            member = BOT_ID if ids["member"] == "@me" else int(ids["member"])
            if method == "PUT" and thread.archived:
                return 400, {"message": "Thread is archived", "code": 50083}
            (thread.members.add if method == "PUT" else thread.members.discard)(member)
            return 204, None
        if template == "/channels/{channel}/thread-members":
            return 200, [
                {"id": str(thread.id), "user_id": str(m), "join_timestamp": EPOCH.isoformat(), "flags": 0} for m in thread.members
            ]
        if method == "PATCH":
            if "name" in body:
                thread.name = str(body["name"])
            if "locked" in body:
                thread.locked = bool(body["locked"])
            if "archived" in body:
                if body["archived"] and not thread.archived:
                    thread.archived_at = next(self.clock)
                thread.archived = bool(body["archived"])
            self.notify(thread)
        return 200, thread.payload()

    def archived_page(self, template: str, query: dict[str, str]) -> Json:
        private = template.endswith("/private")
        joined = "/users/@me/" in template
        limit = int(query.get("limit", 50))
        candidates = [
            t for t in self.threads.values() if t.archived and t.private == private and (not joined or BOT_ID in t.members)
        ]
        candidates.sort(key=lambda t: t.archived_at, reverse=True)
        if before := query.get("before"):
            cutoff = datetime.fromisoformat(before)
            candidates = [t for t in candidates if EPOCH + timedelta(seconds=t.archived_at) < cutoff]
        page = candidates[:limit]
        return {"threads": [t.payload() for t in page], "members": [], "has_more": len(candidates) > limit}

    @staticmethod
    def history(messages: list[FakeMessage], query: dict[str, str]) -> list[Json]:
        limit = int(query.get("limit", 50))
        if "after" in query:
            chosen = [m for m in messages if m.id > int(query["after"])][:limit]
            return [m.payload() for m in reversed(chosen)]  # Discord answers newest first.
        newest_first = list(reversed(messages))
        if "before" in query:
            newest_first = [m for m in newest_first if m.id < int(query["before"])]
        return [m.payload() for m in newest_first[:limit]]

    def notify(self, thread: FakeThreadState) -> None:
        """Deliver a THREAD_UPDATE-like event to gateway listeners after the gateway delay."""
        snapshot = FakeThreadState(**{**thread.__dict__, "members": set(thread.members), "messages": list(thread.messages)})
        loop = asyncio.get_running_loop()
        for listener in self.listeners:
            loop.call_later(self.gateway_delay, listener, snapshot, snapshot.id in self.deleted)
