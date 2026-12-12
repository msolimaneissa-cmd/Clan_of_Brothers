"""Reconciliation uses isolated SQLite and never invokes Discord."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from db import admin_reconciliation as r


@pytest.fixture
def path(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as db:
        db.executescript('''CREATE TABLE mvp_period_runs (
            guild_id INTEGER, period_kind TEXT, period_key TEXT, status TEXT, announcement_channel_id INTEGER,
            message_id INTEGER, send_attempted_at REAL, lease_until REAL, reward_applied INTEGER,
            legacy_reward_unknown INTEGER, created_at REAL, updated_at REAL, PRIMARY KEY (guild_id,period_kind,period_key));
            INSERT INTO mvp_period_runs VALUES (1,'weekly','2026-W01','sending',5,NULL,10,20,0,0,1,10);''')
        for name in ('phase3_content_outbox.sql', 'phase12_shop_control.sql', 'phase13_admin_reconciliation.sql'):
            db.executescript((Path('migrations') / name).read_text())
        db.execute("INSERT INTO content_outbox VALUES (1,'steam-free','12',5,'unknown',?,NULL,10)", ('a' * 32,))
        db.execute('INSERT INTO shop_service_attempts VALUES (1,7,?,10)', ('b' * 32,))
    return path


def decide(path, kind, key, action, snapshot=None, message_id=None):
    snapshot = snapshot if snapshot is not None else r.read(path, 1, kind, key)
    return r.settle(path, 1, 123, kind, key, snapshot, action, 'reviewed independently', 'CASE-42',
                    message_id=message_id, now=30)


def test_mvp_confirm_is_terminal_without_automatic_reward_and_duplicate(path):
    key = ('weekly', '2026-W01')
    snapshot = r.read(path, 1, 'mvp', key)
    with pytest.raises(r.Conflict):
        r.settle(path, 1, 123, 'mvp', key, snapshot, 'confirm', 'reason', 'evidence', message_id=50, now=19)
    decide(path, 'mvp', key, 'confirm', snapshot, 50)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT status,message_id,reward_applied,legacy_reward_unknown FROM mvp_period_runs').fetchone() == ('done', 50, 0, 1)
        assert db.execute('SELECT actor_id,action,reason,evidence FROM admin_reconciliation_audit').fetchone() == (123, 'confirm', 'reviewed independently', 'CASE-42')
    with pytest.raises(r.Conflict):
        decide(path, 'mvp', key, 'confirm', snapshot, 50)


def test_outbox_failure_tombstone_no_auto_release_and_atomic_audit(path):
    key = ('steam-free', '12')
    snapshot = r.read(path, 1, 'outbox', key)
    decide(path, 'outbox', key, 'fail', snapshot)
    assert r.read(path, 1, 'outbox', key)[0] == 'unknown'
    import content_outbox
    with pytest.raises(content_outbox.OutboxConflict):
        content_outbox.mark_sent(path, 1, *key, 'a' * 32, 5, 99)
    with pytest.raises(content_outbox.OutboxConflict):
        content_outbox.reserve(path, 1, *key, 5)
    after = r.read(path, 1, 'outbox', key)
    with pytest.raises(r.Conflict):
        decide(path, 'outbox', key, 'fail', after)
    assert r.read(path, 1, 'outbox', key) == after
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM admin_reconciliation_audit').fetchone() == (1,)


def test_outbox_confirm_rejects_message_identity_collision(path):
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO content_outbox VALUES (1,'other','id',5,'sent',?,90,10)", ('c' * 32,))
    key = ('steam-free', '12')
    snapshot = r.read(path, 1, 'outbox', key)
    with pytest.raises(r.Conflict):
        decide(path, 'outbox', key, 'confirm', snapshot, 90)
    assert r.read(path, 1, 'outbox', key) == snapshot
    decide(path, 'outbox', key, 'confirm', snapshot, 91)
    assert r.read(path, 1, 'outbox', key)[:3] == ('sent', 5, 91)


def test_shop_release_atomic_missing_audit_and_concurrent_replay(path):
    key = (7, 'b' * 32)
    snapshot = r.read(path, 1, 'shop', key)
    with sqlite3.connect(path) as db:
        db.execute('DROP TABLE admin_reconciliation_audit')
    with pytest.raises(sqlite3.OperationalError):
        decide(path, 'shop', key, 'release', snapshot)
    assert r.read(path, 1, 'shop', key) == snapshot
    with sqlite3.connect(path) as db:
        db.executescript(Path('migrations/phase13_admin_reconciliation.sql').read_text())
    barrier = Barrier(2)
    def run():
        barrier.wait()
        try:
            decide(path, 'shop', key, 'release', snapshot)
            return 'ok'
        except r.Conflict:
            return 'conflict'
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        assert sorted(f.result() for f in futures) == ['conflict', 'ok']
    assert r.read(path, 1, 'shop', key) is None
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM admin_reconciliation_audit').fetchone() == (1,)


def test_validation_guild_isolation_and_pending(path):
    key = ('weekly', '2026-W01')
    assert r.read(path, 2, 'mvp', key) is None
    snapshot = r.read(path, 1, 'mvp', key)
    with pytest.raises(ValueError):
        r.settle(path, 1, 123, 'mvp', key, snapshot, 'fail', '', 'CASE', now=30)
    with pytest.raises(ValueError):
        r.settle(path, 1, 123, 'mvp', key, snapshot, 'confirm', 'reason', 'evidence', message_id=0, now=30)
    assert [len(rows) for rows, _ in r.pending(path, 1)] == [1, 1, 1]


def test_mvp_fail_closes_without_reward_or_resend(path):
    key = ('weekly', '2026-W01')
    snapshot = r.read(path, 1, 'mvp', key)
    decide(path, 'mvp', key, 'fail', snapshot)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT status,message_id,reward_applied,legacy_reward_unknown FROM mvp_period_runs').fetchone() == ('done', None, 0, 1)
        assert db.execute('SELECT action FROM admin_reconciliation_audit').fetchone() == ('fail',)


def test_two_competing_outbox_decisions_only_one_commits(path):
    key = ('steam-free', '12')
    snapshot = r.read(path, 1, 'outbox', key)
    barrier = Barrier(2)

    def run(action):
        barrier.wait()
        try:
            decide(path, 'outbox', key, action, snapshot, 91 if action == 'confirm' else None)
            return action
        except r.Conflict:
            return 'conflict'

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [pool.submit(run, action) for action in ('confirm', 'fail')]
        outcomes = [future.result() for future in outcomes]
    assert outcomes.count('conflict') == 1
    with sqlite3.connect(path) as db:
        action = db.execute('SELECT action FROM admin_reconciliation_audit').fetchone()[0]
        state, message = db.execute('SELECT state,message_id FROM content_outbox').fetchone()
        assert (state, message) == (('sent', 91) if action == 'confirm' else ('unknown', None))
        assert db.execute('SELECT count(*) FROM admin_reconciliation_audit').fetchone() == (1,)


def test_mvp_confirm_refuses_reused_message(path):
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO mvp_period_runs VALUES (1,'monthly','2026-01','done',5,50,8,0,0,1,1,10)")
    key = ('weekly', '2026-W01')
    snapshot = r.read(path, 1, 'mvp', key)
    with pytest.raises(r.Conflict):
        decide(path, 'mvp', key, 'confirm', snapshot, 50)
    assert r.read(path, 1, 'mvp', key) == snapshot
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM admin_reconciliation_audit').fetchone() == (0,)
