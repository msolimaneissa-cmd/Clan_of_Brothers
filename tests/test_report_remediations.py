"""Regression tests for the internal-review remediation batch (2026-12).

يغطي إصلاحات جرد المراجعة:
- سياسة إزالة رتب السلّم: لا شطب لرتبة أعلى من الهدف المحسوب (حماية تقدم
  مكتسب بعد رفع صعوبة منحنى XP).
- حارس إعادة التوجيه الخارجي: https بنفس المضيف فقط وبحد قفزات.
- تأكيد الغياب الفعلي بالـfetch قبل إغلاق صفقات المتجر (معيار H6).
- اتفاقية نتائج اعتماد الصانع: فشل ما قبل أي تعديل Discord يرجع ❌
  (يستعيد pending بأمان) بينما النتيجة المجهولة تبقى ⚠️ للمراجعة.
"""
import importlib
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_tmp = tempfile.TemporaryDirectory(prefix="cb-remediations-")
os.environ.setdefault("DB_FILE", os.path.join(_tmp.name, "bot.sqlite"))

import discord  # noqa: E402  (بعد ضبط DB_FILE لأن bot يقرأه عند الاستيراد)

bot = importlib.import_module("bot")
C = bot.C
shop = importlib.import_module("cogs.shop")
streamers_mod = importlib.import_module("cogs.streamers")


class ProgressionRemovalTests(unittest.TestCase):
    """رتب التقدم: تُزال الأدنى من الهدف فقط — لا شطب لرتبة أعلى محفوظة."""

    def test_regression_target_gamer_removes_nothing(self):
        # عضو كان Legend ثم انخفض مستواه المحسوب بعد رفع الصعوبة → لا شطب شيء.
        held = {C.GAMER_ROLE, C.ACTIVE_ROLE, C.LEGEND_ROLE}
        self.assertEqual(bot._progression_roles_to_remove(held, C.GAMER_ROLE), [])

    def test_promotion_to_active_keeps_everything(self):
        held = {C.GAMER_ROLE, C.VETERAN_ROLE}
        self.assertEqual(bot._progression_roles_to_remove(held, C.ACTIVE_ROLE), [])

    def test_promotion_to_veteran_removes_only_lower(self):
        # Brotherhood أعلى من الهدف المحسوب → تُحفظ رغم انخفاض المستوى المحسوب.
        held = {C.GAMER_ROLE, C.ACTIVE_ROLE, C.BROTHER_ROLE}
        removed = bot._progression_roles_to_remove(held, C.VETERAN_ROLE)
        self.assertEqual(removed, [C.ACTIVE_ROLE])

    def test_legend_removes_all_lower_in_order(self):
        held = {C.GAMER_ROLE, C.ACTIVE_ROLE, C.VETERAN_ROLE, C.BROTHER_ROLE}
        removed = bot._progression_roles_to_remove(held, C.LEGEND_ROLE)
        self.assertEqual(removed, [C.ACTIVE_ROLE, C.VETERAN_ROLE, C.BROTHER_ROLE])

    def test_unknown_target_removes_nothing(self):
        self.assertEqual(
            bot._progression_roles_to_remove({C.ACTIVE_ROLE}, "رتبة غير معروفة"), [])


class SameOriginRedirectTests(unittest.TestCase):
    """حارس إعادة التوجيه: https بنفس المضيف فقط، وبحد قفزات."""

    def _handler(self):
        return streamers_mod._SameOriginHTTPSRedirect()

    def test_cross_host_redirect_blocked(self):
        req = urllib.request.Request("https://a.example/x")
        with self.assertRaises(urllib.error.HTTPError):
            self._handler().redirect_request(
                req, None, 302, "Found", {}, "https://evil.example/x")

    def test_http_target_blocked(self):
        req = urllib.request.Request("https://a.example/x")
        with self.assertRaises(urllib.error.HTTPError):
            self._handler().redirect_request(
                req, None, 302, "Found", {}, "http://a.example/x")

    def test_same_host_redirect_allowed(self):
        req = urllib.request.Request("https://a.example/x")
        new_req = self._handler().redirect_request(
            req, None, 302, "Found", {}, "https://a.example/y")
        self.assertIsNotNone(new_req)
        self.assertIn("https://a.example/y", new_req.full_url)

    def test_redirect_count_capped(self):
        req = urllib.request.Request("https://a.example/x")
        req._cb_redirect_count = 3
        with self.assertRaises(urllib.error.HTTPError):
            self._handler().redirect_request(
                req, None, 302, "Found", {}, "https://a.example/y")


class ConfirmMissingChannelsTests(unittest.IsolatedAsyncioTestCase):
    """التأكيد الفعلي للغياب قبل مسح حالة الصفقات (معيار H6)."""

    async def test_not_found_confirms_missing(self):
        guild = SimpleNamespace(
            get_channel=lambda cid: None,
            fetch_channel=AsyncMock(side_effect=discord.NotFound(MagicMock(), None)),
        )
        confirmed, uncertain = await shop.confirm_missing_channels(guild, [11, 12])
        self.assertEqual(confirmed, [11, 12])
        self.assertEqual(uncertain, [])

    async def test_found_channel_not_missing(self):
        guild = SimpleNamespace(
            get_channel=lambda cid: None,
            fetch_channel=AsyncMock(return_value=SimpleNamespace(id=13)),
        )
        confirmed, uncertain = await shop.confirm_missing_channels(guild, [13])
        self.assertEqual(confirmed, [])
        self.assertEqual(uncertain, [])

    async def test_network_failure_is_uncertain(self):
        guild = SimpleNamespace(
            get_channel=lambda cid: None,
            fetch_channel=AsyncMock(side_effect=discord.HTTPException(MagicMock(), "boom")),
        )
        confirmed, uncertain = await shop.confirm_missing_channels(guild, [14])
        self.assertEqual(confirmed, [])
        self.assertEqual(uncertain, [14])


class StreamerPreFlightOutcomeTests(unittest.IsolatedAsyncioTestCase):
    """فشل ما قبل أي تعديل Discord يرجع ❌ (يستعيد pending) — وغير المؤكد يبقى ⚠️."""

    async def test_protocol_not_ready_returns_error(self):
        guild = SimpleNamespace(id=101)
        with patch.object(bot.streamer_hub_sync, "protocol_ready",
                          MagicMock(return_value=False)):
            result = await bot.create_streamer_hub(guild, 77, refresh_select=False)
        self.assertTrue(result.startswith("❌"), result)

    async def test_state_read_failure_returns_error(self):
        guild = SimpleNamespace(id=102)
        with patch.object(bot.streamer_hub_sync, "protocol_ready",
                          MagicMock(side_effect=OSError("locked"))):
            result = await bot.create_streamer_hub(guild, 77, refresh_select=False)
        self.assertTrue(result.startswith("❌"), result)

    async def test_snapshot_read_failure_returns_error(self):
        member = SimpleNamespace(id=77, display_name="Sam", name="Sam")
        guild = SimpleNamespace(id=103, get_member=lambda uid: member)
        with patch.object(bot.streamer_hub_sync, "protocol_ready",
                          MagicMock(return_value=True)), \
             patch.object(bot.streamer_hub_sync, "creator_blocked",
                          MagicMock(return_value=False)), \
             patch.object(bot.streamer_hub_sync, "creator_snapshot",
                          MagicMock(side_effect=OSError("db down"))):
            result = await bot.create_streamer_hub(guild, 77, refresh_select=False)
        self.assertTrue(result.startswith("❌"), result)

    async def test_blocked_creator_stays_warning(self):
        guild = SimpleNamespace(id=104)
        with patch.object(bot.streamer_hub_sync, "protocol_ready",
                          MagicMock(return_value=True)), \
             patch.object(bot.streamer_hub_sync, "creator_blocked",
                          MagicMock(return_value=True)):
            result = await bot.create_streamer_hub(guild, 77, refresh_select=False)
        self.assertTrue(result.startswith("⚠️"), result)


class RecordedChannelMissingTests(unittest.IsolatedAsyncioTestCase):
    """تأكيد الغياب قبل إيقاف مزامنة الصانع: NotFound مؤكد فقط يفتح مسار الإصلاح."""

    async def test_cache_hit_returns_false_without_fetch(self):
        fetch = AsyncMock()
        guild = SimpleNamespace(get_channel=lambda cid: SimpleNamespace(id=9), fetch_channel=fetch)
        self.assertIs(await bot._recorded_channel_missing(guild, 9), False)
        fetch.assert_not_awaited()

    async def test_confirmed_not_found_returns_true(self):
        guild = SimpleNamespace(
            get_channel=lambda cid: None,
            fetch_channel=AsyncMock(side_effect=discord.NotFound(MagicMock(), None)),
        )
        self.assertIs(await bot._recorded_channel_missing(guild, 10), True)

    async def test_network_error_returns_none(self):
        guild = SimpleNamespace(
            get_channel=lambda cid: None,
            fetch_channel=AsyncMock(side_effect=discord.HTTPException(MagicMock(), "boom")),
        )
        self.assertIsNone(await bot._recorded_channel_missing(guild, 10))


if __name__ == "__main__":
    unittest.main()
