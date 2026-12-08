"""Synthetic tests for disabled automatic room deletion and uncertain cache state."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-room-cleanup-guards-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

bot = importlib.import_module('bot')


class AutomaticRoomCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_background_cleanup_returns_without_reading_or_deleting(self):
        with (patch.object(bot, "_AUTO_ROOM_CLEANUP_ENABLED", False),
              patch.object(bot, "_db", side_effect=AssertionError("unexpected DB use"))):
            await bot.temp_voice_cleanup.coro()
            await bot.smart_room_cleanup.coro()
            await bot.game_room_cleanup.coro()
            await bot._sr_sweep_empty(1)

    async def test_smart_reconcile_keeps_orphaned_record_and_channels(self):
        voice = SimpleNamespace(delete=AsyncMock())
        guild = SimpleNamespace(id=1, get_channel=lambda _id: None)
        room = {"chat_id": 2, "category_id": 3}
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [(3,)]
        with (patch.object(bot, "_AUTO_ROOM_CLEANUP_ENABLED", False),
              patch.object(bot, "_db", db), patch.object(bot, "_sr_row", return_value=room),
              patch.object(bot, "_sr_voices", return_value=[voice]),
              patch.object(bot, "_sr_delete") as delete_record,
              patch.object(bot, "delete_smart_room", new=AsyncMock()) as delete_room):
            await bot.smart_reconcile(guild)
        voice.delete.assert_not_awaited()
        delete_record.assert_not_called()
        delete_room.assert_not_awaited()

    async def test_game_reconcile_and_member_leave_do_not_delete_unavailable_room(self):
        guild = SimpleNamespace(id=1, get_channel=lambda _id: None)
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [(3,)]
        with (patch.object(bot, "_AUTO_ROOM_CLEANUP_ENABLED", False),
              patch.object(bot, "_db", db), patch.object(bot, "_gr_row", return_value={}),
              patch.object(bot, "delete_game_room", new=AsyncMock()) as delete_room):
            await bot.game_rooms_reconcile(guild)
            await bot.game_owner_left_guild(SimpleNamespace(id=2, guild=guild))
        delete_room.assert_not_awaited()

    async def test_disabled_free_games_task_does_not_fetch(self):
        with (patch.object(bot, '_LEGACY_FREE_GAME_PUBLISH_ENABLED', False),
              patch.object(bot, '_fetch_free_game_offers', new=AsyncMock()) as fetch):
            await bot.free_games_task.coro()
        fetch.assert_not_awaited()

    async def test_room_creation_copy_does_not_claim_automatic_cleanup(self):
        wizard = bot._sr_wizard_embed().description
        factory = bot.sr_panel_embed().description
        game = bot.game_hub_panel_embed().description
        self.assertIn('disabled', wizard)
        self.assertIn('disabled', factory)
        self.assertIn('disabled', game)
        self.assertNotIn('auto-delete', wizard)
