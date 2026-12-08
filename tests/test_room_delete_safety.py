"""Offline safety tests for manual room deletion with synthetic resources."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_dir = tempfile.TemporaryDirectory(prefix='cb-room-delete-')
atexit.register(_dir.cleanup)
os.environ['DB_FILE'] = os.path.join(_dir.name, 'test.db')

bot = importlib.import_module('bot')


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
        self.guild = SimpleNamespace(id=1)
        self.category = Category(10, self.guild)
        self.voice = Voice(11, self.guild, 10)
        self.chat = Text(12, self.guild, 10)
        self.category.channels = [self.voice, self.chat]
        self.resources = {item.id: item for item in (self.category, self.voice, self.chat)}
        self.guild.get_channel = self.resources.get
        self.smart = {'guild_id': 1, 'category_id': 10, 'voice_ids': [11], 'chat_id': 12,
                      'created_at': 1, 'owner_id': 2, 'peak': 0, 'kind': 'general', 'game': 'test'}
        self.game = {'guild_id': 1, 'channel_id': 11, 'owner_id': 2, 'created_at': 1, 'emoji': 'x',
                     'game': 'Valorant', 'mode': 'general', 'peak': 0, 'lfg_msg_id': 0, 'lfg_channel_id': 0}
        self.stack = [patch.object(bot.bot, 'get_guild', return_value=self.guild),
                      patch.object(bot.discord, 'CategoryChannel', Category),
                      patch.object(bot.discord, 'VoiceChannel', Voice),
                      patch.object(bot.discord, 'TextChannel', Text),
                      patch.object(bot, '_send_server_log', new=AsyncMock()),
                      patch.object(bot.F, 'send_after_action_card', new=AsyncMock())]
        for item in self.stack:
            item.start()
            self.addCleanup(item.stop)

    async def test_smart_extra_channel_blocks_every_delete(self):
        extra = Text(13, self.guild, 10)
        self.category.channels.append(extra)
        with patch.object(bot, '_sr_delete') as remove_record:
            self.assertFalse(await bot.delete_smart_room(self.smart))
        remove_record.assert_not_called()
        for channel in (self.voice, self.chat, extra, self.category):
            channel.delete.assert_not_awaited()

    async def test_smart_missing_or_foreign_resources_block_every_delete(self):
        for state in ('missing', 'foreign'):
            with self.subTest(state=state):
                if state == 'missing':
                    self.resources.pop(self.chat.id)
                else:
                    self.resources[self.chat.id] = self.chat
                    self.chat.guild = SimpleNamespace(id=2)
                with patch.object(bot, '_sr_delete') as remove_record:
                    self.assertFalse(await bot.delete_smart_room(self.smart))
                remove_record.assert_not_called()
                self.voice.delete.assert_not_awaited()
                self.chat.delete.assert_not_awaited()
                self.category.delete.assert_not_awaited()

    async def test_smart_partial_failure_keeps_record_and_does_not_delete_category(self):
        self.chat.delete.side_effect = OSError('synthetic network interruption')
        with patch.object(bot, '_sr_delete') as remove_record:
            self.assertFalse(await bot.delete_smart_room(self.smart))
        self.voice.delete.assert_awaited_once()
        self.chat.delete.assert_awaited_once()
        self.category.delete.assert_not_awaited()
        remove_record.assert_not_called()

    async def test_smart_success_deletes_only_recorded_then_record(self):
        with (patch.object(bot, '_sr_delete') as remove_record,
              patch.object(bot, '_sr_title', return_value='synthetic')):
            self.assertTrue(await bot.delete_smart_room(self.smart))
        self.voice.delete.assert_awaited_once()
        self.chat.delete.assert_awaited_once()
        self.category.delete.assert_awaited_once()
        remove_record.assert_called_once_with(10)

    async def test_game_unavailable_or_delete_failure_preserves_record(self):
        self.resources.pop(self.voice.id)
        with patch.object(bot, '_gr_delete_db') as remove_record:
            self.assertFalse(await bot.delete_game_room(self.game))
            self.resources[self.voice.id] = self.voice
            self.voice.delete.side_effect = OSError('synthetic failure')
            self.assertFalse(await bot.delete_game_room(self.game))
        remove_record.assert_not_called()
        self.voice.delete.assert_awaited_once()

    async def test_game_db_failure_reports_uncertain_after_discord_delete(self):
        with patch.object(bot, '_gr_delete_db', side_effect=sqlite3.OperationalError('synthetic')):
            self.assertFalse(await bot.delete_game_room(self.game))
        self.voice.delete.assert_awaited_once()
        self.assertNotIn(self.voice.id, bot._GR_DELETING)

    async def test_game_record_deleted_only_after_channel_delete(self):
        order = []
        async def delete(**_kwargs):
            order.append('channel')
        self.voice.delete.side_effect = delete
        remove = MagicMock(side_effect=lambda _cid: order.append('db'))
        with patch.object(bot, '_gr_delete_db', remove):
            self.assertTrue(await bot.delete_game_room(self.game))
        self.assertEqual(order, ['channel', 'db'])

    async def test_smart_new_untracked_channel_blocks_category_deletion(self):
        extra = Text(13, self.guild, 10)
        async def add_extra(**_kwargs):
            self.category.channels.append(extra)
        self.chat.delete.side_effect = add_extra
        with patch.object(bot, '_sr_delete') as remove_record:
            self.assertFalse(await bot.delete_smart_room(self.smart))
        self.voice.delete.assert_awaited_once()
        self.chat.delete.assert_awaited_once()
        extra.delete.assert_not_awaited()
        self.category.delete.assert_not_awaited()
        remove_record.assert_not_called()
