"""Stable panel identities preserve existing text and do not authorize automatic adoption."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

_dir = tempfile.TemporaryDirectory(prefix="cb-panel-markers-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')


class PanelMarkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_sender_adds_stable_marker_without_losing_footer_or_icon(self):
        channel = SimpleNamespace(send=AsyncMock())
        embed = discord.Embed(title="Panel")
        embed.set_footer(text="Existing footer", icon_url="https://example.org/icon.png")
        sender = await bot._panel_sender(channel, embed, None, panel_key="gate")
        actual = sender._meta["embed"]
        self.assertIn("Existing footer", actual.footer.text)
        self.assertTrue(bot.C._BIDI_CLEAN_RX.sub("", actual.footer.text).endswith("CB-PANEL:v1:gate"))
        self.assertEqual(actual.footer.icon_url, "https://example.org/icon.png")
        self.assertEqual(bot._panel_message_marker(SimpleNamespace(embeds=[actual])), "gate")
        before = actual.footer.text
        bot._mark_panel_embed(actual, "gate")
        self.assertEqual(actual.footer.text, before)
        channel.send.assert_not_awaited()

    async def test_marker_is_consistent_with_normal_comparison_and_fingerprint(self):
        channel = SimpleNamespace(send=AsyncMock())
        a = await bot._panel_sender(channel, discord.Embed(title="Current"), None, panel_key="rules")
        b = await bot._panel_sender(channel, discord.Embed(title="Current"), None, panel_key="rules")
        self.assertEqual(a._meta["fingerprint"], b._meta["fingerprint"])
        message = SimpleNamespace(content=None, embeds=[a._meta["embed"]], components=[], attachments=[])
        self.assertTrue(bot._message_matches_panel(message, None, b._meta["embed"], None, None))
        self.assertEqual(bot._panel_message_marker(message), "rules")

    async def test_malformed_or_multiple_markers_are_not_accepted(self):
        for footer in ("CB-PANEL:v1:gate\nCB-PANEL:v1:rules", "CB-PANEL:v1:bad-key"):
            embed = discord.Embed(title="Panel")
            embed.set_footer(text=footer)
            self.assertEqual(bot._panel_message_marker(SimpleNamespace(embeds=[embed])), "")
        self.assertIsNone(bot._panel_message_marker(SimpleNamespace(embeds=[discord.Embed()])))

    async def test_marker_does_not_truncate_full_footer(self):
        embed = discord.Embed(title="Panel")
        embed.set_footer(text="x" * 2048)
        with self.assertRaises(ValueError):
            bot._mark_panel_embed(embed, "gate")
        self.assertEqual(embed.footer.text, "x" * 2048)

    async def test_outbound_bidi_pass_keeps_marker_and_comparison_stable(self):
        channel = SimpleNamespace(send=AsyncMock())
        expected = await bot._panel_sender(channel, discord.Embed(title="لوحة"), None, panel_key="gate")
        sent_embed = expected._meta["embed"].copy()
        bot.C.bidi_fix_embed(sent_embed)
        message = SimpleNamespace(content=None, embeds=[sent_embed], components=[], attachments=[])
        self.assertEqual(bot._panel_message_marker(message), "gate")
        self.assertTrue(bot._message_matches_panel(message, None, expected._meta["embed"], None, None))

    async def test_repeated_sync_adds_marker_once_without_sending_or_deleting(self):
        from unittest.mock import patch
        guild = SimpleNamespace(id=7)
        initial = discord.Embed(title="لوحة")
        bot.C.bidi_fix_embed(initial)
        channel = SimpleNamespace(id=8, send=AsyncMock())
        message = SimpleNamespace(id=9, author=SimpleNamespace(id=1), content=None,
                                  embeds=[initial], components=[], attachments=[], delete=AsyncMock())
        async def edit(**kwargs):
            message.embeds = [kwargs["embed"].copy()]
            bot.C.bidi_fix_embed(message.embeds[0])
            return message
        message.edit = AsyncMock(side_effect=edit)
        channel.fetch_message = AsyncMock(return_value=message)
        cfg = {"panels": {"gate": {"ch": 8, "msg": 9, "hash": "", "img_sha": ""}}}
        with (patch.object(bot, "get_cfg", return_value=cfg), patch.object(bot, "save_cfg"),
              patch.object(bot, "cfg_update", side_effect=lambda _gid, fn: fn(cfg)),
              patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=1)))):
            for _ in range(3):
                sender = await bot._panel_sender(channel, discord.Embed(title="لوحة"), None, panel_key="gate")
                await bot.upsert_panel(guild, channel, "gate", sender)
        self.assertEqual(message.edit.await_count, 1)
        self.assertEqual(bot._panel_message_marker(message), "gate")
        channel.send.assert_not_awaited()
        message.delete.assert_not_awaited()

    async def test_footer_that_cannot_fit_after_bidi_fails_without_sending(self):
        channel = SimpleNamespace(send=AsyncMock())
        embed = discord.Embed(title="Panel")
        embed.set_footer(text="س" * 2040)
        with self.assertRaises(ValueError):
            await bot._panel_sender(channel, embed, None, panel_key="gate")
        channel.send.assert_not_awaited()

    async def test_publication_marker_survives_outbound_bidi_and_requires_identity(self):
        channel = SimpleNamespace(send=AsyncMock())
        sender = await bot._panel_sender(channel, discord.Embed(title="لوحة"), None,
                                         panel_key="gate", attempt_marker="a" * 32)
        emitted = sender._meta["embed"].copy()
        bot.C.bidi_fix_embed(emitted)
        message = SimpleNamespace(embeds=[emitted])
        self.assertEqual(bot._panel_message_marker(message), "gate")
        self.assertEqual(bot._panel_message_attempt_marker(message), "a" * 32)
        with self.assertRaises(ValueError):
            await bot._panel_sender(channel, discord.Embed(), None, attempt_marker="a" * 32)
        with self.assertRaises(ValueError):
            await bot._panel_sender(channel, discord.Embed(), None, panel_key="gate", attempt_marker="invalid")
        channel.send.assert_not_awaited()

    async def test_duplicate_or_malformed_publication_marker_is_rejected(self):
        for text in ("CB-PANEL-ATTEMPT:v1:invalid",
                     "CB-PANEL-ATTEMPT:v1:" + "a" * 32 + "\nCB-PANEL-ATTEMPT:v1:" + "a" * 32):
            embed = discord.Embed()
            embed.set_footer(text=text)
            self.assertIsNone(bot._panel_message_attempt_marker(SimpleNamespace(embeds=[embed])))
