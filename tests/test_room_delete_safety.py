"""Offline smart/game room deletion and recovery tests with synthetic Discord resources."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from db import room_instances
from db.schema import initialize_schema

_dir = tempfile.TemporaryDirectory(prefix="cb-room-delete-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

bot = importlib.import_module("bot")


class Voice:
    def __init__(self, identifier, guild, category_id):
        self.id, self.guild, self.category_id = identifier, guild, category_id
        self.delete = AsyncMock()


class Text(Voice):
    pass


class Category:
    def __init__(self, identifier, guild):
        self.id, self.guild = identifier, guild
        self.channels = []
        self.delete = AsyncMock()


class RoomDeleteSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.guild = SimpleNamespace(id=1, unavailable=False)
        self.category = Category(10, self.guild)
        self.voice = Voice(11, self.guild, 10)
        self.chat = Text(12, self.guild, 10)
        self.category.channels = [self.voice, self.chat]
        self.resources = {item.id: item for item in (self.category, self.voice, self.chat)}
        self.guild.get_channel = self.resources.get

        async def fetch_channel(channel_id):
            channel = self.resources.get(channel_id)
            if channel is None:
                raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "missing")
            return channel

        self.guild.fetch_channel = fetch_channel

        async def delete_channel(channel, **_kwargs):
            self.resources.pop(channel.id, None)
            if channel in self.category.channels:
                self.category.channels.remove(channel)

        async def delete_voice(**kwargs):
            await delete_channel(self.voice, **kwargs)

        async def delete_chat(**kwargs):
            await delete_channel(self.chat, **kwargs)

        self.voice_delete_success = delete_voice
        self.chat_delete_success = delete_chat
        self.voice.delete.side_effect = self.voice_delete_success
        self.chat.delete.side_effect = self.chat_delete_success

        async def delete_category(**_kwargs):
            self.resources.pop(self.category.id, None)

        self.category_delete_success = delete_category
        self.category.delete.side_effect = self.category_delete_success
        self.smart = {
            "guild_id": 1, "category_id": 10, "voice_ids": [11], "chat_id": 12,
            "created_at": 1, "owner_id": 2, "peak": 0, "kind": "general", "game": "test",
        }
        self.game = {
            "guild_id": 1, "channel_id": 11, "owner_id": 2, "created_at": 1, "emoji": "x",
            "game": "Valorant", "mode": "general", "peak": 0, "lfg_msg_id": 0,
            "lfg_channel_id": 0,
        }
        with sqlite3.connect(bot.C.DB_FILE) as db:
            initialize_schema(db, bot.C.PLATFORM_META)
            db.execute("DELETE FROM smart_rooms WHERE guild_id=1 AND category_id=10")
            db.execute("DELETE FROM room_instance_intents WHERE guild_id=1 AND owner_id=2")
            db.execute(
                "INSERT INTO smart_rooms "
                "(guild_id,category_id,chat_id,voice_ids,owner_id,kind,game,created_at) "
                "VALUES (1,10,12,'[11]',2,'game','test',1)"
            )
        self.stack = [
            patch.object(bot.bot, "get_guild", return_value=self.guild),
            patch.object(bot.discord, "CategoryChannel", Category),
            patch.object(bot.discord, "VoiceChannel", Voice),
            patch.object(bot.discord, "TextChannel", Text),
            patch.object(bot, "_send_server_log", new=AsyncMock()),
            patch.object(bot.F, "send_after_action_card", new=AsyncMock()),
        ]
        for item in self.stack:
            item.start()
            self.addCleanup(item.stop)

    def _smart_rows(self):
        with sqlite3.connect(bot.C.DB_FILE) as db:
            room = db.execute(
                "SELECT category_id FROM smart_rooms WHERE guild_id=1 AND category_id=10"
            ).fetchone()
            intent = db.execute(
                "SELECT state,channel_id,attempt_nonce FROM room_instance_intents "
                "WHERE guild_id=1 AND owner_id=2"
            ).fetchone()
        return room, intent

    async def test_smart_extra_channel_fences_delete_without_deleting_any_resource(self):
        extra = Text(13, self.guild, 10)
        self.category.channels.append(extra)
        self.resources[extra.id] = extra
        self.assertFalse(await bot.delete_smart_room(self.smart))
        self.voice.delete.assert_not_awaited()
        self.chat.delete.assert_not_awaited()
        extra.delete.assert_not_awaited()
        self.category.delete.assert_not_awaited()
        room, intent = self._smart_rows()
        self.assertEqual(room, (10,))
        self.assertEqual(intent[0:2], ("delete_unknown", 10))

    async def test_smart_foreign_recorded_channel_fences_all_deletes(self):
        self.chat.guild = SimpleNamespace(id=2)
        self.assertFalse(await bot.delete_smart_room(self.smart))
        self.voice.delete.assert_not_awaited()
        self.chat.delete.assert_not_awaited()
        self.category.delete.assert_not_awaited()
        room, intent = self._smart_rows()
        self.assertEqual(room, (10,))
        self.assertEqual(intent[0:2], ("delete_unknown", 10))

    async def test_smart_partial_failure_keeps_owner_lock_then_resumes_only_remaining_resources(self):
        self.chat.delete.side_effect = OSError("synthetic network interruption")
        self.assertFalse(await bot.delete_smart_room(self.smart))
        self.voice.delete.assert_awaited_once()
        self.chat.delete.assert_awaited_once()
        self.category.delete.assert_not_awaited()
        room, intent = self._smart_rows()
        self.assertEqual(room, (10,))
        self.assertEqual(intent[0:2], ("delete_unknown", 10))
        with self.assertRaisesRegex(room_instances.RoomInstanceConflict, "active or unresolved"):
            room_instances.reserve(
                bot.C.DB_FILE, 1, 2, "Fortnite", channel_count=10,
                max_channels=475, max_active=400,
            )

        self.chat.delete.side_effect = self.chat_delete_success
        self.assertTrue(await bot.delete_smart_room(self.smart))
        self.voice.delete.assert_awaited_once()
        self.assertEqual(self.chat.delete.await_count, 2)
        self.category.delete.assert_awaited_once()
        self.assertEqual(self._smart_rows(), (None, None))
        room_instances.reserve(
            bot.C.DB_FILE, 1, 2, "Fortnite", channel_count=10,
            max_channels=475, max_active=400,
        )

    async def test_smart_already_missing_recorded_channel_is_recovered_idempotently(self):
        self.resources.pop(self.voice.id)
        self.category.channels.remove(self.voice)
        self.assertTrue(await bot.delete_smart_room(self.smart))
        self.voice.delete.assert_not_awaited()
        self.chat.delete.assert_awaited_once()
        self.category.delete.assert_awaited_once()
        self.assertEqual(self._smart_rows(), (None, None))

    async def test_smart_category_delete_failure_can_be_recovered_after_children_are_gone(self):
        self.category.delete.side_effect = OSError("synthetic category timeout")
        self.assertFalse(await bot.delete_smart_room(self.smart))
        self.voice.delete.assert_awaited_once()
        self.chat.delete.assert_awaited_once()
        self.category.delete.assert_awaited_once()
        self.assertEqual(self._smart_rows()[0], (10,))
        self.assertEqual(self._smart_rows()[1][0:2], ("delete_unknown", 10))

        self.category.delete.side_effect = self.category_delete_success
        self.assertTrue(await bot.delete_smart_room(self.smart))
        self.assertEqual(self.category.delete.await_count, 2)
        self.assertEqual(self._smart_rows(), (None, None))

    async def test_smart_new_untracked_channel_after_child_deletion_blocks_category_and_retains_record(self):
        extra = Text(13, self.guild, 10)

        async def add_extra(**_kwargs):
            self.resources.pop(self.chat.id, None)
            self.category.channels.remove(self.chat)
            self.resources[extra.id] = extra
            self.category.channels.append(extra)

        self.chat.delete.side_effect = add_extra
        self.assertFalse(await bot.delete_smart_room(self.smart))
        self.voice.delete.assert_awaited_once()
        self.chat.delete.assert_awaited_once()
        extra.delete.assert_not_awaited()
        self.category.delete.assert_not_awaited()
        room, intent = self._smart_rows()
        self.assertEqual(room, (10,))
        self.assertEqual(intent[0:2], ("delete_unknown", 10))

    async def test_smart_database_finalize_failure_keeps_fence_and_later_recovers(self):
        original = room_instances.record_smart_deleted
        with patch.object(room_instances, "record_smart_deleted", side_effect=sqlite3.OperationalError("synthetic")):
            self.assertFalse(await bot.delete_smart_room(self.smart))
        self.assertEqual(self._smart_rows()[0], (10,))
        self.assertEqual(self._smart_rows()[1][0:2], ("delete_unknown", 10))

        with patch.object(room_instances, "record_smart_deleted", wraps=original):
            self.assertTrue(await bot.delete_smart_room(self.smart))
        self.assertEqual(self._smart_rows(), (None, None))

    async def test_game_unavailable_or_delete_failure_preserves_record(self):
        # إصلاح H6: غياب الكاش وحده لم يعد يُثبت الحذف — الفشل غير المؤكد في fetch يحفظ السجل،
        # بينما تأكيد discord.NotFound يصبح مسارًا كاملًا يُختبر في tests/test_rooms_fixes.py.
        self.resources.pop(self.voice.id)

        async def uncertain_fetch(_channel_id):
            raise OSError("synthetic network interruption")

        self.guild.fetch_channel = uncertain_fetch
        with patch.object(bot, "_gr_delete_db") as remove_record:
            self.assertFalse(await bot.delete_game_room(self.game))
            self.resources[self.voice.id] = self.voice
            self.voice.delete.side_effect = OSError("synthetic failure")
            self.assertFalse(await bot.delete_game_room(self.game))
        remove_record.assert_not_called()
        self.voice.delete.assert_awaited_once()

    async def test_game_db_failure_reports_uncertain_after_discord_delete(self):
        with patch.object(bot, "_gr_delete_db", side_effect=sqlite3.OperationalError("synthetic")):
            self.assertFalse(await bot.delete_game_room(self.game))
        self.voice.delete.assert_awaited_once()
        self.assertNotIn(self.voice.id, bot._GR_DELETING)

    async def test_game_record_deleted_only_after_channel_delete(self):
        order = []

        async def delete(**_kwargs):
            order.append("channel")

        self.voice.delete.side_effect = delete
        remove = MagicMock(side_effect=lambda _cid: order.append("db"))
        with patch.object(bot, "_gr_delete_db", remove):
            self.assertTrue(await bot.delete_game_room(self.game))
        self.assertEqual(order, ["channel", "db"])
