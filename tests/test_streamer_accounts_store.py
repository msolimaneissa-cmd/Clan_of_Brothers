"""Transactional streamer-account tests against synthetic migrated SQLite only."""
import asyncio
import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import bot
from db import schema, streamer_accounts


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text(encoding='utf-8'))
        schema.initialize_schema(conn, bot.C.PLATFORM_META)
    return path


def states(path):
    with sqlite3.connect(path) as conn:
        return conn.execute('SELECT platforms,is_live,auto_live,live_platform,live_until,last_video_id '
                            'FROM streamers WHERE guild_id=1 AND user_id=2').fetchone()


def test_concurrent_merges_keep_both_and_replay_preserves_cursor(database):
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(streamer_accounts.merge_platforms, database, 1, 2, {key: key + '-handle'})
                   for key in ('youtube', 'twitch')]
        for future in futures:
            future.result()
    assert json.loads(states(database)[0]) == {'youtube': 'youtube-handle', 'twitch': 'twitch-handle'}
    with sqlite3.connect(database) as conn:
        conn.execute("UPDATE streamers SET last_video_id='saved' WHERE guild_id=1 AND user_id=2")
        conn.execute("INSERT INTO streamer_platform_state(guild_id,user_id,platform,last_video_id) "
                     "VALUES (1,2,'youtube','saved')")
    streamer_accounts.merge_platforms(database, 1, 2, {'youtube': 'youtube-handle'})
    assert states(database)[5] == 'saved'
    streamer_accounts.merge_platforms(database, 1, 2, {'youtube': 'new-handle'})
    assert states(database)[5] is None
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT last_video_id FROM streamer_platform_state').fetchone() == (None,)


def test_disconnect_updates_summary_and_does_not_repeat(database):
    streamer_accounts.merge_platforms(database, 1, 2, {'youtube': 'yt', 'twitch': 'tw'})
    with sqlite3.connect(database) as conn:
        conn.executemany('INSERT INTO streamer_platform_state VALUES (1,2,?,?,?,?,?)', [
            ('youtube', 1, 1, 15, 'video'), ('twitch', 1, 0, 20, None)])
    order = ('youtube', 'twitch')
    assert streamer_accounts.disconnect(database, 1, 2, 'youtube', order) == ('ok', 'yt', ['youtube'])
    assert streamer_accounts.disconnect(database, 1, 2, 'youtube', order)[0] == 'not_linked'
    assert json.loads(states(database)[0]) == {'twitch': 'tw'}
    assert states(database)[1:] == (1, 0, 'twitch', 20, 'video')
    assert streamer_accounts.disconnect(database, 1, 2, 'all', order) == ('ok', None, ['twitch'])
    assert states(database)[1:] == (0, 0, None, 0, 'video')
    assert streamer_accounts.disconnect(database, 1, 2, 'all', order)[0] == 'empty'


def test_concurrent_disconnects_and_merge_are_serialized(database):
    streamer_accounts.merge_platforms(database, 1, 2, {'youtube': 'yt', 'twitch': 'tw'})
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(streamer_accounts.disconnect, database, 1, 2, 'youtube', ('youtube', 'twitch'))
                   for _ in range(2)]
        result = [future.result()[0] for future in futures]
    assert sorted(result) == ['not_linked', 'ok']
    with ThreadPoolExecutor(max_workers=2) as pool:
        leave = pool.submit(streamer_accounts.disconnect, database, 1, 2, 'twitch', ('twitch', 'kick'))
        add = pool.submit(streamer_accounts.merge_platforms, database, 1, 2, {'kick': 'new'})
        leave.result()
        add.result()
    assert json.loads(states(database)[0]) == {'kick': 'new'}


def test_failed_updates_rollback_all_mutations(database):
    streamer_accounts.merge_platforms(database, 1, 2, {'youtube': 'yt'})
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO streamer_platform_state VALUES (1,2,'youtube',1,1,5,'old')")
        conn.execute("UPDATE streamers SET last_video_id='old' WHERE guild_id=1 AND user_id=2")
        conn.execute("CREATE TRIGGER fail_state BEFORE UPDATE ON streamer_platform_state "
                     "BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        streamer_accounts.merge_platforms(database, 1, 2, {'youtube': 'changed'})
    with pytest.raises(sqlite3.IntegrityError):
        streamer_accounts.disconnect(database, 1, 2, 'youtube', ('youtube',))
    assert json.loads(states(database)[0]) == {'youtube': 'yt'}
    assert states(database)[5] == 'old'
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT is_live,last_video_id FROM streamer_platform_state').fetchone() == (1, 'old')


def test_missing_schema_and_missing_database_fail_without_creating(database, tmp_path):
    missing = str(tmp_path / 'missing.sqlite')
    with pytest.raises(sqlite3.OperationalError):
        streamer_accounts.merge_platforms(missing, 1, 2, {'youtube': 'a'})
    assert not Path(missing).exists()
    with sqlite3.connect(database) as conn:
        conn.execute('DROP TABLE streamer_platform_state')
    with pytest.raises(sqlite3.OperationalError):
        streamer_accounts.merge_platforms(database, 1, 2, {'youtube': 'a'})
    assert states(database) is None


def test_async_save_and_sync_disconnect_wrapper(database):
    async def run():
        member = SimpleNamespace(id=2)
        guild = SimpleNamespace(id=1, get_member=lambda _: member)
        interaction = SimpleNamespace(guild=guild, guild_id=1, user=member,
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot, '_bare_platform', return_value='handle'),
              patch.object(bot, '_sync_streamer_platform_channels', new=AsyncMock(return_value=[]))):
            await bot._save_streamer_platforms(interaction, 2, {'twitch': 'handle'})
            bot._sync_streamer_platform_channels.assert_awaited_once()
            assert 'تم فصل' in bot._disconnect_streamer_platform(1, 2, 'twitch')
            interaction.followup.send.assert_awaited_once()
        assert json.loads(states(database)[0]) == {}
    asyncio.run(run())


def test_failed_summary_rolls_back_platforms_and_individual_state(database):
    streamer_accounts.merge_platforms(database, 1, 2, {'youtube': 'yt', 'twitch': 'tw'})
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO streamer_platform_state VALUES (1,2,'youtube',1,1,5,'old')")
        conn.execute("CREATE TRIGGER fail_summary BEFORE UPDATE OF is_live ON streamers "
                     "BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        streamer_accounts.disconnect(database, 1, 2, 'youtube', ('youtube', 'twitch'))
    assert json.loads(states(database)[0]) == {'youtube': 'yt', 'twitch': 'tw'}
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT is_live,auto_live,live_until FROM streamer_platform_state').fetchone() == (1, 1, 5)


def test_active_channels_only_current_guild_and_user(database):
    with sqlite3.connect(database) as conn:
        conn.executemany('INSERT INTO streamer_channels VALUES (?,?,?,?,?,?)', [
            (1, 2, 'twitch', 'live', 10, 1), (1, 2, 'youtube', 'videos', 11, 0),
            (1, 3, 'twitch', 'live', 12, 1)])
    assert streamer_accounts.active_channels(database, 1, 2) == [('twitch', 'live', 10)]
    assert streamer_accounts.disconnect(database, 1, 2, 'all', ('twitch',))[0] == 'missing'
