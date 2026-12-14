"""عقد /setup الأوتوماتيكي: كل اللوحات تُنشر وتُنشأ من /setup نفسه بلا خطوات يدوية.

يقيّد الإصلاحات التالية ضد الانتكاس:
1. _publish_panel ينشئ اللوحات الغائبة (allow_create=True) بأمان فحص السجل.
2. run_setup ينشر smart_hub بـ HangoutHubView و rules بـ RulesAckView.
3. run_setup ينشر لوحات الرتب الثلاث الغائبة (_publish_roles_panels_if_missing).
4. run_full_setup_repair يمسار عبر run_setup (اللي ينشئ اللوحات المفقودة) + تنظيف المتقاعد + مزامنة الأيقونة.
"""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import inspect
import os
import tempfile
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

_test_dir = tempfile.TemporaryDirectory(prefix="cb-setup-auto-panels-")
atexit.register(_test_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_test_dir.name, "test.db")

bot = importlib.import_module('bot')


def _fake_sender(message_id=900):
    async def send(existing=None):
        send.calls.append(existing)
        if existing is not None:
            return existing
        return SimpleNamespace(id=message_id)

    send.calls = []
    send._meta = {
        "fingerprint": "fp-x",
        "img_sha": "",
        "content": None,
        "embed": None,
        "view": None,
        "image_name": None,
        "titles": [],
        "component_ids": [],
    }
    send._last_changed = True
    send._cleanup_errors = []
    send._upsert_errors = []
    return send


class FakeRolesChannel:
    def __init__(self, channel_id=55, existing=()):
        self.id = channel_id
        self.existing = dict(existing)
        self.archived = False

    async def fetch_message(self, message_id):
        msg = self.existing.get(message_id)
        if msg is None:
            raise discord.NotFound(SimpleNamespace(status=404), SimpleNamespace())
        return msg

    async def history(self, *, limit):
        return
        yield  # pragma: no cover — السجل الفارغ افتراضيًا


class PublishPanelContractTests(unittest.TestCase):
    """عقد النشر: setup ينشئ ما هو غائب، بأمان فحص السجل."""

    def test_publish_panel_allows_safe_creation(self):
        source = inspect.getsource(bot._publish_panel)
        self.assertIn("allow_create=True", source)
        self.assertNotIn("allow_create=False", source)

    def test_setup_publishes_smart_hub_with_hangout_view(self):
        source = inspect.getsource(bot.run_setup)
        self.assertIn("HangoutHubView", source)

    def test_setup_publishes_rules_with_ack_view(self):
        source = inspect.getsource(bot.run_setup)
        self.assertIn("RulesAckView", source)

    def test_setup_publishes_missing_roles_panels(self):
        source = inspect.getsource(bot.run_setup)
        self.assertIn("_publish_roles_panels_if_missing", source)

    def test_full_repair_converges_fully(self):
        """[عقد F-06] full_repair يمر عبر run_setup (ينشئ اللوحات الغائبة)
        وينظف الموارد المتقادمة ويزامن الأيقونة — لا كود ميت يحمل إصلاحات فريدة."""
        source = inspect.getsource(bot.run_full_setup_repair)
        self.assertIn("run_setup(guild)", source)
        self.assertIn("_cleanup_retired_resources", source)
        self.assertIn("_sync_guild_icon", source)

    def test_setup_report_no_longer_claims_publication_disabled(self):
        source = inspect.getsource(bot._execute_confirmed_setup)
        self.assertNotIn("معطّل لحين اختبار الأمان", source)
        self.assertIn("panels_published", source)


class PublishRolesPanelsIfMissingTests(unittest.IsolatedAsyncioTestCase):
    """الخانات الغائبة تُنشأ مع تسجيل المرجع فورًا؛ الالتباس يمنع النشر."""

    def _patches(self, cfg, matches=([], [])):
        stack = ExitStack()
        for patcher in (
            patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=77))),
            patch.object(bot, "get_cfg", return_value=cfg),
            patch.object(bot, "cfg_update", side_effect=lambda gid, fn: fn(cfg)),
            patch.object(bot, "_find_panel_history_matches", new=AsyncMock(return_value=matches)),
        ):
            stack.enter_context(patcher)
        return stack

    async def test_publishes_all_three_missing_slots_and_records_references(self):
        cfg = {"panels": {}}
        channel = FakeRolesChannel()
        senders = []

        async def fake_panel_sender(ch, embed, view, *args, **kwargs):
            sender = _fake_sender(900 + len(senders))
            sender._meta["panel_key"] = kwargs.get("panel_key")
            senders.append(sender)
            return sender

        with self._patches(cfg), patch.object(bot, "_panel_sender", new=fake_panel_sender):
            published = await bot._publish_roles_panels_if_missing(
                SimpleNamespace(id=1), channel, [])

        self.assertEqual(published, 3)
        self.assertEqual([s.calls for s in senders], [[None], [None], [None]])
        keys = [s._meta["panel_key"] for s in senders]
        self.assertEqual(keys, ["roles_countries", "roles_ranks", "roles_alerts"])
        self.assertEqual(cfg["panels"]["roles_multi"], [900, 901, 902])
        self.assertEqual(cfg["panels"]["roles_multi_channels"], [55, 55, 55])
        self.assertEqual(cfg["panels"]["roles_multi_hashes"], ["fp-x", "fp-x", "fp-x"])

    async def test_tracked_slots_are_left_to_sync_and_not_republished(self):
        bot_msg = SimpleNamespace(id=31, author=SimpleNamespace(id=77))
        cfg = {"panels": {"roles_multi": [31, 0, 0],
                          "roles_multi_channels": [55, 0, 0],
                          "roles_multi_hashes": ["h", "", ""]}}
        channel = FakeRolesChannel(existing={31: bot_msg})
        senders = []

        async def fake_panel_sender(ch, embed, view, *args, **kwargs):
            sender = _fake_sender(900 + len(senders))
            sender._meta["panel_key"] = kwargs.get("panel_key")
            senders.append(sender)
            return sender

        with self._patches(cfg), patch.object(bot, "_panel_sender", new=fake_panel_sender):
            published = await bot._publish_roles_panels_if_missing(
                SimpleNamespace(id=1), channel, [])

        self.assertEqual(published, 2)
        self.assertEqual(len(senders), 2)
        self.assertEqual(cfg["panels"]["roles_multi"], [31, 900, 901])

    async def test_exact_single_match_is_auto_adopted_with_reference_recorded(self):
        """[إصلاح I21] التبني التلقائي الآمن: مطابقة تامة واحدة (كاتب + بصمة) تُعتمد
        وتُسجّل مرجعها — لا /panel_recover يدوي ولا نشر نسخة مكررة."""
        exact_msg = SimpleNamespace(id=777, author=SimpleNamespace(id=77))
        cfg = {"panels": {}}
        channel = FakeRolesChannel()

        async def fake_panel_sender(ch, embed, view, *args, **kwargs):
            return _fake_sender(900)

        with self._patches(cfg, matches=([exact_msg], [])), \
                patch.object(bot, "_panel_sender", new=fake_panel_sender):
            published = await bot._publish_roles_panels_if_missing(
                SimpleNamespace(id=1), channel, [])

        self.assertEqual(published, 3)
        self.assertEqual(cfg["panels"]["roles_multi"], [777, 777, 777])
        self.assertEqual(cfg["panels"]["roles_multi_channels"], [55, 55, 55])
        self.assertEqual(cfg["panels"]["roles_multi_hashes"], ["fp-x", "fp-x", "fp-x"])

    async def test_identified_candidates_block_creation_with_reported_error(self):
        """المطابقات الجزئية أو المتعددة تبقى للمراجعة اليدوية (/panel_recover)."""
        cfg = {"panels": {}}
        channel = FakeRolesChannel()
        errors = []

        async def fake_panel_sender(ch, embed, view, *args, **kwargs):
            return _fake_sender(900)

        with self._patches(cfg, matches=([], ["candidate"])), \
                patch.object(bot, "_panel_sender", new=fake_panel_sender):
            published = await bot._publish_roles_panels_if_missing(
                SimpleNamespace(id=1), channel, errors)

        self.assertEqual(published, 0)
        self.assertEqual(cfg["panels"], {})
        self.assertEqual(len(errors), 3)
        self.assertTrue(all("panel_recover" in item for item in errors))

    async def test_multiple_exact_matches_block_creation_with_reported_error(self):
        """أكثر من مطابقة تامة = نسخ مكررة محتملة — يُرفض التبني ويُبلّغ يدويًا."""
        cfg = {"panels": {}}
        channel = FakeRolesChannel()
        errors = []

        async def fake_panel_sender(ch, embed, view, *args, **kwargs):
            return _fake_sender(900)

        exact_a = SimpleNamespace(id=701, author=SimpleNamespace(id=77))
        exact_b = SimpleNamespace(id=702, author=SimpleNamespace(id=77))
        with self._patches(cfg, matches=([exact_a, exact_b], [])), \
                patch.object(bot, "_panel_sender", new=fake_panel_sender):
            published = await bot._publish_roles_panels_if_missing(
                SimpleNamespace(id=1), channel, errors)

        self.assertEqual(published, 0)
        self.assertEqual(cfg["panels"], {})
        self.assertEqual(len(errors), 3)
        self.assertTrue(all("panel_recover" in item for item in errors))

    async def test_missing_roles_channel_reports_and_publishes_nothing(self):
        cfg = {"panels": {}}
        errors = []
        with self._patches(cfg):
            published = await bot._publish_roles_panels_if_missing(None, None, errors)
        self.assertEqual(published, 0)
        self.assertEqual(len(errors), 1)

    async def test_unresolved_tracked_reference_is_never_replaced(self):
        """مرجع غير محسوم (فحص فاشل) لا يُستبدل بنسخة عمياء."""
        cfg = {"panels": {"roles_multi": [77, 0, 0]}}
        # fetch_message يفشل بخطأ شبكة غير NotFound
        errors = []

        class NetworkFailChannel(FakeRolesChannel):
            async def fetch_message(self, message_id):
                if message_id == 77:
                    raise OSError("network down")
                raise discord.NotFound(SimpleNamespace(status=404), SimpleNamespace())

        senders = []

        async def fake_panel_sender(ch, embed, view, *args, **kwargs):
            sender = _fake_sender(900 + len(senders))
            senders.append(sender)
            return sender

        with self._patches(cfg), patch.object(bot, "_panel_sender", new=fake_panel_sender):
            published = await bot._publish_roles_panels_if_missing(
                SimpleNamespace(id=1), NetworkFailChannel(), errors)

        self.assertEqual(published, 2)
        self.assertEqual(len(senders), 2)
        self.assertEqual(list(cfg["panels"]["roles_multi"]), [77, 900, 901])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
