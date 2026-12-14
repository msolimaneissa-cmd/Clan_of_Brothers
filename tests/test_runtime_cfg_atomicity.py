"""Synthetic tests for the actual bot config-update wrapper, not just its data layer."""
import sqlite3
import threading
from unittest.mock import patch

import pytest

import bot
from db import config_store, connection


def test_bot_cfg_update_uses_immediate_transaction_and_rolls_back(tmp_path):
    db = connection.open_shared(str(tmp_path / 'config.sqlite'))
    try:
        db.execute('CREATE TABLE guild_cfg (guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL)')
        db.commit()
        statements = []
        db.set_trace_callback(statements.append)
        with patch.object(bot, '_db', db):
            assert bot.cfg_update(1, lambda cfg: cfg.update({'one': 1})) == {'one': 1}
            def fail(cfg):
                cfg['one'] = 99
                raise RuntimeError('test failure')
            with pytest.raises(RuntimeError):
                bot.cfg_update(1, fail)
        assert any(statement.upper().startswith('BEGIN IMMEDIATE') for statement in statements)
        assert config_store.get(db, 1) == {'one': 1}
        assert not db.in_transaction
    finally:
        db.close()


def test_bot_cfg_update_serializes_competing_database_connections(tmp_path):
    path = str(tmp_path / 'config.sqlite')
    primary = connection.open_shared(path)
    other = sqlite3.connect(path, timeout=5, check_same_thread=False)
    entered, release, competitor_started, competitor_finished = (threading.Event() for _ in range(4))
    failures = []
    try:
        primary.execute('CREATE TABLE guild_cfg (guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL)')
        primary.commit()
        def hold(cfg):
            cfg['first'] = 1
            entered.set()
            if not release.wait(3):
                raise TimeoutError('test coordination failed')
        def first_writer():
            try:
                bot.cfg_update(1, hold)
            except BaseException as exc:
                failures.append(exc)
        def second_writer():
            competitor_started.set()
            try:
                config_store.cfg_update(other, 1, lambda cfg: cfg.update({'second': 2}))
            except BaseException as exc:
                failures.append(exc)
            finally:
                competitor_finished.set()
        with patch.object(bot, '_db', primary):
            first = threading.Thread(target=first_writer)
            second = threading.Thread(target=second_writer)
            first.start()
            assert entered.wait(2)
            second.start()
            assert competitor_started.wait(2)
            try:
                # The second connection cannot write until the bot callback commits.
                assert not competitor_finished.wait(0.2)
            finally:
                release.set()
                first.join(5)
                second.join(5)
        assert not first.is_alive() and not second.is_alive()
        assert failures == []
        assert config_store.get(primary, 1) == {'first': 1, 'second': 2}
    finally:
        release.set()
        other.close()
        primary.close()
