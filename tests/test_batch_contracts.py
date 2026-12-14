"""عقود دفعة الإصلاح الموحّدة (H-1 / M-1..M-6 / I13..I23 / F-17 القائمة البيضاء).

تقيّد الإصلاحات ضد الانتكاس:
1. PERSISTENT_CARD_WHITELIST: 14 بطاقة وظيفية تفاعلية مستثناة صراحةً من delete_after.
2. H-1: get_role يحل الأدوار المحمية بالمعرّف المسجّل أولًا + كاش TTL + إبطال عند الحفظ.
3. M-1: safe_external_text يهرب الماركداون ويعطّل منشنات الجميع ويقص الطول.
4. M-3/M-4: كولداون /when والاقتراحات + ذرية حصص التزكية في معاملة واحدة.
5. I13/I14: pacing + retry-on-429 لإنشاء موارد /setup + كشف الازدواج المبكر.
6. I15/I16/I18: تقارب /setup الكامل + بث التقدم + حماية التقرير النهائي.
7. I21: التبني التلقائي الآمن للوحات الرتب عند التطابق التام.
"""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch


_test_dir = tempfile.TemporaryDirectory(prefix="cb-batch-contracts-")
atexit.register(_test_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_test_dir.name, "test.db")

bot = importlib.import_module('bot')
C = importlib.import_module('config')
F = bot.F


class PersistentCardWhitelistTests(unittest.TestCase):
    """عقد القائمة البيضاء: 14 بطاقة وظيفية، بأسماء واضحة وبلا تكرار."""

    def test_whitelist_has_exactly_14_unique_entries(self):
        self.assertEqual(len(C.PERSISTENT_CARD_WHITELIST), 14)
        self.assertEqual(len(set(C.PERSISTENT_CARD_WHITELIST)), 14)

    def test_named_examples_are_present(self):
        for key in ("welcome_greet_card", "suggestion_card", "session_card",
                    "shop_panel", "social_game_cards", "roles_panels"):
            self.assertIn(key, C.PERSISTENT_CARD_WHITELIST)

    def test_ttl_constants_exist(self):
        for attr in ("EPHEMERAL_MSG_TTL", "PUBLIC_REPORT_TTL", "WELCOME_MSG_TTL",
                     "WHEN_COOLDOWN", "SUGGEST_COOLDOWN", "SALUTE_WEEKLY_LIMIT"):
            self.assertTrue(hasattr(C, attr), attr)


class ProtectedRoleResolutionTests(unittest.IsolatedAsyncioTestCase):
    """عقد H-1: الحل بالمعرّف أولًا — رتبة مقلّدة بنفس الاسم لا تنتحل الرتبة المحمية."""

    def _guild(self, protected_id=555, spoofed_id=666):
        protected = SimpleNamespace(id=protected_id, name=C.VERIFIED_ROLE, managed=False)
        spoofed = SimpleNamespace(id=spoofed_id, name=C.VERIFIED_ROLE, managed=False)
        guild = SimpleNamespace(id=1, get_role=lambda rid: protected if rid == protected_id else
                                (spoofed if rid == spoofed_id else None),
                                roles=[spoofed, protected])
        return guild, protected, spoofed

    def test_registered_id_wins_over_name_spoof(self):
        guild, protected, spoofed = self._guild()
        with (patch.object(bot, "_PROTECTED_RECORDS_CACHE", {}),
              patch.object(bot.staff_roles, "protected_records",
                           return_value={"verified": protected.id})):
            role = bot.get_role(guild, C.VERIFIED_ROLE)
            self.assertIs(role, protected)

    def test_missing_registry_falls_back_to_name(self):
        guild, protected, spoofed = self._guild()
        with (patch.object(bot, "_PROTECTED_RECORDS_CACHE", {}),
              patch.object(bot.staff_roles, "protected_records", return_value={})):
            role = bot.get_role(guild, C.VERIFIED_ROLE)
            self.assertIs(role, spoofed)  # discord.utils.get يلتقط أول مطابق بالاسم

    def test_unprotected_names_keep_name_resolution(self):
        guild, protected, spoofed = self._guild()
        with patch.object(bot, "_PROTECTED_RECORDS_CACHE", {}):
            self.assertIsNone(bot.get_role(guild, "رتبة غير محمية"))

    def test_persist_invalidates_cache(self):
        calls = []

        def fake_register(db, guild_id, key, role_id, allowed):
            calls.append(key)

        guild = SimpleNamespace(id=1, roles=[
            SimpleNamespace(id=1, name=C.VERIFIED_ROLE, managed=False)])
        with (patch.object(bot.staff_roles, "protected_register", fake_register),
              patch.object(bot, "_PROTECTED_RECORDS_CACHE", {1: (time.monotonic(), {})})):
            saved = bot._persist_protected_role_ids(guild)
            self.assertGreater(saved, 0)
            self.assertNotIn(1, bot._PROTECTED_RECORDS_CACHE)


class SafeExternalTextTests(unittest.TestCase):
    """عقد M-1: تنقية النصوص الخارجية قبل النشر."""

    def test_escapes_markdown_and_mentions(self):
        raw = "**bold** @everyone <@123> ||spoiler||"
        safe = C.safe_external_text(raw)
        self.assertNotIn("**", safe)
        self.assertNotIn("@everyone", safe.replace("@\u200beveryone", ""))
        self.assertIn("@\u200beveryone", safe)
        self.assertNotIn("||", safe)

    def test_collapse_and_limit(self):
        text = C.safe_external_text("سطر\n\nثاني\nثالث", limit=10, collapse=True)
        self.assertNotIn("\n", text)
        self.assertLessEqual(len(text), 10)

    def test_empty_and_none_safe(self):
        self.assertEqual(C.safe_external_text(None), "")
        self.assertEqual(C.safe_external_text(""), "")


class SaluteAtomicQuotaTests(unittest.TestCase):
    """عقد M-4: حصص التزكية تُفحص وتُدرج في معاملة BEGIN IMMEDIATE واحدة."""

    def test_atomic_transaction_in_modal(self):
        source = __import__('inspect').getsource(F.SaluteReasonModal.on_submit)
        self.assertIn("BEGIN IMMEDIATE", source)
        self.assertIn("INSERT INTO salutes", source)
        self.assertIn("week_limit", source)
        self.assertIn("month_limit", source)


class CooldownContractTests(unittest.IsolatedAsyncioTestCase):
    """عقد M-3: كولداون لكل مستخدم على المواعيد والاقتراحات."""

    def test_when_cooldown_blocks_second_call(self):
        from cogs import social as social_mod
        store = {}
        self.assertEqual(social_mod._check_cooldown(store, 7, 600), 0)
        wait = social_mod._check_cooldown(store, 7, 600)
        self.assertGreater(wait, 0)
        self.assertLessEqual(wait, 600)

    def test_session_creation_has_cooldown_check(self):
        import inspect
        source = inspect.getsource(F._create_scheduled_session)
        self.assertIn("_WHEN_CD", source)
        self.assertIn("C.WHEN_COOLDOWN", source)

    def test_suggest_modal_has_cooldown_check(self):
        import inspect
        source = inspect.getsource(F.SuggestModal.on_submit)
        self.assertIn("_SUGGEST_CD", source)
        self.assertIn("C.SUGGEST_COOLDOWN", source)


class SetupHardeningTests(unittest.TestCase):
    """عقود I13-I18: تحصين /setup pacing/تقدم/تقارب/تبني آمن."""

    def test_create_resource_retries_429(self):
        source = __import__('inspect').getsource(bot._setup_create_resource)
        self.assertIn("RateLimited", source)
        self.assertIn("429", source)
        self.assertIn("_SETUP_CREATE_PACE", source)

    def test_ensure_text_uses_paced_creator(self):
        source = __import__('inspect').getsource(bot.ensure_text)
        self.assertIn("_setup_create_resource", source)

    def test_duplicate_detection_runs_early(self):
        source = __import__('inspect').getsource(bot.run_setup)
        self.assertIn("_detect_duplicate_planned_channels", source)
        self.assertIn("_stage(", source)

    def test_setup_converges_without_full_repair(self):
        source = __import__('inspect').getsource(bot.run_setup)
        self.assertIn("_cleanup_retired_resources", source)
        self.assertIn("_sync_guild_icon", source)
        self.assertIn("grant_level_roles", source)
        self.assertIn("_persist_protected_role_ids", source)

    def test_final_report_has_channel_fallback(self):
        source = __import__('inspect').getsource(bot._execute_confirmed_setup)
        self.assertIn("_send_setup_report", source)
        self.assertIn("C.CH_ADMIN", source)
        self.assertIn("defer(ephemeral=True", source)
        self.assertIn("_setup_progress", source)

    def test_roles_panel_auto_adoption_is_exact_single_match(self):
        source = __import__('inspect').getsource(bot._publish_roles_panels_if_missing)
        self.assertIn("len(exact) == 1 and not identified", source)
        self.assertIn("auto-adopted", source)


class ModLogThrottleTests(unittest.IsolatedAsyncioTestCase):
    """عقد M-6: throttle مسار MOD-LOG-FALLBACK + إغلاق fd في main.py."""

    async def test_missing_channel_warns_once_per_interval(self):
        guild = SimpleNamespace(text_channels=[], id=1)
        with (patch.object(bot, "_MOD_LOG_FALLBACK_STATE", {}),
              patch.object(bot, "_MOD_LOG_FALLBACK_INTERVAL", 300.0)):
            await bot.log_action(guild, "t1", "d1")
            # بعد أول تحذير: ثلاث نداءات إضافية تُكتوم دون تحذير جديد
            for _ in range(3):
                await bot.log_action(guild, "t2", "d2")
            state = bot._MOD_LOG_FALLBACK_STATE[C.CH_PUNISH_LOG]
            self.assertEqual(state[1], 3)  # ثلاثة سجلات مكتومة

    def test_main_closes_fd_on_lock_failure(self):
        import inspect
        import main
        source = inspect.getsource(main._acquire_instance_lock)
        self.assertIn("os.close(fd)", source)


class GamesSelectAndTVRemovalTests(unittest.TestCase):
    """عقد I19/I22: الكود الميت حُذف ولم يعد موجودًا."""

    def test_games_select_removed(self):
        self.assertFalse(hasattr(bot, "GamesSelect"))
        self.assertFalse(hasattr(bot, "_set_games"))

    def test_temp_voice_control_view_removed(self):
        self.assertFalse(hasattr(bot, "TempVoiceControlView"))
        self.assertFalse(hasattr(bot, "TempVoiceNameModal"))


if __name__ == "__main__":
    unittest.main()
