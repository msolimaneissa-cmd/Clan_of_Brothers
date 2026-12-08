import sqlite3

import pytest

from db import room_control


def test_pin_guild_scope_stale_and_existing_db(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with pytest.raises(sqlite3.OperationalError):
        room_control.read_pin(path, 1, 2)
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE game_rooms (guild_id INTEGER, channel_id INTEGER, owner_id INTEGER, '
                   'created_at REAL, name_pinned INTEGER)')
        db.execute('INSERT INTO game_rooms VALUES (1,2,3,4.0,0)')
    snapshot = room_control.read_pin(path, 1, 2)
    assert room_control.read_pin(path, 9, 2) is None
    room_control.set_pin(path, 1, 2, snapshot, True)
    assert room_control.read_pin(path, 1, 2)[2] == 1
    with pytest.raises(ValueError):
        room_control.set_pin(path, 1, 2, snapshot, True)
    with pytest.raises(ValueError):
        room_control.set_pin(path, 9, 2, snapshot, True)
    assert room_control.read_pin(path, 1, 2)[2] == 1
