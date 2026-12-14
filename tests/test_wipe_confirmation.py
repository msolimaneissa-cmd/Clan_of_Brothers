"""No destructive Discord operations: wipe callbacks are mocked."""
import importlib  # Deferred until the synthetic DB path is set.
import asyncio
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-wipe-tests-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "test.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')


class WipeConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.member = MagicMock(spec=discord.Member)
        self.member.id = 123
        self.member.bot = False
        self.guild = SimpleNamespace(id=7, name="Test Server")
        self.member.guild = self.guild
        self.response = SimpleNamespace(send_modal=AsyncMock(), send_message=AsyncMock(),
                                        edit_message=AsyncMock(), defer=AsyncMock(), is_done=lambda: True)
        self.interaction = SimpleNamespace(user=self.member, guild=self.guild, response=self.response,
                                           followup=SimpleNamespace(send=AsyncMock()))
        self.view = bot.WipeConfirmView(123, self.guild.id)
        self.view._execute_wipe = AsyncMock()
        self.modal = bot.WipeNameModal(self.view, 7)
        self.log_channel = SimpleNamespace(send=AsyncMock())

    async def test_button_opens_modal_without_wiping(self):
        with (patch.object(bot, "_stale_click", return_value=False),
              patch.object(bot, "staff_level", return_value=5)):
            await self.view.yes.callback(self.interaction)
        self.assertIsInstance(self.response.send_modal.await_args.args[0], bot.WipeNameModal)
        self.view._execute_wipe.assert_not_awaited()

    async def test_wrong_name_cancels_without_log_or_wipe(self):
        self.modal.server_name.component._value = "Wrong Server"
        with (patch.object(bot, "staff_level", return_value=5),
              patch.object(bot, "log_channel", new=AsyncMock()) as find_log):
            await self.modal.on_submit(self.interaction)
        self.assertTrue(self.view._cancelled)
        self.view._execute_wipe.assert_not_awaited()
        find_log.assert_not_awaited()
        self.response.send_message.assert_awaited_once()

    async def test_exact_name_logs_before_wipe_without_ping(self):
        self.modal.server_name.component._value = self.guild.name
        order = []
        self.log_channel.send.side_effect = lambda **_kwargs: order.append("log")
        self.view._execute_wipe.side_effect = lambda _interaction: order.append("wipe")
        with (patch.object(bot, "staff_level", return_value=5),
              patch.object(bot, "log_channel", new=AsyncMock(return_value=self.log_channel)) as lookup):
            await self.modal.on_submit(self.interaction)
            await self.modal.on_submit(self.interaction)
        self.assertEqual(order, ["log", "wipe"])
        lookup.assert_awaited_once_with(self.guild, bot.C.CH_SERVER_LOG)
        self.assertFalse(self.log_channel.send.await_args.kwargs["allowed_mentions"].users)
        self.view._execute_wipe.assert_awaited_once()

    async def test_missing_log_blocks_wipe_and_consumes_confirmation(self):
        self.modal.server_name.component._value = self.guild.name
        with (patch.object(bot, "staff_level", return_value=5),
              patch.object(bot, "log_channel", new=AsyncMock(return_value=None))):
            await self.modal.on_submit(self.interaction)
        self.view._execute_wipe.assert_not_awaited()
        self.interaction.followup.send.assert_awaited_once()
        self.assertTrue(self.view._started)
        self.view._execute_wipe.assert_not_awaited()

    async def test_permission_change_cancels_before_logging(self):
        self.modal.server_name.component._value = self.guild.name
        with (patch.object(bot, "staff_level", return_value=1),
              patch.object(bot, "log_channel", new=AsyncMock()) as find_log):
            await self.modal.on_submit(self.interaction)
        find_log.assert_not_awaited()
        self.view._execute_wipe.assert_not_awaited()
        self.assertFalse(self.view._started)

    async def test_concurrent_modal_submissions_claim_only_one_wipe(self):
        self.modal.server_name.component._value = self.guild.name
        log_started = asyncio.Event()
        allow_log = asyncio.Event()

        async def delayed_log(**_kwargs):
            log_started.set()
            await allow_log.wait()

        self.log_channel.send.side_effect = delayed_log
        second_response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(),
                                          is_done=lambda: True)
        second = SimpleNamespace(
            user=self.member, guild=self.guild, response=second_response,
            followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot, "staff_level", return_value=5),
              patch.object(bot, "log_channel", new=AsyncMock(return_value=self.log_channel))):
            first_task = asyncio.create_task(self.modal.on_submit(self.interaction))
            await asyncio.wait_for(log_started.wait(), timeout=1)
            await self.modal.on_submit(second)
            allow_log.set()
            await first_task
        self.log_channel.send.assert_awaited_once()
        self.view._execute_wipe.assert_awaited_once_with(self.interaction)
        second_response.send_message.assert_awaited_once()

    async def test_modal_from_another_guild_is_rejected(self):
        self.modal.server_name.component._value = self.guild.name
        self.modal.guild_id = 8
        with (patch.object(bot, "staff_level", return_value=5),
              patch.object(bot, "log_channel", new=AsyncMock()) as find_log):
            await self.modal.on_submit(self.interaction)
        find_log.assert_not_awaited()
        self.view._execute_wipe.assert_not_awaited()
        self.assertFalse(self.view._started)
