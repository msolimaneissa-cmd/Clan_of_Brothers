"""Member history and invite departure accounting on disposable databases."""
import asyncio
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import bot
from db import member_history, schema, xp_actions


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'member-history.sqlite')
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text(encoding='utf-8'))
        schema.initialize_schema(conn, bot.C.PLATFORM_META)
    return path


def seed_invite(path, fake=0):
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO personal_invites (guild_id,user_id,code,real_joins) VALUES (1,2,'test',?)",
                     (0 if fake else 1,))
        conn.execute("INSERT INTO invite_members (guild_id,member_id,inviter_id,is_left,is_fake) VALUES (1,3,2,0,?)",
                     (fake,))


def test_join_history_and_returning_member(database):
    assert not member_history.record_join(database, 1, 3, 10)
    assert member_history.record_join(database, 1, 3, 20)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT first_joined_at,join_count,last_left_at FROM member_history').fetchone() == (10, 2, 0)
    member_history.record_departure(database, 1, 3, 10, 30)
    assert member_history.record_join(database, 1, 3, 40)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT first_joined_at,join_count,last_left_at FROM member_history').fetchone() == (10, 3, 30)


@pytest.mark.parametrize('fake', [0, 1])
def test_repeated_concurrent_departures_count_invite_only_once(database, fake):
    seed_invite(database, fake)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(member_history.record_departure, database, 1, 3, 10, 20) for _ in range(8)]
        for future in futures:
            future.result()
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT is_left FROM invite_members').fetchone() == (1,)
        assert conn.execute('SELECT left_joins,real_joins FROM personal_invites').fetchone() == (1, 0)
        assert conn.execute('SELECT count(*) FROM member_history').fetchone() == (1,)


def test_concurrent_joins_serialize_without_lost_increment(database):
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(member_history.record_join, database, 1, 3, 10) for _ in range(8)]
        values = [future.result() for future in futures]
    assert values.count(False) == 1
    assert values.count(True) == 7
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT join_count FROM member_history').fetchone() == (8,)


def test_departure_rolls_back_history_and_invite_on_failure(database):
    seed_invite(database)
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TRIGGER fail_count BEFORE UPDATE ON personal_invites "
                     "BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        member_history.record_departure(database, 1, 3, 10, 20)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT count(*) FROM member_history').fetchone() == (0,)
        assert conn.execute('SELECT is_left FROM invite_members').fetchone() == (0,)
        assert conn.execute('SELECT left_joins,real_joins FROM personal_invites').fetchone() == (0, 1)


def test_join_failure_rolls_back_and_missing_database_is_not_created(database, tmp_path):
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TRIGGER fail_join BEFORE INSERT ON member_history "
                     "BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        member_history.record_join(database, 1, 3, 10)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT count(*) FROM member_history').fetchone() == (0,)
    missing = str(tmp_path / 'missing.sqlite')
    with pytest.raises(sqlite3.OperationalError):
        member_history.record_departure(missing, 1, 3, 1, 2)
    assert not Path(missing).exists()


def test_departure_and_invite_rejoin_are_serialized(database):
    seed_invite(database)
    with ThreadPoolExecutor(max_workers=2) as pool:
        leave = pool.submit(member_history.record_departure, database, 1, 3, 10, 20)
        join = pool.submit(xp_actions.invite, database, 1, 3, 2, 'test', 21, False,
                           None, [], '2030-01', '2030-W01', [], [])
        leave.result()
        join.result()
    with sqlite3.connect(database) as conn:
        is_left = conn.execute('SELECT is_left FROM invite_members').fetchone()[0]
        counters = conn.execute('SELECT left_joins,real_joins FROM personal_invites').fetchone()
        assert (is_left, counters) in ((1, (1, 0)), (0, (0, 1)))


def test_member_remove_handler_uses_store_and_continues_on_failure(database):
    async def run():
        member = SimpleNamespace(bot=False, id=3, guild=SimpleNamespace(id=1), joined_at=None, mention='member')
        with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot, '_send_server_log', new=AsyncMock()),
              patch.object(bot, 'smart_owner_left_guild', new=AsyncMock()),
              patch.object(bot, 'game_owner_left_guild', new=AsyncMock())):
            await bot.on_member_remove(member)
            with patch.object(member_history, 'record_departure', side_effect=sqlite3.OperationalError('synthetic')):
                await bot.on_member_remove(member)
            assert bot._send_server_log.await_count == 2
        with sqlite3.connect(database) as conn:
            assert conn.execute('SELECT count(*) FROM member_history').fetchone() == (1,)
    asyncio.run(run())


def test_member_join_handler_records_before_welcome(database):
    async def run():
        guild = SimpleNamespace(id=1, member_count=1)
        member = SimpleNamespace(bot=False, id=3, guild=guild, created_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
                                 avatar=object(), mention='member', name='member', display_name='member')
        with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot, 'handle_join_raid', new=AsyncMock(return_value=False)),
              patch.object(bot, '_track_invite', new=AsyncMock()), patch.object(bot, 'find_text_channel', return_value=None),
              patch.object(bot, '_send_server_log', new=AsyncMock()), patch.object(bot, 'push_presence_alert')):
            await bot.on_member_join(member)
            await bot.on_member_join(member)
            assert 'عائد' in bot._send_server_log.await_args.args[2]
        with sqlite3.connect(database) as conn:
            assert conn.execute('SELECT join_count FROM member_history').fetchone() == (2,)
    asyncio.run(run())


def test_missing_invite_schema_rolls_back_departure(database):
    with sqlite3.connect(database) as conn:
        conn.execute('DROP TABLE invite_members')
    with pytest.raises(sqlite3.OperationalError):
        member_history.record_departure(database, 1, 3, 10, 20)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT count(*) FROM member_history').fetchone() == (0,)
