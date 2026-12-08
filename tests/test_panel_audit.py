"""Audit is bounded and read-only, and never treats matches as proof."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-audit-tests-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")


bot = importlib.import_module('bot')


class FakeChannel:
    def __init__(self, name, channel_id, messages, fail=False):
        self.name, self.id, self.messages, self.fail = name, channel_id, messages, fail
        self.limits = []

    async def archived_threads(self, *, private=False, limit=100):
        if False:
            yield None

    async def history(self, *, limit):
        self.limits.append(limit)
        if self.fail:
            raise OSError("no access")
        for item in self.messages[:limit]:
            yield item


def msg(author, *, custom_id=None, title=None):
    child = SimpleNamespace(custom_id=custom_id)
    return SimpleNamespace(author=SimpleNamespace(id=author),
                           components=[SimpleNamespace(children=[child])] if custom_id else [],
                           embeds=[SimpleNamespace(title=title)] if title else [],
                           delete=AsyncMock(), edit=AsyncMock())


class PanelAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_scan_counts_only_bot_candidates_and_reports_limits_and_errors(self):
        first = msg(42, custom_id="shared")
        member = msg(50, custom_id="shared")
        others = [msg(50) for _ in range(2)]
        channel = FakeChannel("general", 1, [first, member, *others])
        inaccessible = FakeChannel("locked", 2, [], fail=True)
        guild = SimpleNamespace(text_channels=[channel, inaccessible], threads=[channel],
                                active_threads=AsyncMock(return_value=[]))
        signatures = {"one": ({"shared"}, "one"), "two": ({"shared"}, "two")}
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=42))),
              patch.object(bot, "_panel_audit_signatures", return_value=signatures),
              patch.object(bot, "_PANEL_AUDIT_LIMIT", 3),
              patch.object(bot, "save_cfg", side_effect=AssertionError("write"))):
            results, failed, archive_truncated = await bot._audit_managed_messages(guild)
        self.assertEqual(results, [("general", 1, 1, True)])
        self.assertEqual(failed, 1)
        self.assertEqual(archive_truncated, 0)
        self.assertEqual(channel.limits, [4])
        first.delete.assert_not_awaited()
        first.edit.assert_not_awaited()
        member.delete.assert_not_awaited()

    async def test_missing_bot_identity_fails_closed(self):
        with (patch.object(bot, "bot", SimpleNamespace(user=None)),
              self.assertRaises(RuntimeError)):
            await bot._audit_managed_messages(SimpleNamespace(text_channels=[]))

    async def test_real_signatures_include_gate_and_stickies(self):
        signatures = bot._panel_audit_signatures(None)
        self.assertTrue(signatures["gate"][0])
        self.assertTrue(signatures["sticky_chat"][0])
        self.assertTrue(signatures["trap_warn"][1])

    async def test_command_is_private_and_never_mentions(self):
        response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
        followup = SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(guild=SimpleNamespace(id=83), response=response, followup=followup)
        with patch.object(bot, "_audit_managed_messages", new=AsyncMock(return_value=([("@everyone", 1, 1, True)], 1, 0))):
            await bot.panel_audit_cmd.callback(interaction)
        args = followup.send.await_args
        self.assertTrue(args.kwargs["ephemeral"])
        self.assertFalse(args.kwargs["allowed_mentions"].everyone)
        self.assertIn("مرشّح", args.args[0])
        self.assertIn("1", args.args[0])

    async def test_audit_finds_marker_even_after_content_changes(self):
        import discord
        embed = discord.Embed(title="Different")
        bot._mark_panel_embed(embed, "gate")
        candidate = msg(42)
        candidate.embeds = [embed]
        channel = FakeChannel("general", 1, [candidate])
        guild = SimpleNamespace(text_channels=[channel], threads=[], active_threads=AsyncMock(return_value=[]))
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=42))),
              patch.object(bot, "_panel_audit_signatures", return_value={"gate": ({"gate:id"}, "gate")})):
            results, failed, archive_truncated = await bot._audit_managed_messages(guild)
        self.assertEqual(results, [("general", 1, 0, False)])
        self.assertEqual(failed, 0)
        self.assertEqual(archive_truncated, 0)
        candidate.edit.assert_not_awaited()
        candidate.delete.assert_not_awaited()
