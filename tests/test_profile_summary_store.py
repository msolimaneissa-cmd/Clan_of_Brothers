"""Quick level snapshots against disposable migrated databases."""
import re
import sqlite3
from pathlib import Path

import pytest

import bot
from db import profile_summary, schema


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


def test_scoped_rank_streak_and_default(database):
    with sqlite3.connect(database) as conn:
        conn.executemany('INSERT INTO xp(guild_id,user_id,xp) VALUES(?,?,?)',
                         [(1, 2, 100), (1, 3, 101), (1, 4, 100), (2, 3, 1000)])
        conn.execute('INSERT INTO daily_streak(guild_id,user_id,streak) VALUES(1,2,4)')
    assert profile_summary.quick_level(database, 1, 2) == (100, 2, 4)
    assert profile_summary.quick_level(database, 2, 4) == (0, 2, 0)


def test_missing_schema_and_database_fails_closed(database, tmp_path):
    with sqlite3.connect(database) as conn:
        conn.execute('DROP TABLE daily_streak')
    with pytest.raises(sqlite3.OperationalError):
        profile_summary.quick_level(database, 1, 2)
    missing = str(tmp_path / 'missing.sqlite')
    with pytest.raises(sqlite3.OperationalError):
        profile_summary.quick_level(missing, 1, 2)
    assert not Path(missing).exists()


def test_snapshot_consistent_under_atomic_concurrent_writes(database):
    import threading

    with sqlite3.connect(database) as conn:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('INSERT INTO xp VALUES(1,2,10)')
        conn.execute('INSERT INTO daily_streak(guild_id,user_id,streak) VALUES(1,2,10)')
    start = threading.Event()

    def writer():
        with sqlite3.connect(database) as conn:
            start.wait()
            for value in range(11, 61):
                conn.execute('UPDATE xp SET xp=? WHERE guild_id=1 AND user_id=2', (value,))
                conn.execute('UPDATE daily_streak SET streak=? WHERE guild_id=1 AND user_id=2', (value,))
                conn.commit()

    thread = threading.Thread(target=writer)
    thread.start()
    start.set()
    try:
        for _ in range(50):
            balance, rank, streak = profile_summary.quick_level(database, 1, 2)
            assert balance == streak
            assert rank == 1
    finally:
        thread.join()
