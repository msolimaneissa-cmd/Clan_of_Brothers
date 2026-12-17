"""CAPTCHA verification without Discord or a real database."""

import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="captcha-tests-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "captcha.db")

discord = importlib.import_module('discord')
Image = importlib.import_module('PIL.Image')

bot = importlib.import_module('bot')



def _isolate_captcha_cfg(testcase):
    """[إصلاح البند 18] عزل حصار الكابتشا المحفوظ في guild_cfg لكل اختبار —
    قاموس محلي بدل قاعدة البيانات المشتركة، كي لا يتسرب الحصار بين الاختبارات."""
    store = {}

    def get_cfg(gid):
        return store.setdefault(gid, {})

    def cfg_update(gid, fn):
        doc = store.setdefault(gid, {})
        fn(doc)
        return doc

    testcase.enterContext(patch.object(bot, 'get_cfg', side_effect=get_cfg))
    testcase.enterContext(patch.object(bot, 'cfg_update', side_effect=cfg_update))
    return store

class CaptchaStateTests(unittest.TestCase):
    def setUp(self):
        bot._CAPTCHA_STATES.clear()
        _isolate_captcha_cfg(self)

    def issue(self, now=100):
        status, challenge = bot._captcha_issue(42, 7, now)
        self.assertEqual(status, "ok")
        return challenge, bot._CAPTCHA_STATES[(7, 42)]["code"]

    def test_generated_code_and_correct_input_are_one_use(self):
        challenge, code = self.issue()
        self.assertEqual(len(code), 5)
        self.assertTrue(set(code) <= set(bot._CAPTCHA_ALPHABET))
        self.assertFalse(set(code) & set("0O1Il"))
        self.assertEqual(bot._captcha_check(42, 7, challenge, code.lower(), 101), "ok")
        self.assertEqual(bot._captcha_check(42, 7, challenge, code, 102), "expired")

    def test_wrong_code_is_counted_including_non_ascii(self):
        challenge, _ = self.issue()
        self.assertEqual(bot._captcha_check(42, 7, challenge, "ééééé", 101), "wrong")
        self.assertEqual(bot._CAPTCHA_STATES[(7, 42)]["failures"], 1)

    def test_refresh_preserves_failures_and_old_challenge_never_counts(self):
        challenge, _ = self.issue()
        self.assertEqual(bot._captcha_check(42, 7, challenge, "00000", 101), "wrong")
        self.assertEqual(bot._captcha_issue(42, 7, 104)[0], "cooldown")
        status, next_challenge = bot._captcha_issue(42, 7, 105)
        self.assertEqual(status, "ok")
        self.assertEqual(bot._captcha_check(42, 7, challenge, "00000", 106), "expired")
        self.assertEqual(bot._CAPTCHA_STATES[(7, 42)]["failures"], 1)
        self.assertEqual(bot._captcha_check(42, 7, next_challenge, "00000", 106), "wrong")
        self.assertEqual(bot._captcha_check(42, 7, next_challenge, "00000", 107), "timeout")
        self.assertEqual(bot._captcha_issue(42, 7, 706)[0], "locked")
        self.assertEqual(bot._captcha_issue(42, 7, 707)[0], "ok")

    def test_expiry_and_user_guild_binding(self):
        challenge, code = self.issue()
        self.assertEqual(bot._captcha_check(43, 7, challenge, code, 101), "expired")
        self.assertEqual(bot._captcha_check(42, 8, challenge, code, 101), "expired")
        self.assertEqual(bot._captcha_check(42, 7, challenge, code, 220), "expired")

    def test_wrong_attempts_are_isolated_between_guilds(self):
        challenge_a, _ = self.issue(now=100)
        self.assertEqual(bot._captcha_check(42, 7, challenge_a, "00000", 101), "wrong")
        self.assertEqual(bot._captcha_check(42, 7, challenge_a, "00000", 102), "wrong")

        status, challenge_b = bot._captcha_issue(42, 8, 106)
        self.assertEqual(status, "ok")
        self.assertEqual(bot._captcha_check(42, 8, challenge_b, "00000", 107), "wrong")

    def test_expiry_callback_cannot_clear_a_new_challenge(self):
        old, _ = self.issue()
        _, new = bot._captcha_issue(42, 7, 105)
        bot._captcha_expire(42, 7, old)
        self.assertIn("code", bot._CAPTCHA_STATES[(7, 42)])
        bot._captcha_expire(42, 7, new)
        self.assertNotIn("code", bot._CAPTCHA_STATES[(7, 42)])
        self.assertEqual(bot._captcha_check(42, 7, new, "AB234", 106), "expired")

    def test_image_is_png(self):
        image = Image.open(bot._render_captcha("AB234"))
        self.assertEqual(image.format, "PNG")
        self.assertEqual(image.size, (360, 110))


class CaptchaInteractionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot._CAPTCHA_STATES.clear()
        _isolate_captcha_cfg(self)
        self.guild = SimpleNamespace(id=7, member_count=1, members=[])
        self.member = MagicMock(spec=discord.Member)
        self.member.id = 42
        self.member.roles = []
        self.member.timed_out_until = None
        self.member.add_roles = AsyncMock()
        self.member.timeout = AsyncMock()
        self.interaction = SimpleNamespace(
            guild=self.guild, user=self.member,
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), send_modal=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

    def modal(self, challenge, value):
        modal = bot.CaptchaModal(42, challenge)
        modal.code_input.component._value = value
        return modal

    async def test_correct_modal_grants_verified_role(self):
        _, challenge = bot._captcha_issue(42, 7, 100)
        code = bot._CAPTCHA_STATES[(7, 42)]["code"]
        role = object()
        fake_db = MagicMock()
        fake_db.execute.return_value.fetchone.return_value = None
        with (patch.object(bot.time, "monotonic", return_value=101),
              patch.object(bot, "get_role", return_value=role),
              patch.object(bot, "_db", fake_db),
              patch.object(bot, "grant_level_roles", new=AsyncMock()),
              patch.object(bot, "find_text_channel", return_value=None),
              patch.object(bot, "reply_with_asset", new=AsyncMock())):
            await self.modal(challenge, code).on_submit(self.interaction)
        self.member.add_roles.assert_awaited_once()
        self.assertEqual(self.member.add_roles.await_args.args[0], role)

    async def test_three_wrong_submissions_timeout_and_log(self):
        _, challenge = bot._captcha_issue(42, 7, 100)
        channel = SimpleNamespace(send=AsyncMock())
        with (patch.object(bot.time, "monotonic", return_value=101),
              patch.object(bot, "log_channel", new=AsyncMock(return_value=channel)) as find_log):
            for _ in range(3):
                await self.modal(challenge, "00000").on_submit(self.interaction)
        self.assertEqual(self.interaction.response.send_message.await_count, 2)
        self.member.timeout.assert_awaited_once()
        until = self.member.timeout.await_args.args[0]
        self.assertLess(abs((until - discord.utils.utcnow()) - timedelta(minutes=10)), timedelta(seconds=5))
        find_log.assert_awaited_once_with(self.guild, bot.C.CH_SERVER_LOG)
        channel.send.assert_awaited_once()
        self.assertIn("<@42>", channel.send.await_args.kwargs["embed"].description)
        self.assertFalse(channel.send.await_args.kwargs["allowed_mentions"].users)
        self.member.add_roles.assert_not_awaited()

    async def test_timeout_permission_failure_keeps_lock_and_logs_failure(self):
        _, challenge = bot._captcha_issue(42, 7, 100)
        response = MagicMock(status=403, reason="Forbidden")
        self.member.timeout.side_effect = discord.Forbidden(response, "no permission")
        channel = SimpleNamespace(send=AsyncMock())
        with (patch.object(bot.time, "monotonic", return_value=101),
              patch.object(bot, "log_channel", new=AsyncMock(return_value=channel))):
            for _ in range(3):
                await self.modal(challenge, "00000").on_submit(self.interaction)
        self.assertEqual(bot._captcha_issue(42, 7, 102)[0], "locked")
        self.assertIn("تعذر تطبيق العقوبة", channel.send.await_args.kwargs["embed"].description)
        self.assertIn("كلم الإدارة", self.interaction.followup.send.await_args.args[0])

    async def test_other_user_cannot_use_view(self):
        _, challenge = bot._captcha_issue(42, 7, 100)
        view = bot.AskCodeView(42, challenge)
        self.member.id = 43
        with patch.object(bot, "_stale_click", return_value=False):
            self.assertFalse(await view.interaction_check(self.interaction))
        self.interaction.response.send_message.assert_awaited_once()

    async def test_send_uses_thread_and_no_code_in_message(self):
        with (patch.object(bot.time, "monotonic", return_value=100),
              patch.object(bot.asyncio, "to_thread", new=AsyncMock(return_value=bot._render_captcha("AB234"))) as worker):
            await bot._captcha_send(self.interaction)
        worker.assert_awaited_once()
        kwargs = self.interaction.followup.send.await_args.kwargs
        code = bot._CAPTCHA_STATES[(7, 42)]["code"]
        self.assertNotIn(code, str(kwargs["embed"].to_dict()))
        self.assertEqual(kwargs["embed"].image.url, "attachment://captcha.png")
        self.assertNotIn(code, str([item.custom_id for item in kwargs["view"].children]))
        self.assertEqual(bot.GateView().children[0].custom_id, "gate_verify")

    async def test_expired_modal_does_not_grant_role(self):
        _, challenge = bot._captcha_issue(42, 7, 100)
        code = bot._CAPTCHA_STATES[(7, 42)]["code"]
        with patch.object(bot.time, "monotonic", return_value=220):
            await self.modal(challenge, code).on_submit(self.interaction)
        self.interaction.response.send_message.assert_awaited_once()
        self.member.add_roles.assert_not_awaited()


def test_captcha_capacity_preserves_live_challenges_and_lockouts():
    bot._CAPTCHA_STATES.clear()
    try:
        maximum = bot._verification_subsystem.components._CAPTCHA_MAX_STATES
        for idx in range(maximum):
            bot._CAPTCHA_STATES[(1000, idx)] = {
                'failures': 3, 'locked_until': 1000.0, 'retain_until': 1000.0,
                'issued_at': 0.0, 'expires_at': 200.0, 'code': 'AB234'}
        before = dict(bot._CAPTCHA_STATES)
        assert bot._captcha_issue(42, 7, 100) == ('capacity', None)
        assert bot._CAPTCHA_STATES == before
    finally:
        bot._CAPTCHA_STATES.clear()
