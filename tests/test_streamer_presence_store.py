"""Synthetic DB transactions for presence announcements; never live Discord."""
import asyncio
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest

import bot
from db import schema, streamer_accounts, streamer_presence


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text(encoding='utf-8'))
        schema.initialize_schema(conn, bot.C.PLATFORM_META)
        conn.execute("INSERT INTO streamers(guild_id,user_id,platforms,followers_role_id) "
                     "VALUES (1,2,'{\"twitch\":\"handle\"}',5)")
        conn.execute("INSERT INTO streamer_channels VALUES (1,2,'twitch','live',10,1)")
    return path


def read_state(path):
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT is_live,auto_live,live_until FROM streamer_platform_state "
                            "WHERE guild_id=1 AND user_id=2 AND platform='twitch'").fetchone()


def test_record_sent_is_idempotent_and_updates_aggregate(database):
    snap = streamer_presence.snapshot(database, 1, 2, 'twitch')
    assert snap is not None
    assert streamer_presence.record_sent(database, 1, 2, 'twitch', snap, 123, ('twitch',))
    assert not streamer_presence.record_sent(database, 1, 2, 'twitch', snap, 123, ('twitch',))
    assert read_state(database) == (1, 1, 123)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT is_live,auto_live,live_platform,live_until FROM streamers').fetchone() == (
            1, 1, 'twitch', 123)


def test_parallel_record_has_one_winner(database):
    snap = streamer_presence.snapshot(database, 1, 2, 'twitch')
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(streamer_presence.record_sent, database, 1, 2, 'twitch', snap, 123, ('twitch',))
                   for _ in range(2)]
        assert sorted(f.result() for f in futures) == [False, True]
    assert read_state(database) == (1, 1, 123)


def test_disconnect_between_snapshot_and_record_is_not_overwritten(database):
    snap = streamer_presence.snapshot(database, 1, 2, 'twitch')
    assert streamer_accounts.disconnect(database, 1, 2, 'twitch', ('twitch',))[0] == 'ok'
    assert not streamer_presence.record_sent(database, 1, 2, 'twitch', snap, 123, ('twitch',))
    assert read_state(database) is None


def test_concurrent_disconnect_serializes_and_never_reactivates(database):
    snap = streamer_presence.snapshot(database, 1, 2, 'twitch')
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(streamer_presence.record_sent, database, 1, 2, 'twitch', snap, 123, ('twitch',))
        two = pool.submit(streamer_accounts.disconnect, database, 1, 2, 'twitch', ('twitch',))
        one.result()
        assert two.result()[0] == 'ok'
    assert read_state(database) in (None, (0, 0, 0))
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT is_live,auto_live,live_platform FROM streamers').fetchone() == (0, 0, None)


def test_rollback_on_failed_aggregate_and_missing_schema(database, tmp_path):
    snap = streamer_presence.snapshot(database, 1, 2, 'twitch')
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TRIGGER deny_summary BEFORE UPDATE OF is_live ON streamers "
                     "BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        streamer_presence.record_sent(database, 1, 2, 'twitch', snap, 123, ('twitch',))
    assert read_state(database) is None
    with sqlite3.connect(database) as conn:
        conn.execute('DROP TABLE streamer_channels')
    with pytest.raises(sqlite3.OperationalError):
        streamer_presence.snapshot(database, 1, 2, 'twitch')
    missing = str(tmp_path / 'missing.sqlite')
    with pytest.raises(sqlite3.OperationalError):
        streamer_presence.snapshot(missing, 1, 2, 'twitch')
    assert not Path(missing).exists()


def test_presence_handler_skips_stale_write_after_discord_send(database):
    async def run():
        guild = SimpleNamespace(id=1)
        activity = SimpleNamespace(type=discord.ActivityType.streaming, url='https://twitch.tv/example', name='Live')
        member = SimpleNamespace(id=2, guild=guild, bot=False, activities=[activity])
        async def send(*args):
            streamer_accounts.disconnect(database, 1, 2, 'twitch', ('twitch',))
            return True
        bot._last_presence_announce.clear()
        with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot, 'game_presence_track', new=AsyncMock()),
              patch.object(bot, '_is_registered_streamer', return_value=True),
              patch.object(bot, '_streamer_channel_id', return_value=10),
              patch.object(bot, '_streamer_platform_state', return_value=(0, 0, 0, None)),
              patch.object(bot, '_post_live', new=AsyncMock(side_effect=send)) as post):
            await bot.on_presence_update(member, member)
            post.assert_awaited_once()
        assert read_state(database) is None
        bot._last_presence_announce.clear()
    asyncio.run(run())


def test_unlinked_or_corrupt_account_never_prepares_presence(database):
    for value in ('{}', 'invalid', '[]'):
        with sqlite3.connect(database) as conn:
            conn.execute('UPDATE streamers SET platforms=?', (value,))
        assert streamer_presence.snapshot(database, 1, 2, 'twitch') is None
