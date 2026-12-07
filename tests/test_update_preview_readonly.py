"""The update status must not run migrations or mutate stored state."""
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-preview-tests-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

import bot
import config as C


class UpdatePreviewTests(unittest.TestCase):
    def test_status_is_read_only_and_warns_about_limits(self):
        migrations = (("pending", "An update", object()),)
        with (patch.object(bot, "_get_applied_updates", return_value={}) as read,
              patch.object(bot, "_ensure_baseline_updates", side_effect=AssertionError("write")),
              patch.object(bot, "_mark_update_applied", side_effect=AssertionError("write")),
              patch.object(bot, "LIVE_UPDATE_MIGRATIONS", migrations)):
            text = C._BIDI_CLEAN_RX.sub("", bot.build_update_status_text(SimpleNamespace(id=17)))
        read.assert_called_once_with(17)
        self.assertIn("pending", text)
        self.assertIn("not a live diff", text)
        self.assertIn("may change or delete resources", text)

    def test_empty_pending_does_not_claim_server_verified(self):
        with (patch.object(bot, "_get_applied_updates", return_value={}),
              patch.object(bot, "LIVE_UPDATE_MIGRATIONS", ())):
            text = C._BIDI_CLEAN_RX.sub("", bot.build_update_status_text(SimpleNamespace(id=17)))
        self.assertIn("لم نتحقق", text)


class DefaultUpdatePreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_update_only_previews_and_never_runs_repair(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=22),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()))
        with (patch.object(bot, "_get_applied_updates", return_value={}),
              patch.object(bot, "run_full_setup_repair", new=AsyncMock()) as repair,
              patch.object(bot, "run_panels_diff_update", new=AsyncMock()) as panels,
              patch.object(bot, "run_fixperms", new=AsyncMock()) as perms):
            await bot.update_cmd.callback(interaction)
        repair.assert_not_awaited()
        panels.assert_not_awaited()
        perms.assert_not_awaited()
        interaction.response.defer.assert_not_awaited()
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertFalse(kwargs["allowed_mentions"].everyone)

    async def test_disabled_duplicate_cleanup_never_marks_migration_success(self):
        with (patch.object(bot, "run_panels_diff_update", new=AsyncMock()) as panels,
              self.assertRaisesRegex(RuntimeError, "disabled")):
            await bot._mig_2026_r47_polish_and_deduplicate_panels(SimpleNamespace(id=22))
        panels.assert_not_awaited()


class StructurePreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_never_runs_repair_and_warns_about_omissions(self):
        guild = SimpleNamespace(roles=[], categories=[], channels=[])
        interaction = SimpleNamespace(guild=guild, response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot, "run_full_setup_repair", new=AsyncMock()) as repair,
              patch.object(bot, "run_fixperms", new=AsyncMock()) as perms,
              patch.object(bot, "run_panels_diff_update", new=AsyncMock()) as panels):
            await bot.update_cmd.callback(interaction, scope="preview_structure")
        repair.assert_not_awaited()
        perms.assert_not_awaited()
        panels.assert_not_awaited()
        message = interaction.followup.send.await_args.args[0]
        self.assertIn("الكاش", message)
        self.assertIn("الستريمرز", message)
        self.assertIn("نتائج إضافية", message)
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
        self.assertFalse(interaction.followup.send.await_args.kwargs["allowed_mentions"].everyone)

    def test_name_in_wrong_category_or_duplicate_is_never_a_clean_match(self):
        category = SimpleNamespace(name=C.CAT_GATEWAY, id=10)
        other = SimpleNamespace(name=C.CAT_GATEWAY, id=11)
        guild = SimpleNamespace(roles=[], categories=[category, other], channels=[])
        findings = bot.preview_server_structure(guild)
        self.assertIn(("category", C.CAT_GATEWAY, "ambiguous"), findings)
        self.assertIn(("text", C.CH_RULES, "ambiguous"), findings)

    def test_wrong_parent_and_duplicate_channel_are_reported(self):
        class FakeText:
            def __init__(self, category_id):
                self.name = C.CH_RULES
                self.category_id = category_id
        parent = SimpleNamespace(name=C.CAT_GATEWAY, id=10)
        guild = SimpleNamespace(roles=[], categories=[parent], channels=[FakeText(11)])
        with patch.object(bot.discord, "TextChannel", FakeText):
            self.assertIn(("text", C.CH_RULES, "review"), bot.preview_server_structure(guild))
            guild.channels.append(FakeText(10))
            self.assertIn(("text", C.CH_RULES, "ambiguous"), bot.preview_server_structure(guild))


class GatewayPermissionsPreviewTests(unittest.IsolatedAsyncioTestCase):
    def test_incomplete_cache_fails_closed_as_candidates(self):
        default = SimpleNamespace(name='everyone')
        guild = SimpleNamespace(roles=[], default_role=default, text_channels=[])
        findings = bot.preview_gateway_permissions(guild)
        self.assertEqual(len(findings), 5)
        self.assertEqual(sum(status == 'role_unavailable' for _, _, status in findings), 2)
        self.assertEqual(sum(status == 'channel_unavailable' for _, _, status in findings), 3)

    def test_effective_role_permissions_are_compared_without_edits(self):
        default = SimpleNamespace(name='everyone')
        verified = SimpleNamespace(name=C.VERIFIED_ROLE)
        def channel(name, base_view, base_send, verified_view, verified_send):
            def permissions_for(role):
                view, send = ((base_view, base_send) if role is default else (verified_view, verified_send))
                return SimpleNamespace(view_channel=view, send_messages=send)
            return SimpleNamespace(name=name, permissions_for=permissions_for, edit=AsyncMock())
        rules = channel(C.CH_RULES, True, False, True, False)
        verify = channel(C.CH_VERIFY, True, False, False, False)
        trap = channel(C.CH_TRAP, False, False, True, True)
        guild = SimpleNamespace(roles=[verified], default_role=default, text_channels=[rules, verify, trap])
        self.assertEqual(bot.preview_gateway_permissions(guild), [])
        trap.permissions_for = lambda role: SimpleNamespace(view_channel=True, send_messages=True)
        self.assertIn((C.CH_TRAP, 'everyone', 'different'), bot.preview_gateway_permissions(guild))
        rules.edit.assert_not_awaited()
        verify.edit.assert_not_awaited()
        trap.edit.assert_not_awaited()

    async def test_command_does_not_apply_permissions(self):
        guild = SimpleNamespace(roles=[], default_role=SimpleNamespace(name='everyone'), text_channels=[])
        interaction = SimpleNamespace(guild=guild, response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with patch.object(bot, 'run_fixperms', new=AsyncMock()) as fix:
            await bot.update_cmd.callback(interaction, scope='preview_gateway')
        fix.assert_not_awaited()
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])
        self.assertIn('لا تشمل الأعضاء', interaction.followup.send.await_args.args[0])
