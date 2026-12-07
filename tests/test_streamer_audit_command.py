"""Synthetic read-only creator audit command tests."""
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix='cb-streamer-audit-cmd-')
atexit.register(_dir.cleanup)
os.environ['DB_FILE'] = os.path.join(_dir.name, 'test.db')

import bot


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
