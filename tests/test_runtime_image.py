"""Opt-in artifact qualification: DISCORD_BLUE_TEST_IMAGE selects a disposable built image."""

import hashlib
import os
import subprocess
import time
import unittest
import uuid
from pathlib import Path

from discord_blue.release_delivery import HOOK_PATH

STATE_DIRECTORY = "/var/lib/discord-blue"


@unittest.skipUnless(os.environ.get("DISCORD_BLUE_TEST_IMAGE"), "requires an explicit disposable container image")
class RuntimeImageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.runtime = {
            "DISCORD_BLUE_GUILD_ID": "123",
            "DISCORD_BLUE_BOT_CHANNEL_ID": "456",
            "DISCORD_BLUE_SPAWNED_CHANNEL_ID": "654",
            "DISCORD_BLUE_AUTO_JOIN_USER_IDS": "[789]",
            "DISCORD_BLUE_STATE_DIR": STATE_DIRECTORY,
            "DISCORD_TOKEN": "fictional-bot-value",
            "AGENT_SESSION_TOKEN": "fictional-bridge-value",
        }

    def run_image(
        self, *command: str, options: tuple[str, ...] = (), overrides: dict[str, str] | None = None, stdin: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        runtime = self.runtime | (overrides or {})
        return subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--volume",
                STATE_DIRECTORY,
                *options,
                *(argument for key in runtime for argument in ("--env", key)),
                os.environ["DISCORD_BLUE_TEST_IMAGE"],
                "/app/.venv/bin/python",
                *command,
            ],
            env=os.environ | runtime,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_entrypoint_delivers_inputs_without_persisting_credentials(self) -> None:
        cases: tuple[dict[str, str], ...] = (
            {},
            {"DISCORD_BLUE_GUILD_ID": "fictional-do-not-persist"},
            {"DISCORD_BLUE_STATE_DIR": "/fictional-wrong-state"},
        )
        for overrides in cases:
            with self.subTest(invalid_keys=list(overrides)):
                result = self.run_image("-c", ENTRYPOINT_PROBE, overrides=overrides)
                if overrides:
                    self.assertNotEqual(result.returncode, 0, "Invalid runtime input must refuse")
                else:
                    self.assertEqual(result.returncode, 0, "Valid runtime input must start")
                for value in ("fictional-bot-value", "fictional-bridge-value", "fictional-do-not-persist"):
                    self.assertNotIn(value, result.stdout + result.stderr)
                if "DISCORD_BLUE_STATE_DIR" in overrides:
                    self.assertNotIn("probe-started", result.stdout)
                else:
                    self.assertIn("probe-started", result.stdout)
                if "DISCORD_BLUE_GUILD_ID" in overrides:
                    self.assertIn("runtime-config-refused", result.stdout)
                if not overrides:
                    self.assertIn("runtime-inputs-qualified", result.stdout)

    def test_container_signal_reaches_python(self) -> None:
        container = f"db-runtime-test-{uuid.uuid4().hex}"
        started = subprocess.run(
            [
                "docker",
                "run",
                "--detach",
                "--name",
                container,
                "--network",
                "none",
                "--volume",
                STATE_DIRECTORY,
                os.environ["DISCORD_BLUE_TEST_IMAGE"],
                "/app/.venv/bin/python",
                "-c",
                SHUTDOWN_PROBE,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.addCleanup(lambda: self.docker("rm", "--force", "--volumes", container))
        self.assertEqual(started.returncode, 0, started.stderr)
        deadline = time.monotonic() + 15
        while "probe-ready" not in self.docker("logs", container) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIn("probe-ready", self.docker("logs", container))
        self.docker("stop", container)
        self.assertIn("probe-finished", self.docker("logs", container))
        self.assertEqual(self.docker("inspect", "--format", "{{.State.ExitCode}}", container).strip(), "0")

    def test_delivery_reports_the_commit_recorded_in_the_image(self) -> None:
        hooks = Path(__file__).resolve().parents[1] / HOOK_PATH
        hooks_sha256 = hashlib.sha256(hooks.read_bytes()).hexdigest()
        revision = os.environ.get("DISCORD_BLUE_IMAGE_TEST_REVISION", "")
        result = self.run_image("-", revision, hooks_sha256, options=("--interactive",), stdin=DELIVERY_PROBE)
        self.assertEqual(result.returncode, 0, result.stderr)

    @staticmethod
    def docker(*arguments: str) -> str:
        return subprocess.run(["docker", *arguments], capture_output=True, text=True, check=True, timeout=30).stdout


DELIVERY_PROBE = """
import asyncio
import os
import sys
from pathlib import Path

from aiohttp import ClientSession

from discord_blue.config import get_config
from discord_blue.doodads.agent_session.bridge import AgentSessionBridge
from discord_blue.plugs.discord_plug import BlueBot

async def check():
    assert os.getuid() != 0
    assert Path.home() == Path(os.environ["DISCORD_BLUE_STATE_DIR"])
    config = get_config()
    bridge = AgentSessionBridge(BlueBot(config))
    await bridge.start()
    try:
        revision, hooks_sha256 = sys.argv[1:]
        url = f"http://127.0.0.1:{config.agent_session.listen_port}/agent-session/delivery"
        async with ClientSession() as client:
            async with client.get(url) as response:
                assert response.status == 401
            headers = {"Authorization": "Bearer " + os.environ["AGENT_SESSION_TOKEN"]}
            async with client.get(url, headers=headers) as response:
                payload = await response.json()
                if revision:
                    assert response.status == 200, payload
                    assert payload["target"] == {"revision": revision, "hooks_sha256": hooks_sha256}, payload
                else:
                    assert response.status == 503 and "target" not in payload, payload
    finally:
        await bridge.stop()

asyncio.run(check())
"""


ENTRYPOINT_PROBE = """
print("probe-started", flush=True)
import asyncio
import json
import os
import tomllib
from pathlib import Path
from unittest.mock import patch
from discord_blue import __main__ as server
assert os.getpid() == 1

class OfflineBot:
    def __init__(self, config):
        assert os.getuid() != 0
        assert Path.home() == Path(os.environ["DISCORD_BLUE_STATE_DIR"])
        assert config.discord.token == os.environ["DISCORD_TOKEN"]
        assert config.agent_session.token == os.environ["AGENT_SESSION_TOKEN"]
        assert config.discord.guild_id > 0 and config.discord.bot_channel_id > 0
        assert "agent_session_doodad" in config.discord.loaded_doodads
        assert config.agent_session.enabled
        assert config.agent_session.spawned_channel_id == int(os.environ["DISCORD_BLUE_SPAWNED_CHANNEL_ID"])
        assert config.agent_session.auto_join_user_ids == json.loads(os.environ["DISCORD_BLUE_AUTO_JOIN_USER_IDS"])
        config.debug = True
        config.save()
        saved = tomllib.loads(config.filepath.read_text())
        assert "token" not in saved["discord"] and "token" not in saved["agent_session"]
    async def start(self, token):
        assert token == os.environ["DISCORD_TOKEN"]
    async def on_signal(self, signal):
        pass

loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)
try:
    with patch.object(server, "BlueBot", OfflineBot), patch("builtins.input", side_effect=AssertionError("Unexpected prompt")):
        try:
            server.main()
        except ValueError:
            print("runtime-config-refused")
            raise SystemExit(1)
    print("runtime-inputs-qualified")
finally:
    loop.close()
"""


SHUTDOWN_PROBE = """
import os
import signal
assert os.getpid() == 1
assert os.getuid() != 0
def stop(_signal: int, _frame: object) -> None:
    print("probe-finished", flush=True)
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
print("probe-ready", flush=True)
while True:
    signal.pause()
"""
