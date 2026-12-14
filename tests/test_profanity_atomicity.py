"""Synthetic SQLite tests for profanity strike serialization."""
import concurrent.futures
import sqlite3

import pytest

from db import profanity


def _database(path):
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.execute('CREATE TABLE profanity_strikes (guild_id INTEGER, user_id INTEGER, '
               'strikes INTEGER, last_offense REAL, PRIMARY KEY(guild_id,user_id))')
    return db


def test_parallel_strikes_do_not_lose_increments(tmp_path):
    path = str(tmp_path / 'strikes.sqlite')
    db = _database(path)
    db.close()
    def record(_):
        with sqlite3.connect(path, timeout=10, isolation_level=None) as conn:
            return profanity.record_strike(conn, 1, 2, 100, 86400)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        numbers = list(pool.map(record, range(20)))
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT strikes FROM profanity_strikes WHERE guild_id=1 AND user_id=2').fetchone() == (20,)
    assert sorted(numbers) == list(range(1, 21))


def test_strike_decay_and_rollback(tmp_path):
    db = _database(str(tmp_path / 'strikes.sqlite'))
    try:
        assert profanity.record_strike(db, 1, 2, 10, 100) == 1
        assert profanity.record_strike(db, 1, 2, 109, 100) == 2
        assert profanity.record_strike(db, 1, 2, 209, 100) == 1
        db.execute("CREATE TRIGGER failure BEFORE UPDATE ON profanity_strikes "
                   "BEGIN SELECT RAISE(ABORT, 'failure'); END")
        with pytest.raises(sqlite3.IntegrityError):
            profanity.record_strike(db, 1, 2, 210, 100)
        assert not db.in_transaction
        assert db.execute('SELECT strikes,last_offense FROM profanity_strikes').fetchone() == (1, 209)
    finally:
        db.close()


def test_failed_begin_does_not_rollback_caller_transaction(tmp_path):
    db = _database(str(tmp_path / 'strikes.sqlite'))
    try:
        db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT INTO profanity_strikes VALUES (1,2,5,10)')
        with pytest.raises(sqlite3.OperationalError):
            profanity.record_strike(db, 1, 2, 11, 100)
        assert db.in_transaction
        assert db.execute('SELECT strikes FROM profanity_strikes').fetchone() == (5,)
        db.rollback()
    finally:
        db.close()
