"""Synthetic SQLite and mocked Discord only; never accesses real services."""
import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import re
import pytest

import bot
import game_room_reservations as reservations
import guild_content_settings as settings
import migration_readiness as readiness
from db import gifts

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def database(tmp_path):
    path = tmp_path / 'synthetic.sqlite'
    with sqlite3.connect(path) as conn:
        for migration in sorted((ROOT / 'migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text(encoding='utf-8'))
        conn.executescript('''
            CREATE TABLE xp (guild_id INTEGER,user_id INTEGER,xp INTEGER, PRIMARY KEY(guild_id,user_id));
            CREATE TABLE xp_month (guild_id INTEGER,user_id INTEGER,month TEXT,xp INTEGER,
                PRIMARY KEY(guild_id,user_id,month));
            CREATE TABLE xp_week (guild_id INTEGER,user_id INTEGER,week TEXT,xp INTEGER,
                PRIMARY KEY(guild_id,user_id,week));
            CREATE TABLE gift_daily (guild_id INTEGER,user_id INTEGER,day_key TEXT,amount INTEGER,
                PRIMARY KEY(guild_id,user_id,day_key));
            CREATE TABLE game_rooms (channel_id INTEGER PRIMARY KEY, guild_id INTEGER,
                owner_id INTEGER, game TEXT, emoji TEXT, mode TEXT, limit_n INTEGER,
                locked INTEGER, name_pinned INTEGER, status_text TEXT, panel_msg_id INTEGER,
                lfg_msg_id INTEGER, lfg_channel_id INTEGER, permitted_ids TEXT, blocked_ids TEXT,
                peak INTEGER, joined_ever INTEGER, empty_since REAL, created_at REAL);
            INSERT INTO xp VALUES (1, 2, 100);
        ''')
    return str(path)


def transfer(path, interaction=10, recipient=3):
    return gifts.transfer(path, 1, interaction, 2, recipient, 80, 76, 200, '2030-01-01', '2030-01', '2030-W01')


def test_gift_concurrent_transfers_and_retry(database):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda i: transfer(database, i), (10, 11)))
    assert sorted(result[0] for result in results) == ['balance', 'sent']
    winner = 10 if results[0][0] == 'sent' else 11
    assert transfer(database, winner)[0] == 'replay'
    with pytest.raises(gifts.GiftConflict):
        transfer(database, winner, recipient=4)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT user_id,xp FROM xp ORDER BY user_id').fetchall() == [(2, 20), (3, 76)]
        assert conn.execute('SELECT xp FROM xp_month').fetchone() == (76,)
        assert conn.execute('SELECT xp FROM xp_week').fetchone() == (76,)
        assert conn.execute('SELECT amount FROM gift_daily').fetchone() == (80,)
        assert conn.execute('SELECT COUNT(*) FROM gift_transfers').fetchone() == (1,)


def test_gift_failure_rolls_back_all_and_missing_schema_fails_closed(database):
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TRIGGER fail_receipt BEFORE INSERT ON gift_transfers "
                     "BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        transfer(database)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT user_id,xp FROM xp').fetchall() == [(2, 100)]
        for table in ('xp_month', 'xp_week', 'gift_daily', 'gift_transfers'):
            assert conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone() == (0,)
        conn.execute('DROP TABLE gift_transfers')
    with pytest.raises(sqlite3.OperationalError):
        transfer(database)


def test_gift_daily_limit_serializes(database):
    with sqlite3.connect(database) as conn:
        conn.execute('UPDATE xp SET xp=500')
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda i: gifts.transfer(database, 1, i, 2, 3, 80, 76, 100,
                                                         '2030-01-01', '2030-01', '2030-W01'), (10, 11)))
    assert sorted(result[0] for result in results) == ['limit', 'sent']


def test_room_release_requires_review_and_is_atomic(database):
    nonce = reservations.reserve_reviewed(database, 1, 'valorant', 2, 1, 10)
    with pytest.raises(reservations.RoomReservationConflict):
        reservations.release_after_verified_absence(database, 1, 'valorant', 3, nonce)
    with sqlite3.connect(database) as conn:
        conn.execute('UPDATE game_room_reservations SET updated_at=1')
        conn.execute("CREATE TRIGGER fail_release BEFORE DELETE ON game_room_reservations "
                     "BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        reservations.release_after_verified_absence(database, 1, 'valorant', 2, nonce)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT COUNT(*) FROM game_room_owner_reservations').fetchone() == (1,)
        conn.execute('DROP TRIGGER fail_release')
    reservations.mark_unknown(database, 1, 'valorant', nonce)
    with sqlite3.connect(database) as conn:
        conn.execute('UPDATE game_room_reservations SET updated_at=1')
    reservations.release_after_verified_absence(database, 1, 'valorant', 2, nonce)
    assert reservations.reserve_reviewed(database, 1, 'valorant', 2, 1, 10)


def test_permissions_fail_closed():
    guild = SimpleNamespace(id=1, me=object())
    perms = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)
    channel = SimpleNamespace(id=2, guild=guild, permissions_for=lambda _: perms)
    guild.get_channel = lambda _: channel
    assert settings.can_send_embeds(guild, channel)
    for attr in ('view_channel', 'send_messages', 'embed_links'):
        setattr(perms, attr, False)
        assert not settings.can_send_embeds(guild, channel)
        setattr(perms, attr, True)
    guild.me = None
    assert not settings.can_send_embeds(guild, channel)


def test_readiness_normalizes_keywords_not_string_literals(database):
    with sqlite3.connect(database) as conn:
        conn.execute('DROP TABLE content_outbox')
        sql = readiness._proposed_schema()['content_outbox'][1]
        conn.execute(sql.replace('CREATE TABLE', 'create    table').replace('NOT NULL', 'not   null'))
    assert dict(readiness.inspect(database))['content_outbox'] == 'matching'
    assert readiness._sql_tokens("CHECK (state='sent')") != readiness._sql_tokens("CHECK (state='SENT')")
    assert readiness._sql_tokens("CHECK (state='a b')") != readiness._sql_tokens("CHECK (state='ab')")


def test_command_rejects_unusable_channel_before_write():
    guild = SimpleNamespace(id=1, me=object())
    channel = SimpleNamespace(id=2, guild=guild,
                              permissions_for=lambda _: SimpleNamespace(view_channel=True,
                                                                       send_messages=False, embed_links=True))
    guild.get_channel = lambda _: channel
    interaction = SimpleNamespace(guild=guild, response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()))
    with patch.object(settings, 'configure_disabled') as write:
        asyncio.run(bot.content_settings_cmd.callback(interaction, 'set_channel', channel))
    write.assert_not_called()
    interaction.response.send_message.assert_awaited_once()


def test_gift_command_deferred_and_no_double_credit_on_replay(database):
    features = bot.F

    member = SimpleNamespace(id=3, bot=False, display_name='Recipient', send=AsyncMock())
    interaction = SimpleNamespace(id=10, guild_id=1, guild=object(),
                                  user=SimpleNamespace(id=2, display_name='Sender'),
                                  response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                  followup=SimpleNamespace(send=AsyncMock()))
    grant = AsyncMock()
    command = bot.bot.tree.get_command('gift')
    with (patch.object(bot.C, 'DB_FILE', database),
          patch.dict(features.services, {'level_of': lambda xp: xp // 50, 'grant_level_roles': grant})):
        asyncio.run(command.callback(interaction, member, 80))
        asyncio.run(command.callback(interaction, member, 80))
    assert interaction.response.defer.await_count == 2
    assert grant.await_count == 1
    assert member.send.await_count == 1
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT xp FROM xp WHERE user_id=2').fetchone() == (20,)
        assert conn.execute('SELECT COUNT(*) FROM gift_transfers').fetchone() == (1,)


def test_verified_created_room_can_be_recorded_after_transaction_failure(database):
    nonce = reservations.reserve_reviewed(database, 1, 'valorant', 2, 1, 10)
    room = {'channel_id': 10, 'guild_id': 1, 'owner_id': 2, 'game': 'Valorant', 'emoji': 'x',
            'mode': 'general', 'limit_n': 4, 'locked': False, 'name_pinned': False,
            'status_text': '', 'panel_msg_id': 0, 'lfg_msg_id': 0, 'lfg_channel_id': 0,
            'permitted_ids': [], 'blocked_ids': [], 'peak': 0, 'joined_ever': False,
            'empty_since': 0.0, 'created_at': 1.0}
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TRIGGER fail_record BEFORE UPDATE ON game_room_reservations "
                     "WHEN NEW.state='recorded' BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        reservations.record_created(database, 1, 'valorant', nonce, room)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT COUNT(*) FROM game_rooms').fetchone() == (0,)
        assert conn.execute('SELECT COUNT(*) FROM game_room_owner_reservations').fetchone() == (1,)
        conn.execute('DROP TRIGGER fail_record')
    reservations.mark_unknown(database, 1, 'valorant', nonce)
    reservations.record_created(database, 1, 'valorant', nonce, room)
    assert reservations.lookup(database, 1, 'valorant') == ('recorded', nonce, 10)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT COUNT(*) FROM game_room_owner_reservations').fetchone() == (0,)


def test_same_interaction_concurrently_credits_once(database):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: transfer(database), range(2)))
    assert sorted(result[0] for result in results) == ['replay', 'sent']
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT xp FROM xp WHERE user_id=3').fetchone() == (76,)


def test_missing_environment_file_is_safe_and_bad_file_warns(tmp_path, caplog):
    import config

    with caplog.at_level('WARNING'):
        config._load_dotenv(str(tmp_path / 'missing'))
        assert not caplog.records
        path = tmp_path / 'bad.env'
        path.write_bytes(b'\xff')
        config._load_dotenv(str(path))
    assert 'Unable to load dotenv configuration' in caplog.text


def test_ui_format_property_errors_are_logged(caplog):
    class BadItem:
        @property
        def label(self):
            raise ValueError('synthetic')

    with caplog.at_level('WARNING'):
        bot._format_outgoing_view(SimpleNamespace(children=[BadItem()]))
    assert 'Unable to read UI formatting property' in caplog.text


def test_room_release_refuses_recent_future_and_invalid_timestamps(database):
    nonce = reservations.reserve_reviewed(database, 1, 'valorant', 2, 1, 10)
    with pytest.raises(reservations.RoomReservationConflict, match='not sufficiently stale'):
        reservations.release_after_verified_absence(database, 1, 'valorant', 2, nonce)
    for timestamp in (0, float('inf'), 10**12):
        with sqlite3.connect(database) as conn:
            conn.execute('UPDATE game_room_reservations SET updated_at=?', (timestamp,))
        with pytest.raises(reservations.RoomReservationConflict, match='not sufficiently stale'):
            reservations.release_after_verified_absence(database, 1, 'valorant', 2, nonce)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT count(*) FROM game_room_reservations').fetchone() == (1,)
        assert conn.execute('SELECT count(*) FROM game_room_owner_reservations').fetchone() == (1,)


def test_recent_room_reservation_cannot_be_released_by_parallel_reviewers(database):
    nonce = reservations.reserve_reviewed(database, 1, 'valorant', 2, 1, 10)
    def release():
        try:
            reservations.release_after_verified_absence(database, 1, 'valorant', 2, nonce)
        except reservations.RoomReservationConflict:
            return 'blocked'
        return 'released'
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(lambda _: release(), range(4))) == ['blocked'] * 4
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT count(*) FROM game_room_reservations').fetchone() == (1,)
        assert conn.execute('SELECT count(*) FROM game_room_owner_reservations').fetchone() == (1,)
