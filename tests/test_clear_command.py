from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import discord
from discord.utils import time_snowflake

from discord_blue.config import DiscordConfig
from discord_blue.doodads import _doodad_setup

# noinspection PyProtectedMember
from discord_blue.doodads._doodad_setup import SetupDoodad
from tests.discord_client import OPERATOR_ID, discord_client
from tests.fake_discord import BOT_ID, GUILD_ID, PARENT_ID, FakeDiscord, FakeMessage

NOW = datetime.now(UTC)
WEBHOOK_ID = 70
BULK_DELETE = ("POST", "/channels/{channel}/messages/bulk-delete")
SINGLE_DELETE = ("DELETE", "/channels/{channel}/messages/{message}")


def posted(age: timedelta, content: str, author_id: int = OPERATOR_ID, webhook_id: int | None = None) -> FakeMessage:
    return FakeMessage(time_snowflake(NOW - age), PARENT_ID, content, author_id=author_id, webhook_id=webhook_id)


def alert(age: timedelta) -> FakeMessage:
    return posted(age, "alert", WEBHOOK_ID, WEBHOOK_ID)


class ClearCommandTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.fake = FakeDiscord()

    async def clear(
        self, scope: str, *, include_old: bool = False, elsewhere: bool = False, clicks: tuple[str, ...] = ()
    ) -> SimpleNamespace:
        config: Any = SimpleNamespace(discord=DiscordConfig())
        config.discord.guild_id = GUILD_ID
        async with discord_client(self.fake, config, {}, []) as bot:
            channel = bot.get_channel(PARENT_ID)
            assert isinstance(channel, discord.TextChannel)
            bot.bot_channel = cast(Any, SimpleNamespace(id=PARENT_ID + 1)) if elsewhere else channel

            async def answer(*_: object, view: discord.ui.View | None = None, **__: object) -> None:
                if view is None:
                    return
                bot._connection.store_view(view)
                buttons = {button.label: button for button in view.children if isinstance(button, discord.ui.Button)}
                for click in clicks:
                    view._dispatch_item(buttons[click], cast(Any, SimpleNamespace(data={}, response=AsyncMock())))

            interaction = SimpleNamespace(
                channel=channel,
                created_at=NOW,
                response=AsyncMock(),
                followup=AsyncMock(),
                edit_original_response=AsyncMock(),
            )
            interaction.response.send_message.side_effect = answer
            command: Any = SetupDoodad(bot).clear_command
            await command.callback(command.binding, interaction, scope, include_old)
        return interaction

    def contents(self) -> list[str]:
        return [message.content for message in self.fake.parent_messages]

    async def test_every_recent_alert_goes_in_batches_and_other_posts_stay(self) -> None:
        self.fake.parent_messages = [
            alert(timedelta(days=20)),
            posted(timedelta(hours=9), "important"),
            *(alert(timedelta(hours=8, seconds=-second)) for second in range(230)),
            posted(timedelta(hours=1), "session card", BOT_ID),
            posted(timedelta(minutes=30), "command reply", BOT_ID, BOT_ID),
            alert(timedelta(minutes=-1)),
        ]

        interaction = await self.clear("alerts")

        self.assertEqual(["alert", "important", "session card", "command reply", "alert"], self.contents())
        self.assertNotIn(SINGLE_DELETE, self.fake.requests)
        self.assertEqual(3, self.fake.requests.count(BULK_DELETE))
        interaction.followup.send.assert_awaited_once_with("Cleared 230 messages.", ephemeral=True)

    async def test_old_posts_go_one_at_a_time_when_asked_for(self) -> None:
        self.fake.parent_messages = [
            alert(timedelta(days=20)),
            alert(timedelta(days=14, seconds=-1)),
            *(alert(timedelta(hours=hour)) for hour in (3, 2)),
        ]

        await self.clear("alerts", include_old=True)

        self.assertEqual([], self.contents())
        self.assertEqual(2, self.fake.requests.count(SINGLE_DELETE))

    async def test_bot_scope_keeps_everyone_elses_posts(self) -> None:
        self.fake.parent_messages = [
            posted(timedelta(hours=3), "person"),
            alert(timedelta(hours=2)),
            posted(timedelta(hours=1), "bot", BOT_ID),
        ]

        await self.clear("bot")

        self.assertEqual(["person", "alert"], self.contents())

    async def test_only_all_asks_first_and_only_the_person_who_ran_it_sees_it(self) -> None:
        for scope, asks in (("alerts", False), ("bot", False), ("all", True)):
            with self.subTest(scope):
                interaction = await self.clear(scope, clicks=("Cancel",))
                self.assertEqual(asks, interaction.response.send_message.await_count == 1)
                if asks:
                    self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

    @staticmethod
    def everyones_posts() -> list[FakeMessage]:
        return [
            posted(timedelta(days=20), "old"),
            posted(timedelta(hours=3), "person"),
            alert(timedelta(hours=2)),
            posted(timedelta(hours=1), "bot", BOT_ID),
            posted(timedelta(milliseconds=-1), "after the command"),
        ]

    async def test_delete_clears_everything_from_before_the_command(self) -> None:
        for include_old, kept in ((False, ["old", "after the command"]), (True, ["after the command"])):
            with self.subTest(include_old=include_old):
                self.fake.parent_messages = self.everyones_posts()
                await self.clear("all", include_old=include_old, clicks=("Delete",))
                self.assertEqual(kept, self.contents())

    async def test_cancel_or_no_answer_deletes_nothing(self) -> None:
        cases: list[tuple[tuple[str, ...], bool]] = [(("Cancel",), False), (("Cancel", "Delete"), False), ((), True)]
        for clicks, times_out in cases:
            with self.subTest(clicks=clicks), patch.object(_doodad_setup, "CONFIRM_SECONDS", 0.5):
                self.fake.parent_messages = self.everyones_posts()
                before = self.contents()
                interaction = await self.clear("all", include_old=True, clicks=clicks)
                self.assertEqual(before, self.contents())
                self.assertEqual(times_out, interaction.edit_original_response.await_count == 1)

    async def test_another_channel_is_left_alone(self) -> None:
        self.fake.parent_messages = [alert(timedelta(hours=1))]

        interaction = await self.clear("all", elsewhere=True)

        self.assertEqual(["alert"], self.contents())
        interaction.response.send_message.assert_awaited_once()
