"""The update status must not run migrations or mutate stored state."""
import asyncio  # Used to verify the setup progress callback is a coroutine function.
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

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

    async def test_mutating_update_scope_requires_separate_single_use_confirmation(self):
        import discord

        user = MagicMock(spec=discord.Member)
        user.id = 101
        user.bot = False
        user.guild = SimpleNamespace(id=22)
        user.roles = []
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=22), user=user,
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        repair_result = ([], 0, {"categories": 0, "channels": 0}, [])
        with (patch.object(C, "OWNER_IDS", [101]),
              patch.object(C, "DB_FILE", "/tmp/update-confirm-no-db.sqlite"),
              patch.object(bot, "run_full_setup_repair", new=AsyncMock(return_value=repair_result)) as repair,
              patch.object(bot, "run_panels_diff_update", new=AsyncMock()) as panels,
              patch.object(bot, "run_fixperms", new=AsyncMock()) as perms,
              patch.object(bot, "build_update_status_text", return_value="preview status"),
              patch.object(bot, "preview_server_structure", return_value=[]),
              patch.object(bot, "preview_gateway_permissions", return_value=[]),
              patch.object(bot, "preview_tracked_panels", new=AsyncMock(return_value=[])),
              patch.object(migration_readiness, "inspect", return_value=[])):
            await bot.update_cmd.callback(interaction, scope="pending")
            confirm = interaction.followup.send.await_args.kwargs["view"]
            self.assertIsInstance(confirm, bot._admin_subsystem.components.UpdateExecutionConfirm)
            self.assertIn("تأكيد مستقل", interaction.followup.send.await_args.args[0])
            repair.assert_not_awaited()

            await confirm.confirm.callback(interaction)
            repair.assert_awaited_once_with(interaction.guild)
            self.assertIn("اكتملت مطابقة موارد", interaction.followup.send.await_args.args[0])
            await confirm.confirm.callback(interaction)
            repair.assert_awaited_once()
            panels.assert_not_awaited()
            perms.assert_not_awaited()

    async def test_update_confirmation_rechecks_owner_before_mutating(self):
        import discord

        user = MagicMock(spec=discord.Member)
        user.id = 101
        user.bot = False
        user.guild = SimpleNamespace(id=22)
        user.roles = []
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=22), user=user,
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with (patch.object(C, "OWNER_IDS", [101]),
              patch.object(C, "DB_FILE", "/tmp/update-confirm-no-db.sqlite"),
              patch.object(bot, "run_fixperms", new=AsyncMock()) as perms,
              patch.object(bot, "preview_gateway_permissions", return_value=[])):
            await bot.update_cmd.callback(interaction, scope="perms")
            confirm = interaction.followup.send.await_args.kwargs["view"]
            with patch.object(C, "OWNER_IDS", []):
                await confirm.confirm.callback(interaction)
            perms.assert_not_awaited()
            self.assertIn("Owner only", interaction.response.send_message.await_args.args[0])

    async def test_update_confirmation_rechecks_preview_before_mutating(self):
        import discord

        user = MagicMock(spec=discord.Member)
        user.id = 101
        user.bot = False
        user.guild = SimpleNamespace(id=22)
        user.roles = []
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=22), user=user,
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with (patch.object(C, "OWNER_IDS", [101]),
              patch.object(C, "DB_FILE", "/tmp/update-confirm-no-db.sqlite"),
              patch.object(bot, "run_fixperms", new=AsyncMock()) as perms,
              patch.object(bot, "preview_gateway_permissions", side_effect=[[], [("verify", "everyone", "different")]])):
            await bot.update_cmd.callback(interaction, scope="perms")
            confirm = interaction.followup.send.await_args.kwargs["view"]
            await confirm.confirm.callback(interaction)
            perms.assert_not_awaited()
            self.assertIn("تغيّرت نتيجة المعاينة", interaction.followup.send.await_args.args[0])


class SetupConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def _request(self):
        import discord

        user = MagicMock(spec=discord.Member)
        user.id = 101
        user.bot = False
        user.guild = SimpleNamespace(id=22)
        user.roles = []
        guild = SimpleNamespace(id=22, me=SimpleNamespace(
            guild_permissions=SimpleNamespace(administrator=True)), text_channels=[])
        interaction = SimpleNamespace(
            guild=guild, user=user,
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        return interaction

    async def test_setup_previews_then_requires_one_owner_confirmation(self):
        interaction = self._request()
        setup_result = (0, [], {
            "roles_created": 0, "categories": 0, "channels": 0,
            "trap": "#trap", "verify": "#verify", "roles_panel": "#roles",
            "streamers_synced": 0, "streamer_channels": 0, "stream_channels_deleted": 0,
        })
        with (patch.object(bot, "_setup_preflight", new=AsyncMock(return_value=("Preview summary", "same"))) as preview,
              patch.object(bot, "run_setup", new=AsyncMock(return_value=setup_result)) as setup,
              patch.object(bot, "_cleanup_public_personal_invite_cards", new=AsyncMock(return_value=(0, []))),
              patch.object(bot, "staff_level", return_value=5)):
            await bot.setup_cmd.callback(interaction)
            preview.assert_awaited_once_with(interaction.guild)
            setup.assert_not_awaited()
            message = interaction.followup.send.await_args
            self.assertIn("Preview summary", message.args[0])
            self.assertIn("تأكيد", message.args[0])
            confirmation = message.kwargs["view"]
            self.assertIsInstance(confirmation, bot.SetupConfirmView)

            await confirmation.confirm.callback(interaction)
            # [إصلاح I16] /setup الآن يمرّر كولبك تقدم حي (progress) مع السيرفر؛
            # الكولبك يحدّث رسالة الحالة كل ثانيتين ولا يغيّر نتائج الإعداد.
            setup.assert_awaited_once()
            setup_kwargs = setup.await_args.kwargs
            self.assertIn("progress", setup_kwargs)
            self.assertTrue(asyncio.iscoroutinefunction(setup_kwargs["progress"]))
            self.assertIn("تم بناء السيرفر", interaction.followup.send.await_args.args[0])
            await confirmation.confirm.callback(interaction)
            setup.assert_awaited_once()
            self.assertIn("استُخدم التأكيد", interaction.response.send_message.await_args.args[0])

    async def test_setup_stale_preview_or_revoked_owner_never_runs(self):
        interaction = self._request()
        with (patch.object(bot, "_setup_preflight", new=AsyncMock(
                  side_effect=[("Preview summary", "before"), ("Changed summary", "after")])),
              patch.object(bot, "run_setup", new=AsyncMock()) as setup,
              patch.object(bot, "staff_level", return_value=5)):
            await bot.setup_cmd.callback(interaction)
            confirmation = interaction.followup.send.await_args.kwargs["view"]
            await confirmation.confirm.callback(interaction)
            setup.assert_not_awaited()
            self.assertIn("تغيّرت نتيجة المعاينة", interaction.followup.send.await_args.args[0])

        interaction = self._request()
        with (patch.object(bot, "_setup_preflight", new=AsyncMock(return_value=("Preview summary", "same"))),
              patch.object(bot, "run_setup", new=AsyncMock()) as setup,
              patch.object(bot, "staff_level", return_value=4)):
            await bot.setup_cmd.callback(interaction)
            confirmation = interaction.followup.send.await_args.kwargs["view"]
            await confirmation.confirm.callback(interaction)
            setup.assert_not_awaited()
            self.assertIn("Owner/requester only", interaction.response.send_message.await_args.args[0])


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
        self.assertIn(("text", C.GAM_NEWS, "missing"), findings)
        self.assertIn(("text", C.CH_GAME_PLAY, "missing"), findings)
        # خطة 26 قناة: لقطات الألعاب دُمجت في media-hub (Community) — فلا دخول منفصل
        # للـ clips داخل Gaming، ولا فويس ثابت في الألعاب
        self.assertEqual(
            [name for kind, name, status in findings
             if kind == "text" and status == "missing"].count(C.CH_MEDIA), 1)
        self.assertNotIn(("voice", C.CH_GAME_JOIN, "missing"), findings)

    def test_separate_game_categories_do_not_treat_sibling_labels_as_duplicates(self):
        class FakeText:
            def __init__(self, name, category_id):
                self.name = name
                self.category_id = category_id

        gaming = SimpleNamespace(name=C.CAT_GAMING, id=10)
        game_categories = [
            SimpleNamespace(name=f"{emoji} {name}", id=index + 20)
            for index, (emoji, name) in enumerate(C.GAMES)
        ]
        channels = [
            FakeText(channel_name, category.id)
            for category in game_categories
            for channel_name in (C.GCH_CHAT, C.GCH_CLIPS)
        ]
        guild = SimpleNamespace(
            roles=[], categories=[gaming, *game_categories], channels=channels)
        with (patch.object(C, "GAME_SECTIONS_SEPARATE", True),
              patch.object(bot.discord, "TextChannel", FakeText)):
            findings = bot.preview_server_structure(guild)
        self.assertFalse(any(
            kind == "text" and name in (C.GCH_CHAT, C.GCH_CLIPS)
            and status in ("missing", "ambiguous", "review")
            for kind, name, status in findings
        ))

    def test_unexpected_channels_inside_separate_game_sections_are_reported(self):
        class FakeText:
            def __init__(self, name, category_id):
                self.name = name
                self.category_id = category_id

        class FakeVoice:
            def __init__(self, name, category_id):
                self.name = name
                self.category_id = category_id

        gaming = SimpleNamespace(name=C.CAT_GAMING, id=10)
        game_category = SimpleNamespace(name=f"{C.GAMES[0][0]} {C.GAMES[0][1]}", id=20)
        expected_chat = FakeText(C.GCH_CHAT, game_category.id)
        expected_clips = FakeText(C.GCH_CLIPS, game_category.id)
        extra_text = FakeText("💬・untracked-game-channel", game_category.id)
        extra_voice = FakeVoice("🔊・unexpected-game-voice", game_category.id)
        guild = SimpleNamespace(
            roles=[], categories=[gaming, game_category],
            channels=[expected_chat, expected_clips, extra_text, extra_voice])
        with (patch.object(C, "GAME_SECTIONS_SEPARATE", True),
              patch.object(bot.discord, "TextChannel", FakeText),
              patch.object(bot.discord, "VoiceChannel", FakeVoice)):
            findings = bot.preview_server_structure(guild)
        self.assertIn(("channel", extra_text.name, "unexpected_in_gaming"), findings)
        self.assertIn(("channel", extra_voice.name, "unexpected_in_gaming"), findings)
        self.assertNotIn(("channel", expected_chat.name, "unexpected_in_gaming"), findings)
        self.assertNotIn(("channel", expected_clips.name, "unexpected_in_gaming"), findings)

    def test_stale_separate_game_category_is_reviewed_when_layout_is_collapsed(self):
        stale = SimpleNamespace(name=f"{C.GAMES[0][0]} {C.GAMES[0][1]}", id=20)
        gaming = SimpleNamespace(name=C.CAT_GAMING, id=10)
        guild = SimpleNamespace(roles=[], categories=[gaming, stale], channels=[])
        with patch.object(C, "GAME_SECTIONS_SEPARATE", False):
            findings = bot.preview_server_structure(guild)
        self.assertIn(("category", stale.name, "unexpected_in_gaming"), findings)

    def test_missing_parent_is_not_reported_as_duplicate_or_ambiguous(self):
        guild = SimpleNamespace(roles=[], categories=[], channels=[])
        findings = bot.preview_server_structure(guild)
        self.assertIn(("text", C.CH_RULES, "missing"), findings)
        self.assertNotIn(("text", C.CH_RULES, "ambiguous"), findings)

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

    def test_non_gaming_channels_are_flagged_in_gaming_without_flagging_team_voices(self):
        class FakeText:
            def __init__(self, name, category_id):
                self.name = name
                self.category_id = category_id

        class FakeVoice:
            def __init__(self, name, category_id):
                self.name = name
                self.category_id = category_id

        gaming = SimpleNamespace(name=C.CAT_GAMING, id=10)
        extra = FakeText("💬・old-general", 10)
        # الخطة المعتمدة: Gaming نصي فقط (شات/أخبار/ألعاب مجانية) — game-rooms في Community
        valid = FakeText(C.GAM_CHAT, 10)
        misplaced_entry = FakeText(C.CH_GAME_PLAY, 10)
        misplaced_voice = FakeVoice(C.CH_VOICE_MAIN, 10)
        team_voice = FakeVoice("🎮・valorant-squad", 10)
        guild = SimpleNamespace(
            roles=[], categories=[gaming],
            channels=[extra, valid, misplaced_entry, misplaced_voice, team_voice])
        with (patch.object(bot.discord, "TextChannel", FakeText),
              patch.object(bot.discord, "VoiceChannel", FakeVoice)):
            findings = bot.preview_server_structure(guild)
        self.assertIn(("channel", extra.name, "unexpected_in_gaming"), findings)
        self.assertIn(("channel", misplaced_voice.name, "unexpected_in_gaming"), findings)
        self.assertIn(("channel", misplaced_entry.name, "unexpected_in_gaming"), findings)
        self.assertNotIn(("channel", valid.name, "unexpected_in_gaming"), findings)
        self.assertNotIn(("channel", team_voice.name, "unexpected_in_gaming"), findings)


class StructurePreviewCommandTests(unittest.TestCase):
    def test_command_renders_new_unexpected_channel_statuses(self):
        import asyncio

        async def run():
            guild = SimpleNamespace(id=1)
            interaction = SimpleNamespace(
                guild=guild,
                response=SimpleNamespace(defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            findings = [
                ("channel", "extra-general", "unexpected_in_general"),
                ("channel", "extra-game", "unexpected_in_gaming"),
            ]
            with patch.object(bot, "preview_server_structure", return_value=findings):
                await bot.update_cmd.callback(interaction, scope="preview_structure")
            message = interaction.followup.send.await_args.args[0]
            self.assertIn("قناة زائدة في General", message)
            self.assertIn("عنصر زائد في قسم Gaming أو أجزائه", message)
            self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
        asyncio.run(run())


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
        # الخطة المعتمدة: المصيدة ظاهرة للغير مفعل للقراءة فقط (view=True, send=False)
        trap = channel(C.CH_TRAP, True, False, True, True)
        guild = SimpleNamespace(roles=[verified], default_role=default, text_channels=[rules, verify, trap])
        self.assertEqual(bot.preview_gateway_permissions(guild), [])
        # لو الغير مفعل بقى يقدر يكتب في المصيدة → انحراف لازم يطلع في المعاينة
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
        # الخطة المعتمدة: General يحمل كل القنوات العامة — Community مدخلا الروومات فقط
        self.assertIn(['ch_chat', 'ch_cmds', 'ch_inv', 'ch_intro', 'ch_media',
                       'ch_sugg', 'stats_v'], groups)
        self.assertIn(['game_play_ch', 'hangout_ch'], groups)
        self.assertIn(['tickets_ch', 'shop_ch'], groups)
        self.assertIn(['op_chat', 'admin_rooms_ch', 'op_plog', 'op_slog'], groups)
        # Gaming نصي فقط — الروومات الديناميكية تتولد في Community
        self.assertIn(['g_chat', 'g_news', 'g_free_games'], groups)
        self.assertIn(['game_chat', 'game_clips'], groups)
        self.assertNotIn(['game_play_ch', 'g_chat', 'g_news', 'g_free_games'], groups)

    def test_separate_game_categories_are_ordered_after_the_gaming_category(self):
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(bot.run_setup))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
        self.assertTrue(any(
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == 'game_categories'
            and call.func.attr == 'append'
            and call.args and isinstance(call.args[0], ast.Name)
            and call.args[0].id == 'game_category'
            for call in calls
        ))
        self.assertTrue(any(
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == 'ordered_categories'
            and call.func.attr == 'extend'
            and call.args and isinstance(call.args[0], ast.Name)
            and call.args[0].id == 'game_categories'
            for call in calls
        ))
