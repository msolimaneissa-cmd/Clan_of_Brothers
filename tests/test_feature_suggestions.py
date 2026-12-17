"""Regression tests for suggestion cards and feature-button dispatch."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-suggestion-tests-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "bot.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')

features = bot.F


class SuggestionSubmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_submitted_suggestion_is_saved_with_columns_used_by_vote_buttons(self):
        db = sqlite3.connect(":memory:")
        db.execute("""CREATE TABLE suggestions (
            guild_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
            author_id INTEGER NOT NULL, thread_id INTEGER,
            status TEXT NOT NULL DEFAULT 'open',
            up_votes TEXT NOT NULL DEFAULT '[]', down_votes TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (guild_id, message_id))""")
        db.commit()
        channel = MagicMock(spec=discord.TextChannel)
        channel.send = AsyncMock(return_value=SimpleNamespace(id=301))
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=7),
            channel=channel,
            user=SimpleNamespace(
                id=42, mention="<@42>",
                display_avatar=SimpleNamespace(url="https://example.test/avatar.png")),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        modal = features.SuggestModal()
        modal.title_in.component._value = "إضافة روم للعبة"
        modal.body_in.component._value = "اقتراح تجريبي"
        features._SUGGEST_CD.clear()  # [M-3] الكولداون حالة مشتركة بين الاختبارات — يُصفّر لكل اختبار

        with (patch.object(features, "db", db),
              patch.object(features, "mark_quest_done"),
              patch.object(features, "schedule_sticky_refresh"),
              patch.dict(features.services, {"SuggestionView": bot.SuggestionView})):
            await modal.on_submit(interaction)
            row = db.execute(
                "SELECT guild_id, message_id, author_id, up_votes, down_votes "
                "FROM suggestions WHERE guild_id=? AND message_id=?",
                (7, 301),
            ).fetchone()

        self.assertEqual(row, (7, 301, 42, "[]", "[]"))
        interaction.followup.send.assert_awaited_once_with(
            "✅ تم نشر اقتراحك للتصويت!", ephemeral=True)
        db.close()

    async def test_database_failure_removes_untracked_card_and_does_not_claim_success(self):
        db = sqlite3.connect(":memory:")
        sent = SimpleNamespace(id=302, delete=AsyncMock())
        channel = MagicMock(spec=discord.TextChannel)
        channel.send = AsyncMock(return_value=sent)
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=7),
            channel=channel,
            user=SimpleNamespace(
                id=42, mention="<@42>",
                display_avatar=SimpleNamespace(url="https://example.test/avatar.png")),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        modal = features.SuggestModal()
        modal.title_in.component._value = "فكرة"
        modal.body_in.component._value = "تفاصيل"
        mark_quest = MagicMock()
        features._SUGGEST_CD.clear()  # [M-3] الكولداون حالة مشتركة بين الاختبارات — يُصفّر لكل اختبار

        with (patch.object(features, "db", db),
              patch.object(features, "mark_quest_done", mark_quest),
              patch.object(features, "schedule_sticky_refresh")):
            await modal.on_submit(interaction)

        sent.delete.assert_awaited_once_with()
        mark_quest.assert_not_called()
        interaction.followup.send.assert_awaited_once()
        self.assertNotIn("تم نشر", interaction.followup.send.await_args.args[0])
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
        db.close()


class FeatureButtonDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_sticky_help_button_sends_private_plain_text(self):
        interaction = SimpleNamespace(
            data={"custom_id": "sg_help_chat"},
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        await features.StickyGuideView("chat")._dispatch(interaction)
        interaction.response.send_message.assert_awaited_once()
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertEqual(kwargs["content"], bot.C.bidi_fit(
            features._STICKY_DEFS["chat"][3] + "\n\n-# هذا الشرح ظاهر لك وحدك.", 2000))
        self.assertNotIn("embed", kwargs)
        self.assertTrue(kwargs["ephemeral"])

    async def test_squad_button_returns_private_squad_summary(self):
        db = sqlite3.connect(":memory:")
        db.execute("""CREATE TABLE voice_pairs (
            guild_id INTEGER NOT NULL, user_a INTEGER NOT NULL,
            user_b INTEGER NOT NULL, minutes INTEGER NOT NULL,
            updated_at REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_a, user_b))""")
        member = MagicMock(spec=discord.Member)
        member.id = 42
        member.display_name = "عضو"
        interaction = SimpleNamespace(
            data={"custom_id": "sg_squad"},
            guild=SimpleNamespace(id=7, get_member=lambda _member_id: None),
            user=member,
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        with patch.object(features, "db", db):
            await features.StickyGuideView("clan")._dispatch(interaction)

        interaction.response.send_message.assert_awaited_once()
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertEqual(kwargs["embed"].title, "🧬 سجل فريقك الخاص")
        self.assertTrue(kwargs["ephemeral"])
        db.close()
