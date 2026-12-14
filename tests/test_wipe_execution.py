"""Exercise the real wipe executor with isolated Discord doubles."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-wipe-execution-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "test.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')
wipe_store = importlib.import_module('db.wipe')


class WipeExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_kept_channel_edit_failure_stops_before_deleting_or_clearing_data(self):
        kept = MagicMock(spec=discord.TextChannel)
        kept.id = 101
        kept.mention = "#setup"
        kept.edit = AsyncMock(side_effect=RuntimeError("cannot configure kept channel"))
        kept.send = AsyncMock()

        other = MagicMock(spec=discord.TextChannel)
        other.id = 102
        other.delete = AsyncMock()

        admin = MagicMock(spec=discord.Member)
        admin.id, admin.mention, admin.bot, admin.roles = 5, "<@5>", False, []
        bot_member = SimpleNamespace(roles=[], top_role=object())
        guild = SimpleNamespace(
            id=7,
            channels=[kept, other],
            text_channels=[kept, other],
            threads=[],
            roles=[],
            owner_id=9,
            default_role=object(),
            me=bot_member,
            get_member=lambda _member_id: None,
            fetch_scheduled_events=AsyncMock(return_value=[]),
            fetch_automod_rules=AsyncMock(return_value=[]),
        )
        interaction = SimpleNamespace(
            id=(10 << 22),
            guild=guild,
            channel=kept,
            user=admin,
            followup=SimpleNamespace(send=AsyncMock()),
        )
        admin.guild = guild
        fake_db = MagicMock()

        with (patch.object(bot, "_db", fake_db), patch.object(wipe_store, "preflight"),
              patch.object(wipe_store, "clear"), patch.object(bot, "staff_level", return_value=5)):
            view = bot.WipeConfirmView(admin.id, guild.id)
            view._started = True
            view.parent = SimpleNamespace(id=(9 << 22), edit_original_response=AsyncMock())
            await view._execute_wipe(interaction)

        other.delete.assert_not_awaited()
        # إصلاح L27: القراءة الوحيدة المسموحة قبل الإحباط هي اختيار قناة الإبقاء من guild_cfg؛
        # لا كتابة ولا commit ولا مسح.
        fake_db.execute.assert_called_once_with("SELECT data FROM guild_cfg WHERE guild_id=?", (7,))
        fake_db.commit.assert_not_called()
        interaction.followup.send.assert_awaited_once()
        self.assertIn("ممسحتش حاجة", interaction.followup.send.await_args.args[0])

    async def test_successful_wipe_reports_deleted_channel_count(self):
        kept = MagicMock(spec=discord.TextChannel)
        kept.id = 101
        kept.mention = "#setup"
        kept.edit = AsyncMock()
        kept.send = AsyncMock()

        other = MagicMock(spec=discord.TextChannel)
        other.id = 102
        other.delete = AsyncMock()

        admin = MagicMock(spec=discord.Member)
        admin.id, admin.mention, admin.bot, admin.roles = 5, "<@5>", False, []
        bot_member = SimpleNamespace(roles=[], top_role=object())
        guild = SimpleNamespace(
            id=7,
            channels=[kept, other],
            text_channels=[kept, other],
            threads=[],
            roles=[],
            owner_id=9,
            default_role=object(),
            me=bot_member,
            get_member=lambda _member_id: None,
            fetch_scheduled_events=AsyncMock(return_value=[]),
            fetch_automod_rules=AsyncMock(return_value=[]),
        )
        interaction = SimpleNamespace(
            id=(10 << 22),
            guild=guild,
            channel=kept,
            user=admin,
            followup=SimpleNamespace(send=AsyncMock()),
        )
        admin.guild = guild
        fake_db = MagicMock()

        with (patch.object(bot, "_db", fake_db), patch.object(wipe_store, "preflight"),
              patch.object(wipe_store, "clear"), patch.object(bot, "staff_level", return_value=5)):
            view = bot.WipeConfirmView(admin.id, guild.id)
            view._started = True
            view.parent = SimpleNamespace(id=(9 << 22), edit_original_response=AsyncMock())
            await view._execute_wipe(interaction)

        other.delete.assert_awaited_once_with(reason="wipe")
        interaction.followup.send.assert_awaited_once()
        self.assertIn("اتمسح **1** عنصر", interaction.followup.send.await_args.args[0])
