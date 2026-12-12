"""Offline MVP transition tests using migrated synthetic SQLite databases."""
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import bot
from db import mvp_transitions as state
from db import schema


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text(encoding='utf-8'))
        schema.initialize_schema(conn, bot.C.PLATFORM_META)
        conn.execute("INSERT INTO mvp_period_runs "
                     "(guild_id,period_kind,period_key,winner_id,points,announcement_channel_id,created_at,updated_at) "
                     "VALUES(1,'weekly','2026-W01',2,100,3,1,1)")
    return path


def test_parallel_claim_and_stale_finalization(database):
    def claim(now):
        return state.claim_send(database, 1, 'weekly', '2026-W01', now, now + 30)
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(claim, range(10, 18))) == 1
    with sqlite3.connect(database) as conn:
        attempted, lease = conn.execute('SELECT send_attempted_at,lease_until FROM mvp_period_runs').fetchone()
    assert not state.finalize_send(database, 1, 'weekly', '2026-W01', 7, attempted + 1, 50)
    assert not state.reconcile_sent(database, 1, 'weekly', '2026-W01', 7, attempted, lease + 1, 50)
    assert state.reconcile_sent(database, 1, 'weekly', '2026-W01', 7, attempted, lease, 50)
    assert not state.finalize_send(database, 1, 'weekly', '2026-W01', 8, attempted, 51)
    assert not state.mark_done(database, 1, 'weekly', '2026-W01', 52)
    with sqlite3.connect(database) as conn:
        conn.execute('UPDATE mvp_period_runs SET reward_applied=1')
    assert state.mark_done(database, 1, 'weekly', '2026-W01', 53)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT status,message_id FROM mvp_period_runs').fetchone() == ('done', 7)


def test_bind_legacy_recovery_and_guild_scope(database):
    with sqlite3.connect(database) as conn:
        conn.execute('UPDATE mvp_period_runs SET announcement_channel_id=0,channel_resolution_required=1')
    assert not state.bind_channel(database, 99, 'weekly', '2026-W01', 4, 10)
    assert state.bind_channel(database, 1, 'weekly', '2026-W01', 4, 10)
    assert not state.bind_channel(database, 1, 'weekly', '2026-W01', 5, 10)
    with sqlite3.connect(database) as conn:
        conn.execute('UPDATE mvp_period_runs SET channel_resolution_required=1')
    assert not state.clear_channel_resolution(database, 1, 'weekly', '2026-W01', 5, 11)
    assert state.clear_channel_resolution(database, 1, 'weekly', '2026-W01', 4, 11)
    assert state.recover_legacy(database, 1, 'weekly', '2026-W01', 6, 12)
    assert not state.claim_send(database, 1, 'weekly', '2026-W01', 13, 20)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT status,legacy_reward_unknown,reward_applied FROM mvp_period_runs').fetchone() == ('done', 1, 0)


def test_write_failure_rolls_back_and_missing_database_not_created(database, tmp_path):
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TRIGGER fail_claim BEFORE UPDATE ON mvp_period_runs "
                     "BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        state.claim_send(database, 1, 'weekly', '2026-W01', 10, 20)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT status,send_attempted_at FROM mvp_period_runs').fetchone() == ('pending', None)
    missing = str(tmp_path / 'missing.sqlite')
    with pytest.raises(sqlite3.OperationalError):
        state.claim_send(missing, 1, 'weekly', '2026-W01', 10, 20)
    assert not Path(missing).exists()
