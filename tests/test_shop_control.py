"""Disposable SQLite tests of service snapshots and deal reservations."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from db import shop_control


@pytest.fixture
def path(tmp_path):
    path = str(tmp_path / 'shop.sqlite')
    with sqlite3.connect(path) as conn:
        conn.executescript('''CREATE TABLE services (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, seller_id INTEGER NOT NULL,
            title TEXT NOT NULL, description TEXT NOT NULL, price TEXT NOT NULL, contact TEXT NOT NULL,
            message_id INTEGER, channel_id INTEGER, created_at REAL NOT NULL);''')
        conn.executescript(Path('migrations/phase12_shop_control.sql').read_text())
    return path


def fields(**changes):
    data = dict(seller_id=3, title='test', description='description', price='10', contact='contact')
    data.update(changes)
    return data


def test_save_enable_disable_and_stale_snapshot(path):
    sid = shop_control.create(path, 1, **fields())
    initial = shop_control.read(path, 1, sid)
    assert initial[7:] == (0, 1)
    assert shop_control.read(path, 2, sid) is None
    with pytest.raises(shop_control.Conflict):
        shop_control.reserve(path, 1, sid)
    shop_control.update(path, 1, sid, initial, **fields(title='updated'), enabled=True)
    current = shop_control.read(path, 1, sid)
    assert current[1] == 'updated' and current[7:] == (1, 2)
    with pytest.raises(shop_control.Conflict):
        shop_control.update(path, 1, sid, initial, **fields(), enabled=False)
    token, observed = shop_control.reserve(path, 1, sid)
    assert observed == current
    with pytest.raises(shop_control.Conflict):
        shop_control.update(path, 1, sid, current, **fields(), enabled=False)
    shop_control.finish(path, 1, sid, token)
    shop_control.update(path, 1, sid, current, **fields(), enabled=False)
    with pytest.raises(shop_control.Conflict):
        shop_control.reserve(path, 1, sid)
    with pytest.raises(shop_control.Conflict):
        shop_control.finish(path, 1, sid, token)


def test_concurrent_disable_and_reservation_are_serialized(path):
    sid = shop_control.create(path, 1, **fields())
    initial = shop_control.read(path, 1, sid)
    shop_control.update(path, 1, sid, initial, **fields(), enabled=True)
    expected = shop_control.read(path, 1, sid)
    barrier = Barrier(2)

    def reserve():
        barrier.wait()
        try:
            return 'reserved', shop_control.reserve(path, 1, sid)
        except shop_control.Conflict:
            return 'denied', None

    def disable():
        barrier.wait()
        try:
            shop_control.update(path, 1, sid, expected, **fields(), enabled=False)
            return 'disabled'
        except shop_control.Conflict:
            return 'busy'

    with ThreadPoolExecutor(max_workers=2) as pool:
        r = pool.submit(reserve)
        d = pool.submit(disable)
        result, disabled = r.result(), d.result()
    assert (result[0], disabled) in {('reserved', 'busy'), ('denied', 'disabled')}
    if result[0] == 'reserved':
        shop_control.finish(path, 1, sid, result[1][0])
    else:
        with pytest.raises(shop_control.Conflict):
            shop_control.reserve(path, 1, sid)


def test_missing_schema_rolls_back_create(tmp_path):
    path = str(tmp_path / 'missing.sqlite')
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE services (id INTEGER PRIMARY KEY, guild_id INTEGER, seller_id INTEGER, '
                     'title TEXT, description TEXT, price TEXT, contact TEXT, created_at REAL)')
    with pytest.raises(sqlite3.OperationalError):
        shop_control.create(path, 1, **fields())
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM services').fetchone()[0] == 0
