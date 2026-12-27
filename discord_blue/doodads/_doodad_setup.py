import logging
from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar, Self

import discord
from discord import app_commands
from discord.abc import Messageable
from discord.app_commands import Choice
from discord.ext import commands
from discord.ext.commands import Context

from discord_blue.plugs.discord import checks
from discord_blue.plugs.discord_plug import BlueBot

logger = logging.getLogger(__name__)

BATCH_DELETE_AGE = timedelta(days=13)
CONFIRM_SECONDS = 60


class ConfirmDeleteEverything(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=CONFIRM_SECONDS)
        self.confirmed = False

    async def interaction_check(self, _: discord.Interaction[Any]) -> bool:
        return not self.is_finished()

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def delete(self, interaction: discord.Interaction[BlueBot], _: discord.ui.Button[Self]) -> None:
        self.confirmed = True
        self.stop()
        await interaction.response.edit_message(content="Deleting everything.", view=None)

    @discord.ui.button(label="Cancel")
    async def cancel(self, interaction: discord.Interaction[BlueBot], _: discord.ui.Button[Self]) -> None:
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was deleted.", view=None)


class SetupDoodad(commands.Cog):
    def __init__(self, bot: BlueBot) -> None:
        self.bot = bot
        super().__init__()

    @commands.Cog.listener("on_ready")
    async def my_on_ready(self) -> None:
        if self.bot.handover.startup_caller is not None:
            return
        await self.sync_commands()

    @commands.Cog.listener("on_handover_replayed")
    async def sync_commands(self) -> None:
        tree_sync = await self.bot.sync_home_commands()
        logger.info(f"Loaded {len(tree_sync)} commands")

    @commands.hybrid_command(name="sync")
    @checks.has_employee_role()
    async def sync_command(self, context: Context[BlueBot]) -> None:
        logger.info("Syncing commands")
        if (
            isinstance(context, Context)
            and isinstance(context.interaction, discord.Interaction)
            and isinstance(context.interaction.response, discord.InteractionResponse)
        ):
            await context.interaction.response.defer()
        self.bot.tree.clear_commands(guild=await self.bot.blue_guild())
        tree_sync = await self.bot.tree.sync(guild=await self.bot.blue_guild())
        logger.info(f"Loaded {len(tree_sync)} commands")
        await context.send(f"Loaded {len(tree_sync)} commands")

    CLEAR_CHOICES: ClassVar[list[app_commands.Choice[str]]] = [
        app_commands.Choice(name="Alerts", value="alerts"),
        app_commands.Choice(name="Bot", value="bot"),
        app_commands.Choice(name="All", value="all"),
    ]

    @app_commands.command(name="clear", description="Clear the bot channel")
    @app_commands.describe(
        scope="Alerts: posts from Launchplane and other services. Bot: this bot's own posts. All: everything.",
        include_old="Also delete posts older than 13 days, one at a time. This is slow.",
    )
    @app_commands.choices(scope=CLEAR_CHOICES)
    @checks.has_employee_role()
    async def clear_command(self, interaction: discord.Interaction[BlueBot], scope: str, include_old: bool = False) -> None:
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel) or channel.id != self.bot.bot_channel.id:
            await interaction.response.send_message("Cannot use in this channel", ephemeral=True)
            return
        if scope != "all":
            await interaction.response.defer(ephemeral=True)
        elif not await self._confirm_delete_everything(interaction):
            return
        oldest_batchable = interaction.created_at - BATCH_DELETE_AGE

        def in_scope(message: discord.Message) -> bool:
            return self._is_in_clear_scope(message, scope)

        recent = await channel.purge(
            limit=None, check=in_scope, before=interaction.created_at, after=oldest_batchable, oldest_first=False
        )
        if not include_old:
            await self._report_cleared(interaction, f"Cleared {len(recent)} messages.")
            return
        await self._report_cleared(interaction, f"Cleared {len(recent)} recent messages. Deleting older ones, one at a time.")
        old = await channel.purge(limit=None, check=in_scope, before=oldest_batchable, oldest_first=False, bulk=False)
        await self._report_cleared(interaction, f"Cleared {len(old)} older messages.")

    @staticmethod
    async def _confirm_delete_everything(interaction: discord.Interaction[BlueBot]) -> bool:
        confirmation = ConfirmDeleteEverything()
        await interaction.response.send_message("Delete everything?", view=confirmation, ephemeral=True)
        timed_out = await confirmation.wait()
        if timed_out:
            await interaction.edit_original_response(content="No answer. Nothing was deleted.", view=None)
        return confirmation.confirmed

    def _is_in_clear_scope(self, message: discord.Message, scope: str) -> bool:
        is_from_this_bot = message.author == self.bot.user
        if scope == "alerts":
            return message.webhook_id is not None and not is_from_this_bot
        return scope == "all" or is_from_this_bot

    @staticmethod
    async def _report_cleared(interaction: discord.Interaction[BlueBot], report: str) -> None:
        logger.info(report)
        try:
            await interaction.followup.send(report, ephemeral=True)
        except discord.HTTPException:
            logger.warning("Discord no longer accepted a reply to the clear command")


@app_commands.default_permissions(administrator=True)
class SetupCommands(commands.GroupCog, name="setup"):
    def __init__(self, bot: BlueBot) -> None:
        self.bot = bot
        super().__init__()

    permissions_group = app_commands.Group(name="permissions", description="Manage permissions")

    @permissions_group.command(name="get", description="Get role with employee permissions")
    async def get_employee_role_command(self, interaction: discord.Interaction[BlueBot]) -> None:
        if isinstance(interaction.response, discord.InteractionResponse):
            message = f"{self.bot.config.discord.employee_role_name} is the role with employee permission"
            await interaction.response.send_message(message)

    @permissions_group.command(name="set", description="Set role with employee permissions")
    async def set_employee_role_command(self, context: discord.Interaction[BlueBot], role: discord.Role) -> None:
        self.bot.config.discord.employee_role_name = role.name
        self.bot.config.save()
        if isinstance(context.response, discord.InteractionResponse):
            await context.response.send_message("Replacing permissions")

    doodads_group = app_commands.Group(name="doodads", description="Manage doodads")

    def get_loaded_doodads(self) -> list[str]:
        loaded_doodad_names = [
            doodad_name.lower().replace("discord_blue.doodads.", "")
            for doodad_name in self.bot.extensions
            if not doodad_name.startswith("discord_blue.doodads._")
        ]
        return loaded_doodad_names

    async def get_doodads_to_load_autocomplete(self, _: discord.Interaction[BlueBot], current: str) -> list[Choice[str]]:
        loaded_doodad_names = self.get_loaded_doodads()
        doodad_names = [
            doodad_path.stem
            for doodad_path in Path(__file__).parent.glob("*_doodad.py")
            if doodad_path.stem not in loaded_doodad_names
        ]
        logger.info(f"{doodad_names=}")
        logger.info(f"{loaded_doodad_names=}")
        if current:
            doodad_names = [doodad_name for doodad_name in doodad_names if current.lower() in doodad_name.lower()]
        doodad_names = doodad_names[:25]

        return [Choice(name=doodad_name, value=doodad_name) for doodad_name in doodad_names]

    async def get_doodads_to_unload_autocomplete(self, _: discord.Interaction[BlueBot], current: str) -> list[Choice[str]]:
        loaded_doodad_names = self.get_loaded_doodads()
        if current:
            loaded_doodad_names = [doodad_name for doodad_name in loaded_doodad_names if current.lower() in doodad_name.lower()]
        return [Choice(name=doodad_name, value=doodad_name) for doodad_name in loaded_doodad_names]

    @doodads_group.command(name="get_all", description="List all doodads")
    async def list_doodads_command(self, interaction: discord.Interaction[BlueBot]) -> None:
        if isinstance(interaction.response, discord.InteractionResponse):
            doodads = list(Path(__file__).parent.glob("*_doodad.py"))
            doodads_formatted = "\n".join([doodad.stem for doodad in doodads])
            await interaction.response.send_message(f"{doodads_formatted}")

    @doodads_group.command(name="get_loaded", description="List loaded doodads")
    async def list_running_doodads_command(self, interaction: discord.Interaction[BlueBot]) -> None:
        if isinstance(interaction.response, discord.InteractionResponse):
            if not self.bot.config.discord.loaded_doodads:
                await interaction.response.send_message("No doodads loaded")
                return
            doodads_formatted = "\n".join(self.bot.config.discord.loaded_doodads)
            await interaction.response.send_message(f"{doodads_formatted}")

    @doodads_group.command(name="load", description="Load a doodad")
    @app_commands.autocomplete(doodad_name=get_doodads_to_load_autocomplete)
    async def load_doodad_command(self, interaction: discord.Interaction[BlueBot], doodad_name: str) -> None:
        if isinstance(interaction.response, discord.InteractionResponse):
            await interaction.response.defer()
        await self.bot.load_extension(f"discord_blue.doodads.{doodad_name}")
        logger.info(f"Loaded {doodad_name}")
        tree_sync = await self.bot.tree.sync(guild=await self.bot.blue_guild())
        logger.info(f"Loaded {len(tree_sync)} commands")
        self.bot.config.discord.loaded_doodads.append(doodad_name)
        self.bot.config.save()
        if isinstance(interaction.channel, Messageable):
            await interaction.followup.send(f"Loaded {doodad_name}")
            await interaction.followup.send(f"Loaded {len(tree_sync)} commands")

    @doodads_group.command(name="unload", description="Unload a doodad")
    @app_commands.autocomplete(doodad_name=get_doodads_to_unload_autocomplete)
    async def unload_doodad_command(self, interaction: discord.Interaction[BlueBot], doodad_name: str) -> None:
        if isinstance(interaction.response, discord.InteractionResponse):
            await interaction.response.defer()
        await self.bot.unload_extension(f"discord_blue.doodads.{doodad_name}")
        logger.info(f"Unloaded {doodad_name}")
        tree_sync = await self.bot.tree.sync(guild=await self.bot.blue_guild())
        logger.info(f"Unloaded {len(tree_sync)} commands")
        self.bot.config.discord.loaded_doodads.remove(doodad_name)
        self.bot.config.save()
        if isinstance(interaction.channel, Messageable):
            await interaction.followup.send(f"Unloaded {doodad_name}")
            await interaction.followup.send(f"Unloaded {len(tree_sync)} commands")

    @app_commands.command(name="reload", description="config")
    async def reload_config_command(self, interaction: discord.Interaction[BlueBot]) -> None:
        if isinstance(interaction.response, discord.InteractionResponse):
            await interaction.response.defer()
        self.bot.config.load()
        if isinstance(interaction.channel, Messageable):
            await interaction.followup.send("Reloaded config")


async def setup(bot: BlueBot) -> None:
    await bot.add_cog(SetupDoodad(bot))
    await bot.add_cog(SetupCommands(bot))
