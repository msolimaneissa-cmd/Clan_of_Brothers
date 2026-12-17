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
            assert bot.bot.tree.get_command('operations_summary') is bot.operations_summary_cmd
            assert bot.bot.tree.get_command('setup') is bot.setup_cmd
            assert bot.bot.tree.get_command('health') is bot.health_cmd
            assert bot.bot.tree.get_command('announce') is bot.announce_cmd
            assert bot.bot.tree.get_command('giverank') is bot.giverank_cmd
            assert bot.bot.tree.get_command('takerank') is bot.takerank_cmd
            assert bot.bot.tree.get_command('mvp') is bot.mvp_cmd
            assert bot.wipe_cmd.callback.__module__ == 'cogs.admin'
            assert bot.update_cmd.callback.__module__ == 'cogs.admin'
            assert bot.operations_summary_cmd.callback.__module__ == 'cogs.admin'
            assert bot.setup_cmd.callback.__module__ == 'cogs.admin'
            assert bot.health_cmd.callback.__module__ == 'cogs.admin'
            assert bot.announce_cmd.callback.__module__ == 'cogs.admin'
            assert bot.giverank_cmd.callback.__module__ == 'cogs.admin'
            assert bot.takerank_cmd.callback.__module__ == 'cogs.admin'
            assert bot.mvp_cmd.callback.__module__ == 'cogs.admin'
            assert bot.wipe_cmd.default_permissions.administrator
            assert bot.update_cmd.default_permissions.ban_members
            assert bot.update_cmd.guild_only
            assert len(bot.wipe_cmd.checks) == len(bot.update_cmd.checks) == 1
            assert issubclass(bot.WipeConfirmView, bot._SafeView)
            assert issubclass(bot.WipeNameModal, bot._SafeModal)
            assert bot.WipeConfirmView(1, 9).timeout == 120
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


def test_operations_summary_posts_once_and_records_aggregate_receipt(tmp_path):
    import sqlite3
    from datetime import date, datetime
    from pathlib import Path
    from types import SimpleNamespace

    from db import operations

    async def run():
        path = str(tmp_path / 'synthetic-operations.sqlite')
        with sqlite3.connect(path) as conn:
            conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
            conn.execute('CREATE TABLE warnings (id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER, '
                         'reason TEXT, by_id INTEGER, created_at REAL)')
        operations.record_verification(path, 1, 2, verified_at=1893456001)

        class Channel:
            id = 20

            def __init__(self, guild):
                self.guild = guild
                self.send = AsyncMock(return_value=SimpleNamespace(id=300))

            def permissions_for(self, _member):
                return SimpleNamespace(view_channel=True, send_messages=True)

        guild = SimpleNamespace(id=1, me=object(), unavailable=False)
        channel = Channel(guild)
        guild.get_channel = lambda channel_id: channel if channel_id == channel.id else None
        report = bot._admin_subsystem.components.post_daily_operations_summary
        with (patch.object(bot.C, 'DB_FILE', path),
              patch.object(bot.C, 'OPERATIONS_DAILY_SUMMARY_ENABLED', True),
              patch.object(bot.C, 'now_cairo', return_value=datetime(2030, 1, 2, tzinfo=bot.C.BOT_TZ)),
              patch.object(bot, 'find_text_channel', return_value=channel),
              patch.object(bot.discord, 'TextChannel', Channel)):
            assert await report(guild, date(2030, 1, 1)) == 'sent'
            assert await report(guild, date(2030, 1, 1)) == 'sent'
        channel.send.assert_awaited_once()
        content = channel.send.await_args.kwargs['content']
        assert 'تفعيلات جديدة: **1**' in content
        assert 'member' not in content.lower()
        assert channel.send.await_args.kwargs['allowed_mentions'].users is False
        assert operations.read_daily_summary_receipt(path, 1, '2030-01-01') == 'sent'

    asyncio.run(run())


def test_uncertain_operations_summary_is_not_resent(tmp_path):
    import sqlite3
    from datetime import date, datetime
    from pathlib import Path
    from types import SimpleNamespace

    from db import operations

    async def run():
        path = str(tmp_path / 'synthetic-operations-unknown.sqlite')
        with sqlite3.connect(path) as conn:
            conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
            conn.execute('CREATE TABLE warnings (id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER, '
                         'reason TEXT, by_id INTEGER, created_at REAL)')
        channel = SimpleNamespace(id=21, guild=None,
                                  send=AsyncMock(side_effect=TimeoutError('synthetic')),
                                  permissions_for=lambda _member: SimpleNamespace(view_channel=True, send_messages=True))
        guild = SimpleNamespace(id=1, me=object(), unavailable=False,
                                get_channel=lambda channel_id: channel if channel_id == channel.id else None)
        channel.guild = guild
        report = bot._admin_subsystem.components.post_daily_operations_summary
        with (patch.object(bot.C, 'DB_FILE', path),
              patch.object(bot.C, 'OPERATIONS_DAILY_SUMMARY_ENABLED', True),
              patch.object(bot.C, 'now_cairo', return_value=datetime(2030, 1, 2, tzinfo=bot.C.BOT_TZ)),
              patch.object(bot, 'find_text_channel', return_value=channel),
              patch.object(bot.discord, 'TextChannel', SimpleNamespace)):
            assert await report(guild, date(2030, 1, 1)) == 'review'
            assert await report(guild, date(2030, 1, 1)) == 'review'
        channel.send.assert_awaited_once()
        assert operations.read_daily_summary_receipt(path, 1, '2030-01-01') == 'unknown'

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
