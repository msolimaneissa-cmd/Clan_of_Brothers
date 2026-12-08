"""Synthetic DB regression tests for the PR 88 storage batch."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from db import maintenance, mvp_runs, streamer_hubs


@pytest.fixture
def path(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as db:
        db.executescript('''
            CREATE TABLE mvp_period_runs (guild_id INTEGER,period_kind TEXT,period_key TEXT,winner_id INTEGER,
             points INTEGER,announcement_channel_id INTEGER,status TEXT,message_id INTEGER,send_attempted_at REAL,
             lease_until REAL DEFAULT 0,reward_applied INTEGER DEFAULT 0,legacy_reward_unknown INTEGER DEFAULT 0,
             channel_resolution_required INTEGER DEFAULT 0,created_at REAL,updated_at REAL,
             PRIMARY KEY (guild_id,period_kind,period_key));
            CREATE TABLE xp (guild_id INTEGER,user_id INTEGER,xp INTEGER);
            CREATE TABLE xp_week (guild_id INTEGER,user_id INTEGER,week TEXT,xp INTEGER);
            CREATE TABLE xp_month (guild_id INTEGER,user_id INTEGER,month TEXT,xp INTEGER);
            CREATE TABLE streamers (guild_id INTEGER,user_id INTEGER,category_id INTEGER,platforms TEXT,
                                    followers_role_id INTEGER,ch_live INTEGER,ch_yt INTEGER,ch_fans INTEGER);
            CREATE TABLE streamer_channels (guild_id INTEGER,user_id INTEGER,platform TEXT,kind TEXT,
                                            channel_id INTEGER,active INTEGER);
            CREATE TABLE streamer_platform_state (guild_id INTEGER,user_id INTEGER,platform TEXT,is_live INTEGER);
            CREATE TABLE welcome_greets (day_key TEXT);
            CREATE TABLE gift_daily (day_key TEXT);
            CREATE TABLE smart_rooms (category_id INTEGER);
            CREATE TABLE game_rooms (channel_id INTEGER);
        ''')
    return path


def test_mvp_candidates_preserve_fallback_and_order(path):
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO xp VALUES (1,10,700)")
        db.execute("INSERT INTO xp_month VALUES (1,11,'2026-12',50)")
        calls = []
        month = lambda: calls.append(True) or '2026-12'  # noqa: E731
        assert mvp_runs.candidates(db, 1, 'weekly', '2026-W50', month) == [(11, 50)]
        assert calls == [True]
        db.execute("INSERT INTO xp_week VALUES (1,12,'2026-W50',1)")
        assert mvp_runs.candidates(db, 1, 'weekly', '2026-W50', month) == [(12, 1)]
        assert calls == [True]
        assert mvp_runs.candidates(db, 1, 'monthly', 'missing', month) == [(10, 700)]
        assert mvp_runs.candidates(db, 2, 'monthly', 'missing', month) == []


def test_mvp_concurrent_first_writer_wins_and_no_duplicates(path):
    barrier = Barrier(2)
    def create(winner):
        barrier.wait()
        return mvp_runs.create(path, 1, 'weekly', '2026-W50', winner, 10, 99, 100.0)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(create, winner) for winner in (7, 8)]
        rows = [f.result() for f in futures]
    assert rows[0] == rows[1] and rows[0][0] in (7, 8)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT COUNT(*) FROM mvp_period_runs').fetchone() == (1,)
        assert mvp_runs.unfinished(db, 1) == [('weekly', '2026-W50')]
        assert mvp_runs.unfinished(db, 2) == []


def test_mvp_create_failure_rollback_and_no_implicit_db(tmp_path, path):
    missing = str(tmp_path / 'does-not-exist')
    with pytest.raises(sqlite3.OperationalError):
        mvp_runs.create(missing, 1, 'weekly', 'x', 1, 1, 1, 1)
    assert not (tmp_path / 'does-not-exist').exists()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TRIGGER reject_mvp BEFORE INSERT ON mvp_period_runs BEGIN SELECT RAISE(ABORT,'fail'); END")
    with pytest.raises(sqlite3.IntegrityError):
        mvp_runs.create(path, 1, 'weekly', 'x', 1, 1, 1, 1)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT COUNT(*) FROM mvp_period_runs').fetchone() == (0,)


def test_purge_atomic_rollback_and_cutoff(path):
    with sqlite3.connect(path) as db:
        db.executemany('INSERT INTO welcome_greets VALUES (?)', [('2026-01-01',), ('2026-12-01',)])
        db.executemany('INSERT INTO gift_daily VALUES (?)', [('2026-01-01',), ('2026-12-01',)])
        db.execute("CREATE TRIGGER stop_gifts BEFORE DELETE ON gift_daily BEGIN SELECT RAISE(ABORT,'no'); END")
    with pytest.raises(sqlite3.IntegrityError):
        maintenance.purge_expired(path, '2026-06-01')
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM welcome_greets').fetchone() == (2,)
        assert db.execute('SELECT count(*) FROM gift_daily').fetchone() == (2,)
        db.execute('DROP TRIGGER stop_gifts')
    maintenance.purge_expired(path, '2026-06-01')
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT day_key FROM welcome_greets').fetchall() == [('2026-12-01',)]
        assert db.execute('SELECT day_key FROM gift_daily').fetchall() == [('2026-12-01',)]


def test_streamer_snapshots_conflicts_and_guild_isolation(path):
    with sqlite3.connect(path) as db:
        db.executemany('INSERT INTO streamers VALUES (?,?,?,?,?,?,?,?)', [
            (1, 10, 30, '{}', 40, 50, None, None), (2, 11, 31, '{}', 41, 51, None, None)])
        db.execute("INSERT INTO streamer_channels VALUES (1,10,'twitch','live',52,1)")
        assert streamer_hubs.tracked_ids(db, 1) == {50, 52}
        assert streamer_hubs.categories(db, 1, ordered=True) == [(10, 30)]
        assert streamer_hubs.creator_ids(db, 2) == [(11,)]
        assert streamer_hubs.active_count(db, 1) == 1
        assert streamer_hubs.channel_mapping_owned_by_other(db, 52, 1, 11, 'twitch', 'live')
        assert not streamer_hubs.channel_mapping_owned_by_other(db, 52, 1, 10, 'twitch', 'live')
        assert streamer_hubs.legacy_channel_owned_by_other(db, 51, 1, 10)
        assert streamer_hubs.category_owned_by_other(db, 31, 1, 10)
        assert maintenance.table_count(db) == 11


def test_streamer_remove_compares_and_rolls_back(path):
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO streamers VALUES (1,10,30,'{}',40,50,NULL,NULL)")
        db.execute("INSERT INTO streamer_channels VALUES (1,10,'twitch','live',52,1)")
        db.execute("INSERT INTO streamer_platform_state VALUES (1,10,'twitch',1)")
        db.commit()
        snapshot = streamer_hubs.removal_snapshot(db, 1, 10)
        db.execute('UPDATE streamer_platform_state SET is_live=0 WHERE guild_id=1 AND user_id=10')
        db.commit()
        assert not streamer_hubs.remove_if_unchanged(path, 1, 10, snapshot)
        assert db.execute('SELECT COUNT(*) FROM streamer_channels').fetchone() == (1,)
        snapshot = streamer_hubs.removal_snapshot(db, 1, 10)
        db.execute("CREATE TRIGGER stop_removal BEFORE DELETE ON streamers BEGIN SELECT RAISE(ABORT,'fail'); END")
        db.commit()
    with pytest.raises(sqlite3.IntegrityError):
        streamer_hubs.remove_if_unchanged(path, 1, 10, snapshot)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT COUNT(*) FROM streamer_channels').fetchone() == (1,)
        assert db.execute('SELECT COUNT(*) FROM streamer_platform_state').fetchone() == (1,)
        assert db.execute('SELECT COUNT(*) FROM streamers').fetchone() == (1,)
        db.execute('DROP TRIGGER stop_removal')
    assert streamer_hubs.remove_if_unchanged(path, 1, 10, snapshot)
    assert not streamer_hubs.remove_if_unchanged(path, 1, 10, snapshot)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT COUNT(*) FROM streamer_channels').fetchone() == (0,)
        assert db.execute('SELECT COUNT(*) FROM streamer_platform_state').fetchone() == (0,)
        assert db.execute('SELECT COUNT(*) FROM streamers').fetchone() == (0,)


def test_concurrent_streamer_removal_only_one_wins(path):
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO streamers VALUES (1,10,30,'{}',40,50,NULL,NULL)")
        db.commit()
        snapshot = streamer_hubs.removal_snapshot(db, 1, 10)
    barrier = Barrier(2)
    def remove():
        barrier.wait()
        return streamer_hubs.remove_if_unchanged(path, 1, 10, snapshot)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(remove) for _ in range(2)]
        assert sorted(f.result() for f in futures) == [False, True]
