"""Synthetic phase 1–9 data and mocked Discord interactions for opt-in LFG."""
import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import discord
import pytest

import bot
import config as C
import content_game_preferences as prefs
from db import schema


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('phase*.sql')):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text())
        schema.initialize_schema(conn, C.PLATFORM_META)
        conn.execute("INSERT INTO game_rooms(channel_id,guild_id,owner_id,game,mode,limit_n,created_at) "
                     "VALUES (10,1,2,'Valorant','squad',4,1)")
    return path


def test_opt_in_is_per_guild_user_game_and_atomic_claim(database):
    prefs.set_lfg_interest(database, 1, 3, 'valorant', True)
    assert prefs.read_lfg_interest(database, 1, 3, 'valorant')
    assert not prefs.read_lfg_interest(database, 2, 3, 'valorant')
    assert not prefs.read_lfg_interest(database, 1, 4, 'valorant')
    with ThreadPoolExecutor(max_workers=2) as pool:
        values = list(pool.map(lambda _: prefs.claim_lfg_notification(database, 1, 10, 3, 'valorant'), range(2)))
    assert sorted(values) == [False, True]
    assert prefs.list_lfg_interested(database, 1, 'valorant', 10) == []
    prefs.set_lfg_interest(database, 1, 3, 'valorant', False)
    assert not prefs.read_lfg_interest(database, 1, 3, 'valorant')


def test_button_notifies_only_opted_in_visible_member_without_mentions(database):
    class Member:
        def __init__(self, member_id):
            self.id, self.bot, self.send = member_id, False, AsyncMock()

    class Channel:
        def __init__(self, guild):
            self.id, self.guild, self.members, self.mention = 10, guild, [], 'room'
        def permissions_for(self, member):
            return SimpleNamespace(view_channel=member.id != 4, connect=True)

    async def run():
        interested, hidden, other = Member(3), Member(4), Member(5)
        guild = SimpleNamespace(id=1, unavailable=False, get_member=lambda uid: {3: interested, 4: hidden, 5: other}.get(uid))
        vc = Channel(guild)
        guild.get_channel = lambda cid: vc if cid == 10 else None
        room = {'guild_id': 1, 'channel_id': 10, 'owner_id': 2, 'game': 'Valorant',
                'locked': False, 'mode': 'squad', 'limit_n': 4}
        i = SimpleNamespace(guild=guild, channel=vc, user=SimpleNamespace(id=2),
                            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                            followup=SimpleNamespace(send=AsyncMock()))
        prefs.set_lfg_interest(database, 1, 3, 'valorant', True)
        prefs.set_lfg_interest(database, 1, 4, 'valorant', True)
        view = bot.GameRoomPanelView()
        with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'LFG_NOTIFICATIONS_ENABLED', True),
              patch.object(bot.bot, 'is_ready', return_value=True), patch.object(discord, 'VoiceChannel', Channel),
              patch.object(bot, '_gr_row', return_value=room)):
            await view.notify_interested.callback(i)
            await view.notify_interested.callback(i)
        interested.send.assert_awaited_once()
        hidden.send.assert_not_awaited()
        other.send.assert_not_awaited()
        assert interested.send.await_args.kwargs['allowed_mentions'].to_dict()['parse'] == []
        assert i.followup.send.await_args.kwargs['ephemeral'] is True
    asyncio.run(run())


@pytest.mark.parametrize("failure", [TimeoutError, aiohttp.ServerDisconnectedError])
def test_timeout_keeps_receipt_and_does_not_retry(database, failure):
    class Member:
        id = 3
        bot = False
        def __init__(self):
            self.send = AsyncMock(side_effect=failure('synthetic'))

    class Channel:
        id = 10
        mention = 'room'
        def __init__(self, guild):
            self.guild = guild
            self.members = []
        def permissions_for(self, member):
            return SimpleNamespace(view_channel=True, connect=True)

    async def run():
        member = Member()
        guild = SimpleNamespace(id=1, unavailable=False, get_member=lambda uid: member if uid == 3 else None)
        vc = Channel(guild)
        guild.get_channel = lambda _: vc
        room = {'guild_id': 1, 'channel_id': 10, 'owner_id': 2, 'game': 'Valorant',
                'locked': False, 'mode': 'squad', 'limit_n': 4}
        interaction = SimpleNamespace(guild=guild, channel=vc, user=SimpleNamespace(id=2),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        prefs.set_lfg_interest(database, 1, 3, 'valorant', True)
        view = bot.GameRoomPanelView()
        with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'LFG_NOTIFICATIONS_ENABLED', True),
              patch.object(bot.bot, 'is_ready', return_value=True), patch.object(discord, 'VoiceChannel', Channel),
              patch.object(bot, '_gr_row', return_value=room)):
            await view.notify_interested.callback(interaction)
            await view.notify_interested.callback(interaction)
        member.send.assert_awaited_once()
        with sqlite3.connect(database) as conn:
            assert conn.execute('SELECT COUNT(*) FROM lfg_notification_receipts').fetchone() == (1,)
    asyncio.run(run())


def test_cleanup_claim_blocks_lfg_claim(database):
    prefs.set_lfg_interest(database, 1, 3, 'valorant', True)
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO game_room_cleanup_attempts VALUES (1,'valorant',10,2,?,?,'dispatching',1)",
                     ('a' * 32, 'b' * 32))
    assert not prefs.claim_lfg_notification(database, 1, 10, 3, 'valorant')


def test_lfg_disabled_prevents_notify():
    async def run():
        view = bot.GameRoomPanelView()
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        with patch.object(C, 'LFG_NOTIFICATIONS_ENABLED', False):
            await view.notify_interested.callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args.kwargs['ephemeral'] is True
    asyncio.run(run())
