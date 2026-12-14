"""Shared DB helper coverage with caller-owned in-memory synthetic SQLite."""
import sqlite3

import pytest

from db import config_store, schema, update_store


def test_config_round_trip_and_corrupt_json_fails_loud():
    with sqlite3.connect(':memory:') as db:
        schema.initialize_schema(db, {})
        assert config_store.get(db, 1) == {}
        config_store.save(db, 1, {'title': 'أهلاً'})
        assert config_store.get(db, 1) == {'title': 'أهلاً'}
        assert 'أهلاً' in db.execute('SELECT data FROM guild_cfg').fetchone()[0]
        # إصلاح H21: JSON التالف يُرفع صراحةً بدل إرجاع {} الذي كان يمحو الإعدادات
        db.execute("UPDATE guild_cfg SET data='not-json'")
        with pytest.raises(config_store.ConfigCorruptionError):
            config_store.get(db, 1)
        db.execute("UPDATE guild_cfg SET data='[1,2]'")
        with pytest.raises(config_store.ConfigCorruptionError):
            config_store.get(db, 1)
        db.execute("DELETE FROM guild_cfg")
        assert config_store.get(db, 1) == {}


def test_update_history_baseline_and_guild_isolation():
    with sqlite3.connect(':memory:') as db:
        schema.initialize_schema(db, {})
        update_store.mark_applied(db, 1, 'a', 'x' * 301, 1.5)
        update_store.ensure_baseline(db, 1, [('a', 'already'), ('b', 'old')],
                                     update_store.get_applied(db, 1), 2.0)
        update_store.ensure_baseline(db, 1, [('b', 'changed')], {}, 3.0)
        rows = update_store.get_applied(db, 1)
        assert rows['a'] == (1.5, 'x' * 300)
        assert rows['b'] == (2.0, 'مطبّق مسبقًا — old')
        assert update_store.get_applied(db, 2) == {}


def test_trusted_roles_fail_closed_and_filter_names():
    import pytest

    from db import staff_roles

    with sqlite3.connect(':memory:') as db:
        assert staff_roles.records(db, 1, {'admin'}) == {}
        schema.initialize_schema(db, {})
        with pytest.raises(ValueError):
            staff_roles.register(db, 1, 'untrusted', 9, {'admin'})
        staff_roles.register(db, 1, 'admin', 9, {'admin'})
        assert staff_roles.records(db, 1, {'admin'}) == {'admin': 9}
        assert staff_roles.records(db, 2, {'admin'}) == {}
        assert staff_roles.records(db, 1, {'other'}) == {}


def test_read_balance_default_and_guild_isolation():
    from db import xp

    with sqlite3.connect(':memory:') as db:
        schema.initialize_schema(db, {})
        assert xp.read_balance(db, 1, 2) == 0
        db.execute('INSERT INTO xp(guild_id, user_id, xp) VALUES (1, 2, 50)')
        assert xp.read_balance(db, 1, 2) == 50
        assert xp.read_balance(db, 3, 2) == 0
