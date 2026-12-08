"""The update status must not run migrations or mutate stored state."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-preview-tests-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

bot = importlib.import_module('bot')
C = importlib.import_module('config')
content_outbox = importlib.import_module('content_outbox')
game_room_identity = importlib.import_module('game_room_identity')
game_room_reservations = importlib.import_module('game_room_reservations')
migration_readiness = importlib.import_module('migration_readiness')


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

    def test_separate_gaming_layout_still_previews_free_games(self):
        parent = SimpleNamespace(name=C.CAT_GAMING, id=10)
        guild = SimpleNamespace(roles=[], categories=[parent], channels=[])
        with patch.object(C, "GAME_SECTIONS_SEPARATE", True):
            findings = bot.preview_server_structure(guild)
        self.assertIn(("text", C.GAM_FREE_GAMES, "missing"), findings)
        self.assertNotIn(("text", C.GAM_NEWS, "missing"), findings)

    def test_rob_run_category_and_channels_are_included_in_read_only_preview(self):
        category = SimpleNamespace(name=C.CAT_ROB_RUN, id=77)
        guild = SimpleNamespace(roles=[], categories=[category], channels=[])
        findings = bot.preview_server_structure(guild)
        expected_text = (C.ROB_RUN_START, C.ROB_RUN_COLLECTIONS, C.ROB_RUN_DATABASE,
                         C.ROB_RUN_MAPS, C.ROB_RUN_UPDATES, C.ROB_RUN_CHAT)
        for name in expected_text:
            self.assertIn(("text", name, "missing"), findings)
        self.assertIn(("voice", C.ROB_RUN_VOICE, "missing"), findings)
        self.assertNotIn(("category", C.CAT_ROB_RUN, "missing"), findings)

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


class UpgradeOverviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_overview_reports_sections_and_never_repairs(self):
        guild = SimpleNamespace(id=22, categories=[], text_channels=[])
        interaction = SimpleNamespace(guild=guild, response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        summary = {key: 0 for key in ('category_unavailable', 'channel_unavailable', 'invalid_platforms',
                                      'invalid_channels', 'duplicate_channels', 'orphan_rows',
                                      'shared_categories', 'wrong_category', 'missing_expected',
                                      'unexpected_active')}
        summary['creators'] = 2
        with (patch.object(bot, 'preview_server_structure', return_value=[('role', 'x', 'missing')]),
              patch.object(bot, 'preview_gateway_permissions', return_value=[]),
              patch.object(bot, 'preview_tracked_panels', new=AsyncMock(return_value=[('a', 'different'), ('b', 'untracked')])),
              patch.object(game_room_identity, 'read_report', return_value=({}, [], True, {})),
              patch.object(bot.streamer_audit, 'snapshot', return_value=([], [], False)),
              patch.object(bot.streamer_audit, 'summarize', return_value=summary),
              patch.object(game_room_reservations, 'audit_ledger', side_effect=OSError()),
              patch.object(content_outbox, 'audit', side_effect=OSError()),
              patch.object(migration_readiness, 'inspect', return_value=[('a', 'missing'), ('b', 'review')]),
              patch.object(bot, 'run_full_setup_repair', new=AsyncMock()) as repair,
              patch.object(bot, 'run_panels_diff_update', new=AsyncMock()) as panels,
              patch.object(bot, 'run_fixperms', new=AsyncMock()) as perms):
            await bot.update_cmd.callback(interaction, scope='review_all')
        repair.assert_not_awaited()
        panels.assert_not_awaited()
        perms.assert_not_awaited()
        msg = interaction.followup.send.await_args.args[0]
        for fragment in ('الهيكل', 'البوابة', 'اللوحات', 'الغرف', 'الصنّاع', 'العينة مقطوعة', 'panels_diff', '1 غير موجود، 1 مختلف'):
            self.assertIn(fragment, msg)
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])
        self.assertFalse(interaction.followup.send.await_args.kwargs['allowed_mentions'].everyone)

    async def test_failures_are_independent_and_not_reported_as_clean(self):
        guild = SimpleNamespace(id=22, categories=[], text_channels=[])
        with (patch.object(bot, 'preview_server_structure', side_effect=ValueError()),
              patch.object(bot, 'preview_gateway_permissions', return_value=[]),
              patch.object(bot, 'preview_tracked_panels', new=AsyncMock(side_effect=OSError())),
              patch.object(game_room_identity, 'read_report', side_effect=OSError()),
              patch.object(bot.streamer_audit, 'snapshot', side_effect=OSError()),
              patch.object(game_room_reservations, 'audit_ledger', side_effect=OSError()),
              patch.object(content_outbox, 'audit', side_effect=OSError()),
              patch.object(migration_readiness, 'inspect', return_value=[])):
            msg = await bot.preview_upgrade_overview(guild)
        self.assertEqual(msg.count('تعذّر الفحص'), 4)
        self.assertIn('البوابة: 0', msg)
        self.assertIn('لا يثبتان', msg)

    async def test_optional_ledgers_report_review_and_truncation_independently(self):
        guild = SimpleNamespace(id=22, categories=[], text_channels=[])
        room_counts = dict.fromkeys(('reserved', 'unknown', 'invalid_intents', 'unresolved_rooms',
                                     'duplicate_games', 'untracked_rooms', 'stale_recorded',
                                     'unpaired_pending', 'orphan_owner_locks', 'invalid_owner_locks'), 0)
        room_counts['unknown'] = 1
        content_counts = {'reserved': 2, 'unknown': 1, 'invalid': 0, 'shared_message': 0}
        with (patch.object(bot, 'preview_server_structure', return_value=[]),
              patch.object(bot, 'preview_gateway_permissions', return_value=[]),
              patch.object(bot, 'preview_tracked_panels', new=AsyncMock(return_value=[])),
              patch.object(game_room_identity, 'read_report', return_value=({}, [], False, {})),
              patch.object(bot.streamer_audit, 'snapshot', side_effect=OSError()),
              patch.object(game_room_reservations, 'audit_ledger', return_value=(room_counts, True)),
              patch.object(content_outbox, 'audit', return_value=(content_counts, False)),
              patch.object(migration_readiness, 'inspect', side_effect=OSError())):
            msg = await bot.preview_upgrade_overview(guild)
        self.assertIn('حجز الغرف: مؤشرات مراجعة 1؛ العينة مقطوعة', msg)
        self.assertIn('سجل المحتوى: مؤشرات مراجعة 3', msg)
        self.assertIn('/game_room_intents', msg)
        self.assertIn('/content_audit', msg)

    async def test_missing_optional_tables_are_not_reported_clean(self):
        import sqlite3
        guild = SimpleNamespace(id=22, categories=[], text_channels=[])
        with (patch.object(bot, 'preview_server_structure', return_value=[]),
              patch.object(bot, 'preview_gateway_permissions', return_value=[]),
              patch.object(bot, 'preview_tracked_panels', new=AsyncMock(return_value=[])),
              patch.object(game_room_identity, 'read_report', return_value=({}, [], False, {})),
              patch.object(bot.streamer_audit, 'snapshot', side_effect=OSError()),
              patch.object(game_room_reservations, 'audit_ledger', side_effect=sqlite3.OperationalError()),
              patch.object(content_outbox, 'audit', side_effect=sqlite3.OperationalError()),
              patch.object(migration_readiness, 'inspect', return_value=[])):
            msg = await bot.preview_upgrade_overview(guild)
        self.assertIn('حجز الغرف: غير متاح أو غير مجهز', msg)
        self.assertIn('سجل المحتوى: غير متاح أو غير مجهز', msg)


class SetupOrderContractTests(unittest.TestCase):
    def test_setup_channel_order_matches_documented_groups(self):
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(bot.run_setup))
        groups = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == '_order_channels' and node.args
                    and isinstance(node.args[0], ast.List)):
                groups.append([item.id for item in node.args[0].elts if isinstance(item, ast.Name)])
        self.assertIn(['rules_ch', 'verify_ch', 'welcome_ch', 'roles_ch', 'trap'], groups)
        self.assertIn(['n_ann', 'n_lvl'], groups)
        self.assertIn(['ch_chat', 'ch_cmds', 'ch_inv', 'ch_intro', 'ch_media', 'ch_sugg', 'ch_clan'], groups)
        self.assertIn(['tickets_ch', 'shop_ch'], groups)
        self.assertIn(['op_chat', 'admin_rooms_ch', 'op_plog', 'op_slog', 'op_voice'], groups)
        self.assertIn(['game_play_ch', 'g_chat', 'g_news', 'g_free_games', 'g_clips',
                       'g_join', 'v_main', 'afk_v', 'stats_v'], groups)
