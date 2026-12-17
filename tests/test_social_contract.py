"""Social subsystem contracts with synthetic databases and Discord doubles."""
import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord.ext import commands

import config as C
from cogs.social import Social, _central_game_room_entry


class SafeView(discord.ui.View):
    pass


class SafeModal(discord.ui.Modal):
    pass


EXPECTED_STICKY_IDS = {
    'chat': {'sg_quests', 'sg_squad', 'sg_cosmetics', 'sg_help_chat'},
    'intro': {'sg_intro_open', 'sg_help_intro'},
    'suggestions': {'sg_sugg_open', 'sg_help_suggestions'},
    'media': {'sg_help_media'},
    'clan': {'sg_squad', 'sg_when_open', 'sg_help_clan'},
    'gaming': {'sg_when_open', 'sg_squad', 'sg_help_gaming'},
    'streams': {'sg_help_streams'},
}


def test_session_game_room_entry_requires_unique_channel_in_community():
    # الخطة المعتمدة: مدخل إنشاء الروومات (game-rooms) في قسم Community
    channel = SimpleNamespace(name=C.CH_GAME_PLAY, category_id=10, mention='<#11>')
    community = SimpleNamespace(name=C.CAT_COMMUNITY, id=10)
    guild = SimpleNamespace(text_channels=[channel], categories=[community])
    assert _central_game_room_entry(guild) is channel

    duplicate_channel = SimpleNamespace(name=C.CH_GAME_PLAY, category_id=10, mention='<#12>')
    guild.text_channels = [channel, duplicate_channel]
    assert _central_game_room_entry(guild) is None

    guild.text_channels = [channel]
    channel.category_id = 99
    assert _central_game_room_entry(guild) is None

    channel.category_id = 10
    guild.categories = [community, SimpleNamespace(name=C.CAT_COMMUNITY, id=20)]
    assert _central_game_room_entry(guild) is None


def test_registered_commands_and_persistent_custom_ids():
    async def run():
        bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        db = sqlite3.connect(':memory:')
        try:
            features = Social(bot, db, {}, SafeView, SafeModal)
            with patch.object(features.session_scheduler_task, 'start') as start:
                features.register_persistent_views(bot)
                start.assert_called_once_with()
                assert {'salute', 'squad', 'when', 'quests', 'cosmetics', 'gift', 'whenis'} <= {
                    command.name for command in bot.tree.get_commands()
                }
                assert bot.tree.get_command('🔖 احفظ في الخاص', type=discord.AppCommandType.message) is not None
                actual = {view.kind: {item.custom_id for item in view.children}
                          for view in bot.persistent_views if isinstance(view, features.StickyGuideView)}
                expected = set().union(*EXPECTED_STICKY_IDS.values())
                assert actual == {'all': expected}
                assert len(expected) == sum(len(ids) for ids in actual.values())
                other = {type(view).__name__: {item.custom_id for item in view.children}
                         for view in bot.persistent_views if not isinstance(view, features.StickyGuideView)}
                assert other == {
                    'SessionRSVPView': {'when_going', 'when_maybe', 'when_cancel'},
                    'WildcardDoneView': {'wc_done'},
                    'SpyGameView': {'spy_reveal', 'spy_end'},
                    'AfterActionGGView': {'aa_gg_btn'},
                }
                assert all(view.is_persistent() and isinstance(view, SafeView) for view in bot.persistent_views)
                assert issubclass(features.IntroModal, SafeModal)
                assert issubclass(features.CosmeticsView, SafeView)
        finally:
            db.close()
            await bot.close()
    asyncio.run(run())


def test_gift_receipt_failure_rolls_back_without_notifying_recipient(tmp_path):
    async def run():
        path = str(tmp_path / 'synthetic.sqlite')
        with sqlite3.connect(path) as db:
            for name in ('phase6_gift_transfers.sql', 'phase7_xp_receipts_and_epoch.sql'):
                db.executescript((Path('migrations') / name).read_text())
            db.executescript('''
                CREATE TABLE xp (guild_id INTEGER,user_id INTEGER,xp INTEGER,PRIMARY KEY(guild_id,user_id));
                CREATE TABLE xp_month (guild_id INTEGER,user_id INTEGER,month TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,month));
                CREATE TABLE xp_week (guild_id INTEGER,user_id INTEGER,week TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,week));
                CREATE TABLE gift_daily (guild_id INTEGER,user_id INTEGER,day_key TEXT,amount INTEGER,PRIMARY KEY(guild_id,user_id,day_key));
                INSERT INTO xp VALUES (1,2,1000);
                CREATE TRIGGER fail_receipt BEFORE INSERT ON gift_transfers
                BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END;
            ''')
        bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        registration_db = sqlite3.connect(':memory:')
        recipient = SimpleNamespace(id=3, bot=False, display_name='Recipient', send=AsyncMock())
        interaction = SimpleNamespace(
            guild_id=1, id=100, user=SimpleNamespace(id=2, display_name='Sender'),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))
        try:
            Social(bot, registration_db, {}, discord.ui.View, discord.ui.Modal)
            with patch.object(C, 'DB_FILE', path):
                await bot.tree.get_command('gift').callback(interaction, recipient, 100)
            interaction.response.defer.assert_awaited_once()
            interaction.followup.send.assert_awaited_once()
            assert 'تعذّر تأكيد الهدية' in interaction.followup.send.await_args.args[0]
            recipient.send.assert_not_awaited()
            with sqlite3.connect(path) as db:
                assert db.execute('SELECT user_id,xp FROM xp').fetchall() == [(2, 1000)]
                assert db.execute('SELECT COUNT(*) FROM gift_daily').fetchone() == (0,)
                assert db.execute('SELECT COUNT(*) FROM gift_transfers').fetchone() == (0,)
        finally:
            registration_db.close()
            await bot.close()
    asyncio.run(run())


def test_social_instances_keep_dependencies_caches_and_schedulers_isolated():
    async def run():
        bots = [commands.Bot(command_prefix='!', intents=discord.Intents.none()) for _ in range(2)]
        databases = [sqlite3.connect(':memory:') for _ in range(2)]
        try:
            one, two = [Social(bot, db, {'identity': index}, discord.ui.View, discord.ui.Modal)
                        for index, (bot, db) in enumerate(zip(bots, databases, strict=True))]
            assert one.bot is bots[0] and two.bot is bots[1]
            assert one.db is databases[0] and two.db is databases[1]
            assert one.services['identity'] == 0 and two.services['identity'] == 1
            assert one.session_scheduler_task is not two.session_scheduler_task
            one._CLIP_CD[(1, 2)] = 99
            assert not two._CLIP_CD
            one.record_voice_pairs(1, [2, 3])
            assert one.shared_voice_minutes(1, 2, 3) == 1
            assert two.shared_voice_minutes(1, 2, 3) == 0
            await bots[0].add_cog(one)
            assert bots[0].get_cog('Social') is one
            assert not two.session_scheduler_task.is_running()
            pending = asyncio.create_task(asyncio.Event().wait())
            one._STICKY_TASKS[7] = pending
            await bots[0].remove_cog("Social")
            await asyncio.sleep(0)
            assert pending.cancelled()
            assert bots[0].tree.get_command("gift") is None
            assert bots[1].tree.get_command("gift") is not None
            await bots[0].add_cog(one)
            assert bots[0].tree.get_command("gift") is not None
            assert not two.session_scheduler_task.is_running()
        finally:
            for bot in bots:
                await bot.close()
            for db in databases:
                db.close()
    asyncio.run(run())
