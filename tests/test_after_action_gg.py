"""Persistence regressions for the After-Action GG button."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-after-action-gg-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "bot.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')
wipe_store = importlib.import_module('db.wipe')

features = bot.F


class AfterActionGGPersistenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db_path = os.path.join(_TEST_DIR.name, f"gg-{id(self)}.sqlite3")
        self.db = sqlite3.connect(self.db_path)
        features.init_feature_tables(self.db)

    def tearDown(self):
        self.db.close()

    def _interaction(self, message_id=501, user_id=99):
        return SimpleNamespace(
            guild_id=7,
            message=SimpleNamespace(id=message_id),
            user=SimpleNamespace(id=user_id),
            response=SimpleNamespace(
                send_message=AsyncMock(),
                edit_message=AsyncMock(),
            ),
        )

    async def _post_report(self):
        channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=501)))
        guild = SimpleNamespace(
            id=7,
            get_member=lambda user_id: SimpleNamespace(display_name=f"member-{user_id}"),
        )
        room = {"emoji": "🎮", "game": "Valorant", "peak": 2}
        with (patch.object(features, "db", self.db),
              patch.dict(features.services, {"find_text_channel": lambda _guild, _name: channel})):
            await features.send_after_action_card(guild, room, 10, [42, 43])
        return channel.send.await_args.kwargs["view"]

    def _clear_lost_process_state(self):
        for name in ("_GG_PARTICIPANTS", "_GG_CLICKED"):
            cache = getattr(features, name, None)
            if cache is not None:
                cache.clear()

    async def test_report_vote_survives_cache_loss_and_duplicate_is_prevented(self):
        view = await self._post_report()
        self._clear_lost_process_state()

        first = self._interaction()
        with patch.object(features, "db", self.db):
            await view.children[0].callback(first)

        points = self.db.execute(
            "SELECT user_id, gg_points FROM user_cosmetics "
            "WHERE guild_id=7 ORDER BY user_id"
        ).fetchall()
        self.assertEqual(points, [(42, 1), (43, 1)])
        votes = self.db.execute(
            "SELECT COUNT(*) FROM after_action_gg_votes WHERE guild_id=7 AND message_id=501"
        ).fetchone()[0]
        self.assertEqual(votes, 1)
        self.assertEqual(
            first.response.edit_message.await_args.kwargs["view"].children[0].label,
            "❤️ GG للسكواد! (1)",
        )

        self.db.close()
        self.db = sqlite3.connect(self.db_path)
        self._clear_lost_process_state()
        second = self._interaction()
        with patch.object(features, "db", self.db):
            await view.children[0].callback(second)

        points_after_retry = self.db.execute(
            "SELECT user_id, gg_points FROM user_cosmetics "
            "WHERE guild_id=7 ORDER BY user_id"
        ).fetchall()
        self.assertEqual(points_after_retry, [(42, 1), (43, 1)])
        self.assertEqual(second.response.send_message.await_count, 1)
        self.assertTrue(second.response.send_message.await_args.kwargs["ephemeral"])

    async def test_unknown_legacy_report_does_not_claim_gg_was_recorded(self):
        interaction = self._interaction(message_id=999)
        view = features.AfterActionGGView()

        with patch.object(features, "db", self.db):
            await view.children[0].callback(interaction)

        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])
        interaction.response.edit_message.assert_not_awaited()
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM user_cosmetics").fetchone()[0],
            0,
        )

    async def test_server_wipe_removes_persisted_reports_and_votes(self):
        self.db.execute("""CREATE TABLE IF NOT EXISTS after_action_reports (
            guild_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
            participant_ids TEXT NOT NULL, created_at REAL NOT NULL,
            PRIMARY KEY (guild_id, message_id))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS after_action_gg_votes (
            guild_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, created_at REAL NOT NULL,
            PRIMARY KEY (guild_id, message_id, user_id))""")
        self.db.execute(
            "INSERT INTO after_action_reports VALUES (7, 501, '[42,43]', 1.0)")
        self.db.execute(
            "INSERT INTO after_action_gg_votes VALUES (7, 501, 99, 2.0)")
        self.db.commit()

        kept = MagicMock(spec=discord.TextChannel)
        kept.id = 101
        kept.mention = "#setup"
        kept.edit = AsyncMock()
        kept.send = AsyncMock()
        admin = MagicMock(spec=discord.Member)
        admin.id, admin.mention, admin.bot, admin.roles = 5, "<@5>", False, []
        guild = SimpleNamespace(
            id=7,
            channels=[kept],
            text_channels=[kept],
            threads=[],
            roles=[],
            owner_id=9,
            default_role=object(),
            me=SimpleNamespace(roles=[], top_role=object()),
            get_member=lambda _member_id: None,
            fetch_scheduled_events=AsyncMock(return_value=[]),
            fetch_automod_rules=AsyncMock(return_value=[]),
        )
        interaction = SimpleNamespace(
            id=(10 << 22),
            guild=guild,
            channel=kept,
            user=admin,
            followup=SimpleNamespace(send=AsyncMock()),
        )

        for name in ("phase6_gift_transfers.sql", "phase7_xp_receipts_and_epoch.sql",
                     "phase16_operations_and_ticket_feedback.sql"):
            self.db.executescript((Path(__file__).resolve().parents[1] / "migrations" / name).read_text())
        for table in wipe_store.TABLES:
            self.db.execute(f"CREATE TABLE IF NOT EXISTS {table} (guild_id INTEGER)")
        self.db.commit()
        admin.guild = guild
        with (patch.object(bot.C, "DB_FILE", self.db_path),
              patch.object(bot, "staff_level", return_value=5)):
            view = bot.WipeConfirmView(admin.id, guild.id)
            view._started = True
            view.parent = SimpleNamespace(id=(9 << 22), edit_original_response=AsyncMock())
            await view._execute_wipe(interaction)

        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM after_action_reports").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM after_action_gg_votes").fetchone()[0],
            0,
        )
