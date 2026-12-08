"""Panel synchronization never publishes, adopts, or deletes untracked messages."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-panel-sync-guard-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')


class PanelSyncGuardTests(unittest.IsolatedAsyncioTestCase):
    def _sender(self):
        async def sender(message=None):
            raise AssertionError("unexpected message write")
        sender._meta = {"fingerprint": "v1", "img_sha": ""}
        return sender

    async def test_repeated_untracked_sync_never_searches_or_writes(self):
        guild = SimpleNamespace(id=7)
        channel = SimpleNamespace(id=8)
        cfg = {"panels": {}}
        with (patch.object(bot, "get_cfg", return_value=cfg),
              patch.object(bot, "save_cfg", side_effect=AssertionError("unexpected db write")),
              patch.object(bot, "_find_panel_history_matches", new=AsyncMock()) as history):
            for _ in range(3):
                with self.assertRaisesRegex(RuntimeError, "غير مسجّلة"):
                    await bot.upsert_panel(guild, channel, "gate", self._sender())
        history.assert_not_awaited()
        self.assertEqual(cfg, {"panels": {}})

    async def test_missing_tracked_message_never_searches_publishes_or_adopts(self):
        response = SimpleNamespace(status=404, reason="Not Found")
        channel = SimpleNamespace(id=8, fetch_message=AsyncMock(side_effect=discord.NotFound(response, "missing")))
        guild = SimpleNamespace(id=7)
        cfg = {"panels": {"gate": {"ch": 8, "msg": 9}}}
        with (patch.object(bot, "get_cfg", return_value=cfg),
              patch.object(bot, "save_cfg", side_effect=AssertionError("unexpected db write")),
              patch.object(bot, "_find_panel_history_matches", new=AsyncMock()) as history,
              self.assertRaisesRegex(RuntimeError, "مراجعة")):
            await bot.upsert_panel(guild, channel, "gate", self._sender(), allow_create=True)
        history.assert_not_awaited()
        self.assertEqual(cfg["panels"]["gate"]["msg"], 9)

    async def test_truncated_history_blocks_explicit_publication(self):
        class Channel:
            id = 8
            async def history(self, *, limit):
                for _ in range(limit):
                    yield SimpleNamespace(author=SimpleNamespace(id=99))
        cfg = {"panels": {}}
        with (patch.object(bot, "get_cfg", return_value=cfg),
              patch.object(bot, "save_cfg", side_effect=AssertionError("unexpected db write")),
              patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=1))),
              patch.object(bot, "_panel_audit_signatures", return_value={}),
              self.assertRaises(RuntimeError)):
            await bot.upsert_panel(SimpleNamespace(id=7), Channel(), "gate", self._sender(), allow_create=True)
        self.assertEqual(cfg, {"panels": {}})
