"""Community extraction integration with synthetic data and mocked Discord."""
import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

import bot


@pytest.fixture(autouse=True)
def _isolated_recent_invite_attributions():
    """تفريغ سجل الإسنادات الأخيرة (نافذة 5 ثوانٍ) بعد كل اختبار كي لا يتسرب
    الحالة العامة للعملية إلى اختبارات الدعوات اللاحقة (حماية الانضمام المتزامن)."""
    from cogs import community as community_module
    yield
    community_module._RECENT_INVITE_ATTRIBUTIONS.clear()


def test_registration_and_persistent_ids():
    async def run():
        instance = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        try:
            await instance.add_cog(bot._community_subsystem)
            assert instance.get_cog('Community') is bot._community_subsystem
            ui = bot._community_subsystem
            ui.register_welcome_view(instance)
            ui.register_suggestion_view(instance)
            ui.register_guide_views(instance)
            actual = {type(v).__name__: {x.custom_id for x in v.children} for v in instance.persistent_views}
            assert actual == {
                'WelcomeGreetView': {'welcome_greet_btn'},
                'SuggestionView': {'sug_up', 'sug_down', 'sug_accept', 'sug_reject'},
                'MemberQuickGuideView': {'mqg_rank_help', 'mqg_my_level', 'mqg_top', 'mqg_quests',
                                         'mqg_profile', 'mqg_daily', 'mqg_invites', 'mqg_activities'},
                'LevelUpQuickView': {'lvl_my_level', 'lvl_top', 'lvl_profile', 'lvl_daily', 'lvl_quests'},
                'StaffOpsGuideView': {'ops_my_cmds', 'ops_matrix', 'ops_ranks',
                                      'ops_health', 'ops_announce', 'ops_mvp', 'ops_raidmode', 'ops_owner'},
                'InviteHubView': {'inv_hub_mine', 'inv_hub_copy', 'inv_hub_refresh', 'inv_hub_top'},
            }
            assert all(v.is_persistent() and isinstance(v, bot._SafeView) for v in instance.persistent_views)
            assert bot.WelcomeGreetView.__module__ == 'cogs.community'
            assert bot.bot.on_invite_create is ui.components.on_invite_create
            assert bot.bot.on_invite_delete is ui.components.on_invite_delete
            assert bot.invites_cmd is ui.components.invites_cmd
            assert bot.daily_cmd is ui.components.daily_cmd
            assert bot.daily_cmd.callback.__module__ == 'cogs.community'
            assert bot.report_message.callback.__module__ == 'cogs.community'
            assert bot.ReportModal.__module__ == 'cogs.community'
            assert bot.bot.tree.get_command(
                '🚨 إبلاغ الإدارة', type=discord.AppCommandType.message
            ) is bot.report_message
        finally:
            await instance.close()
    asyncio.run(run())


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / 'community.sqlite')
    with sqlite3.connect(path) as conn:
        conn.executescript(Path('migrations/phase7_xp_receipts_and_epoch.sql').read_text())
        conn.executescript('''
          CREATE TABLE xp(guild_id INTEGER,user_id INTEGER,xp INTEGER,PRIMARY KEY(guild_id,user_id));
          CREATE TABLE xp_month(guild_id INTEGER,user_id INTEGER,month TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,month));
          CREATE TABLE xp_week(guild_id INTEGER,user_id INTEGER,week TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,week));
          CREATE TABLE welcome_greets(guild_id INTEGER,msg_id INTEGER,greeter_id INTEGER,day_key TEXT,created_at REAL,PRIMARY KEY(guild_id,msg_id,greeter_id));
          CREATE TABLE invite_cache(guild_id INTEGER,code TEXT,uses INTEGER,inviter_id INTEGER,PRIMARY KEY(guild_id,code));
          CREATE TABLE invite_members(guild_id INTEGER,member_id INTEGER,inviter_id INTEGER,code TEXT,joined_at REAL,is_left INTEGER,is_fake INTEGER,PRIMARY KEY(guild_id,member_id));
          CREATE TABLE invite_stats(guild_id INTEGER,user_id INTEGER,uses INTEGER,PRIMARY KEY(guild_id,user_id));
          CREATE TABLE personal_invites(guild_id INTEGER,user_id INTEGER,code TEXT,total_joins INTEGER,real_joins INTEGER,left_joins INTEGER,fake_joins INTEGER,milestone_awarded INTEGER,updated_at REAL,PRIMARY KEY(guild_id,user_id));
        ''')
    return path


def test_welcome_cap_and_duplicate_transaction(db_path):
    async def run():
        member = MagicMock(spec=discord.Member)
        member.id = 2
        guild = SimpleNamespace(id=1, text_channels=[])
        def make_interaction(msg_id, *, ephemeral=False):
            msg = SimpleNamespace(id=msg_id, flags=SimpleNamespace(ephemeral=ephemeral), mentions=[], embeds=[],
                                  edit=AsyncMock())
            return SimpleNamespace(guild=guild, user=member, message=msg, id=100 + msg_id,
                                   response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                                   followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot.C, 'DB_FILE', db_path), patch.object(bot, 'level_of', return_value=0),
              patch.object(bot.F, 'mark_quest_done')):
            view = bot.WelcomeGreetView()
            preview = make_interaction(20, ephemeral=True)
            await view.greet_member.callback(preview)
            preview.response.defer.assert_not_awaited()
            for mid in range(1, 7):
                i = make_interaction(mid)
                await view.greet_member.callback(i)
            assert 'لمكافأة XP' in i.followup.send.await_args.args[0]
            duplicate = make_interaction(1)
            await view.greet_member.callback(duplicate)
            assert 'بالفعل' in duplicate.followup.send.await_args.args[0]
        with sqlite3.connect(db_path) as conn:
            assert conn.execute('SELECT xp FROM xp WHERE guild_id=1 AND user_id=2').fetchone() == (50,)
            assert conn.execute('SELECT COUNT(*) FROM welcome_greets').fetchone() == (6,)
            assert conn.execute('SELECT xp FROM xp_month').fetchone() == (50,)
            assert conn.execute('SELECT xp FROM xp_week').fetchone() == (50,)
    asyncio.run(run())


def test_welcome_rollback_does_not_record_greeting(db_path):
    async def run():
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TRIGGER fail_xp BEFORE INSERT ON xp BEGIN SELECT RAISE(ABORT,'test'); END")
        member = MagicMock(spec=discord.Member)
        member.id = 2
        msg = SimpleNamespace(id=1, flags=SimpleNamespace(ephemeral=False), mentions=[], embeds=[], edit=AsyncMock())
        i = SimpleNamespace(guild=SimpleNamespace(id=1, text_channels=[]), user=member, message=msg, id=100,
                            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                            followup=SimpleNamespace(send=AsyncMock()))
        with patch.object(bot.C, 'DB_FILE', db_path):
            await bot.WelcomeGreetView().greet_member.callback(i)
        assert 'تعذّر تأكيد المكافأة' in i.followup.send.await_args.args[0]
        msg.edit.assert_not_awaited()
        with sqlite3.connect(db_path) as conn:
            assert conn.execute('SELECT COUNT(*) FROM welcome_greets').fetchone() == (0,)
            assert conn.execute('SELECT COUNT(*) FROM xp').fetchone() == (0,)
    asyncio.run(run())


def test_invite_tracking_commits_xp_and_cache_together(db_path):
    async def run():
        with sqlite3.connect(db_path) as conn:
            conn.execute("INSERT INTO invite_cache VALUES(1,'code',4,2)")
            conn.execute("INSERT INTO personal_invites VALUES(1,2,'code',4,4,0,0,0,0)")
        inviter = SimpleNamespace(id=2, bot=False, send=AsyncMock())
        invite = SimpleNamespace(code='code', uses=5, inviter=inviter, created_at=None)
        guild = SimpleNamespace(id=1, invites=AsyncMock(return_value=[invite]),
                                get_member=lambda uid: inviter if uid == 2 else None)
        member = SimpleNamespace(id=3, guild=guild, created_at=discord.utils.utcnow() - timedelta(days=10))
        with (sqlite3.connect(db_path) as conn, patch.object(bot.C, 'DB_FILE', db_path),
              patch.object(bot, '_db', conn), patch.object(bot, '_invite_tier_for_member', return_value='member'),
              patch.object(bot, 'level_of', return_value=0)):
            result = await bot._community_subsystem.components._track_invite(member)
        assert result == (inviter, 'member')
        with sqlite3.connect(db_path) as conn:
            assert conn.execute('SELECT uses FROM invite_cache').fetchone() == (5,)
            assert conn.execute('SELECT real_joins FROM personal_invites').fetchone() == (5,)
            assert conn.execute('SELECT COUNT(*) FROM invite_members').fetchone() == (1,)
            assert conn.execute('SELECT xp FROM xp').fetchone() == (bot.C.INVITE_TIERS['member']['xp'] + 300,)
    asyncio.run(run())


@pytest.mark.parametrize(('content', 'allowed'), [
    ('https://youtube.com/watch?v=test', True),
    ('https://youtube.com/watch?v=test https://evil.example/video', False),
    ('https://youtube.com.evil.example/watch', False),
    ('ordinary text', False),
])
def test_media_url_checks_for_suggestion_or_other_content(content, allowed):
    assert bot._community_subsystem.components._is_allowed_media_url(content) is allowed


def test_suggestion_submission_and_staff_guard():
    async def run():
        db = sqlite3.connect(':memory:')
        db.execute("CREATE TABLE suggestions(guild_id INTEGER, message_id INTEGER, author_id INTEGER, "
                   "status TEXT DEFAULT 'open', up_votes TEXT DEFAULT '[]', down_votes TEXT DEFAULT '[]', "
                   "PRIMARY KEY(guild_id,message_id))")
        try:
            sent = SimpleNamespace(id=7, create_thread=AsyncMock(side_effect=OSError('synthetic')))
            channel = SimpleNamespace(name=bot.C.SUGGESTIONS_CHANNEL, send=AsyncMock(return_value=sent))
            message = SimpleNamespace(channel=channel, content='An idea', guild=SimpleNamespace(id=1),
                                      author=SimpleNamespace(id=2, bot=False, mention='member'), delete=AsyncMock())
            with patch.object(bot, '_db', db):
                assert await bot._community_subsystem.components.handle_suggestions(message)
                assert db.execute('SELECT author_id FROM suggestions').fetchone() == (2,)
                i = SimpleNamespace(user=SimpleNamespace(id=3), guild_id=1, message=sent,
                                    response=SimpleNamespace(send_message=AsyncMock()))
                with patch.object(bot, 'staff_level', return_value=2):
                    await bot.SuggestionView().accept.callback(i)
                assert db.execute('SELECT status FROM suggestions').fetchone() == ('open',)
        finally:
            db.close()
    asyncio.run(run())


def test_parallel_welcome_respects_cap(db_path):
    async def run():
        member = MagicMock(spec=discord.Member)
        member.id = 2
        guild = SimpleNamespace(id=1, text_channels=[])
        def make_interaction(mid):
            return SimpleNamespace(guild=guild, user=member, id=100 + mid,
                                   message=SimpleNamespace(id=mid, flags=SimpleNamespace(ephemeral=False),
                                                           mentions=[], embeds=[], edit=AsyncMock()),
                                   response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                                   followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot.C, 'DB_FILE', db_path), patch.object(bot, 'level_of', return_value=0),
              patch.object(bot.F, 'mark_quest_done')):
            await asyncio.gather(*(bot.WelcomeGreetView().greet_member.callback(make_interaction(n))
                                   for n in range(1, 9)))
        with sqlite3.connect(db_path) as conn:
            assert conn.execute('SELECT xp FROM xp WHERE guild_id=1 AND user_id=2').fetchone() == (50,)
            assert conn.execute('SELECT COUNT(*) FROM welcome_greets').fetchone() == (8,)
    asyncio.run(run())


def test_invite_tracking_does_not_attribute_multiple_vanished_codes(db_path):
    async def run():
        with sqlite3.connect(db_path) as conn:
            conn.executemany('INSERT INTO invite_cache VALUES(1,?,0,?)', [('one', 2), ('two', 4)])
        guild = SimpleNamespace(id=1, invites=AsyncMock(return_value=[]))
        member = SimpleNamespace(id=3, guild=guild)
        with (sqlite3.connect(db_path) as conn, patch.object(bot.C, 'DB_FILE', db_path),
              patch.object(bot, '_db', conn), patch.object(bot.xp_actions, 'invite') as award):
            assert await bot._track_invite(member) == (None, None)
            award.assert_not_called()
        with sqlite3.connect(db_path) as conn:
            assert conn.execute('SELECT COUNT(*) FROM invite_members').fetchone() == (0,)
            assert conn.execute('SELECT COUNT(*) FROM xp').fetchone() == (0,)
    asyncio.run(run())


def test_suggestion_channel_uses_media_filter_only_when_configured():
    async def run():
        channel = SimpleNamespace(id=7, name=bot.C.SUGGESTIONS_CHANNEL)
        message = SimpleNamespace(channel=channel, guild=SimpleNamespace(id=1),
                                  author=SimpleNamespace(bot=False), content='https://youtube.com.evil.example/x',
                                  attachments=[], embeds=[], delete=AsyncMock())
        with (patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot, 'get_cfg', return_value={'media_channels': []}) as settings):
            assert not await bot.handle_media_filter(message)
            message.delete.assert_not_awaited()
            settings.return_value = {'media_channels': [7]}
            assert await bot.handle_media_filter(message)
            message.delete.assert_awaited_once()
    asyncio.run(run())


def test_media_filter_checks_attachment_extensions_and_suffixless_mime():
    async def run():
        channel = SimpleNamespace(id=7, name=bot.C.CH_MEDIA)
        message = SimpleNamespace(
            channel=channel, guild=SimpleNamespace(id=1),
            author=SimpleNamespace(bot=False), content="", embeds=[],
            attachments=[SimpleNamespace(filename="payload.zip", content_type="application/zip")],
            delete=AsyncMock(),
        )
        with (patch.object(bot, "staff_level", return_value=1),
              patch.object(bot, "get_cfg", return_value={"media_channels": []})):
            assert await bot.handle_media_filter(message)
            message.delete.assert_awaited_once()
            message.attachments = [SimpleNamespace(filename="clip.MP4", content_type=None)]
            message.delete.reset_mock()
            assert not await bot.handle_media_filter(message)
            message.delete.assert_not_awaited()
            message.attachments = [SimpleNamespace(filename="upload", content_type="image/png")]
            assert not await bot.handle_media_filter(message)
            message.attachments = [SimpleNamespace(filename="upload", content_type="application/pdf")]
            assert await bot.handle_media_filter(message)
    asyncio.run(run())
