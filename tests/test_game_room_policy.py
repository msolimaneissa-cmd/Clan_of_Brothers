"""Synthetic integration tests for isolated, owner-scoped team rooms."""

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import bot
import config as C
import game_room_identity
from db import room_instances
from db.schema import initialize_schema


class _FakeGuild:
    def __init__(self, guild_id):
        self.id = guild_id
        self.unavailable = False
        self.channels = {}
        self.category = SimpleNamespace(id=guild_id + 100, name=C.CAT_GAMING)
        self.create_voice_channel = AsyncMock(side_effect=self._create_voice_channel)

    async def _create_voice_channel(self, name, **_kwargs):
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id = 970000000000000000 + len(self.channels) + 1
        channel.guild = self
        channel.name = name
        channel.mention = f"<#{channel.id}>"
        channel.members = []
        channel.user_limit = _kwargs.get("user_limit") or 0
        channel.send = AsyncMock(return_value=SimpleNamespace(id=channel.id + 1000))
        channel.edit = AsyncMock()
        channel.delete = AsyncMock()
        self.channels[channel.id] = channel
        return channel

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)


def _member(user_id, *, voice=None):
    member = SimpleNamespace(
        id=user_id,
        display_name=f"player-{user_id}",
        mention=f"<@{user_id}>",
        voice=voice,
        bot=False,
    )
    member.move_to = AsyncMock()
    return member


class GameRoomPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="cb-team-room-tests-")
        self.db_path = Path(self._temp.name) / "rooms.sqlite3"
        with sqlite3.connect(self.db_path) as db:
            initialize_schema(db, {})
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.guild = _FakeGuild(970000000000000001)
        self.patches = [
            patch.object(bot, "_db", self.db),
            patch.object(bot.C, "DB_FILE", str(self.db_path)),
            patch.object(bot.C, "GAME_ROOM_COOLDOWN", 0),
            patch.object(bot.C, "LFG_NOTIFICATIONS_ENABLED", False),
            patch.object(bot, "find_category", return_value=self.guild.category),
            patch.object(bot, "_gr_build_overwrites", return_value={}),
            patch.object(bot, "_gr_apply_status", new=AsyncMock()),
            patch.object(bot, "_gr_panel_embed", return_value=discord.Embed(title="test")),
            patch.object(bot._rooms_subsystem.components, "_notify_room_open_lfg", new=AsyncMock()),
        ]
        for item in self.patches:
            item.start()
        bot._GR_COOLDOWN.clear()
        bot._USER_CREATE_INFLIGHT.clear()
        bot._GR_DELETING.clear()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.db.close()
        self._temp.cleanup()
        bot._GR_COOLDOWN.clear()
        bot._USER_CREATE_INFLIGHT.clear()
        bot._GR_DELETING.clear()

    async def _create(self, owner, game="Valorant", *, mode="general", **kwargs):
        return await bot.create_game_room(
            self.guild, owner, game, "🎮", mode, auto_move=False, **kwargs,
        )

    async def test_different_owners_create_independent_rooms_for_the_same_game(self):
        first_owner = _member(970000000000000011)
        second_owner = _member(970000000000000012)

        first, first_error = await self._create(first_owner, "PUBG Mobile", mode="squad")
        second, second_error = await self._create(
            second_owner, "PUBG: Battlegrounds", mode="duo")

        self.assertEqual(first_error, "")
        self.assertEqual(second_error, "")
        self.assertEqual(first["game"], "PUBG Mobile")
        self.assertEqual(second["game"], "PUBG: Battlegrounds")
        self.assertNotEqual(first["channel_id"], second["channel_id"])
        self.assertEqual(self.guild.create_voice_channel.await_count, 2)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute(
                "SELECT game_rooms.owner_id,game_rooms.game,room_instance_intents.state "
                "FROM game_rooms JOIN room_instance_intents USING (guild_id,owner_id) "
                "ORDER BY game_rooms.owner_id"
            ).fetchall(), [
                (first_owner.id, "PUBG Mobile", "recorded"),
                (second_owner.id, "PUBG: Battlegrounds", "recorded"),
            ])

    async def test_one_owner_cannot_create_a_second_room_even_for_another_game(self):
        owner = _member(970000000000000021)
        first, error = await self._create(owner, "Valorant")
        self.assertEqual(error, "")

        second, error = await self._create(owner, "Minecraft")

        self.assertIsNone(second)
        self.assertIn("لم ننشئ غرفة مكررة", error)
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute(
                "SELECT owner_id,channel_id FROM game_rooms"
            ).fetchall(), [(owner.id, first["channel_id"])])

    async def test_channel_name_and_capacity_are_chosen_before_creation(self):
        owner = _member(970000000000000031)
        owner.display_name = "A Player"

        room, error = await self._create(
            owner, "A custom game", mode="trio", name_style="owner")

        self.assertEqual(error, "")
        channel = self.guild.get_channel(room["channel_id"])
        self.assertIn("room-a-player", channel.name)
        self.assertEqual(channel.user_limit, 3)
        self.assertEqual(room["limit_n"], 3)

    async def test_concurrent_same_owner_attempts_have_one_discord_create(self):
        owner = _member(970000000000000041)
        started = asyncio.Event()
        release = asyncio.Event()
        original_create = self.guild._create_voice_channel

        async def delayed_create(name, **kwargs):
            started.set()
            await release.wait()
            return await original_create(name, **kwargs)

        self.guild.create_voice_channel = AsyncMock(side_effect=delayed_create)
        first_task = asyncio.create_task(self._create(owner, "Fortnite"))
        await started.wait()
        second_task = asyncio.create_task(self._create(owner, "Fortnite"))
        await asyncio.sleep(0)
        release.set()
        (first, first_error), (second, second_error) = await asyncio.gather(
            first_task, second_task,
        )

        self.assertEqual(first_error, "")
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertIn("جاري إنشاء غرفة باسمك", second_error)
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)

    async def test_uncertain_discord_create_keeps_owner_locked_and_never_retries(self):
        owner = _member(970000000000000051)
        self.guild.create_voice_channel.side_effect = OSError("synthetic network failure")

        first, first_error = await self._create(owner, "Valorant")
        second, second_error = await self._create(owner, "Valorant")

        self.assertIsNone(first)
        self.assertIn("غير مؤكدة", first_error)
        self.assertIsNone(second)
        self.assertIn("لم ننشئ غرفة مكررة", second_error)
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)
        unresolved = room_instances.audit(str(self.db_path), self.guild.id)[1]
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0]["state"], "unknown")

    async def test_failed_database_record_keeps_observed_channel_and_does_not_delete_it(self):
        owner = _member(970000000000000061)
        with patch.object(
                room_instances, "record_created",
                side_effect=sqlite3.OperationalError("synthetic write failure")):
            result, error = await self._create(owner, "Valorant")

        self.assertIsNone(result)
        self.assertIn("تسجيلها غير مؤكد", error)
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)
        channel = next(iter(self.guild.channels.values()))
        channel.delete.assert_not_awaited()
        intent = room_instances.for_channel(
            str(self.db_path), self.guild.id, channel.id)
        self.assertEqual(intent["state"], "unknown")
        self.assertEqual(intent["owner_id"], owner.id)

    async def test_legacy_voice_joins_do_not_create_rooms(self):
        member = _member(970000000000000071)
        member.guild = self.guild
        voice = SimpleNamespace(id=7, category=self.guild.category)

        await bot.handle_temp_voice_join(member, voice)
        await bot.handle_game_join_voice(member, voice)

        self.guild.create_voice_channel.assert_not_awaited()

    async def test_manual_close_prompts_and_confirmed_delete_releases_owner_lock(self):
        owner = _member(970000000000000081)
        room, error = await self._create(owner, "Valorant")
        self.assertEqual(error, "")
        channel = self.guild.get_channel(room["channel_id"])
        actor = MagicMock(spec=discord.Member)
        actor.id = owner.id
        actor.display_name = owner.display_name
        panel_interaction = SimpleNamespace(
            guild=self.guild,
            user=actor,
            channel=channel,
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        panel = bot.GameRoomPanelView()
        delete_button = next(item for item in panel.children if item.custom_id == "grp_delete")
        await delete_button.callback(panel_interaction)

        channel.delete.assert_not_awaited()
        confirm_view = panel_interaction.response.send_message.await_args.kwargs["view"]
        confirm_button = next(item for item in confirm_view.children
                              if item.label.startswith("🗑️"))
        confirm_interaction = SimpleNamespace(
            guild=self.guild,
            user=actor,
            created_at=discord.utils.utcnow(),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with (patch.object(bot.bot, "get_guild", return_value=self.guild),
              patch.object(bot.F, "send_after_action_card", new=AsyncMock()),
              patch.object(bot, "_send_server_log", new=AsyncMock())):
            self.assertTrue(await confirm_view.interaction_check(confirm_interaction))
            await confirm_button.callback(confirm_interaction)

        channel.delete.assert_awaited_once()
        self.assertTrue(confirm_view.is_finished())
        self.assertIsNone(room_instances.for_channel(
            str(self.db_path), self.guild.id, channel.id))
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM game_rooms").fetchone()[0], 0)

    async def test_stale_delete_confirmation_cannot_delete_after_owner_transfer(self):
        owner = _member(970000000000000091)
        new_owner = _member(970000000000000092)
        room, error = await self._create(owner, "Valorant")
        self.assertEqual(error, "")
        channel = self.guild.get_channel(room["channel_id"])
        actor = MagicMock(spec=discord.Member)
        actor.id = owner.id
        actor.display_name = owner.display_name
        prompt = SimpleNamespace(
            guild=self.guild,
            user=actor,
            channel=channel,
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        panel = bot.GameRoomPanelView()
        delete_button = next(item for item in panel.children if item.custom_id == "grp_delete")
        await delete_button.callback(prompt)
        confirm_view = prompt.response.send_message.await_args.kwargs["view"]
        confirm_button = next(item for item in confirm_view.children
                              if item.label.startswith("🗑️"))
        room_instances.transfer_owner(
            str(self.db_path), self.guild.id, channel.id, owner.id, new_owner.id)
        stale_interaction = SimpleNamespace(
            guild=self.guild,
            user=actor,
            created_at=discord.utils.utcnow(),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with patch.object(bot, "staff_level", return_value=0):
            await confirm_button.callback(stale_interaction)

        channel.delete.assert_not_awaited()
        stale_interaction.response.send_message.assert_awaited_once()
        self.assertEqual(room_instances.for_channel(
            str(self.db_path), self.guild.id, channel.id)["owner_id"], new_owner.id)


class GameRoomAuditCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_audit_is_ephemeral_read_only_and_includes_intent_summary(self):
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=8, get_channel=lambda _channel_id: None),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with (patch.object(
                    game_room_identity, "read_report",
                    return_value=({(8, "valorant"): [(1, "Valorant"), (2, "VALORANT")]},
                                  [(8, 3, "Unknown")], True,
                                  {1: ["Valorant", "Unknown"]})),
              patch.object(room_instances, "audit", return_value=(
                  {"reserved": 1, "dispatching": 0, "unknown": 0,
                   "recorded": 2, "deleting": 0, "delete_unknown": 0},
                  [{"owner_id": 10, "game": "Valorant", "state": "reserved",
                    "channel_id": None}], False)),
              patch.object(bot, "delete_game_room", new=AsyncMock()) as delete,
              patch.object(bot, "create_game_room", new=AsyncMock()) as create):
            await bot.game_room_audit_cmd.callback(interaction)

        delete.assert_not_awaited()
        create.assert_not_awaited()
        sent = interaction.followup.send.await_args
        self.assertTrue(sent.kwargs["ephemeral"])
        self.assertFalse(sent.kwargs["allowed_mentions"].everyone)
        self.assertIn("السجل مقطوع", sent.args[0])
        self.assertIn("لا نفحص", sent.args[0])
        self.assertIn("سجلات لنفس القناة", sent.args[0])
        self.assertIn("recorded=2", sent.args[0])
        self.assertIn("no observed channel ID", sent.args[0])


if __name__ == "__main__":
    unittest.main()
