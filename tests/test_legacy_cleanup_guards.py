"""Legacy cleanup remains disabled without an explicit code change and review."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-cleanup-guard-tests-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

bot = importlib.import_module('bot')
C = importlib.import_module('config')

F = bot.F


class LegacyCleanupGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_message_cleanup_fails_closed_without_discord_or_db_calls(self):
        guild = SimpleNamespace(id=1)
        with (patch.object(bot, "get_cfg", side_effect=AssertionError("DB read")),
              patch.object(bot, "save_cfg", side_effect=AssertionError("DB write"))):
            news_count, news_errors = await bot._cleanup_legacy_bot_news_guides(guild)
            invite_count, invite_errors = await bot._cleanup_public_personal_invite_cards(guild)
        self.assertEqual((news_count, invite_count), (0, 0))
        self.assertTrue(news_errors)
        self.assertIn("disabled", invite_errors[0])

    async def test_generic_and_sticky_purge_and_pin_cleanup_do_not_scan(self):
        class NeverScan:
            def history(self, **kwargs):
                raise AssertionError("history accessed")
        channel = NeverScan()
        errors = []
        self.assertEqual(await bot._purge_stale_bot_panels(channel, errors=errors), 0)
        self.assertTrue(errors)
        self.assertEqual(await bot._clean_pin_system_msgs(channel), 0)
        self.assertEqual(await F._purge_duplicate_stickies(channel, "chat", 1), 0)

    async def test_legacy_channel_cleanup_does_not_delete_or_clear_state(self):
        name = next(iter(C.LEGACY_STREAM_PLATFORM_CHANNELS))
        channel = SimpleNamespace(name=name, delete=AsyncMock())
        guild = SimpleNamespace(id=1, text_channels=[channel])
        errors = []
        with patch.object(bot, "_tracked_streamer_channel_ids", side_effect=AssertionError("DB read")):
            removed = await bot._delete_legacy_stream_platform_channels(guild, errors)
        self.assertEqual(removed, 0)
        self.assertTrue(errors)
        channel.delete.assert_not_awaited()
