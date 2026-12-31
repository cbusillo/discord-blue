"""Entry point Claude Code starts over stdio, once per session, from the dui plugin."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
import os
import sys
from contextlib import suppress
from pathlib import Path

from discord_blue.agent_client import bridge_http_session
from discord_blue.claude_channel.mcp import LINE_LIMIT, ChannelServer, Json, Output
from discord_blue.claude_channel.conversation import CMConversation, INSTRUCTIONS as CM_INSTRUCTIONS, REPLY_TOOL
from discord_blue.claude_channel.session import HOOK_TOOL, ClaudeSession, Identity, host_label
from discord_blue.bridge_version import bridge_version
from discord_blue.codex_bridge.config import DEFAULT_CONFIG_PATH, BridgeConfig, load_config

logger = logging.getLogger(__name__)

INSTRUCTIONS = (
    'Messages in <channel source="..." command_id="..."> tags come from the owner of this session. They typed them in '
    "their chat that mirrors this session, so treat each one exactly like a prompt typed in this terminal. "
    "Your answer reaches that chat when the turn ends; there is no reply tool, so answer normally. "
    "Never call dui_hook_event: it belongs to this plugin's hooks."
)


async def ignore_hook(_arguments: Json, _meta: Json) -> str:
    return ""


async def serve(config: BridgeConfig | None, identity: Identity | None, *, conversation: bool = False) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=LINE_LIMIT)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    transport, protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout)
    await run_channel(reader, asyncio.StreamWriter(transport, protocol, reader, loop), config, identity, conversation=conversation)


async def run_channel(
    reader: asyncio.StreamReader,
    output: Output,
    config: BridgeConfig | None,
    identity: Identity | None,
    *,
    conversation: bool = False,
) -> None:
    server = ChannelServer(
        reader, output, name="dui", version="0.1.0", instructions=CM_INSTRUCTIONS if conversation else INSTRUCTIONS
    )
    if config is None or identity is None:
        # The plugin's hooks still call their tool; answer them quietly rather than fail every hook.
        server.add_tool(HOOK_TOOL, ignore_hook)
        await server.serve()
        return
    session: ClaudeSession | CMConversation
    if conversation:
        session = CMConversation(config, identity, server.notify)
        server.add_tool(REPLY_TOOL, session.reply_tool)
    else:
        session = ClaudeSession(config, identity, server.notify)
    server.add_tool(HOOK_TOOL, session.on_hook_call)
    async with bridge_http_session() as http:
        mirror = asyncio.create_task(session.run(http), name="claude-channel-session")
        try:
            # Claude Code closes stdin when the session ends (/exit); session_end closes the thread now.
            await server.serve()
        finally:
            await session.end()
            mirror.cancel()
            await asyncio.gather(mirror, return_exceptions=True)


def mirror_config(path: Path) -> BridgeConfig | None:
    config = load_config(path)
    return dataclasses.replace(config, host_label=host_label()) if config.mirror else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Claude Code channel that mirrors this session into Discord Blue.")
    parser.add_argument("--version", action="version", version=bridge_version())
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("DISCORD_BLUE_CHANNEL_CONFIG", str(DEFAULT_CONFIG_PATH))),
        help="TOML config file (the Codex bridge's)",
    )
    parser.add_argument("--conversation", choices=["cell_mechanic"], default=os.environ.get("DISCORD_BLUE_CONVERSATION"))
    args = parser.parse_args()
    # stdout carries the MCP protocol; Claude Code keeps stderr in its MCP logs.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logger.info("Bridge source %s", bridge_version())
    config: BridgeConfig | None = None
    identity = Identity.from_environment()
    if identity is None:
        logger.warning("CLAUDE_CODE_SESSION_ID is not set; not mirroring this session")
    else:
        try:
            config = mirror_config(args.config)
        except (OSError, ValueError) as exc:
            # Keep answering MCP so Claude Code does not report a failed server; there is just no mirror.
            logger.error("claude channel config error, not mirroring this session: %s", exc)
    with suppress(KeyboardInterrupt):
        asyncio.run(serve(config, identity, conversation=args.conversation == "cell_mechanic"))


if __name__ == "__main__":
    main()
