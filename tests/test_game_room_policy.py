"""Behavioral tests for one shared game room per canonical game."""

import importlib  # Deferred until the synthetic DB path is set.
import asyncio
import atexit
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_TEST_DB_DIR = tempfile.TemporaryDirectory(prefix="cb-game-room-tests-")
os.environ["DB_FILE"] = os.path.join(_TEST_DB_DIR.name, "test.db")
atexit.register(_TEST_DB_DIR.cleanup)

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')
game_room_identity = importlib.import_module('game_room_identity')
game_room_reservations = importlib.import_module('game_room_reservations')


class _FakeGuild:
    def __init__(self, guild_id):
        self.id = guild_id
        self.channels = {}
        self.create_voice_channel = AsyncMock(side_effect=self._create_voice_channel)

    async def _create_voice_channel(self, name, **_kwargs):
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id = 970000000000000000 + len(self.channels) + 1
        channel.name = name
        channel.members = []
        channel.user_limit = 0
        channel.send = AsyncMock(return_value=SimpleNamespace(id=channel.id + 1000))
        channel.edit = AsyncMock()
        self.channels[channel.id] = channel
        return channel

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)


class GameRoomPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guild = _FakeGuild(970000000000000001)
        self._cleanup_guild_rows()
        self.patches = [
            patch.object(bot, "_gr_build_overwrites", return_value={}),
            patch.object(bot, "find_category", return_value=None),
            patch.object(bot, "_gr_apply_status", new_callable=AsyncMock),
            patch.object(bot, "_gr_panel_embed", return_value=discord.Embed(title="test")),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self._cleanup_guild_rows()
        bot._GR_COOLDOWN.clear()

    def _cleanup_guild_rows(self):
        bot._db.execute("DELETE FROM game_rooms WHERE guild_id=?", (self.guild.id,))
        bot._db.execute("DELETE FROM game_room_presets WHERE guild_id=?", (self.guild.id,))
        bot._db.commit()

    @staticmethod
    def _member(user_id, *, voice=None):
        member = SimpleNamespace(
            id=user_id,
            display_name=f"player-{user_id}",
            mention=f"<@{user_id}>",
            voice=voice,
        )
        member.move_to = AsyncMock()
        return member

    async def test_alias_request_reuses_the_existing_canonical_game_room(self):
        first_owner = self._member(970000000000000011)
        requester = self._member(
            970000000000000012,
            voice=SimpleNamespace(channel=SimpleNamespace(id=123)),
        )

        created, error = await bot.create_game_room(
            self.guild, first_owner, "PUBG Mobile", "🪖", "squad", auto_move=False,
        )
        self.assertEqual(error, "")
        reused, error = await bot.create_game_room(
            self.guild, requester, "PUBG: Battlegrounds", "🎮", "duo", auto_move=True,
        )

        self.assertEqual(error, "")
        self.assertEqual(created["channel_id"], reused["channel_id"])
        self.assertEqual(reused["game"], "PUBG Mobile")
        self.assertEqual(reused["mode"], "squad")
        self.assertTrue(reused["reused"])
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)
        requester.move_to.assert_awaited_once_with(
            self.guild.get_channel(created["channel_id"]),
            reason="الانضمام إلى روم اللعبة المشتركة",
        )

    async def test_full_shared_room_rejects_creation_instead_of_making_a_duplicate(self):
        room_owner = self._member(970000000000000021)
        requester = self._member(970000000000000022)
        existing, error = await bot.create_game_room(
            self.guild, room_owner, "Valorant", "🎯", "squad", auto_move=False,
        )
        self.assertEqual(error, "")
        vc = self.guild.get_channel(existing["channel_id"])
        vc.members = [SimpleNamespace(id=970000000000000030 + i, bot=False) for i in range(5)]

        result, error = await bot.create_game_room(
            self.guild, requester, "valorant", "🎮", "general", auto_move=True,
        )

        self.assertIsNone(result)
        self.assertIn("ممتلئة", error)
        self.assertIn(f"<#{existing['channel_id']}>", error)
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)
        requester.move_to.assert_not_awaited()

    async def test_member_already_inside_full_shared_room_can_reuse_it_without_move(self):
        owner = self._member(970000000000000023)
        requester = self._member(
            970000000000000024,
            voice=SimpleNamespace(channel=SimpleNamespace(id=456)),
        )
        room, error = await bot.create_game_room(
            self.guild, owner, "Fortnite", "🛡️", "squad", auto_move=False,
        )
        self.assertEqual(error, "")
        channel = self.guild.get_channel(room["channel_id"])
        channel.members = [
            SimpleNamespace(id=owner.id, bot=False),
            SimpleNamespace(id=requester.id, bot=False),
            SimpleNamespace(id=970000000000000025, bot=False),
            SimpleNamespace(id=970000000000000026, bot=False),
        ]

        reused, error = await bot.create_game_room(
            self.guild, requester, "Fortnite", "🎮", "general", auto_move=True,
        )

        self.assertEqual(error, "")
        self.assertEqual(reused["channel_id"], room["channel_id"])
        self.assertTrue(reused["reused"])
        requester.move_to.assert_not_awaited()
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)

    async def test_room_filling_during_move_reports_full_without_creating_duplicate(self):
        owner = self._member(970000000000000027)
        requester = self._member(
            970000000000000028,
            voice=SimpleNamespace(channel=SimpleNamespace(id=789)),
        )
        room, error = await bot.create_game_room(
            self.guild, owner, "Fortnite", "🛡️", "squad", auto_move=False,
        )
        self.assertEqual(error, "")
        channel = self.guild.get_channel(room["channel_id"])
        channel.members = [
            SimpleNamespace(id=970000000000000029 + i, bot=False)
            for i in range(3)
        ]

        async def fill_last_slot_then_reject_move(destination, **_kwargs):
            self.assertIs(destination, channel)
            channel.members.append(SimpleNamespace(id=970000000000000039, bot=False))
            raise RuntimeError("the last slot was taken")

        requester.move_to.side_effect = fill_last_slot_then_reject_move
        result, error = await bot.create_game_room(
            self.guild, requester, "Fortnite", "🎮", "trio", auto_move=True,
        )

        self.assertIsNone(result)
        self.assertIn("امتلأت أثناء الانضمام", error)
        self.assertIn(f"<#{room['channel_id']}>", error)
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)

    async def test_concurrent_requests_for_same_game_cannot_create_duplicate_channels(self):
        creator = self._member(970000000000000041)
        concurrent_requester = self._member(970000000000000042)
        started = asyncio.Event()
        release = asyncio.Event()
        original_create = self.guild._create_voice_channel

        async def delayed_create(name, **kwargs):
            started.set()
            await release.wait()
            return await original_create(name, **kwargs)

        self.guild.create_voice_channel = AsyncMock(side_effect=delayed_create)
        first_task = asyncio.create_task(bot.create_game_room(
            self.guild, creator, "Fortnite", "🛡️", "squad", auto_move=False,
        ))
        await started.wait()
        second_task = asyncio.create_task(bot.create_game_room(
            self.guild, concurrent_requester, "FORTNITE", "🎮", "trio", auto_move=False,
        ))
        await asyncio.sleep(0)
        release.set()
        (first, first_error), (second, second_error) = await asyncio.gather(
            first_task, second_task,
        )

        self.assertEqual(first_error, "")
        self.assertIsNone(second)
        self.assertIn("قيد الإنشاء", second_error)
        self.assertEqual(first["game"], "Fortnite")
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)

        later, later_error = await bot.create_game_room(
            self.guild, concurrent_requester, "Fortnite", "🛡️", "trio", auto_move=False,
        )
        self.assertEqual(later_error, "")
        self.assertEqual(later["channel_id"], first["channel_id"])
        self.assertTrue(later["reused"])
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)

    async def test_missing_cached_room_keeps_record_and_refuses_replacement(self):
        owner = self._member(970000000000000071)
        room, error = await bot.create_game_room(self.guild, owner, "Valorant", "🎯", "general", auto_move=False)
        self.assertEqual(error, "")
        self.guild.channels.pop(room["channel_id"])
        requester = self._member(970000000000000072)
        new_room, error = await bot.create_game_room(self.guild, requester, "Valorant", "🎯", "general", auto_move=False)
        self.assertIsNone(new_room)
        self.assertIn("غير متاحة", error)
        self.assertIsNotNone(bot._gr_row(room["channel_id"]))
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)

    async def test_duplicate_records_refuse_auto_reuse_or_move(self):
        owner = self._member(970000000000000073)
        room, error = await bot.create_game_room(self.guild, owner, "Valorant", "🎯", "general", auto_move=False)
        self.assertEqual(error, "")
        duplicate = dict(room)
        duplicate["channel_id"] += 1
        duplicate["owner_id"] += 1
        bot._gr_save(duplicate)
        requester = self._member(970000000000000074, voice=SimpleNamespace(channel=SimpleNamespace(id=9)))
        reused, error = await bot.create_game_room(self.guild, requester, "Valorant", "🎯", "general")
        self.assertIsNone(reused)
        self.assertIn("متعددة", error)
        requester.move_to.assert_not_awaited()
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)
        self.assertIsNotNone(bot._gr_row(duplicate["channel_id"]))

    async def test_auto_detect_menu_renames_the_room_without_referencing_missing_slot(self):
        owner = self._member(970000000000000051)
        room, error = await bot.create_game_room(
            self.guild, owner, "Valorant", "🎯", "squad", auto_move=False,
        )
        self.assertEqual(error, "")
        channel = self.guild.get_channel(room["channel_id"])
        channel.mention = f"<#{channel.id}>"
        self.guild.get_member = lambda _user_id: owner
        interaction = SimpleNamespace(
            guild=self.guild,
            user=owner,
            channel=channel,
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        view = bot.GameRoomPanelView()
        select = next(
            item for item in view.children if item.custom_id == "grp_more"
        )
        select._values = ["detect_game"]

        with (
            patch.object(bot, "_gr_detect_member_game", return_value=("🎯", "Valorant")),
            patch.object(bot, "_gr_refresh_panel", new_callable=AsyncMock),
        ):
            await select.callback(interaction)

        channel.edit.assert_awaited_once()
        self.assertTrue(channel.edit.await_args.kwargs["name"])
        self.assertEqual(channel.edit.await_args.kwargs["reason"], "auto-detect game rename")
        interaction.followup.send.assert_awaited_once()

    async def test_join_to_play_prefers_the_detected_games_shared_room_over_owner_old_room(self):
        returning_player = self._member(
            970000000000000061,
            voice=SimpleNamespace(channel=SimpleNamespace(id=456)),
        )
        returning_player.guild = self.guild
        other_owner = self._member(970000000000000062)
        owned_room, owned_error = await bot.create_game_room(
            self.guild, returning_player, "Valorant", "🎯", "squad", auto_move=False,
        )
        shared_room, shared_error = await bot.create_game_room(
            self.guild, other_owner, "Fortnite", "🛡️", "squad", auto_move=False,
        )
        self.assertEqual(owned_error, "")
        self.assertEqual(shared_error, "")

        with patch.object(
            bot, "_gr_detect_member_game", return_value=("🛡️", "Fortnite"),
        ):
            await bot.handle_game_join_voice(returning_player, SimpleNamespace())

        returning_player.move_to.assert_awaited_once_with(
            self.guild.get_channel(shared_room["channel_id"]),
            reason="الانضمام إلى روم اللعبة المشتركة",
        )
        self.assertNotEqual(owned_room["channel_id"], shared_room["channel_id"])


if __name__ == "__main__":
    unittest.main()


class GameRoomAuditCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_audit_is_ephemeral_read_only_and_warns_on_incomplete(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=8),
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(game_room_identity, 'read_report',
                           return_value=({(8, 'valorant'): [(1, 'Valorant'), (2, 'VALORANT')]},
                                         [(8, 3, 'Unknown')], True, {1: ['Valorant', 'Unknown']})),
              patch.object(bot, 'delete_game_room', new=AsyncMock()) as delete,
              patch.object(bot, 'create_game_room', new=AsyncMock()) as create):
            await bot.game_room_audit_cmd.callback(interaction)
        delete.assert_not_awaited()
        create.assert_not_awaited()
        sent = interaction.followup.send.await_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertFalse(sent.kwargs['allowed_mentions'].everyone)
        self.assertIn('مقطوع', sent.args[0])
        self.assertIn('لا نفحص', sent.args[0])
        self.assertIn('سجلات لنفس القناة', sent.args[0])


class ReservationCreationPolicyTests(GameRoomPolicyTests):
    async def test_reservation_enabled_rejects_unknown_and_missing_schema_without_creation(self):
        owner = self._member(970000000000000011)
        with patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True):
            room, error = await bot.create_game_room(self.guild, owner, 'Some Unknown Game', '🎮', 'general', auto_move=False)
            self.assertIsNone(room)
            self.assertIn('غير معروفة', error)
            with patch.object(game_room_reservations, 'reserve_reviewed', side_effect=sqlite3.OperationalError('missing')):
                room, error = await bot.create_game_room(self.guild, owner, 'Valorant', '🎮', 'general', auto_move=False)
        self.assertIsNone(room)
        self.assertIn('مراجعة', error)
        self.guild.create_voice_channel.assert_not_awaited()

    async def test_uncertain_discord_create_keeps_reservation_and_does_not_record(self):
        owner = self._member(970000000000000011)
        self.guild.create_voice_channel.side_effect = OSError('network failed')
        with (patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(game_room_reservations, 'reserve_reviewed', return_value='a'*32) as reserve,
              patch.object(game_room_reservations, 'begin_guarded_create'),
              patch.object(game_room_reservations, 'record_created') as record):
            room, error = await bot.create_game_room(self.guild, owner, 'Valorant', '🎮', 'general', auto_move=False)
        self.assertIsNone(room)
        self.assertIn('غير مؤكدة', error)
        reserve.assert_called_once()
        record.assert_not_called()
        self.guild.create_voice_channel.assert_awaited_once()

    async def test_failed_atomic_record_never_deletes_or_retries_created_channel(self):
        owner = self._member(970000000000000011)
        with (patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(game_room_reservations, 'reserve_reviewed', return_value='a'*32),
              patch.object(game_room_reservations, 'begin_guarded_create'),
              patch.object(game_room_reservations, 'record_created', side_effect=sqlite3.OperationalError('synthetic'))):
            room, error = await bot.create_game_room(self.guild, owner, 'Valorant', '🎮', 'general', auto_move=False)
        self.assertIsNone(room)
        self.assertIn('غير مؤكدة', error)
        self.guild.create_voice_channel.assert_awaited_once()
        channel = next(iter(self.guild.channels.values()))
        channel.delete.assert_not_called()

    async def test_reservation_backed_success_and_reuse_on_synthetic_database(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory(prefix='cb-integrated-room-') as root:
            path = os.path.join(root, 'synthetic.db')
            conn = sqlite3.connect(path)
            self.addCleanup(conn.close)
            for name in ('game_rooms', 'game_room_presets'):
                ddl = bot._db.execute('SELECT sql FROM sqlite_master WHERE type=? AND name=?', ('table', name)).fetchone()[0]
                conn.execute(ddl)
            migration = Path(__file__).resolve().parents[1] / 'migrations/phase2_room_reservations.sql'
            conn.executescript(migration.read_text(encoding='utf-8'))
            conn.executescript((migration.parent / 'phase8_room_recovery.sql').read_text(encoding='utf-8'))
            owner = self._member(970000000000000011)
            other = self._member(970000000000000012)
            with (patch.object(bot, '_db', conn), patch.object(bot.C, 'DB_FILE', path),
                  patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True)):
                created, error = await bot.create_game_room(self.guild, owner, 'Valorant', '🎮', 'general', auto_move=False)
                self.assertEqual(error, '')
                self.assertIsNotNone(created)
                reused, error = await bot.create_game_room(self.guild, other, 'valorant', '🎮', 'general', auto_move=False)
                self.assertEqual(error, '')
                self.assertEqual(created['channel_id'], reused['channel_id'])
                self.assertTrue(reused['reused'])
                self.assertEqual(conn.execute('SELECT count(*) FROM game_rooms').fetchone()[0], 1)
                self.assertEqual(conn.execute('SELECT state,channel_id FROM game_room_reservations').fetchone(),
                                 ('recorded', created['channel_id']))
            self.guild.create_voice_channel.assert_awaited_once()

    async def test_legacy_canonicalization_cannot_merge_distinct_known_games(self):
        owner = self._member(970000000000000011)
        with patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True):
            room, error = await bot.create_game_room(self.guild, owner, 'PUBG: Battlegrounds', '🎮', 'general', auto_move=False)
        self.assertIsNone(room)
        self.assertIn('ملتبسة', error)
        self.guild.create_voice_channel.assert_not_awaited()

    async def test_persistent_reservation_blocks_retry_after_uncertain_create(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory(prefix='cb-integrated-uncertain-') as root:
            path = os.path.join(root, 'synthetic.db')
            conn = sqlite3.connect(path)
            self.addCleanup(conn.close)
            for name in ('game_rooms', 'game_room_presets'):
                ddl = bot._db.execute('SELECT sql FROM sqlite_master WHERE type=? AND name=?', ('table', name)).fetchone()[0]
                conn.execute(ddl)
            migration = Path(__file__).resolve().parents[1] / 'migrations/phase2_room_reservations.sql'
            conn.executescript(migration.read_text(encoding='utf-8'))
            conn.executescript((migration.parent / 'phase8_room_recovery.sql').read_text(encoding='utf-8'))
            self.guild.create_voice_channel.side_effect = OSError('synthetic disconnect')
            owner = self._member(970000000000000011)
            with (patch.object(bot, '_db', conn), patch.object(bot.C, 'DB_FILE', path),
                  patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True)):
                first, error = await bot.create_game_room(self.guild, owner, 'Valorant', '🎮', 'general', auto_move=False)
                self.assertIsNone(first)
                self.assertIn('غير مؤكدة', error)
                second, error = await bot.create_game_room(self.guild, owner, 'Valorant', '🎮', 'general', auto_move=False)
                self.assertIsNone(second)
                self.assertIn('مراجعة', error)
                self.assertEqual(conn.execute('SELECT state FROM game_room_reservations').fetchone(), ('reserved',))
            self.guild.create_voice_channel.assert_awaited_once()
