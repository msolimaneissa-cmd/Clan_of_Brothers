"""Disposable SQLite fixtures and local threads only; no real bot or database."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import re
import pytest

from db import gifts, xp

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def database(tmp_path):
    path = tmp_path / 'xp-synthetic.sqlite'
    with sqlite3.connect(path) as conn:
        for migration in sorted((ROOT / 'migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text(encoding='utf-8'))
        conn.executescript('''
            CREATE TABLE xp (guild_id INTEGER, user_id INTEGER, xp INTEGER,
                             PRIMARY KEY(guild_id,user_id));
            CREATE TABLE xp_month (guild_id INTEGER,user_id INTEGER,month TEXT,xp INTEGER,
                                   PRIMARY KEY(guild_id,user_id,month));
            CREATE TABLE xp_week (guild_id INTEGER,user_id INTEGER,week TEXT,xp INTEGER,
                                  PRIMARY KEY(guild_id,user_id,week));
            CREATE TABLE gift_daily (guild_id INTEGER,user_id INTEGER,day_key TEXT,amount INTEGER,
                                     PRIMARY KEY(guild_id,user_id,day_key));
            INSERT INTO xp VALUES (1,2,100);
        ''')
    return str(path)


def test_simultaneous_gift_and_positive_credit_preserve_both(database):
    def gift():
        return gifts.transfer(database, 1, 10, 2, 3, 80, 76, 200, '2030-01-01', '2030-01', '2030-W01')

    def credit():
        return xp.adjust(database, 1, 2, 50, '2030-01', '2030-W01')

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(gift), pool.submit(credit)]
        assert futures[0].result()[0] == 'sent'
        assert futures[1].result()[1] in (150, 70)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT user_id,xp FROM xp ORDER BY user_id').fetchall() == [(2, 70), (3, 76)]
        # Period debits clamp at zero: the two serialized orders legitimately
        # produce 76 (credit first) or 126 (gift first), with matching periods.
        month = conn.execute('SELECT SUM(xp) FROM xp_month').fetchone()[0]
        week = conn.execute('SELECT SUM(xp) FROM xp_week').fetchone()[0]
        assert month in (76, 126)
        assert week == month


def test_competing_debit_and_gift_never_spend_more_than_balance(database):
    def gift():
        return gifts.transfer(database, 1, 10, 2, 3, 80, 76, 200, '2030-01-01', '2030-01', '2030-W01')[0]

    def debit():
        try:
            xp.adjust(database, 1, 2, -80, '2030-01', '2030-W01')
            return 'sent'
        except xp.InsufficientXP:
            return 'balance'

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result() for future in (pool.submit(gift), pool.submit(debit))]
    assert sorted(results) == ['balance', 'sent']
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT xp FROM xp WHERE user_id=2').fetchone()[0] == 20


def test_failed_period_update_rolls_back_total(database):
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TRIGGER deny_week BEFORE INSERT ON xp_week "
                     "BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        xp.adjust(database, 1, 2, 5, '2030-01', '2030-W01')
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT xp FROM xp WHERE user_id=2').fetchone()[0] == 100
        assert conn.execute('SELECT COUNT(*) FROM xp_month').fetchone()[0] == 0


def test_existing_transaction_is_required_and_no_new_db_created(database, tmp_path):
    with sqlite3.connect(database, isolation_level=None) as conn, pytest.raises(RuntimeError):
        xp.adjust_locked(conn, 1, 2, 5, '2030-01', '2030-W01')
    missing = tmp_path / 'missing.sqlite'
    with pytest.raises(sqlite3.OperationalError):
        xp.adjust(str(missing), 1, 2, 5, '2030-01', '2030-W01')
    assert not missing.exists()


def test_gift_and_credit_serialize_across_processes(database):
    import subprocess
    import sys

    scripts = (
        ("from db.gifts import transfer; import sys; "
         "print(transfer(sys.argv[1],1,10,2,3,80,76,200,'2030-01-01','2030-01','2030-W01')[0])"),
        ("from db.xp import adjust; import sys; "
         "adjust(sys.argv[1],1,2,50,'2030-01','2030-W01'); print('credited')"),
    )
    processes = []
    try:
        for script in scripts:
            processes.append(subprocess.Popen([sys.executable, '-c', script, database], stdout=subprocess.PIPE,
                                               stderr=subprocess.PIPE, text=True))
        results = [process.communicate(timeout=15) for process in processes]
        assert [process.returncode for process in processes] == [0, 0], results
        assert [result[0].strip() for result in results] == ['sent', 'credited']
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate()
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT user_id,xp FROM xp ORDER BY user_id').fetchall() == [(2, 70), (3, 76)]
