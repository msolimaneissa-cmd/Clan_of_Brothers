"""Synthetic read-only creator audit command tests."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix='cb-streamer-audit-cmd-')
atexit.register(_dir.cleanup)
os.environ['DB_FILE'] = os.path.join(_dir.name, 'test.db')

bot = importlib.import_module('bot')


class StreamerAuditCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_command_never_reconciles_or_sends_publicly(self):
        guild = SimpleNamespace(id=1, categories=[], text_channels=[])
        interaction = SimpleNamespace(guild=guild, response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot.streamer_audit, 'snapshot', return_value=([], [], True)),
              patch.object(bot, '_reconcile_streamer_hubs', new=AsyncMock()) as reconcile):
            await bot.streamer_audit_cmd.callback(interaction)
        reconcile.assert_not_awaited()
        sent = interaction.followup.send.await_args
        self.assertIn('مقطوعة', sent.args[0])
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertFalse(sent.kwargs['allowed_mentions'].everyone)

    async def test_drift_counts_are_ephemeral_and_no_handles_or_mutations(self):
        guild = SimpleNamespace(id=1, categories=[SimpleNamespace(id=10)],
                                text_channels=[SimpleNamespace(id=20, category_id=11)])
        interaction = SimpleNamespace(guild=guild, response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot.streamer_audit, 'snapshot',
                           return_value=([(1, 10, '{"youtube":"sensitive-handle"}')],
                                         [(1, 'youtube', 'live', 20, 1)], False)),
              patch.object(bot, '_sync_streamer_platform_channels', new=AsyncMock()) as sync):
            await bot.streamer_audit_cmd.callback(interaction)
        sync.assert_not_awaited()
        sent = interaction.followup.send.await_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertFalse(sent.kwargs['allowed_mentions'].everyone)
        self.assertIn('خارج القسم المسجل: 1', sent.args[0])
        self.assertIn('غير نشطة/غير موجودة في العينة: 1', sent.args[0])
        self.assertNotIn('sensitive-handle', sent.args[0])
