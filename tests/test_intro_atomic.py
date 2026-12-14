"""Synthetic SQLite and mocked Discord interaction for the two intro routes."""
import importlib  # Deferred until the synthetic DB path is set.
import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot

features = bot.F
xp_actions = importlib.import_module('db.xp_actions')


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / 'intro.sqlite')
    with sqlite3.connect(path) as c:
        c.executescript((Path(__file__).resolve().parents[1] / 'migrations/phase7_xp_receipts_and_epoch.sql').read_text())
        c.executescript('''
          CREATE TABLE xp(guild_id INTEGER,user_id INTEGER,xp INTEGER,PRIMARY KEY(guild_id,user_id));
          CREATE TABLE xp_month(guild_id INTEGER,user_id INTEGER,month TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,month));
          CREATE TABLE xp_week(guild_id INTEGER,user_id INTEGER,week TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,week));
          CREATE TABLE intro_done(guild_id INTEGER,user_id INTEGER,created_at REAL NOT NULL,PRIMARY KEY(guild_id,user_id));
          INSERT INTO xp VALUES(1,2,10);
        ''')
    return path


def test_parallel_claim_and_rollback(db_path):
    def claim():
        return xp_actions.intro(db_path, 1, 2, 1.0, 20, '2030-01', '2030-W01', 10)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim), pool.submit(claim)]
        assert sorted(f.result()[0] for f in futures) == [False, True]
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT xp FROM xp').fetchone() == (30,)
        c.execute('DELETE FROM intro_done')
        c.execute("CREATE TRIGGER fail_intro BEFORE UPDATE ON xp BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        claim()
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT count(*) FROM intro_done').fetchone() == (0,)
        assert c.execute('SELECT xp FROM xp').fetchone() == (30,)


def test_message_intro_callback_credits_once(db_path):
    async def run():
        message = SimpleNamespace(id=10, channel=SimpleNamespace(name=bot.C.CH_INTRO), content='hello everyone here',
                                  guild=SimpleNamespace(id=1), reply=AsyncMock())
        member = SimpleNamespace(id=2)
        with (patch.object(bot.C, 'DB_FILE', db_path), patch.object(bot, 'level_of', return_value=0)):
            await asyncio.gather(bot.handle_intro_xp(message, member), bot.handle_intro_xp(message, member))
        message.reply.assert_awaited_once()
        with sqlite3.connect(db_path) as c:
            assert c.execute('SELECT xp FROM xp').fetchone() == (10 + bot.C.INTRO_XP_BONUS,)
    asyncio.run(run())


def test_intro_modal_callback(db_path):
    async def run():
        member = MagicMock(spec=discord.Member)
        member.id = 2
        member.display_avatar.url = 'https://example.invalid/avatar'
        channel = MagicMock(spec=discord.TextChannel)
        sent = SimpleNamespace(add_reaction=AsyncMock())
        channel.send = AsyncMock(return_value=sent)
        interaction = SimpleNamespace(id=10, guild=SimpleNamespace(id=1), user=member, channel=channel,
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        modal = features.IntroModal()
        with (patch.object(bot.C, 'DB_FILE', db_path), patch.object(features, 'mark_quest_done'),
              patch.object(features, 'schedule_sticky_refresh'),
              patch.dict(features.services, {'level_of': lambda _: 0})):
            await modal.on_submit(interaction)
        interaction.response.defer.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        with sqlite3.connect(db_path) as c:
            assert c.execute('SELECT xp FROM xp').fetchone() == (10 + bot.C.INTRO_XP_BONUS,)
    asyncio.run(run())


def setup_invites(db_path):
    with sqlite3.connect(db_path) as c:
        c.executescript('''
          CREATE TABLE invite_cache(guild_id INTEGER,code TEXT,uses INTEGER,inviter_id INTEGER,PRIMARY KEY(guild_id,code));
          CREATE TABLE invite_members(guild_id INTEGER,member_id INTEGER,inviter_id INTEGER,code TEXT,joined_at REAL,is_left INTEGER,is_fake INTEGER,PRIMARY KEY(guild_id,member_id));
          CREATE TABLE invite_stats(guild_id INTEGER,user_id INTEGER,uses INTEGER,PRIMARY KEY(guild_id,user_id));
          CREATE TABLE personal_invites(guild_id INTEGER,user_id INTEGER,code TEXT,total_joins INTEGER,real_joins INTEGER,left_joins INTEGER,fake_joins INTEGER,milestone_awarded INTEGER,updated_at REAL,PRIMARY KEY(guild_id,user_id));
          INSERT INTO invite_cache VALUES(1,'code',4,2);
          INSERT INTO personal_invites VALUES(1,2,'code',4,4,0,0,0,0);
        ''')


def test_invite_transaction_rolls_back_cache_and_milestone(db_path):
    setup_invites(db_path)
    args = (db_path, 1, 3, 2, 'code', 1.0, False, 50, [(5, 300, 'title')],
            '2030-01', '2030-W01', [('code', 4, 2)], [('code', 5, 2)])
    with sqlite3.connect(db_path) as c:
        c.execute("CREATE TRIGGER fail_xp BEFORE UPDATE ON xp BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        xp_actions.invite(*args)
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT uses FROM invite_cache').fetchone() == (4,)
        assert c.execute('SELECT real_joins,milestone_awarded FROM personal_invites').fetchone() == (4, 0)
        assert c.execute('SELECT count(*) FROM invite_members').fetchone() == (0,)
        c.execute('DROP TRIGGER fail_xp')
    rewards, levels = xp_actions.invite(*args)
    assert rewards == [(5, 300, 'title')] and levels == (10, 360)
    with pytest.raises(RuntimeError):
        xp_actions.invite(*args)


def test_track_invite_flow(db_path):
    from datetime import timedelta
    from cogs import community as community_module

    # عزل دفاعي: سجل الإسنادات الأخيرة عام للعملية؛ لو تسربت منه مدخلات خلال
    # نافذة 5 ثوانٍ فُعّلت حماية الانضمام المتزامن وفشل الاختبار عشوائيًا.
    community_module._RECENT_INVITE_ATTRIBUTIONS.clear()
    setup_invites(db_path)
    async def run():
        inviter = SimpleNamespace(id=2, bot=False, send=AsyncMock())
        invite = SimpleNamespace(code='code', uses=5, inviter=inviter, created_at=None)
        guild = SimpleNamespace(id=1, invites=AsyncMock(return_value=[invite]),
                                get_member=lambda uid: inviter if uid == 2 else None)
        member = SimpleNamespace(id=3, guild=guild, created_at=discord.utils.utcnow() - timedelta(days=10))
        with (sqlite3.connect(db_path) as c, patch.object(bot.C, 'DB_FILE', db_path),
              patch.object(bot, '_invite_tier_for_member', return_value='member'),
              patch.object(bot, 'level_of', return_value=0), patch.object(bot, '_db', c)):
            await bot._track_invite(member)
        with sqlite3.connect(db_path) as c:
            assert c.execute('SELECT uses FROM invite_cache').fetchone() == (5,)
            assert c.execute('SELECT real_joins,milestone_awarded FROM personal_invites').fetchone() == (5, 5)
            assert c.execute('SELECT xp FROM xp').fetchone() == (10 + bot.C.INVITE_TIERS['member']['xp'] + 300,)
        inviter.send.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize('operation', ['intro', 'invite'])
def test_intro_or_invite_serializes_with_gift(db_path, operation):
    from db import gifts

    with sqlite3.connect(db_path) as c:
        c.executescript((Path(__file__).resolve().parents[1] / 'migrations/phase6_gift_transfers.sql').read_text())
        c.executescript((Path(__file__).resolve().parents[1] / 'migrations/phase7_xp_receipts_and_epoch.sql').read_text())
        c.execute('CREATE TABLE gift_daily(guild_id INTEGER,user_id INTEGER,day_key TEXT,amount INTEGER,PRIMARY KEY(guild_id,user_id,day_key))')
        c.execute('UPDATE xp SET xp=100')
    if operation == 'invite':
        setup_invites(db_path)
    def award():
        if operation == 'intro':
            return xp_actions.intro(db_path, 1, 2, 1.0, 50, '2030-01', '2030-W01', 10)
        return xp_actions.invite(db_path, 1, 3, 2, 'code', 1.0, False, 50, [],
                                 '2030-01', '2030-W01', [('code', 4, 2)], [('code', 5, 2)])
    with ThreadPoolExecutor(max_workers=2) as pool:
        credit = pool.submit(award)
        gift = pool.submit(gifts.transfer, db_path, 1, 20, 2, 4, 80, 76, 200,
                           '2030-01-03', '2030-01', '2030-W01')
        credit.result()
        assert gift.result()[0] == 'sent'
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT xp FROM xp WHERE user_id=2').fetchone() == (70,)
        assert c.execute('SELECT xp FROM xp WHERE user_id=4').fetchone() == (76,)
