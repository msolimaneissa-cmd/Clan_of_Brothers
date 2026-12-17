"""Synthetic, offline tests of fail-closed creator channel sync."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix='cb-streamer-guard-')
atexit.register(_dir.cleanup)
os.environ['DB_FILE'] = os.path.join(_dir.name, 'test.db')

bot = importlib.import_module('bot')
bot._db.executescript(Path('migrations/phase15_streamer_effect_intents.sql').read_text(encoding='utf-8'))


class StreamerSyncGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.guild_id = 880001
        self.user_id = 880002
        self.category_id = 880003
        self.channel_id = 880004
        bot._db.execute('DELETE FROM streamer_effect_intents WHERE guild_id=?', (self.guild_id,))
        bot._db.execute('DELETE FROM streamer_channels WHERE guild_id=?', (self.guild_id,))
        bot._db.execute('DELETE FROM streamers WHERE guild_id=?', (self.guild_id,))
        bot._db.commit()
        self.addCleanup(self.cleanup_rows)

    def cleanup_rows(self):
        bot._db.execute('DELETE FROM streamer_effect_intents WHERE guild_id=?', (self.guild_id,))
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

    async def test_ambiguous_channel_candidates_never_edited_or_replaced(self):
        class Category:
            def __init__(self, name):
                self.id = 880003
                self.name = name
                self.overwrites = {}
                self.text_channels = []
                self.channels = []
                self.edit = AsyncMock()
                self.create_text_channel = AsyncMock()
        class Text:
            def __init__(self, identifier, name, topic):
                self.id, self.name, self.topic = identifier, name, topic
                self.category_id = 880003
                self.overwrites = {}
                self.edit = AsyncMock()
        member = SimpleNamespace(id=self.user_id, name='Creator', display_name='Creator')
        name = bot._creator_platform_channel_name('twitch', 'live')
        marker = f'creator_id={self.user_id};platform=twitch;kind=live'
        for scenario in ('duplicate_marker', 'unmarked_name', 'marker_suffix', 'other_owner', 'other_legacy_owner', 'wrong_saved_marker'):
            with self.subTest(scenario=scenario):
                bot._db.execute('DELETE FROM streamer_channels WHERE guild_id=?', (self.guild_id,))
                bot._db.execute('DELETE FROM streamers WHERE guild_id=?', (self.guild_id,))
                category = Category(bot._creator_category_name(member, self.user_id))
                one = Text(880004, name, f'Creator Channels • {marker}')
                channels = [one]
                if scenario == 'duplicate_marker':
                    channels.append(Text(880005, 'other', marker))
                elif scenario == 'unmarked_name':
                    one.topic = ''
                elif scenario == 'marker_suffix':
                    one.topic = marker + '-extra'
                elif scenario == 'other_owner':
                    bot._db.execute("INSERT INTO streamer_channels VALUES(?,?,'twitch','live',?,1)",
                                    (self.guild_id, self.user_id + 10, one.id))
                elif scenario == 'other_legacy_owner':
                    bot._db.execute('INSERT INTO streamers(guild_id,user_id,platforms,ch_live) VALUES(?,?,?,?)',
                                    (self.guild_id, self.user_id + 10, '{}', one.id))
                elif scenario == 'wrong_saved_marker':
                    one.topic = 'Creator Channels • creator_id=other;platform=twitch;kind=live'
                    bot._db.execute("INSERT INTO streamer_channels VALUES(?,?,'twitch','live',?,1)",
                                    (self.guild_id, self.user_id, one.id))
                category.text_channels.extend(channels)
                bot._db.execute('INSERT INTO streamers(guild_id,user_id,platforms,category_id,ch_live) VALUES(?,?,?,?,?)',
                                (self.guild_id, self.user_id, '{"twitch":"handle"}', category.id,
                                 one.id if scenario == 'wrong_saved_marker' else None))
                bot._db.commit()
                lookup = {category.id: category, **{item.id: item for item in channels}}
                guild = SimpleNamespace(id=self.guild_id, get_channel=lookup.get, categories=[category], text_channels=channels)
                with (patch.object(bot.discord, 'CategoryChannel', Category), patch.object(bot.discord, 'TextChannel', Text),
                      patch.object(bot, 'stream_channel_ows', return_value={})):
                    errors = await bot._sync_streamer_platform_channels(guild, self.user_id, member)
                self.assertTrue(any('ملتبس' in error for error in errors), errors)
                category.create_text_channel.assert_not_awaited()
                for item in channels:
                    item.edit.assert_not_awaited()
                self.assertEqual(bot._db.execute('SELECT ch_live FROM streamers WHERE guild_id=? AND user_id=?',
                                                 (self.guild_id, self.user_id)).fetchone()[0],
                                 one.id if scenario == 'wrong_saved_marker' else None)

    async def test_duplicate_categories_block_all_discord_changes(self):
        class Category:
            def __init__(self, identifier, name):
                self.id, self.name = identifier, name
                self.edit = AsyncMock()
        member = SimpleNamespace(id=self.user_id, name='Creator', display_name='Creator')
        name = bot._creator_category_name(member, self.user_id)
        categories = [Category(880003, name), Category(880005, name)]
        bot._db.execute('INSERT INTO streamers(guild_id,user_id,platforms) VALUES(?,?,?)',
                        (self.guild_id, self.user_id, '{}'))
        bot._db.commit()
        guild = SimpleNamespace(id=self.guild_id, categories=categories, text_channels=[],
                                get_channel=lambda _id: None, create_category=AsyncMock())
        with (patch.object(bot.discord, 'CategoryChannel', Category),
              patch.object(bot, 'find_category', return_value=categories[0])):
            errors = await bot._sync_streamer_platform_channels(guild, self.user_id, member)
        self.assertTrue(any('متكررة' in error for error in errors))
        guild.create_category.assert_not_awaited()
        for category in categories:
            category.edit.assert_not_awaited()

    async def test_unique_exact_marker_can_be_adopted_without_replacement(self):
        class Category:
            def __init__(self, name):
                self.id, self.name, self.overwrites = 880003, name, {}
                self.text_channels = []
                self.channels = []
                self.create_text_channel = AsyncMock()
        class Text:
            def __init__(self):
                self.id = 880004
                self.name = bot._creator_platform_channel_name('twitch', 'live')
                self.topic = f'Creator Channels • creator_id={880002};platform=twitch;kind=live'
                self.category_id = 880003
                self.overwrites = {}
                self.slowmode_delay = 0
                self.edit = AsyncMock()
        member = SimpleNamespace(id=self.user_id, name='Creator', display_name='Creator')
        category = Category(bot._creator_category_name(member, self.user_id))
        channel = Text()
        category.text_channels.append(channel)
        guild = SimpleNamespace(id=self.guild_id, categories=[category], text_channels=[channel],
                                get_channel={category.id: category, channel.id: channel}.get)
        bot._db.execute('INSERT INTO streamers(guild_id,user_id,platforms,category_id) VALUES(?,?,?,?)',
                        (self.guild_id, self.user_id, '{"twitch":"handle"}', category.id))
        bot._db.commit()
        with (patch.object(bot.discord, 'CategoryChannel', Category), patch.object(bot.discord, 'TextChannel', Text),
              patch.object(bot, 'stream_channel_ows', return_value={}),
              patch.object(bot, '_order_channels', new=AsyncMock())):
            errors = await bot._sync_streamer_platform_channels(guild, self.user_id, member)
        self.assertEqual(errors, [])
        category.create_text_channel.assert_not_awaited()
        channel.edit.assert_not_awaited()
        self.assertEqual(bot._db.execute('SELECT channel_id,active FROM streamer_channels WHERE guild_id=? AND user_id=?',
                                         (self.guild_id, self.user_id)).fetchone(), (channel.id, 1))


class StreamerRenameTests(unittest.IsolatedAsyncioTestCase):
    async def test_display_name_change_reuses_recorded_creator_category(self):
        from db import streamer_hub_sync

        guild_id, user_id, category_id = 881001, 881002, 881003
        old_member = SimpleNamespace(id=user_id, name='old', display_name='old')
        new_member = SimpleNamespace(id=user_id, name='new', display_name='new')

        class Category:
            def __init__(self):
                self.id = category_id
                self.name = bot._creator_category_name(old_member, user_id)
                self.overwrites = {}
                self.text_channels = []
                self.channels = []
                self.edit = AsyncMock(side_effect=self.change)
            async def change(self, **kwargs):
                self.name = kwargs.get('name', self.name)
                self.overwrites = kwargs.get('overwrites', self.overwrites)
                return self

        category = Category()
        guild = SimpleNamespace(id=guild_id, categories=[category], text_channels=[],
                                get_channel=lambda cid: category if cid == category_id else None,
                                create_category=AsyncMock())
        bot._db.execute('INSERT INTO streamers(guild_id,user_id,platforms,category_id) VALUES(?,?,?,?)',
                        (guild_id, user_id, '{}', category_id))
        bot._db.commit()
        try:
            with (patch.object(bot.discord, 'CategoryChannel', Category),
                  patch.object(bot, 'stream_channel_ows', return_value={})):
                errors = await bot._sync_streamer_platform_channels(guild, user_id, new_member)
            self.assertEqual(errors, [])
            guild.create_category.assert_not_awaited()
            category.edit.assert_awaited_once()
            self.assertEqual(category.name, bot._creator_category_name(new_member, user_id))
            self.assertEqual(bot._db.execute('SELECT category_id FROM streamers WHERE guild_id=? AND user_id=?',
                                             (guild_id, user_id)).fetchone()[0], category_id)
            self.assertFalse(streamer_hub_sync.creator_blocked(bot.C.DB_FILE, guild_id, user_id))
        finally:
            bot._db.execute('DELETE FROM streamer_effect_intents WHERE guild_id=?', (guild_id,))
            bot._db.execute('DELETE FROM streamers WHERE guild_id=?', (guild_id,))
            bot._db.commit()


    async def test_display_name_collision_never_renames_or_creates(self):
        guild_id, user_id = 881101, 881102
        new_member = SimpleNamespace(id=user_id, name='new', display_name='new')

        class Category:
            def __init__(self, cid, name):
                self.id, self.name = cid, name
                self.edit = AsyncMock()

        old = Category(881103, bot._creator_category_name(
            SimpleNamespace(name='old', display_name='old'), user_id))
        conflicting = Category(881104, bot._creator_category_name(new_member, user_id))
        guild = SimpleNamespace(id=guild_id, categories=[old, conflicting],
                                get_channel=lambda cid: old if cid == old.id else None,
                                create_category=AsyncMock())
        bot._db.execute('INSERT INTO streamers(guild_id,user_id,platforms,category_id) VALUES(?,?,?,?)',
                        (guild_id, user_id, '{}', old.id))
        bot._db.commit()
        try:
            with patch.object(bot.discord, 'CategoryChannel', Category):
                errors = await bot._sync_streamer_platform_channels(guild, user_id, new_member)
            self.assertTrue(any('لم نغيّر الأقسام' in error for error in errors))
            old.edit.assert_not_awaited()
            conflicting.edit.assert_not_awaited()
            guild.create_category.assert_not_awaited()
        finally:
            bot._db.execute('DELETE FROM streamers WHERE guild_id=?', (guild_id,))
            bot._db.commit()
