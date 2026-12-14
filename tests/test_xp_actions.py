import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from db import gifts, xp, xp_actions


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / 'synthetic.db'
    with sqlite3.connect(path) as c:
        c.executescript((Path(__file__).resolve().parents[1] / 'migrations/phase6_gift_transfers.sql').read_text())
        c.executescript((Path(__file__).resolve().parents[1] / 'migrations/phase7_xp_receipts_and_epoch.sql').read_text())
        c.executescript('''
        CREATE TABLE xp(guild_id INTEGER,user_id INTEGER,xp INTEGER,PRIMARY KEY(guild_id,user_id));
        CREATE TABLE xp_month(guild_id INTEGER,user_id INTEGER,month TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,month));
        CREATE TABLE xp_week(guild_id INTEGER,user_id INTEGER,week TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,week));
        CREATE TABLE gift_daily(guild_id INTEGER,user_id INTEGER,day_key TEXT,amount INTEGER,PRIMARY KEY(guild_id,user_id,day_key));
        CREATE TABLE daily_quests(guild_id INTEGER,user_id INTEGER,day_key TEXT,q1_done INTEGER,q2_done INTEGER,q3_done INTEGER,bonus_claimed INTEGER,PRIMARY KEY(guild_id,user_id,day_key));
        CREATE TABLE user_cosmetics(guild_id INTEGER,user_id INTEGER,streak_shield INTEGER DEFAULT 0,owned_frames TEXT DEFAULT '["gold"]',frame_style TEXT DEFAULT 'gold',custom_title TEXT DEFAULT '',PRIMARY KEY(guild_id,user_id));
        INSERT INTO xp VALUES(1,2,200);
        INSERT INTO daily_quests VALUES(1,2,'2030-01-03',1,1,1,0);
        ''')
    return str(path)


def gift(path):
    return gifts.transfer(path, 1, 10, 2, 3, 80, 76, 200, '2030-01-03', '2030-01', '2030-W01')


def test_quest_parallel_gift_and_duplicate_claim(db_path):
    def quest():
        return xp_actions.quest(db_path, 1, 2, '2030-01-03', '2030-01', '2030-W01', 12)
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(quest), pool.submit(quest), pool.submit(gift, db_path)]
        results = [f.result() for f in futures]
    assert sorted(r[0] for r in results) == ['claimed', 'ok', 'sent']
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT xp FROM xp WHERE user_id=2').fetchone() == (270,)
        assert c.execute('SELECT bonus_claimed FROM daily_quests').fetchone() == (1,)


@pytest.mark.parametrize('kind,value,column,expected', [
    ('title', 'hero', 'custom_title', 'hero'),
    ('shield', '', 'streak_shield', 1),
    ('frame', 'blue', 'frame_style', 'blue'),
])
def test_purchase_parallel_gift(db_path, kind, value, column, expected):
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(xp_actions.purchase, db_path, 1, 2, kind, value, 100, '2030-01', '2030-W01', 11)
        b = pool.submit(gift, db_path)
        a.result()
        assert b.result()[0] == 'sent'
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT xp FROM xp WHERE user_id=2').fetchone() == (20,)
        assert c.execute(f'SELECT {column} FROM user_cosmetics').fetchone() == (expected,)


def test_purchase_insufficient_rolls_back_cosmetic(db_path):
    with pytest.raises(xp.InsufficientXP):
        xp_actions.purchase(db_path, 1, 2, 'shield', '', 201, '2030-01', '2030-W01', 11)
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT count(*) FROM user_cosmetics').fetchone() == (0,)
        assert c.execute('SELECT xp FROM xp').fetchone() == (200,)


def test_owned_frame_not_charged_twice(db_path):
    for _ in range(2):
        xp_actions.purchase(db_path, 1, 2, 'frame', 'blue', 100, '2030-01', '2030-W01', 11)
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT xp FROM xp').fetchone() == (100,)


def test_welcome_duplicate_and_gift_atomic(db_path):
    with sqlite3.connect(db_path) as c:
        c.execute('CREATE TABLE welcome_greets(guild_id INTEGER,msg_id INTEGER,greeter_id INTEGER,day_key TEXT,created_at REAL,PRIMARY KEY(guild_id,msg_id,greeter_id))')
    def welcome():
        return xp_actions.welcome(db_path, 1, 20, 2, '2030-01-03', 1.0, 5, 10, '2030-01', '2030-W01', 12)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = [f.result() for f in (pool.submit(welcome), pool.submit(welcome), pool.submit(gift, db_path))]
    assert sorted(r[0] for r in results) == ['awarded', 'duplicate', 'sent']
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT xp FROM xp WHERE user_id=2').fetchone() == (130,)
        assert c.execute('SELECT count(*) FROM welcome_greets').fetchone() == (1,)


def test_quest_failure_rolls_back_claim_and_credit(db_path):
    with sqlite3.connect(db_path) as c:
        c.execute("CREATE TRIGGER fail_quest BEFORE UPDATE ON daily_quests BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        xp_actions.quest(db_path, 1, 2, '2030-01-03', '2030-01', '2030-W01', 12)
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT xp FROM xp').fetchone() == (200,)
        assert c.execute('SELECT bonus_claimed FROM daily_quests').fetchone() == (0,)
        assert c.execute('SELECT count(*) FROM xp_month').fetchone() == (0,)


def test_purchase_failure_rolls_back_debit(db_path):
    with sqlite3.connect(db_path) as c:
        c.execute("CREATE TRIGGER fail_cosmetic BEFORE UPDATE ON user_cosmetics BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        xp_actions.purchase(db_path, 1, 2, 'shield', '', 100, '2030-01', '2030-W01', 11)
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT xp FROM xp').fetchone() == (200,)
        assert c.execute('SELECT count(*) FROM user_cosmetics').fetchone() == (0,)
