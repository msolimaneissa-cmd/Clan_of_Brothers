"""Preview tracked panel differences without any changes to Discord or SQLite."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-tracked-preview-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')


class TrackedPanelPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_comparison_is_read_only_and_handles_unknown_states(self):
        same = SimpleNamespace(author=SimpleNamespace(id=1), edit=AsyncMock(), delete=AsyncMock())
        member = SimpleNamespace(author=SimpleNamespace(id=2), edit=AsyncMock(), delete=AsyncMock())
        first = SimpleNamespace(id=100, name="first", fetch_message=AsyncMock(return_value=same))
        second = SimpleNamespace(id=101, name="second", fetch_message=AsyncMock(return_value=member))
        failed = SimpleNamespace(id=102, name="failed", fetch_message=AsyncMock(side_effect=OSError("unavailable")))
        guild = SimpleNamespace(id=99, text_channels=[first, second, failed])
        specs = [("first", "same", lambda: discord.Embed(title="Panel"), None, None),
                 ("second", "member", lambda: discord.Embed(title="Panel"), None, None),
                 ("failed", "failed", lambda: discord.Embed(title="Panel"), None, None),
                 ("first", "untracked", lambda: discord.Embed(), None, None),
                 ("first", "wrong_channel", lambda: discord.Embed(), None, None),
                 ("missing", "no_channel", lambda: discord.Embed(), None, None)]
        entries = {"same": {"ch": 100, "msg": 10}, "member": {"ch": 101, "msg": 11},
                   "failed": {"ch": 102, "msg": 12}, "wrong_channel": {"ch": 102, "msg": 13}}
        sender = SimpleNamespace(_meta={"content": None, "embed": discord.Embed(title="Panel"),
                                        "view": None, "image_name": None, "img_sha": ""})
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=1))),
              patch.object(bot, "get_cfg", return_value={"panels": entries}),
              patch.object(bot, "_get_static_panel_specs", return_value=specs),
              patch.object(bot, "_get_guide_panel_specs", return_value=()),
              patch.object(bot, "_panel_sender", new=AsyncMock(return_value=sender)),
              patch.object(bot, "_message_matches_panel", return_value=True),
              patch.object(bot, "save_cfg", side_effect=AssertionError("DB write")),
              patch.object(bot, "upsert_panel", new=AsyncMock()) as upsert):
            result = dict(await bot.preview_tracked_panels(guild))
        self.assertEqual(result["same"], "unchanged")
        self.assertEqual(result["member"], "not_bot")
        self.assertEqual(result["failed"], "unavailable")
        self.assertEqual(result["untracked"], "untracked")
        self.assertEqual(result["wrong_channel"], "unavailable")
        self.assertEqual(result["no_channel"], "untracked")
        upsert.assert_not_awaited()
        same.edit.assert_not_awaited()
        same.delete.assert_not_awaited()
        member.edit.assert_not_awaited()
        member.delete.assert_not_awaited()

    async def test_changed_image_is_reported_even_if_message_content_matches(self):
        message = SimpleNamespace(author=SimpleNamespace(id=1), edit=AsyncMock(), delete=AsyncMock())
        channel = SimpleNamespace(id=100, name="first", fetch_message=AsyncMock(return_value=message))
        guild = SimpleNamespace(id=99, text_channels=[channel])
        specs = [("first", "gate", lambda: discord.Embed(title="Panel"), None, "verify")]
        sender = SimpleNamespace(_meta={"content": None, "embed": discord.Embed(), "view": None,
                                        "image_name": "verify", "img_sha": "new"})
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=1))),
              patch.object(bot, "get_cfg", return_value={"panels": {"gate": {
                  "ch": 100, "msg": 10, "img_sha": "old"}}}),
              patch.object(bot, "_get_static_panel_specs", return_value=specs),
              patch.object(bot, "_get_guide_panel_specs", return_value=()),
              patch.object(bot, "_panel_sender", new=AsyncMock(return_value=sender)),
              patch.object(bot, "_message_matches_panel", return_value=True)):
            result = dict(await bot.preview_tracked_panels(guild))
        self.assertEqual(result["gate"], "different")
        message.edit.assert_not_awaited()
        message.delete.assert_not_awaited()

    async def test_preview_option_is_private_and_does_not_apply(self):
        response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
        followup = SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(guild=SimpleNamespace(id=99), response=response, followup=followup)
        with (patch.object(bot, "preview_tracked_panels", new=AsyncMock(return_value=[("gate", "different")])),
              patch.object(bot, "run_panels_diff_update", new=AsyncMock()) as apply):
            await bot.update_cmd.callback(interaction, "preview_panels")
        apply.assert_not_awaited()
        self.assertTrue(followup.send.await_args.kwargs["ephemeral"])
        self.assertFalse(followup.send.await_args.kwargs["allowed_mentions"].everyone)
        self.assertIn("gate", followup.send.await_args.args[0])
        self.assertIn("Sticky", followup.send.await_args.args[0])

    async def test_role_panels_are_reported_without_writes(self):
        role_message = SimpleNamespace(author=SimpleNamespace(id=1), edit=AsyncMock(), delete=AsyncMock())
        role_channel = SimpleNamespace(id=301, name="roles", fetch_message=AsyncMock(return_value=role_message))
        guild = SimpleNamespace(id=99, text_channels=[role_channel])
        sender = SimpleNamespace(_meta={"content": None, "embed": discord.Embed(), "view": None,
                                        "image_name": None, "img_sha": ""})
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=1))),
              patch.object(bot, "find_text_channel", side_effect=lambda _guild, name: role_channel if name == bot.C.CH_ROLES else None),
              patch.object(bot, "get_cfg", return_value={"panels": {"roles_multi": [42]}}),
              patch.object(bot, "_get_static_panel_specs", return_value=()),
              patch.object(bot, "_get_guide_panel_specs", return_value=()),
              patch.object(bot, "_panel_sender", new=AsyncMock(return_value=sender)),
              patch.object(bot, "_message_matches_panel", return_value=True),
              patch.object(bot, "save_cfg", side_effect=AssertionError("write"))):
            result = dict(await bot.preview_tracked_panels(guild))
        self.assertEqual(result["roles_countries"], "unchanged")
        self.assertEqual(result["roles_ranks"], "untracked")
        self.assertEqual(result["roles_alerts"], "untracked")
        role_message.edit.assert_not_awaited()
        role_message.delete.assert_not_awaited()

    async def test_preview_reports_differences_skips_and_candidate_command(self):
        response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
        followup = SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(guild=SimpleNamespace(id=99), response=response, followup=followup)
        results = [("gate", "different"), ("rules", "unchanged"),
                   ("shop", "message_missing"), ("roles_alerts", "untracked")]
        with patch.object(bot, "preview_tracked_panels", new=AsyncMock(return_value=results)):
            await bot.update_cmd.callback(interaction, "preview_panels")
        text = followup.send.await_args.args[0]
        self.assertIn("مختلفة قد تحتاج تعديلًا: 1", text)
        self.assertIn("متخطّاة أو تحتاج مراجعة: 2", text)
        self.assertIn("/panel_recover", text)
