"""Synthetic Discord/SQLite checks for smart-room reconciliation safeguards."""
import importlib
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_tmp = tempfile.TemporaryDirectory(prefix="cb-smart-reconcile-")
atexit.register(_tmp.cleanup)
os.environ["DB_FILE"] = os.path.join(_tmp.name, "bot.sqlite")

bot = importlib.import_module("bot")


class VoiceChannel:
    def __init__(self, channel_id, guild, category_id, members=None):
        self.id = channel_id
        self.guild = guild
        self.category_id = category_id
        self.members = [] if members is None else members
        self.delete = AsyncMock()


class TextChannel:
    def __init__(self, channel_id, guild, category_id):
        self.id = channel_id
        self.guild = guild
        self.category_id = category_id
        self.delete = AsyncMock()


class CategoryChannel:
    def __init__(self, channel_id, guild, channels):
        self.id = channel_id
        self.guild = guild
        self.channels = channels
        self.delete = AsyncMock()


class SmartReconcileSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.guild = SimpleNamespace(id=1, unavailable=False)
        self.voice = VoiceChannel(11, self.guild, 10)
        self.chat = TextChannel(12, self.guild, 10)
        self.category = CategoryChannel(10, self.guild, [self.voice, self.chat])
        self.resources = {10: self.category, 11: self.voice, 12: self.chat}
        self.guild.get_channel = lambda channel_id: self.resources.get(channel_id)
        self.client = SimpleNamespace(
            get_guild=MagicMock(return_value=self.guild),
            is_ready=MagicMock(return_value=True),
            intents=SimpleNamespace(voice_states=True),
        )
        self.room = {
            "guild_id": 1,
            "category_id": 10,
            "chat_id": 12,
            "voice_ids": [11],
            "owner_id": 30,
            "kind": "game",
            "game": "synthetic",
            "limit_n": 0,
            "locked": False,
            "peak": 0,
            "card_id": 0,
            "created_at": 1.0,
        }
        self.db = MagicMock()
        self.db.execute.return_value.fetchall.return_value = [(10,)]
        self.delete_room = AsyncMock(return_value=False)
        self.delete_record = MagicMock()
        self.update_card = AsyncMock()
        self.patches = [
            patch.object(bot, "_db", self.db),
            patch.object(bot, "bot", self.client),
            patch.object(bot, "_AUTO_ROOM_CLEANUP_ENABLED", True),
            patch.object(bot.discord, "CategoryChannel", CategoryChannel),
            patch.object(bot.discord, "VoiceChannel", VoiceChannel),
            patch.object(bot.discord, "TextChannel", TextChannel),
            patch.object(bot, "_sr_row", return_value=self.room),
            patch.object(bot, "delete_smart_room", new=self.delete_room),
            patch.object(bot, "_sr_delete", new=self.delete_record),
            patch.object(bot, "sr_update_card", new=self.update_card),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    async def test_missing_category_keeps_record_and_all_visible_resources(self):
        self.resources.pop(10)

        await bot.smart_reconcile(self.guild)

        self.voice.delete.assert_not_awaited()
        self.chat.delete.assert_not_awaited()
        self.delete_record.assert_not_called()
        self.delete_room.assert_not_awaited()

    async def test_missing_registered_voice_keeps_record_and_category(self):
        self.resources.pop(11)

        await bot.smart_reconcile(self.guild)

        self.chat.delete.assert_not_awaited()
        self.category.delete.assert_not_awaited()
        self.delete_record.assert_not_called()
        self.delete_room.assert_not_awaited()

    async def test_orphaned_nonempty_voice_is_never_deleted_or_unrecorded(self):
        self.resources.pop(12)
        self.voice.members = [SimpleNamespace(bot=False)]

        await bot.smart_reconcile(self.guild)

        self.voice.delete.assert_not_awaited()
        self.category.delete.assert_not_awaited()
        self.delete_record.assert_not_called()
        self.delete_room.assert_not_awaited()

    async def test_wrong_guild_or_wrong_category_resources_are_left_for_review(self):
        self.voice.category_id = 99

        await bot.smart_reconcile(self.guild)

        self.voice.delete.assert_not_awaited()
        self.chat.delete.assert_not_awaited()
        self.category.delete.assert_not_awaited()
        self.delete_record.assert_not_called()
        self.delete_room.assert_not_awaited()

        self.voice.category_id = 10
        self.chat.guild = SimpleNamespace(id=2)
        await bot.smart_reconcile(self.guild)

        self.voice.delete.assert_not_awaited()
        self.chat.delete.assert_not_awaited()
        self.category.delete.assert_not_awaited()
        self.delete_record.assert_not_called()
        self.delete_room.assert_not_awaited()

    async def test_extra_category_channel_blocks_reconciliation_cleanup(self):
        extra = TextChannel(13, self.guild, 10)
        self.resources[13] = extra
        self.category.channels.append(extra)

        await bot.smart_reconcile(self.guild)

        for channel in (self.voice, self.chat, extra, self.category):
            channel.delete.assert_not_awaited()
        self.delete_record.assert_not_called()
        self.delete_room.assert_not_awaited()

    async def test_valid_empty_room_uses_confirmed_delete_path(self):
        await bot.smart_reconcile(self.guild)

        self.delete_room.assert_awaited_once_with(
            self.room, reason="اتلقت فاضية بعد إعادة التشغيل")
        self.delete_record.assert_not_called()
        self.update_card.assert_not_awaited()

    async def test_valid_occupied_room_updates_card_without_delete(self):
        self.voice.members = [SimpleNamespace(bot=False)]

        await bot.smart_reconcile(self.guild)

        self.delete_room.assert_not_awaited()
        self.delete_record.assert_not_called()
        self.update_card.assert_awaited_once_with(self.room, force=True)
