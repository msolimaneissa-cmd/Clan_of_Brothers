"""Synthetic SQLite and Discord doubles for the extracted profile subsystem."""
import asyncio
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.profile_leaderboard import ProfileLeaderboard, make_leaderboard_view


@pytest.fixture
def cog(tmp_path):
    conn = sqlite3.connect(tmp_path / 'synthetic.sqlite')
    conn.executescript('''
        CREATE TABLE xp(guild_id INTEGER,user_id INTEGER,xp INTEGER);
        CREATE TABLE xp_month(guild_id INTEGER,user_id INTEGER,month TEXT,xp INTEGER);
        CREATE TABLE xp_week(guild_id INTEGER,user_id INTEGER,week TEXT,xp INTEGER);
        CREATE TABLE warnings(guild_id INTEGER,user_id INTEGER);
        CREATE TABLE daily_streak(guild_id INTEGER,user_id INTEGER,last_claim TEXT,streak INTEGER);
        CREATE TABLE invite_stats(guild_id INTEGER,user_id INTEGER,uses INTEGER);
        INSERT INTO xp VALUES(1,2,200),(1,3,500);
    ''')
    service = ProfileLeaderboard(db=lambda: conn, level_of=lambda x: x // 100,
                                 next_level_xp=lambda lvl: (lvl + 1) * 100,
                                 staff_level=lambda _: 0, make_rank_card=AsyncMock(side_effect=OSError('synthetic')),
                                 get_top_wingman=lambda *_: None,
                                 profile_extras=lambda *_: {'title': '', 'service_bars': 0, 'streak_shield': 0,
                                                            'honor': 0, 'gg_points': 0})
    yield service
    conn.close()


def test_profile_command_fallback_preserves_private_result(cog):
    async def run():
        member = MagicMock(spec=discord.Member)
        member.id, member.bot, member.display_name = 2, False, 'Tester'
        member.display_avatar.url = 'https://example.invalid/avatar'
        i = SimpleNamespace(guild=object(), guild_id=1, user=member,
                            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        await cog.profile(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True)
        sent = i.followup.send.await_args.kwargs
        assert sent['ephemeral'] and sent['embed'].title.startswith('📈')
        assert not sent['allowed_mentions'].everyone
    asyncio.run(run())


def test_leaderboard_periods_and_private_interactions(cog, monkeypatch):
    monkeypatch.setattr('config.now_cairo', lambda: datetime(2030, 1, 3, tzinfo=UTC))
    cog._db().executemany('INSERT INTO xp_month VALUES(?,?,?,?)', [(1, 2, '2030-01', 70), (1, 3, '2030-01', 100)])
    cog._db().executemany('INSERT INTO xp_week VALUES(?,?,?,?)', [(1, 2, '2030-W01', 40), (1, 3, '2030-W01', 60)])
    for period, value in [('all', '200'), ('month', '70'), ('week', '40')]:
        embed = cog.build_leaderboard(1, period, 2)
        assert value in embed.description and '#2' in embed.description
        assert '<@' not in embed.description

    class SafeView(discord.ui.View):
        pass

    view_type = make_leaderboard_view(SafeView, cog.build_leaderboard)
    async def run():
        i = SimpleNamespace(guild=object(), guild_id=1, user=SimpleNamespace(id=2),
                            response=SimpleNamespace(send_message=AsyncMock()))
        await cog.leaderboard(i, None, view_type)
        assert i.response.send_message.await_args.kwargs['ephemeral']
        view = i.response.send_message.await_args.kwargs['view']
        intruder = SimpleNamespace(user=SimpleNamespace(id=3), response=SimpleNamespace(send_message=AsyncMock()))
        await next(x for x in view.children if not x.disabled).callback(intruder)
        intruder.response.send_message.assert_awaited_once()
        assert intruder.response.send_message.await_args.kwargs['ephemeral']
    asyncio.run(run())


def test_cog_registration_and_ui_base(cog):
    from discord.ext import commands

    class SafeView(discord.ui.View):
        async def interaction_check(self, interaction):
            return False

    async def run():
        bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        try:
            await bot.add_cog(cog)
            assert bot.get_cog('ProfileLeaderboard') is cog
            view_type = make_leaderboard_view(SafeView, cog.build_leaderboard)
            view = view_type(1, 2)
            assert isinstance(view, SafeView)
            assert not await view.interaction_check(SimpleNamespace())
        finally:
            await bot.close()
    asyncio.run(run())
