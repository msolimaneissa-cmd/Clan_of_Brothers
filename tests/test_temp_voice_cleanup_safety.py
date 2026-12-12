"""Temporary voice cleanup keeps its ledger on uncertain Discord outcomes."""
import importlib
import atexit
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from db import temp_voice_deletion
from db.connection import open_shared


_PHASE18 = Path(__file__).resolve().parents[1] / "migrations" / "phase18_temp_voice_delete_intents.sql"

_tmp = tempfile.TemporaryDirectory(prefix="cb-temp-voice-cleanup-")
atexit.register(_tmp.cleanup)
os.environ["DB_FILE"] = os.path.join(_tmp.name, "bot.sqlite")

bot = importlib.import_module("bot")


class VoiceChannel:
    def __init__(self, channel_id, guild, members=None):
        self.id = channel_id
        self.guild = guild
        self.members = [] if members is None else members
        self.delete = AsyncMock()


class TemporaryVoiceCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = open_shared(":memory:")
        self.db.execute("""CREATE TABLE temp_voices (
            guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
            owner_id INTEGER NOT NULL, created_at REAL NOT NULL,
            PRIMARY KEY (guild_id, channel_id))""")
        self.db.executescript(_PHASE18.read_text(encoding="utf-8"))
        self.guild = SimpleNamespace(id=1, unavailable=False)
        self.voice = VoiceChannel(20, self.guild)
        self.channel = self.voice
        self.client = SimpleNamespace(
            is_ready=MagicMock(return_value=True),
            intents=SimpleNamespace(voice_states=True),
            get_guild=MagicMock(return_value=self.guild),
        )
        self.guild.get_channel = MagicMock(return_value=self.channel)
        self.db.execute(
            "INSERT INTO temp_voices VALUES (1, 20, 30, 100.0)")
        self.db.commit()
        self.patches = [
            patch.object(bot, "_AUTO_ROOM_CLEANUP_ENABLED", True),
            patch.object(bot, "_db", self.db),
            patch.object(bot, "bot", self.client),
            patch.object(bot, "time", SimpleNamespace(time=MagicMock(return_value=200.0))),
            patch.object(bot.discord, "VoiceChannel", VoiceChannel),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    async def asyncTearDown(self):
        self.db.close()

    def ledger_rows(self):
        return self.db.execute(
            "SELECT guild_id, channel_id, owner_id, created_at FROM temp_voices"
        ).fetchall()

    async def test_failed_discord_delete_persists_unknown_and_never_retries_blindly(self):
        self.voice.delete.side_effect = OSError("synthetic timeout")

        await bot.temp_voice_cleanup.coro()
        await bot.temp_voice_cleanup.coro()

        self.voice.delete.assert_awaited_once()
        self.assertEqual(self.ledger_rows(), [(1, 20, 30, 100.0)])
        rows = self.db.execute(
            "SELECT state, error_code FROM temp_voice_delete_intents WHERE guild_id=1 AND channel_id=20"
        ).fetchall()
        self.assertEqual(rows, [("unknown", "discord_delete_uncertain")])

    async def test_cache_miss_keeps_ledger_and_does_not_delete(self):
        self.guild.get_channel.return_value = None

        await bot.temp_voice_cleanup.coro()

        self.voice.delete.assert_not_awaited()
        self.assertEqual(self.ledger_rows(), [(1, 20, 30, 100.0)])

    async def test_only_ready_voice_state_observations_can_delete(self):
        cases = (
            (False, True, False),
            (True, False, False),
            (True, True, True),
        )
        for ready, voice_intent, unavailable in cases:
            with self.subTest(ready=ready, voice_intent=voice_intent,
                              unavailable=unavailable):
                self.client.is_ready.return_value = ready
                self.client.intents.voice_states = voice_intent
                self.guild.unavailable = unavailable
                await bot.temp_voice_cleanup.coro()
                self.voice.delete.assert_not_awaited()
                self.assertEqual(self.ledger_rows(), [(1, 20, 30, 100.0)])

    async def test_occupied_or_unknown_membership_blocks_delete(self):
        for members in ([SimpleNamespace(bot=False)], None):
            with self.subTest(members=members):
                self.voice.members = members
                await bot.temp_voice_cleanup.coro()
                self.voice.delete.assert_not_awaited()
                self.assertEqual(self.ledger_rows(), [(1, 20, 30, 100.0)])

    async def test_wrong_channel_type_or_foreign_guild_blocks_delete(self):
        self.guild.get_channel.return_value = SimpleNamespace(
            id=20, guild=self.guild, members=[], delete=AsyncMock())
        await bot.temp_voice_cleanup.coro()
        self.guild.get_channel.return_value.delete.assert_not_awaited()
        self.assertEqual(self.ledger_rows(), [(1, 20, 30, 100.0)])

        foreign = VoiceChannel(20, SimpleNamespace(id=2))
        self.guild.get_channel.return_value = foreign
        await bot.temp_voice_cleanup.coro()
        foreign.delete.assert_not_awaited()
        self.assertEqual(self.ledger_rows(), [(1, 20, 30, 100.0)])

    async def test_confirmed_delete_removes_only_the_unchanged_ledger_row_and_keeps_a_receipt(self):
        await bot.temp_voice_cleanup.coro()

        self.voice.delete.assert_awaited_once()
        self.assertEqual(self.ledger_rows(), [])
        self.assertEqual(
            self.db.execute(
                "SELECT state FROM temp_voice_delete_intents WHERE guild_id=1 AND channel_id=20"
            ).fetchall(),
            [("deleted",)],
        )

    async def test_confirmed_delete_fences_a_reappearing_stale_ledger_row(self):
        await bot.temp_voice_cleanup.coro()
        self.db.execute("INSERT INTO temp_voices VALUES (1, 20, 30, 100.0)")
        self.db.commit()

        await bot.temp_voice_cleanup.coro()

        self.voice.delete.assert_awaited_once()
        self.assertEqual(self.ledger_rows(), [(1, 20, 30, 100.0)])

    async def test_stale_ledger_snapshot_is_not_removed_after_discord_delete(self):
        def replace_ledger_row(**_kwargs):
            self.db.execute(
                "UPDATE temp_voices SET owner_id=31 WHERE guild_id=1 AND channel_id=20")
            self.db.commit()
        self.voice.delete.side_effect = replace_ledger_row

        await bot.temp_voice_cleanup.coro()

        self.voice.delete.assert_awaited_once()
        self.assertEqual(self.ledger_rows(), [(1, 20, 31, 100.0)])
        self.assertEqual(
            self.db.execute(
                "SELECT state FROM temp_voice_delete_intents WHERE guild_id=1 AND channel_id=20"
            ).fetchall(),
            [("deleted",)],
        )

    async def test_ledger_delete_transaction_failure_keeps_row_and_dispatch_fence(self):
        self.db.execute("""CREATE TRIGGER preserve_temp_voice
            BEFORE DELETE ON temp_voices
            BEGIN SELECT RAISE(ABORT, 'synthetic ledger failure'); END""")
        self.db.commit()

        await bot.temp_voice_cleanup.coro()
        await bot.temp_voice_cleanup.coro()

        self.voice.delete.assert_awaited_once()
        self.assertEqual(self.ledger_rows(), [(1, 20, 30, 100.0)])
        self.assertEqual(
            self.db.execute(
                "SELECT state FROM temp_voice_delete_intents WHERE guild_id=1 AND channel_id=20"
            ).fetchall(),
            [("dispatching",)],
        )

    async def test_prepared_intent_is_recovered_because_no_discord_request_was_sent(self):
        prepared = await bot.connection.run_serialized_async(
            self.db, temp_voice_deletion.prepare, 1, 20, 30, 100.0, now=200.0)
        self.assertIsNotNone(prepared)

        await bot.temp_voice_cleanup.coro()

        self.voice.delete.assert_awaited_once()
        states = self.db.execute(
            "SELECT state FROM temp_voice_delete_intents WHERE guild_id=1 AND channel_id=20 "
            "ORDER BY intent_id").fetchall()
        self.assertEqual(states, [("cancelled",), ("deleted",)])

    async def test_cache_occupancy_change_after_prepare_cancels_without_discord_io(self):
        run_serialized_async = bot.connection.run_serialized_async

        async def prepare_then_add_human(db, operation, *args, **kwargs):
            result = await run_serialized_async(db, operation, *args, **kwargs)
            if operation is temp_voice_deletion.prepare and result is not None:
                self.voice.members = [SimpleNamespace(bot=False)]
            return result

        with patch.object(bot.connection, "run_serialized_async", side_effect=prepare_then_add_human):
            await bot.temp_voice_cleanup.coro()

        self.voice.delete.assert_not_awaited()
        self.assertEqual(
            self.db.execute(
                "SELECT state, error_code FROM temp_voice_delete_intents "
                "WHERE guild_id=1 AND channel_id=20").fetchall(),
            [("cancelled", "preflight_changed")],
        )
        self.assertEqual(self.ledger_rows(), [(1, 20, 30, 100.0)])

    async def test_missing_intent_schema_fails_closed(self):
        self.db.execute("DROP TABLE temp_voice_delete_intents")
        self.db.commit()

        await bot.temp_voice_cleanup.coro()

        self.voice.delete.assert_not_awaited()
        self.assertEqual(self.ledger_rows(), [(1, 20, 30, 100.0)])

    async def test_cleanup_never_commits_an_existing_shared_transaction(self):
        self.db.execute("BEGIN IMMEDIATE")

        await bot.temp_voice_cleanup.coro()

        self.voice.delete.assert_not_awaited()
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.ledger_rows(), [(1, 20, 30, 100.0)])
        self.db.rollback()
