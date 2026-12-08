"""Regression tests for moderator-facing warning delivery messages."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-moderation-message-tests-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "bot.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')


def _warnings_db():
    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE warnings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        reason TEXT NOT NULL, by_id INTEGER NOT NULL, created_at REAL NOT NULL)""")
    db.commit()
    return db


class WarningMessageTests(unittest.IsolatedAsyncioTestCase):
    def _interaction(self, target, actor, guild_name="Clan Test"):
        return SimpleNamespace(
            guild_id=7,
            guild=SimpleNamespace(id=7, name=guild_name),
            user=actor,
            response=SimpleNamespace(send_message=AsyncMock()),
        )

    async def test_long_reason_is_bounded_in_dm_without_truncating_saved_record(self):
        db = _warnings_db()
        reason = "R" * 3000
        actor = SimpleNamespace(id=1, mention="<@1>")
        target = SimpleNamespace(bot=False, id=2, mention="<@2>", send=AsyncMock())
        interaction = self._interaction(target, actor)

        with (patch.object(bot, "_db", db),
              patch.object(bot, "staff_level", side_effect=lambda member: 3 if member is actor else 1),
              patch.object(bot, "log_action", new=AsyncMock())):
            await bot.warn_cmd.callback(interaction, target, reason)

        dm_text = target.send.await_args.args[0]
        self.assertLessEqual(len(dm_text), 2000)
        self.assertIn("…", dm_text)
        self.assertEqual(db.execute("SELECT reason FROM warnings").fetchone()[0], reason)
        db.close()

    async def test_warnings_embed_keeps_description_within_discord_limit(self):
        db = _warnings_db()
        db.executemany(
            "INSERT INTO warnings (guild_id, user_id, reason, by_id, created_at) "
            "VALUES (7, 2, ?, 1, 0)",
            [("R" * 300,) for _ in range(15)],
        )
        member = SimpleNamespace(id=2, mention="<@2>", display_name="Member")
        interaction = SimpleNamespace(
            guild_id=7,
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        with patch.object(bot, "_db", db):
            await bot.warnings_cmd.callback(interaction, member)

        embed = interaction.response.send_message.await_args.kwargs["embed"]
        self.assertLessEqual(len(embed.description), 4096)
        self.assertIn("…", embed.description)
        db.close()

    async def test_failed_dm_is_reported_without_claiming_delivery(self):
        db = _warnings_db()
        actor = SimpleNamespace(id=1, mention="<@1>")
        target = SimpleNamespace(bot=False, id=2, mention="<@2>", send=AsyncMock())
        target.send.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "DMs are closed")
        interaction = self._interaction(target, actor)

        with (patch.object(bot, "_db", db),
              patch.object(bot, "staff_level", side_effect=lambda member: 3 if member is actor else 1),
              patch.object(bot, "log_action", new=AsyncMock())):
            await bot.warn_cmd.callback(interaction, target, "اختبار")

        response_text = interaction.response.send_message.await_args.args[0]
        self.assertIn("تعذّر إرسال الخاص", response_text)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM warnings").fetchone()[0], 1)
        db.close()
