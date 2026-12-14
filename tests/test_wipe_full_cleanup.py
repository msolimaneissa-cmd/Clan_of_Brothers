"""Regression: /wipe must fully empty the server — emojis, stickers, soundboard
sounds, invites, welcome screen, onboarding and stale guild channel references
are no longer preserved by design (owner decision: nothing old survives for
/setup to rename or edit)."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-wipe-full-cleanup-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "test.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')
wipe_store = importlib.import_module('db.wipe')


def _build_guild(emoji_delete_side_effect=None):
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
    emoji = SimpleNamespace(delete=AsyncMock(side_effect=emoji_delete_side_effect))
    sticker = SimpleNamespace(delete=AsyncMock())
    sound = SimpleNamespace(delete=AsyncMock())
    invite = SimpleNamespace(delete=AsyncMock())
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
        fetch_emojis=AsyncMock(return_value=[emoji]),
        stickers=[sticker],
        fetch_soundboard_sounds=AsyncMock(return_value=[sound]),
        invites=AsyncMock(return_value=[invite]),
        edit_welcome_screen=AsyncMock(),
        edit_onboarding=AsyncMock(),
        edit=AsyncMock(),
    )
    interaction = SimpleNamespace(
        id=(10 << 22),
        guild=guild,
        channel=kept,
        user=admin,
        followup=SimpleNamespace(send=AsyncMock()),
    )
    admin.guild = guild
    return guild, interaction, emoji, sticker, sound, invite, other


class WipeFullCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_wipe_deletes_emojis_stickers_sounds_invites_and_resets_settings(self):
        guild, interaction, emoji, sticker, sound, invite, other = _build_guild()
        fake_db = MagicMock()

        with (patch.object(bot, "_db", fake_db), patch.object(wipe_store, "preflight"),
              patch.object(wipe_store, "clear") as clear_mock,
              patch.object(bot, "staff_level", return_value=5)):
            view = bot.WipeConfirmView(admin_id := 5, guild.id)
            view._started = True
            view.parent = SimpleNamespace(id=(9 << 22), edit_original_response=AsyncMock())
            await view._execute_wipe(interaction)

        emoji.delete.assert_awaited_once_with(reason="wipe")
        sticker.delete.assert_awaited_once_with(reason="wipe")
        sound.delete.assert_awaited_once_with(reason="wipe")
        invite.delete.assert_awaited_once_with(reason="wipe")
        other.delete.assert_awaited_once_with(reason="wipe")
        clear_mock.assert_called_once()

        guild.edit_welcome_screen.assert_awaited_once()
        welcome_kwargs = guild.edit_welcome_screen.await_args.kwargs
        self.assertFalse(welcome_kwargs.get("enabled", True))
        self.assertEqual(welcome_kwargs.get("welcome_channels"), [])

        guild.edit_onboarding.assert_awaited_once()
        onboarding_kwargs = guild.edit_onboarding.await_args.kwargs
        self.assertEqual(onboarding_kwargs.get("prompts"), [])
        self.assertFalse(onboarding_kwargs.get("enabled", True))

        guild_edits = [call.kwargs for call in guild.edit.await_args_list]
        self.assertTrue(any(e.get("afk_channel") is None for e in guild_edits))
        self.assertTrue(any(e.get("system_channel") is None for e in guild_edits))
        self.assertTrue(any(e.get("rules_channel") is None for e in guild_edits))

        interaction.followup.send.assert_awaited_once()
        message = interaction.followup.send.await_args.args[0]
        self.assertIn("ساوندبورد", message)
        self.assertIn("دعوات", message)
        self.assertIn("🧼 اتظفّت كمان", message)
        self.assertNotIn("متحافظ عليهم عمدًا", message)
        del admin_id

    async def test_failed_emoji_delete_counts_as_skipped_and_wipe_still_completes(self):
        guild, interaction, emoji, _sticker, _sound, _invite, _other = _build_guild(
            emoji_delete_side_effect=RuntimeError("403"))
        fake_db = MagicMock()

        with (patch.object(bot, "_db", fake_db), patch.object(wipe_store, "preflight"),
              patch.object(wipe_store, "clear") as clear_mock,
              patch.object(bot, "staff_level", return_value=5)):
            view = bot.WipeConfirmView(5, guild.id)
            view._started = True
            view.parent = SimpleNamespace(id=(9 << 22), edit_original_response=AsyncMock())
            await view._execute_wipe(interaction)

        emoji.delete.assert_awaited_once()
        clear_mock.assert_called_once()  # فشل عنصر واحد لا يلغي المسح كله
        interaction.followup.send.assert_awaited_once()
        message = interaction.followup.send.await_args.args[0]
        self.assertIn("🛡️ اتحافظ على **1** عنصر", message)

    async def test_guild_without_new_attributes_still_wipes_defensively(self):
        """Old mock/real guilds lacking the new attrs must not crash the wipe."""
        kept = MagicMock(spec=discord.TextChannel)
        kept.id = 101
        kept.mention = "#setup"
        kept.edit = AsyncMock()
        kept.send = AsyncMock()
        admin = MagicMock(spec=discord.Member)
        admin.id, admin.mention, admin.bot, admin.roles = 5, "<@5>", False, []
        bot_member = SimpleNamespace(roles=[], top_role=object())
        guild = SimpleNamespace(
            id=7,
            channels=[kept],
            text_channels=[kept],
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
              patch.object(wipe_store, "clear"),
              patch.object(bot, "staff_level", return_value=5)):
            view = bot.WipeConfirmView(5, guild.id)
            view._started = True
            view.parent = SimpleNamespace(id=(9 << 22), edit_original_response=AsyncMock())
            await view._execute_wipe(interaction)

        interaction.followup.send.assert_awaited_once()
        message = interaction.followup.send.await_args.args[0]
        self.assertIn("اتمسح **0** عنصر", message)
