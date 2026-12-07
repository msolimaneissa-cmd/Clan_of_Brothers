"""Test content settings command with mocks and synthetic DB path only."""
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix='cb-content-cmd-')
atexit.register(_dir.cleanup)
os.environ['DB_FILE'] = os.path.join(_dir.name, 'test.db')

import bot


class ContentSettingsCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_reads_only_and_never_sends_public_message(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot.guild_content_settings, 'read', return_value=(None, 0)) as read,
              patch.object(bot.guild_content_settings, 'configure_disabled') as write):
            await bot.content_settings_cmd.callback(interaction)
        read.assert_called_once()
        write.assert_not_called()
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])
        self.assertFalse(interaction.followup.send.await_args.kwargs['allowed_mentions'].everyone)

    async def test_foreign_channel_is_rejected_before_write(self):
        guild = SimpleNamespace(id=1, get_channel=lambda _id: None)
        channel = SimpleNamespace(id=2, guild=SimpleNamespace(id=99))
        interaction = SimpleNamespace(guild=guild,
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()))
        with patch.object(bot.guild_content_settings, 'configure_disabled') as write:
            await bot.content_settings_cmd.callback(interaction, 'set_channel', channel)
        write.assert_not_called()
        interaction.response.defer.assert_not_awaited()

    async def test_content_preview_only_reports_counts_and_does_not_publish(self):
        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot.safe_source_fetch, 'fetch_gamerpower', new=AsyncMock(return_value=[])),
              patch.object(bot, '_process_free_game_offers', new=AsyncMock()) as publish):
            await bot.content_preview_cmd.callback(interaction)
        publish.assert_not_awaited()
        sent = interaction.followup.send.await_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertFalse(sent.kwargs['allowed_mentions'].everyone)
        self.assertIn('لا نشر أو تخزين', sent.args[0])

    async def test_outbox_audit_is_ephemeral_counts_only_and_never_mutates(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        counts = {'reserved': 1, 'unknown': 2, 'sent': 3, 'invalid': 1, 'shared_message': 1}
        with (patch.object(bot.content_outbox, 'audit', return_value=(counts, True)),
              patch.object(bot.content_outbox, 'reserve') as reserve,
              patch.object(bot.content_outbox, 'mark_sent') as record,
              patch.object(bot, '_process_free_game_offers', new=AsyncMock()) as publish):
            await bot.content_audit_cmd.callback(interaction)
        reserve.assert_not_called()
        record.assert_not_called()
        publish.assert_not_awaited()
        sent = interaction.followup.send.await_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertFalse(sent.kwargs['allowed_mentions'].everyone)
        self.assertIn('العينة مقطوعة', sent.args[0])
        self.assertIn('لا يعنيان إعادة الإرسال', sent.args[0])

    async def test_outbox_audit_missing_schema_does_not_attempt_recovery(self):
        import sqlite3
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot.content_outbox, 'audit', side_effect=sqlite3.OperationalError('missing')),
              patch.object(bot.content_outbox, 'reserve') as reserve):
            await bot.content_audit_cmd.callback(interaction)
        reserve.assert_not_called()
        self.assertIn('غير متاح', interaction.followup.send.await_args.args[0])
