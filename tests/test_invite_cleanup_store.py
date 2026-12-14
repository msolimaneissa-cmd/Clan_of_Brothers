"""Offline transactional tests of durable invite-deletion intents."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from db import invite_cleanup


@pytest.fixture
def path(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE personal_invites (guild_id INTEGER,user_id INTEGER,message_id INTEGER,channel_id INTEGER, '
                   'PRIMARY KEY (guild_id,user_id))')
        db.executescript(Path('migrations/phase14_legacy_effect_intents.sql').read_text())
        db.execute('INSERT INTO personal_invites VALUES (1,2,3,4)')
    return path


def test_reserve_concurrency_and_atomic_finish(path):
    barrier = Barrier(2)
    def reserve():
        barrier.wait()
        try:
            return invite_cleanup.reserve(path, 1, 4, 3, 2)
        except invite_cleanup.Conflict:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(reserve) for _ in range(2)]
        tokens = [f.result() for f in futures]
    token = next(t for t in tokens if t)
    assert sum(t is not None for t in tokens) == 1
    assert invite_cleanup.finish(path, 1, 4, 3, 2, token)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT message_id,channel_id FROM personal_invites').fetchone() == (0, 0)
        assert db.execute('SELECT state FROM legacy_effect_intents').fetchone() == ('done',)
    with pytest.raises(invite_cleanup.Conflict):
        invite_cleanup.reserve(path, 1, 4, 3, None)


def test_changed_reference_and_ambiguous_effect_are_durable(path):
    token = invite_cleanup.reserve(path, 1, 4, 3, 2)
    with sqlite3.connect(path) as db:
        db.execute('UPDATE personal_invites SET message_id=5 WHERE guild_id=1 AND user_id=2')
    assert not invite_cleanup.finish(path, 1, 4, 3, 2, token)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT message_id FROM personal_invites').fetchone() == (5,)
        assert db.execute('SELECT state FROM legacy_effect_intents').fetchone() == ('unknown',)
    with pytest.raises(invite_cleanup.Conflict):
        invite_cleanup.reserve(path, 1, 4, 3, None)


def test_unknown_never_retries_and_cross_guild_isolation(path):
    token = invite_cleanup.reserve(path, 1, 4, 3, 2)
    invite_cleanup.mark_unknown(path, 1, 4, 3, token)
    with pytest.raises(invite_cleanup.Conflict):
        invite_cleanup.reserve(path, 1, 4, 3, 2)
    assert invite_cleanup.candidates(path, 2) == []
    assert invite_cleanup.pending(path, 1)[0][0][4] == 'unknown'
    assert invite_cleanup.pending(path, 2) == ([], False)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT state FROM legacy_effect_intents').fetchone() == ('unknown',)
        assert db.execute('SELECT message_id FROM personal_invites').fetchone() == (3,)


def test_missing_schema_or_shared_reference_fails_before_external_action(path):
    with sqlite3.connect(path) as db:
        db.execute('INSERT INTO personal_invites VALUES (1,8,3,4)')
    with pytest.raises(invite_cleanup.Conflict):
        invite_cleanup.reserve(path, 1, 4, 3, 2)
    with sqlite3.connect(path) as db:
        db.execute('DROP TABLE legacy_effect_intents')
        db.execute('DELETE FROM personal_invites WHERE user_id=8')
    with pytest.raises(sqlite3.OperationalError):
        invite_cleanup.reserve(path, 1, 4, 3, 2)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT message_id FROM personal_invites').fetchone() == (3,)


def test_finalization_failure_rolls_back_reference_and_keeps_reservation(path):
    token = invite_cleanup.reserve(path, 1, 4, 3, 2)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TRIGGER fail_finish BEFORE UPDATE ON legacy_effect_intents BEGIN SELECT RAISE(ABORT,'fail'); END")
    with pytest.raises(sqlite3.IntegrityError):
        invite_cleanup.finish(path, 1, 4, 3, 2, token)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT message_id FROM personal_invites').fetchone() == (3,)
        assert db.execute('SELECT state FROM legacy_effect_intents').fetchone() == ('reserved',)


@pytest.mark.asyncio
async def test_discord_delete_has_no_sqlite_lock_and_ambiguous_never_retries(path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import bot

    seen = []

    async def ambiguous_delete():
        with sqlite3.connect(path, timeout=0.1) as db:
            db.execute('BEGIN IMMEDIATE')
            seen.append(db.execute('SELECT state FROM legacy_effect_intents').fetchone()[0])
            db.rollback()
        raise TimeoutError('synthetic ambiguous response')

    message = SimpleNamespace(id=3, author=SimpleNamespace(id=99), delete=AsyncMock(side_effect=ambiguous_delete),
                              attachments=[], embeds=[])

    async def history(**kwargs):
        yield message

    channel = SimpleNamespace(id=4, fetch_message=AsyncMock(return_value=message), history=history)
    guild = SimpleNamespace(id=1, text_channels=[channel], get_channel=lambda cid: channel if cid == 4 else None)
    monkeypatch.setattr(bot.C, 'DB_FILE', path)
    monkeypatch.setattr(bot, '_LEGACY_MESSAGE_CLEANUP_ENABLED', True)
    monkeypatch.setattr(bot, 'find_text_channel', lambda *args: channel)
    monkeypatch.setattr(bot, 'bot', SimpleNamespace(user=SimpleNamespace(id=99)))
    removed, errors = await bot._cleanup_public_personal_invite_cards(guild)
    assert removed == 0 and errors and seen == ['reserved']
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT state FROM legacy_effect_intents').fetchone() == ('unknown',)
        assert db.execute('SELECT message_id FROM personal_invites').fetchone() == (3,)
    removed, errors = await bot._cleanup_public_personal_invite_cards(guild)
    assert removed == 0 and errors
    message.delete.assert_awaited_once()


def test_checkpoint_closes_caller_owned_connection(tmp_path):
    from db import connection

    path = str(tmp_path / 'shutdown.sqlite')
    db = sqlite3.connect(path)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE synthetic (id INTEGER)')
    db.commit()
    connection.checkpoint_and_close(db)
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute('SELECT 1')
