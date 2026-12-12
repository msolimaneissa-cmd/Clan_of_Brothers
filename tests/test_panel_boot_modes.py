"""Boot panel reconciliation skips untracked messages and never creates missing role panels."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_test_dir = tempfile.TemporaryDirectory(prefix="cb-panel-boot-mode-")
atexit.register(_test_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_test_dir.name, "test.db")

bot = importlib.import_module('bot')


class PanelUpdateModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_tracked_only_delta_skips_untracked_panels_without_sending(self):
        guild = SimpleNamespace(id=414)
        channel = SimpleNamespace(id=21, name="test", send=AsyncMock())
        sender = AsyncMock()
        roles = AsyncMock(return_value=(0, 0, []))
        with (patch.object(bot, "find_text_channel", return_value=channel),
              patch.object(bot, "get_cfg", return_value={"panels": {}}),
              patch.object(bot, "_get_static_panel_specs", return_value=[
                  ("gate", "gate", lambda: bot.discord.Embed(title="Gate"), None, None)]),
              patch.object(bot, "_get_guide_panel_specs", return_value=[]),
              patch.object(bot, "_panel_sender", new=sender),
              patch.object(bot, "_sync_roles_panels", new=roles)):
            stats, errors = await bot.run_panels_diff_update(guild, only_tracked=True)

        sender.assert_not_awaited()
        roles.assert_awaited_once_with(guild, tracked_only=True)
        self.assertEqual(stats["untracked_skipped"], 5)
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(stats["unchanged"], 0)
        self.assertEqual(errors, [])

    async def test_partial_roles_are_counted_without_treating_missing_as_unchanged(self):
        guild = SimpleNamespace(id=415)
        with (patch.object(bot, "get_cfg", return_value={"panels": {"roles_multi": [1]}}),
              patch.object(bot, "_get_static_panel_specs", return_value=[]),
              patch.object(bot, "_get_guide_panel_specs", return_value=[]),
              patch.object(bot, "_sync_roles_panels", new=AsyncMock(return_value=(0, 0, [])))):
            stats, errors = await bot.run_panels_diff_update(guild)
        self.assertEqual((stats["unchanged"], stats["untracked_skipped"]), (1, 3))
        self.assertEqual(errors, [])

    async def test_tracked_only_roles_sync_does_not_create_missing_role_panels(self):
        guild = SimpleNamespace(id=515)
        channel = SimpleNamespace(id=22, send=AsyncMock())
        dummy_view = SimpleNamespace(children=[])
        cfg = {"panels": {}}
        with (patch.object(bot, "find_text_channel", return_value=channel),
              patch.object(bot, "get_cfg", return_value=cfg),
              patch.object(bot, "roles_panel_embeds", return_value=[object(), object(), object()]),
              patch.object(bot, "NationPanelView", return_value=dummy_view),
              patch.object(bot, "GamesPanelView", return_value=dummy_view),
              patch.object(bot, "StreamerPanelView", return_value=dummy_view),
              patch.object(bot, "_format_outgoing_view"),
              patch.object(bot.C, "bidi_fix_embed"),
              patch.object(bot, "_apply_panel_marker"),
              patch.object(bot, "asset_path", return_value=None),
              patch.object(bot, "_asset_file_sha1", return_value=""),
              patch.object(bot, "_find_panel_history_matches", new=AsyncMock(return_value=([], []))),
              patch.object(bot, "_panel_fingerprint", return_value="fingerprint")):
            with self.assertLogs(level="INFO") as captured:
                changed, cleaned, errors = await bot._sync_roles_panels(guild, tracked_only=True)

        # الخانات غير المنشورة تُتجاوز وتُبلَّغ كمعلومة (وليست خطأ برتقاليًا) — ولا يُنشر أي بديل.
        self.assertEqual((changed, cleaned), (0, 0))
        self.assertEqual(errors, [])
        self.assertTrue(any("غير منشورة بعد" in line for line in captured.output))
        self.assertEqual(channel.send.await_count, 0)
        self.assertEqual(cfg["panels"], {})

    async def test_untracked_exact_role_panels_require_approval(self):
        guild = SimpleNamespace(id=616)
        channel = SimpleNamespace(id=23, send=AsyncMock())
        existing = [
            SimpleNamespace(id=701 + index, role_index=index,
                            author=SimpleNamespace(id=77), attachments=[], embeds=[], components=[],
                            delete=AsyncMock(), edit=AsyncMock())
            for index in range(3)
        ]

        async def history(*, limit):
            for message in existing[:limit]:
                yield message

        channel.history = history
        channel.history_limits = []
        original_history = channel.history

        async def tracked_history(*, limit):
            channel.history_limits.append(limit)
            async for message in original_history(limit=limit):
                yield message

        channel.history = tracked_history
        embeds = [SimpleNamespace(role_index=index, title=f"Roles {index}") for index in range(3)]
        dummy_view = SimpleNamespace(children=[])
        cfg = {"panels": {}}
        role_keys = ("roles_countries", "roles_ranks", "roles_alerts")
        signatures = {key: ({f"role:{index}"}, f"roles {index}")
                      for index, key in enumerate(role_keys)}

        with (patch.object(bot, "find_text_channel", return_value=channel),
              patch.object(bot, "get_cfg", return_value=cfg),
              patch.object(bot, "save_cfg"),
              patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=77))),
              patch.object(bot, "roles_panel_embeds", return_value=embeds),
              patch.object(bot, "NationPanelView", return_value=dummy_view),
              patch.object(bot, "GamesPanelView", return_value=dummy_view),
              patch.object(bot, "StreamerPanelView", return_value=dummy_view),
              patch.object(bot, "_format_outgoing_view"),
              patch.object(bot.C, "bidi_fix_embed"),
              patch.object(bot, "_apply_panel_marker"),
              patch.object(bot, "asset_path", return_value=None),
              patch.object(bot, "_asset_file_sha1", return_value=""),
              patch.object(bot, "_panel_fingerprint", return_value="fingerprint"),
              patch.object(bot, "_panel_audit_signatures", return_value=signatures),
              patch.object(bot, "_message_matches_panel",
                           side_effect=lambda message, _content, embed, *_: message.role_index == embed.role_index)):
            with self.assertLogs(level="INFO") as captured:
                changed, cleaned, errors = await bot._sync_roles_panels(guild, tracked_only=False)

        # المرشّحات غير المعتمدة تُتجاوز وتُبلَّغ كمعلومة — لا تبنٍ صامت ولا نشر.
        self.assertEqual((changed, cleaned), (0, 0))
        self.assertEqual(errors, [])
        self.assertTrue(any("غير منشورة بعد" in line for line in captured.output))
        self.assertEqual(channel.send.await_count, 0)
        self.assertEqual(cfg["panels"], {})
        for message in existing:
            message.delete.assert_not_awaited()
            message.edit.assert_not_awaited()
