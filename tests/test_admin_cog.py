"""Admin wiring and authorization checks, with no live Discord operations."""
import importlib  # Deferred until the synthetic DB path is set.
import asyncio
import atexit
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-admin-tests-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "test.db")

bot = importlib.import_module('bot')


def test_admin_registration_and_command_metadata():
    async def run():
        instance = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        try:
            await instance.add_cog(bot._admin_subsystem)
            assert instance.get_cog('Admin') is bot._admin_subsystem
            assert bot.bot.tree.get_command('wipe') is bot.wipe_cmd
            assert bot.bot.tree.get_command('update') is bot.update_cmd
            assert bot.wipe_cmd.callback.__module__ == 'cogs.admin'
            assert bot.update_cmd.callback.__module__ == 'cogs.admin'
            assert bot.wipe_cmd.default_permissions.administrator
            assert bot.update_cmd.default_permissions.ban_members
            assert bot.update_cmd.guild_only
            assert len(bot.wipe_cmd.checks) == len(bot.update_cmd.checks) == 1
            assert issubclass(bot.WipeConfirmView, bot._SafeView)
            assert issubclass(bot.WipeNameModal, bot._SafeModal)
            assert bot.WipeConfirmView(1).timeout == 120
        finally:
            await instance.close()
    asyncio.run(run())


def test_command_checks_enforce_live_staff_level():
    async def run():
        member = MagicMock(spec=discord.Member)
        interaction = SimpleNamespace(guild=object(), user=member,
                                      response=SimpleNamespace(send_message=AsyncMock()))
        with patch.object(bot, 'staff_level', return_value=3):
            assert not await bot.update_cmd.checks[0](interaction)
            assert not await bot.wipe_cmd.checks[0](interaction)
        with patch.object(bot, 'staff_level', return_value=4):
            assert await bot.update_cmd.checks[0](interaction)
            assert not await bot.wipe_cmd.checks[0](interaction)
        with patch.object(bot, 'staff_level', return_value=5):
            assert await bot.wipe_cmd.checks[0](interaction)
    asyncio.run(run())


def test_review_scope_uses_injected_preview_only():
    async def run():
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot, 'preview_upgrade_overview', new=AsyncMock(return_value='read only')) as preview,
              patch.object(bot, 'run_full_setup_repair', new=AsyncMock()) as repair):
            await bot.update_cmd.callback(interaction, scope='review_all')
        preview.assert_awaited_once_with(interaction.guild)
        repair.assert_not_awaited()
        assert interaction.followup.send.await_args.kwargs['ephemeral']
        assert not interaction.followup.send.await_args.kwargs['allowed_mentions'].everyone
    asyncio.run(run())
