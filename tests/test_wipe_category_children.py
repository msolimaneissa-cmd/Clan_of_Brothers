"""Regression: /wipe must delete category children explicitly (real API semantics).

Discord API documentation is explicit: "Deleting a category does not delete its
child channels; they will have their parent_id removed and a Channel Update
Gateway event will fire for each of them."

The previous implementation (H28) assumed cascade deletion and skipped any
channel whose cached category_id was already deleted — leaving orphaned
channels on the server after every wipe. These tests model the REAL API
behavior (no cascade) and require the executor to delete everything.
"""
import atexit
import importlib  # Deferred until the synthetic DB path is set.
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-wipe-categories-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "test.db")

discord = importlib.import_module('discord')
bot = importlib.import_module('bot')
wipe_store = importlib.import_module('db.wipe')


def _member(mid):
    m = MagicMock(spec=discord.Member)
    m.id, m.mention, m.bot, m.roles = mid, f"<@{mid}>", False, []
    return m


def _text_channel(cid, name, category=None):
    ch = MagicMock(spec=discord.TextChannel)
    ch.id, ch.name = cid, name
    ch.category_id = category.id if category is not None else None
    ch.delete = AsyncMock()
    ch.webhooks = AsyncMock(return_value=[])
    return ch


def _category(cid, name):
    cat = MagicMock(spec=discord.CategoryChannel)
    cat.id, cat.name = cid, name
    cat.category_id = None
    cat.delete = AsyncMock()
    return cat


def _voice_channel(cid, name, category=None):
    ch = MagicMock(spec=discord.VoiceChannel)
    ch.id, ch.name = cid, name
    ch.category_id = category.id if category is not None else None
    ch.delete = AsyncMock()
    ch.webhooks = AsyncMock(return_value=[])
    return ch


def _make_role(guild, rid, name, position, managed=False):
    state = SimpleNamespace()
    return discord.Role(
        guild=guild, state=state,
        data={"id": rid, "name": name, "position": position, "managed": managed,
              "permissions": "0", "color": 0, "hoist": False,
              "mentionable": False, "flags": 0})


def _base_guild(channels, roles=()):
    bot_member = SimpleNamespace(roles=[], top_role=None)
    guild = SimpleNamespace(
        id=7,
        channels=list(channels),
        text_channels=[c for c in channels if isinstance(c, discord.TextChannel)],
        threads=[],
        roles=list(roles),
        owner_id=9,
        default_role=object(),
        me=bot_member,
        get_member=lambda _member_id: None,
        fetch_scheduled_events=AsyncMock(return_value=[]),
        fetch_automod_rules=AsyncMock(return_value=[]),
        fetch_active_threads=AsyncMock(return_value=SimpleNamespace(threads=[])),
        afk_channel=None,
        voice_channels=[c for c in channels
                        if isinstance(c, (discord.VoiceChannel, discord.StageChannel))],
    )
    return guild, bot_member


async def _run_wipe(guild, admin, kept, *, extra_patches=()):
    """Run the real wipe executor with isolated Discord doubles."""
    fake_db = MagicMock()
    interaction = SimpleNamespace(
        id=(10 << 22), guild=guild, channel=kept,
        user=admin, followup=SimpleNamespace(send=AsyncMock()))
    admin.guild = guild
    import contextlib
    with contextlib.ExitStack() as stack:
        for cm in (patch.object(bot, "_db", fake_db), patch.object(wipe_store, "preflight"),
                   patch.object(wipe_store, "clear"),
                   patch.object(bot, "staff_level", return_value=5), *extra_patches):
            stack.enter_context(cm)
        view = bot.WipeConfirmView(admin.id, guild.id)
        view._started = True
        view.parent = SimpleNamespace(id=(9 << 22), edit_original_response=AsyncMock())
        await view._execute_wipe(interaction)
    return interaction


class WipeCategoryRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_category_children_deleted_explicitly_no_cascade(self):
        """Category deletion does NOT cascade (real Discord API) — the wipe must
        still delete every child channel explicitly, regardless of list order."""
        kept = _text_channel(101, "🔧・setup")
        kept.edit = AsyncMock()
        kept.send = AsyncMock()
        cat_a = _category(200, "🚪 ┇ Gateway")
        rules = _text_channel(201, "📜・rules", category=cat_a)
        verify = _text_channel(202, "✅・verify", category=cat_a)
        cat_b = _category(300, "💬 ┇ General")
        chat = _text_channel(301, "💬・general-chat", category=cat_b)
        # Worst-case payload order: category interleaved AFTER its children.
        channels = [rules, verify, chat, cat_a, cat_b, kept]
        guild, _bot_member = _base_guild(channels)
        admin = _member(5)

        interaction = await _run_wipe(guild, admin, kept)

        # Real API semantics: deleting a category never touches its children —
        # the executor must have deleted each one explicitly itself.
        for ch in (rules, verify, chat, cat_a, cat_b):
            ch.delete.assert_awaited_once_with(reason="wipe")
        kept.delete.assert_not_awaited()
        self.assertIn("اتمسح", interaction.followup.send.await_args.args[0])

    async def test_voice_channels_deleted_and_kept_channel_webhooks_purged(self):
        kept = _text_channel(101, "🔧・setup")
        kept.edit = AsyncMock()
        kept.send = AsyncMock()
        cat = _category(200, "🔇 ┇ AFK")
        afk = _voice_channel(210, "🔇・afk", category=cat)
        legacy_voice = _voice_channel(211, "🔊・general-voice", category=cat)
        guild, _bot_member = _base_guild([cat, afk, legacy_voice, kept])
        admin = _member(5)

        interaction = await _run_wipe(guild, admin, kept)

        afk.delete.assert_awaited_once_with(reason="wipe")
        legacy_voice.delete.assert_awaited_once_with(reason="wipe")
        cat.delete.assert_awaited_once_with(reason="wipe")
        kept.webhooks.assert_awaited()  # kept-channel webhooks are purged too
        self.assertIn("اتمسح", interaction.followup.send.await_args.args[0])

    async def test_active_threads_fetched_from_api_and_deleted(self):
        kept = _text_channel(101, "🔧・setup")
        kept.edit = AsyncMock()
        kept.send = AsyncMock()
        cat = _category(200, "💬 ┇ General")
        chat = _text_channel(301, "💬・general-chat", category=cat)
        orphan_thread = MagicMock(spec=discord.Thread)
        # الثريد اليتيم: أبها مش موجود أصلاً (مات في مسح قديم ناقص) — لازم تُحذف صراحةً
        orphan_thread.parent_id, orphan_thread.delete = 999, AsyncMock()
        kept_thread = MagicMock(spec=discord.Thread)
        kept_thread.parent_id, kept_thread.delete = 101, AsyncMock()
        guild, _bot_member = _base_guild([cat, chat, kept])
        guild.fetch_active_threads = AsyncMock(
            return_value=SimpleNamespace(threads=[orphan_thread, kept_thread]))
        admin = _member(5)

        interaction = await _run_wipe(guild, admin, kept)

        guild.fetch_active_threads.assert_awaited_once()
        orphan_thread.delete.assert_awaited_once_with(reason="wipe")
        kept_thread.delete.assert_not_awaited()  # kept channel's thread survives
        self.assertIn("اتمسح", interaction.followup.send.await_args.args[0])

    async def test_strict_role_wipe_deletes_everything_below_bot_top(self):
        kept = _text_channel(101, "🔧・setup")
        kept.edit = AsyncMock()
        kept.send = AsyncMock()
        guild, bot_member = _base_guild([kept])
        admin = _member(5)
        # Real discord.Role objects so position comparisons behave as in production.
        everyone = _make_role(guild, 7, "@everyone", 0, managed=False)
        bot_integrated = _make_role(guild, 800, "CB Pro Bot", 1, managed=True)
        founder_role = _make_role(guild, 801, "👑 ┇ المؤسس · 𝗙𝗼𝘂𝗻𝗱𝗲𝗿", 5)
        gamer_role = _make_role(guild, 802, "🎮 ┇ لاعب · 𝗚𝗮𝗺𝗲𝗿", 2)
        above_bot = _make_role(guild, 900, "Above Bot", 50)
        my_top = _make_role(guild, 850, "CB Pro Bot Role", 40)
        bot_member.top_role = my_top
        guild.roles = [everyone, bot_integrated, founder_role, gamer_role,
                       above_bot, my_top]
        admin.roles = [founder_role]  # requester roles are NOT preserved anymore
        # discord.Role uses __slots__; patch delete at class level with a recording stub.
        deleted_role_ids = []

        async def _fake_role_delete(self, *, reason=None):
            deleted_role_ids.append(self.id)
            return True

        import discord as _d
        await _run_wipe(
            guild, admin, kept,
            extra_patches=(patch.object(_d.Role, "delete", _fake_role_delete),))

        self.assertIn(founder_role.id, deleted_role_ids)   # requester role — strict wipe
        self.assertIn(gamer_role.id, deleted_role_ids)
        self.assertEqual(sorted(deleted_role_ids), [founder_role.id, gamer_role.id])
        self.assertNotIn(bot_integrated.id, deleted_role_ids)   # managed integration role
        self.assertNotIn(above_bot.id, deleted_role_ids)        # above bot's top role
        self.assertNotIn(everyone.id, deleted_role_ids)         # @everyone
        self.assertNotIn(my_top.id, deleted_role_ids)           # bot's own top role


if __name__ == "__main__":
    unittest.main()
