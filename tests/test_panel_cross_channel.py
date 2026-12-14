"""A reviewed, bot-owned reference may be updated in its existing channel."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import copy
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-panel-cross-channel-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')
panel_publish_store = importlib.import_module('panel_publish_store')


class Channel:
    def __init__(self, channel_id, messages=()):
        self.id = channel_id
        self.messages = {message.id: message for message in messages}
        self.send = AsyncMock()
        self.fetch_message = AsyncMock(side_effect=self.fetch)

    async def fetch(self, message_id):
        if message_id not in self.messages:
            raise discord.NotFound(SimpleNamespace(status=404, reason="missing"), "missing")
        return self.messages[message_id]

    async def archived_threads(self, *, private=False, limit=100):
        if False:
            yield None

    async def history(self, *, limit):
        for message in list(self.messages.values())[:limit]:
            yield message


def make_message(mid):
    message = SimpleNamespace(id=mid, author=SimpleNamespace(id=1), content=None,
                              embeds=[discord.Embed(title="Old")], components=[], attachments=[],
                              delete=AsyncMock())
    async def edit(**kwargs):
        message.embeds = [kwargs["embed"].copy()]
        bot.C.bidi_fix_embed(message.embeds[0])
        return message
    message.edit = AsyncMock(side_effect=edit)
    return message


class CrossChannelPanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.message = make_message(10)
        self.old = Channel(20, [self.message])
        self.default = Channel(21)
        self.guild = SimpleNamespace(id=30, text_channels=[self.old, self.default], threads=[])
        self.cfg = {"panels": {"gate": {"ch": 20, "msg": 10, "hash": "", "img_sha": ""}}}
        self.guild.active_threads = AsyncMock(return_value=[])
        self.patches = [patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=1))),
                        patch.object(bot, "get_cfg", side_effect=lambda _id: copy.deepcopy(self.cfg)),
                        # [إصلاح سباق مرجع اللوحة] الحارس يقرأ داخل المعاملة؛ نطبّق fn
                        # على نفس قاموس الإعداد كي يحاكي cfg_update الحقيقية.
                        patch.object(bot, "cfg_update", side_effect=lambda _gid, fn: fn(self.cfg)),
                        patch.object(bot, "save_cfg", side_effect=self.save),
                        patch.object(bot, "_get_static_panel_specs", return_value=[
                            ("configured", "gate", lambda: discord.Embed(title="Current"), None, None)]),
                        patch.object(bot, "_get_guide_panel_specs", return_value=[]),
                        patch.object(bot, "find_text_channel", return_value=self.default)]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def save(self, _guild, cfg):
        self.cfg = copy.deepcopy(cfg)

    async def test_sync_twice_edits_recorded_message_in_its_own_channel(self):
        with patch.object(bot, "_sync_roles_panels", new=AsyncMock(return_value=(0, 0, []))):
            first, errors1 = await bot.run_panels_diff_update(self.guild)
            second, errors2 = await bot.run_panels_diff_update(self.guild)
        self.assertFalse(errors1)
        self.assertFalse(errors2)
        self.assertEqual(first["changed"], 1)
        self.assertEqual(second["changed"], 0)
        self.assertEqual(self.cfg["panels"]["gate"]["ch"], self.old.id)
        self.assertEqual(self.message.edit.await_count, 1)
        self.old.send.assert_not_awaited()
        self.default.send.assert_not_awaited()
        self.default.fetch_message.assert_not_awaited()
        self.message.delete.assert_not_awaited()

    async def test_unavailable_recorded_channel_does_not_fall_back(self):
        self.guild.text_channels = [self.default]
        with patch.object(bot, "_sync_roles_panels", new=AsyncMock(return_value=(0, 0, []))):
            stats, errors = await bot.run_panels_diff_update(self.guild)
        self.assertEqual(stats["changed"], 0)
        self.assertTrue(errors)
        self.default.fetch_message.assert_not_awaited()
        self.default.send.assert_not_awaited()
        self.old.send.assert_not_awaited()
        self.message.edit.assert_not_awaited()

    async def test_recorded_channel_is_previewed_without_writes(self):
        with patch.object(bot, "save_cfg", side_effect=AssertionError("write")):
            result = dict(await bot.preview_tracked_panels(self.guild))
        self.assertEqual(result["gate"], "different")
        self.old.fetch_message.assert_awaited_once_with(self.message.id)
        self.default.fetch_message.assert_not_awaited()
        self.message.edit.assert_not_awaited()

    async def test_recovery_previews_other_channel_then_registers_only_after_approval(self):
        self.cfg = {"panels": {}}
        bot._apply_panel_marker(self.message.embeds[0], "gate")
        signatures = {"gate": ({"gate:button"}, "current")}
        def adopt(_path, _guild, key, channel_id, message_id, expected_ref):
            self.assertIsNone(expected_ref)
            new_cfg = copy.deepcopy(self.cfg)
            panel_publish_store._store_ref(new_cfg, key, channel_id, message_id)
            self.save(_guild, new_cfg)
        with (patch.object(bot, "_panel_recovery_target", return_value=self.default),
              patch.object(bot, "_panel_audit_signatures", return_value=signatures),
              patch.object(bot, "_panel_attempt_status", new=AsyncMock(return_value=None)),
              patch.object(panel_publish_store, "adopt", side_effect=adopt)):
            response, followup = SimpleNamespace(defer=AsyncMock()), SimpleNamespace(send=AsyncMock())
            interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=7),
                                          response=response, followup=followup)
            await bot.panel_recover_cmd.callback(interaction, "gate")
            self.assertEqual(self.cfg, {"panels": {}})
            self.assertIsInstance(followup.send.await_args.kwargs["view"], bot.PanelRecoveryConfirmView)
            await bot._approve_panel_candidate(self.guild, "gate", self.old.id, self.message.id, None)
        self.assertEqual(self.cfg["panels"]["gate"]["ch"], self.old.id)
        self.assertEqual(self.cfg["panels"]["gate"]["msg"], self.message.id)
        self.message.edit.assert_not_awaited()
        self.message.delete.assert_not_awaited()
        self.old.send.assert_not_awaited()

    async def test_ambiguous_cross_channel_candidates_never_show_approval(self):
        self.cfg = {"panels": {}}
        another = make_message(11)
        for message in (self.message, another):
            bot._apply_panel_marker(message.embeds[0], "gate")
        self.default.messages[another.id] = another
        signatures = {"gate": ({"gate:button"}, "current")}
        with (patch.object(bot, "_panel_recovery_target", return_value=self.default),
              patch.object(bot, "_panel_audit_signatures", return_value=signatures),
              patch.object(bot, "_panel_attempt_status", new=AsyncMock(return_value=None))):
            response, followup = SimpleNamespace(defer=AsyncMock()), SimpleNamespace(send=AsyncMock())
            interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=7),
                                          response=response, followup=followup)
            await bot.panel_recover_cmd.callback(interaction, "gate")
        self.assertIsNone(followup.send.await_args.kwargs["view"])
        self.assertEqual(self.cfg, {"panels": {}})
        self.message.edit.assert_not_awaited()
        another.edit.assert_not_awaited()

    async def test_tracked_role_in_other_channel_is_edited_in_place(self):
        self.cfg = {"panels": {"roles_multi": [10, 0, 0], "roles_multi_channels": [20]}}
        dummy_view = SimpleNamespace(children=[])
        with (patch.object(bot, "find_text_channel", return_value=None),
              patch.object(bot, "roles_panel_embeds", return_value=[object(), object(), object()]),
              patch.object(bot, "NationPanelView", return_value=dummy_view),
              patch.object(bot, "GamesPanelView", return_value=dummy_view),
              patch.object(bot, "StreamerPanelView", return_value=dummy_view),
              patch.object(bot, "_format_outgoing_view"), patch.object(bot.C, "bidi_fix_embed"),
              patch.object(bot, "_apply_panel_marker"), patch.object(bot, "asset_path", return_value=None),
              patch.object(bot, "_asset_file_sha256", return_value=""),
              patch.object(bot, "_panel_fingerprint", return_value="new"),
              patch.object(bot, "_message_matches_panel", return_value=False)):
            self.message.edit = AsyncMock(return_value=self.message)
            changed, cleaned, errors = await bot._sync_roles_panels(self.guild, tracked_only=True)
        self.assertEqual((changed, cleaned), (1, 0))
        # الخانتان غير المنشورتين تُتجاوزان كمعلومة وليس خطأ؛ اللوحة المسجّلة تُعدَّل في مكانها.
        self.assertEqual(errors, [])
        self.assertEqual(self.cfg["panels"]["roles_multi_channels"], [20])
        self.message.edit.assert_awaited_once()
        self.message.delete.assert_not_awaited()
        self.old.send.assert_not_awaited()
        self.default.send.assert_not_awaited()

    async def test_unknown_role_channel_does_not_fall_back_to_default(self):
        self.cfg = {"panels": {"roles_multi": [10], "roles_multi_channels": [999]}}
        dummy_view = SimpleNamespace(children=[])
        with (patch.object(bot, "roles_panel_embeds", return_value=[object(), object(), object()]),
              patch.object(bot, "NationPanelView", return_value=dummy_view),
              patch.object(bot, "GamesPanelView", return_value=dummy_view),
              patch.object(bot, "StreamerPanelView", return_value=dummy_view),
              patch.object(bot, "_format_outgoing_view"), patch.object(bot.C, "bidi_fix_embed"),
              patch.object(bot, "_apply_panel_marker"), patch.object(bot, "asset_path", return_value=None),
              patch.object(bot, "_asset_file_sha256", return_value=""),
              patch.object(bot, "_panel_fingerprint", return_value="new")):
            changed, cleaned, errors = await bot._sync_roles_panels(self.guild, tracked_only=True)
        self.assertEqual((changed, cleaned), (0, 0))
        self.assertTrue(errors)
        self.default.fetch_message.assert_not_awaited()
        self.message.edit.assert_not_awaited()

    async def test_recorded_active_thread_is_updated_without_sending(self):
        self.guild.text_channels = [self.default]
        self.guild.threads = [self.old]
        with patch.object(bot, "_sync_roles_panels", new=AsyncMock(return_value=(0, 0, []))):
            stats, errors = await bot.run_panels_diff_update(self.guild)
        self.assertFalse(errors)
        self.assertEqual(stats["changed"], 1)
        self.message.edit.assert_awaited_once()
        self.old.send.assert_not_awaited()
        self.message.delete.assert_not_awaited()

    async def test_malformed_role_channels_never_fall_back_to_default(self):
        self.cfg = {"panels": {"roles_multi": [10], "roles_multi_channels": {}}}
        changed, cleaned, errors = await bot._sync_roles_panels(self.guild, tracked_only=True)
        self.assertEqual((changed, cleaned), (0, 0))
        self.assertTrue(errors)
        self.default.fetch_message.assert_not_awaited()
        self.message.edit.assert_not_awaited()

    async def test_direct_upsert_uses_recorded_channel_even_when_given_the_default(self):
        sender = await bot._panel_sender(self.default, discord.Embed(title="Current"), None, panel_key="gate")
        await bot.upsert_panel(self.guild, self.default, "gate", sender)
        self.old.fetch_message.assert_awaited_once_with(10)
        self.default.fetch_message.assert_not_awaited()
        self.message.edit.assert_awaited_once()
        self.default.send.assert_not_awaited()
        self.message.delete.assert_not_awaited()

    async def test_pin_uses_recorded_channel_not_the_configured_channel(self):
        self.default.guild = self.guild
        self.old.guild = self.guild
        self.message.pinned = True
        self.message.pin = AsyncMock()
        errors = []
        result = await bot._pin_panel(self.default, "gate", errors=errors)
        self.assertTrue(result)
        self.assertEqual(errors, [])
        self.old.fetch_message.assert_awaited_once_with(10)
        self.default.fetch_message.assert_not_awaited()
        self.message.pin.assert_not_awaited()

    async def test_missing_configured_channel_does_not_block_registered_channel(self):
        with (patch.object(bot, "find_text_channel", return_value=None),
              patch.object(bot, "_sync_roles_panels", new=AsyncMock(return_value=(0, 0, [])))):
            stats, errors = await bot.run_panels_diff_update(self.guild)
        self.assertFalse(errors)
        self.assertEqual(stats["changed"], 1)
        self.message.edit.assert_awaited_once()
        self.old.send.assert_not_awaited()

    async def test_recovery_finds_and_registers_candidate_in_active_thread(self):
        self.cfg = {"panels": {}}
        self.guild.text_channels = [self.default]
        self.guild.threads = [self.old]
        bot._apply_panel_marker(self.message.embeds[0], "gate")
        signatures = {"gate": ({"gate:button"}, "current")}
        def adopt(_path, guild_id, key, channel_id, message_id, expected_ref):
            new_cfg = copy.deepcopy(self.cfg)
            panel_publish_store._store_ref(new_cfg, key, channel_id, message_id)
            self.save(guild_id, new_cfg)
        with (patch.object(bot, "_panel_recovery_target", return_value=self.default),
              patch.object(bot, "_panel_audit_signatures", return_value=signatures),
              patch.object(bot, "_panel_attempt_status", new=AsyncMock(return_value=None)),
              patch.object(panel_publish_store, "adopt", side_effect=adopt)):
            response, followup = SimpleNamespace(defer=AsyncMock()), SimpleNamespace(send=AsyncMock())
            interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=7),
                                          response=response, followup=followup)
            await bot.panel_recover_cmd.callback(interaction, "gate")
            self.assertIsInstance(followup.send.await_args.kwargs["view"], bot.PanelRecoveryConfirmView)
            await bot._approve_panel_candidate(self.guild, "gate", self.old.id, self.message.id, None)
        self.assertEqual(self.cfg["panels"]["gate"]["ch"], self.old.id)
        self.message.edit.assert_not_awaited()
        self.message.delete.assert_not_awaited()
