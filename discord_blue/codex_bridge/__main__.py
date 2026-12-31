from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import traceback
from asyncio import sleep
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from time import monotonic

from discord_blue.codex_bridge.bridge import CodexBridge
from discord_blue.codex_bridge.accounts import supervisor_homes
from discord_blue.bridge_version import bridge_version
from discord_blue.codex_bridge.config import DEFAULT_CONFIG_PATH, BridgeConfig, load_config, socket_for_home
from discord_blue.codex_bridge.daemon import start_daemon
from discord_blue.codex_bridge.launcher import LiveBridges, run_launcher
from discord_blue.release_delivery import STARTUP_RECEIPT, save_json

logger = logging.getLogger(__name__)
FAILURE_RESET_SECONDS = 60


def codex_home(value: str) -> Path:
    if not value.strip():
        raise argparse.ArgumentTypeError("CODEX_HOME must not be empty; omit --codex-home to use the configured/default socket")
    return Path(value)


async def run_bridge(config: BridgeConfig, live: LiveBridges | None = None) -> None:
    delay = config.reconnect_seconds
    while True:
        started = monotonic()
        try:
            bridge = CodexBridge(config)
            if live is not None:
                live.by_socket[config.socket_path] = bridge
            await bridge.run()
            return
        except Exception as exc:
            if monotonic() - started >= FAILURE_RESET_SECONDS:
                delay = config.reconnect_seconds
            # Keep a malformed response or client bug in one home from ending every other mirror.
            # Exception messages can contain provider data; log only the exception type.
            frames = "".join(
                f"\n  {frame.filename}:{frame.lineno} in {frame.name}" for frame in traceback.extract_tb(exc.__traceback__)
            )
            logger.error("Codex bridge failed (%s); retrying this connection in %s seconds%s", type(exc).__name__, delay, frames)
            await sleep(delay)
            delay = min(delay * 2, max(config.reconnect_seconds, FAILURE_RESET_SECONDS))


async def run_home(config: BridgeConfig, home: Path | None, codex_bin: str, live: LiveBridges | None) -> None:
    if home is not None:
        await start_daemon(home, codex_bin)
    await run_bridge(config, live)


async def run_bridges(
    config: BridgeConfig,
    homes: list[Path],
    codex_bin: str = "codex",
    *,
    include_configured_socket: bool = False,
    launcher: LiveBridges | None = None,
    supervisor_config: Path | None = None,
) -> None:
    if not config.mirror:
        # Client updates check that this job runs, so it stays and shows nothing.
        await asyncio.Event().wait()
    # A connection failure is retried by its own bridge, without detaching other homes.
    sockets = [socket_for_home(home.expanduser().resolve()) for home in homes]
    if not sockets or include_configured_socket:
        sockets.append(config.socket_path.expanduser().resolve() if include_configured_socket else config.socket_path)
    sockets = list(dict.fromkeys(sockets))
    launch_socket = config.socket_path.expanduser().resolve()
    launch_socket = launch_socket if launch_socket in sockets else sockets[0]
    async with asyncio.TaskGroup() as group:
        if launcher is not None:
            launcher.default_socket = launch_socket
            group.create_task(run_launcher(config, launcher, supervisor_config))
        for path in sockets:
            # Explicit custom sockets remain supported, but cannot identify a native daemon home.
            home = path.parent.parent if path == socket_for_home(path.parent.parent) else None
            group.create_task(run_home(replace(config, socket_path=path), home, codex_bin, launcher))


def startup_config(args: argparse.Namespace) -> tuple[BridgeConfig, list[Path]]:
    try:
        return load_config(args.config), supervisor_homes(args.supervisor_config) if args.supervisor_config else args.codex_home
    except (OSError, ValueError) as exc:
        print(f"codex bridge config error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def main() -> None:
    parser = argparse.ArgumentParser(description="Mirror live stock Codex threads into Discord Blue agent sessions.")
    parser.add_argument("--version", action="version", version=bridge_version())
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="TOML config file")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--codex-home",
        type=codex_home,
        action="append",
        default=[],
        help="Mirror this CODEX_HOME's daemon (repeat for multiple accounts); overrides socket_path",
    )
    selection.add_argument(
        "--supervisor-config", type=Path, help="Read all OpenAI CODEX_HOME mappings from the Supervisor account TOML"
    )
    parser.add_argument("--codex-bin", default="codex", help="Codex executable for native daemon start (absolute path for launchd)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logger.info("Bridge source %s", bridge_version())
    config, homes = startup_config(args)
    try:
        save_json(Path.home() / STARTUP_RECEIPT, {"pid": os.getpid(), "revision": bridge_version().split()[-1]})
    except OSError as exc:
        logger.warning("Bridge startup receipt unavailable (%s)", type(exc).__name__)
    with suppress(KeyboardInterrupt):
        asyncio.run(
            run_bridges(
                config,
                homes,
                args.codex_bin,
                include_configured_socket=args.supervisor_config is not None,
                launcher=LiveBridges(),
                supervisor_config=args.supervisor_config,
            )
        )


if __name__ == "__main__":
    main()
