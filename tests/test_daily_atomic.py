"""Synthetic databases and mocked interactions; no live Discord."""
import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import re
import pytest

import bot
from db import daily, gifts

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / 'synthetic.sqlite'
    with sqlite3.connect(path) as conn:
        for script in sorted((ROOT / 'migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if script.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(script.read_text(encoding='utf-8'))
        conn.executescript('''
            CREATE TABLE xp (guild_id INTEGER,user_id INTEGER,xp INTEGER,PRIMARY KEY(guild_id,user_id));
            CREATE TABLE xp_month (guild_id INTEGER,user_id INTEGER,month TEXT,xp INTEGER,
                                   PRIMARY KEY(guild_id,user_id,month));
            CREATE TABLE xp_week (guild_id INTEGER,user_id INTEGER,week TEXT,xp INTEGER,
                                  PRIMARY KEY(guild_id,user_id,week));
            CREATE TABLE daily_streak (guild_id INTEGER,user_id INTEGER,last_claim TEXT,streak INTEGER,total INTEGER,
                                       PRIMARY KEY(guild_id,user_id));
            CREATE TABLE user_cosmetics (guild_id INTEGER,user_id INTEGER,streak_shield INTEGER,
                                         PRIMARY KEY(guild_id,user_id));
            CREATE TABLE gift_daily (guild_id INTEGER,user_id INTEGER,day_key TEXT,amount INTEGER,
                                     PRIMARY KEY(guild_id,user_id,day_key));
            INSERT INTO xp VALUES (1,2,100);
        ''')
    return str(path)


def claim(path):
    return daily.claim(path, 1, 2, date(2030, 1, 3), 50, 10, 100, 10)


def test_parallel_daily_claim_grants_once_and_shield_once(db_path):
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO daily_streak VALUES (1,2,'2030-01-01',3,120)")
        conn.execute('INSERT INTO user_cosmetics VALUES (1,2,1)')
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: claim(db_path), range(2)))
    assert sorted(row[0] for row in results) == ['already', 'claimed']
    assert next(row for row in results if row[0] == 'claimed')[1:4] == (4, 80, True)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute('SELECT xp FROM xp WHERE user_id=2').fetchone() == (180,)
        assert conn.execute('SELECT streak,total FROM daily_streak').fetchone() == (4, 200)
        assert conn.execute('SELECT streak_shield FROM user_cosmetics').fetchone() == (0,)
        assert conn.execute('SELECT xp FROM xp_month').fetchone() == (80,)
        assert conn.execute('SELECT xp FROM xp_week').fetchone() == (80,)


def test_daily_and_gift_concurrently_preserve_both(db_path):
    def gift():
        return gifts.transfer(db_path, 1, 10, 2, 3, 80, 76, 200, '2030-01-03', '2030-01', '2030-W01')
    with ThreadPoolExecutor(max_workers=2) as executor:
        a, b = executor.submit(claim, db_path), executor.submit(gift)
        assert a.result()[0] == 'claimed' and b.result()[0] == 'sent'
    with sqlite3.connect(db_path) as conn:
        assert conn.execute('SELECT user_id,xp FROM xp ORDER BY user_id').fetchall() == [(2, 70), (3, 76)]


def test_daily_failure_rolls_back_shield_streak_and_xp(db_path):
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO daily_streak VALUES (1,2,'2030-01-01',3,120)")
        conn.execute('INSERT INTO user_cosmetics VALUES (1,2,1)')
        conn.execute("CREATE TRIGGER fail_streak BEFORE UPDATE ON daily_streak "
                     "BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        claim(db_path)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute('SELECT xp FROM xp').fetchone() == (100,)
        assert conn.execute('SELECT streak_shield FROM user_cosmetics').fetchone() == (1,)
        assert conn.execute('SELECT streak,total FROM daily_streak').fetchone() == (3, 120)
        assert conn.execute('SELECT COUNT(*) FROM xp_month').fetchone() == (0,)


def test_daily_command_defers_before_atomic_claim_and_role_update(db_path):
    async def run():
        member = MagicMock(spec=discord.Member)
        member.id = 2
        member.display_avatar.url = 'https://example.invalid/avatar'
        interaction = SimpleNamespace(id=10, user=member, guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot.C, 'DB_FILE', db_path), patch.object(bot, 'grant_level_roles', new=AsyncMock()) as roles):
            await bot.daily_cmd.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        roles.assert_awaited_once()
        assert interaction.followup.send.await_args.kwargs['ephemeral']
    asyncio.run(run())


def test_passive_message_xp_uses_worker_transaction_with_gift(db_path):
    async def run():
        guild = SimpleNamespace(id=1)
        member = SimpleNamespace(id=2)
        message = SimpleNamespace(guild=guild)
        with (patch.object(bot.C, 'DB_FILE', db_path), patch.dict(bot.XP_COOLDOWN, {}, clear=True),
              patch.object(bot, '_random_xp_amount', return_value=20), patch.object(bot, 'level_of', return_value=0)):
            await asyncio.gather(
                bot.give_chat_xp(message, member),
                asyncio.to_thread(gifts.transfer, db_path, 1, 10, 2, 3, 80, 76, 200,
                                  '2030-01-03', '2030-01', '2030-W01'))
        with sqlite3.connect(db_path) as conn:
            assert conn.execute('SELECT xp FROM xp WHERE user_id=2').fetchone() == (40,)
    asyncio.run(run())


def test_voice_xp_task_uses_worker_for_each_eligible_member(db_path):
    async def run():
        voice = SimpleNamespace(deaf=False, self_deaf=False, afk=False)
        members = [SimpleNamespace(id=2, bot=False, voice=voice), SimpleNamespace(id=3, bot=False, voice=voice)]
        channel = SimpleNamespace(name='synthetic', members=members)
        guild = SimpleNamespace(id=1, voice_channels=[channel], afk_channel=None)
        with (patch.object(bot.C, 'DB_FILE', db_path), patch.dict(bot.VOICE_XP, {}, clear=True),
              patch.object(bot, 'bot', SimpleNamespace(guilds=[guild])),
              patch.object(bot.F, 'record_voice_pairs'), patch.object(bot, '_random_xp_amount', return_value=10),
              patch.object(bot, 'level_of', return_value=0)):
            await bot.voice_xp_task.coro()
        with sqlite3.connect(db_path) as conn:
            assert conn.execute('SELECT user_id,xp FROM xp ORDER BY user_id').fetchall() == [(2, 110), (3, 10)]
    asyncio.run(run())
