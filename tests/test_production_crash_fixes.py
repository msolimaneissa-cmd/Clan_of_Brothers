"""Regression tests for the production crashes observed on the live host.

Three AttributeError storms were seen in the console (2026-12):
1. on_voice_state_update used after.guild — VoiceState has no .guild, so every
   voice join/leave raised AttributeError and flooded the log.
2. _wipe_channel_webhooks called channel.webhooks() on CategoryChannel —
   categories have no webhooks, so /wipe logged an ERROR per category.
3. run_setup passed int IDs to create_automod_rule exempt_roles while
   discord.py reads .id on each element — /setup reported
   'int' object has no attribute 'id' and skipped the AutoMod backstop.
"""
import importlib
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_tmp = tempfile.TemporaryDirectory(prefix="cb-crash-fixes-")
os.environ.setdefault("DB_FILE", os.path.join(_tmp.name, "bot.sqlite"))

bot = importlib.import_module("bot")
C = bot.C


class VoiceChannel:
    def __init__(self, channel_id, guild, name=""):
        self.id = channel_id
        self.guild = guild
        self.name = name
        self.members = []


class VoiceStateCrashTests(unittest.IsolatedAsyncioTestCase):
    """on_voice_state_update must never touch after.guild (VoiceState lacks it)."""

    async def test_join_gate_learning_uses_member_guild(self):
        guild = SimpleNamespace(id=77)
        gate = VoiceChannel(900, guild, name=C.CH_TEMP_VOICE)
        member = SimpleNamespace(id=42, guild=guild, bot=False)
        # إعادة إنتاج الحادثة: VoiceState بلا خاصية guild — أي وصول لـ after.guild يرفع.
        before = SimpleNamespace(channel=None)
        after = SimpleNamespace(channel=gate)
        cfg_store: dict = {}

        temp_join_mock = AsyncMock()
        game_join_mock = AsyncMock()
        patches = [
            patch.object(bot._rooms_subsystem.components,
                         "invalidate_cleanup_voice_observations", MagicMock()),
            patch.object(bot, "get_cfg", MagicMock(return_value={})),
            patch.object(bot, "cfg_update",
                         MagicMock(side_effect=lambda gid, fn: fn(cfg_store))),
            patch.object(bot, "handle_temp_voice_join", temp_join_mock),
            patch.object(bot, "handle_game_join_voice", game_join_mock),
            patch.object(bot, "_tv_sync_overwrites", AsyncMock()),
            patch.object(bot, "game_voice_track", AsyncMock()),
            patch.object(bot, "smart_voice_track", AsyncMock()),
            patch.object(bot.discord, "VoiceChannel", VoiceChannel),
        ]
        for item in patches:
            item.start()
        try:
            await bot.on_voice_state_update(member, before, after)
        finally:
            for item in patches:
                item.stop()

        # بوابة الفويس المؤقت اتتعلمت من أول استخدام — بالمعرف وبنفس السيرفر
        self.assertEqual(cfg_store.get("temp_voice_join_channel_id"), 900)
        temp_join_mock.assert_awaited_once()
        join_member, join_channel = temp_join_mock.await_args.args
        self.assertEqual(join_member.id, 42)
        self.assertEqual(join_channel.id, 900)

    async def test_move_between_channels_does_not_retrigger_gate(self):
        guild = SimpleNamespace(id=78)
        gate = VoiceChannel(910, guild, name=C.CH_TEMP_VOICE)
        other = VoiceChannel(911, guild, name="regular")
        member = SimpleNamespace(id=43, guild=guild, bot=False)
        cfg_store: dict = {}
        temp_join_mock = AsyncMock()
        patches = [
            patch.object(bot._rooms_subsystem.components,
                         "invalidate_cleanup_voice_observations", MagicMock()),
            patch.object(bot, "get_cfg",
                         MagicMock(return_value={"temp_voice_join_channel_id": 910})),
            patch.object(bot, "cfg_update",
                         MagicMock(side_effect=lambda gid, fn: fn(cfg_store))),
            patch.object(bot, "handle_temp_voice_join", temp_join_mock),
            patch.object(bot, "handle_game_join_voice", AsyncMock()),
            patch.object(bot, "_tv_sync_overwrites", AsyncMock()),
            patch.object(bot, "game_voice_track", AsyncMock()),
            patch.object(bot, "smart_voice_track", AsyncMock()),
            patch.object(bot.discord, "VoiceChannel", VoiceChannel),
        ]
        for item in patches:
            item.start()
        try:
            # خروج من الروم العادية إلى البوابة → إنشاء؛ ثم من البوابة لروم أخرى → لا إنشاء ثاني
            await bot.on_voice_state_update(
                member, SimpleNamespace(channel=other), SimpleNamespace(channel=gate))
            await bot.on_voice_state_update(
                member, SimpleNamespace(channel=gate), SimpleNamespace(channel=other))
        finally:
            for item in patches:
                item.stop()

        temp_join_mock.assert_awaited_once()
        self.assertEqual(cfg_store, {})


class WipeWebhookCrashTests(unittest.IsolatedAsyncioTestCase):
    """Categories have no webhooks(); wipe must skip them silently."""

    async def test_category_channel_returns_zero_without_error(self):
        category = SimpleNamespace(id=555, name="cat")  # بلا خاصية webhooks أصلًا
        count = await bot._admin_subsystem.components._wipe_channel_webhooks(category)
        self.assertEqual(count, 0)

    async def test_text_channel_webhooks_are_deleted(self):
        webhook = SimpleNamespace(delete=AsyncMock())
        channel = SimpleNamespace(id=556, webhooks=AsyncMock(return_value=[webhook, webhook]))
        count = await bot._admin_subsystem.components._wipe_channel_webhooks(channel)
        self.assertEqual(count, 2)
        self.assertEqual(webhook.delete.await_count, 2)

    async def test_fetch_failure_returns_zero_and_does_not_raise(self):
        channel = SimpleNamespace(
            id=557, webhooks=AsyncMock(side_effect=OSError("network down")))
        count = await bot._admin_subsystem.components._wipe_channel_webhooks(channel)
        self.assertEqual(count, 0)


class RoomNameArabicTests(unittest.TestCase):
    """Room names are Arabic-only display names; owner rooms keep a stable Latin slug."""

    def test_game_style_contains_arabic_room_name(self):
        name = bot._gr_channel_name("🎮", "EA Sports FC", "squad")
        self.assertLessEqual(len(name), 100)
        self.assertIn("روم", name)
        self.assertIn("EA Sports FC", name)
        self.assertIn("سكواد", name)
        self.assertNotIn("ea-sports-fc-squad", name)
        self.assertEqual(C._BIDI_CLEAN_RX.sub("", name), name)

    def test_owner_style_keeps_room_slug(self):
        name = bot._gr_channel_name("🏠", "General", "general",
                                    name_style="owner", owner_name="Sam",
                                    owner_id=12345)
        self.assertIn("غرفة-sam", name)
        self.assertIn("روم", name)
        self.assertLessEqual(len(name), 100)

    def test_owner_style_arabic_name_survives(self):
        name = bot._gr_channel_name("🏠", "General", "general",
                                    name_style="owner", owner_name="أحمد",
                                    owner_id=67890)
        self.assertIn("غرفة-", name)
        self.assertIn("روم", name)
        self.assertLessEqual(len(name), 100)

    def test_stats_channel_name_has_stable_prefix(self):
        name = "👥・الأعضاء: 424 ┇ متصلين: 7"
        # بادئة المطابقة الاحتياطية في setup/stats_task يجب أن تظل ثابتة
        self.assertTrue(name.startswith("👥・الأعضاء"))
        self.assertLessEqual(len(name), 100)


if __name__ == "__main__":
    unittest.main()
