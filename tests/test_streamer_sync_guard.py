"""Synthetic, offline tests of fail-closed creator channel sync."""
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix='cb-streamer-guard-')
atexit.register(_dir.cleanup)
os.environ['DB_FILE'] = os.path.join(_dir.name, 'test.db')

import bot


class StreamerSyncGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.guild_id = 880001
        self.user_id = 880002
        self.category_id = 880003
        self.channel_id = 880004
        bot._db.execute('DELETE FROM streamer_channels WHERE guild_id=?', (self.guild_id,))
        bot._db.execute('DELETE FROM streamers WHERE guild_id=?', (self.guild_id,))
        bot._db.commit()
        self.addCleanup(self.cleanup_rows)

    def cleanup_rows(self):
        bot._db.execute('DELETE FROM streamer_channels WHERE guild_id=?', (self.guild_id,))
        bot._db.execute('DELETE FROM streamers WHERE guild_id=?', (self.guild_id,))
        bot._db.commit()

    async def test_bad_metadata_never_touches_discord_or_database(self):
        for raw in ('{bad', 'null', '{"twitch":"one","twitch":"two"}', '{"future_platform":"x"}'):
            with self.subTest(raw=raw):
                bot._db.execute('INSERT OR REPLACE INTO streamers(guild_id,user_id,platforms,category_id) VALUES(?,?,?,?)',
                                (self.guild_id, self.user_id, raw, self.category_id))
                bot._db.commit()
                guild = SimpleNamespace(id=self.guild_id, get_member=AsyncMock(), create_category=AsyncMock())
                with patch.object(bot, '_archive_streamer_channel', new=AsyncMock()) as archive:
                    errors = await bot._sync_streamer_platform_channels(guild, self.user_id)
                self.assertTrue(errors)
                guild.get_member.assert_not_called()
                guild.create_category.assert_not_awaited()
                archive.assert_not_awaited()
                self.assertEqual(bot._db.execute('SELECT platforms,category_id FROM streamers WHERE guild_id=? AND user_id=?',
                                                 (self.guild_id, self.user_id)).fetchone(), (raw, self.category_id))

    async def test_automatic_retirement_disabled_leaves_old_channel_and_reference(self):
        class Category:
            def __init__(self, name):
                self.id = 880003
                self.name = name
                self.overwrites = {}
                self.text_channels = []
                self.channels = []
        class Text:
            def __init__(self):
                self.id = 880004
                self.category_id = 880003
        member = SimpleNamespace(id=self.user_id, name='Creator', display_name='Creator')
        category = Category(bot._creator_category_name(member, self.user_id))
        channel = Text()
        category.text_channels.append(channel)
        guild = SimpleNamespace(id=self.guild_id, get_channel=lambda key: {category.id: category, channel.id: channel}.get(key),
                                get_member=lambda key: member, categories=[category], text_channels=[channel])
        bot._db.execute('INSERT INTO streamers(guild_id,user_id,platforms,category_id,ch_live) VALUES(?,?,?,?,?)',
                        (self.guild_id, self.user_id, '{}', self.category_id, self.channel_id))
        bot._db.execute("INSERT INTO streamer_channels VALUES(?,?,'twitch','live',?,1)",
                        (self.guild_id, self.user_id, self.channel_id))
        bot._db.commit()
        with (patch.object(bot.discord, 'CategoryChannel', Category), patch.object(bot.discord, 'TextChannel', Text),
              patch.object(bot, 'stream_channel_ows', return_value={}),
              patch.object(bot, '_archive_streamer_channel', new=AsyncMock()) as archive):
            errors = await bot._sync_streamer_platform_channels(guild, self.user_id, member)
        archive.assert_not_awaited()
        self.assertTrue(any('مراجعة' in error for error in errors))
        self.assertEqual(bot._db.execute('SELECT channel_id,active FROM streamer_channels WHERE guild_id=? AND user_id=?',
                                         (self.guild_id, self.user_id)).fetchone(), (self.channel_id, 1))
        self.assertEqual(bot._db.execute('SELECT category_id,ch_live FROM streamers WHERE guild_id=? AND user_id=?',
                                         (self.guild_id, self.user_id)).fetchone(), (self.category_id, self.channel_id))

    async def test_invisible_recorded_category_or_channel_blocks_replacement(self):
        class Category:
            id = 880003
        for category_id, channel_id in ((self.category_id, None), (None, self.channel_id)):
            with self.subTest(category=bool(category_id)):
                bot._db.execute('INSERT OR REPLACE INTO streamers(guild_id,user_id,platforms,category_id,ch_live) '
                                'VALUES(?,?,?,?,?)', (self.guild_id, self.user_id, '{}', category_id, channel_id))
                bot._db.commit()
                guild = SimpleNamespace(id=self.guild_id, get_channel=lambda _key: None,
                                        create_category=AsyncMock(), get_member=AsyncMock())
                with (patch.object(bot.discord, 'CategoryChannel', Category),
                      patch.object(bot, '_archive_streamer_channel', new=AsyncMock()) as archive):
                    errors = await bot._sync_streamer_platform_channels(guild, self.user_id)
                self.assertTrue(errors)
                guild.create_category.assert_not_awaited()
                guild.get_member.assert_not_called()
                archive.assert_not_awaited()
                self.assertEqual(bot._db.execute('SELECT category_id,ch_live FROM streamers WHERE guild_id=? AND user_id=?',
                                                 (self.guild_id, self.user_id)).fetchone(), (category_id, channel_id))

    async def test_legacy_category_is_not_archived_or_deleted(self):
        class Category:
            def __init__(self, identifier, name):
                self.id = identifier
                self.name = name
                self.overwrites = {}
                self.text_channels = []
                self.channels = []
                self.delete = AsyncMock()
        member = SimpleNamespace(id=self.user_id, name='Creator', display_name='Creator')
        old = Category(self.category_id, bot.C.CAT_STREAMS)
        target = Category(880005, bot._creator_category_name(member, self.user_id))
        guild = SimpleNamespace(id=self.guild_id, get_channel=lambda key: {old.id: old, target.id: target}.get(key),
                                categories=[old, target], text_channels=[])
        bot._db.execute('INSERT INTO streamers(guild_id,user_id,platforms,category_id) VALUES(?,?,?,?)',
                        (self.guild_id, self.user_id, '{}', self.category_id))
        bot._db.commit()
        with (patch.object(bot.discord, 'CategoryChannel', Category),
              patch.object(bot, 'find_category', return_value=target),
              patch.object(bot, 'stream_channel_ows', return_value={}),
              patch.object(bot, '_archive_streamer_channel', new=AsyncMock()) as archive):
            errors = await bot._sync_streamer_platform_channels(guild, self.user_id, member)
        self.assertTrue(any('القسم القديم' in error for error in errors))
        old.delete.assert_not_awaited()
        archive.assert_not_awaited()
        self.assertEqual(bot._db.execute('SELECT category_id FROM streamers WHERE guild_id=? AND user_id=?',
                                         (self.guild_id, self.user_id)).fetchone()[0], self.category_id)
