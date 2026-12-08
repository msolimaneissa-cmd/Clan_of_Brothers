"""Guarded deletion records, exercised only on synthetic migrated SQLite."""
import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot
import config as C
import game_room_reservations as reservations
from db import schema


@pytest.fixture
def migrated_db(tmp_path):
    path = tmp_path / 'synthetic.sqlite'
    migrations = sorted(Path('migrations').glob('phase*.sql'))
    assert {p.name.split('_')[0] for p in migrations} >= {f'phase{i}' for i in range(1, 9)}
    with sqlite3.connect(path) as conn:
        for migration in migrations:
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text())
        schema.initialize_schema(conn, C.PLATFORM_META)
    return str(path)


def room():
    return {'channel_id': 10, 'guild_id': 1, 'owner_id': 2, 'game': 'Valorant', 'emoji': 'x',
            'mode': 'general', 'limit_n': 4, 'locked': False, 'name_pinned': False, 'status_text': '',
            'panel_msg_id': 0, 'lfg_msg_id': 0, 'lfg_channel_id': 0, 'permitted_ids': [],
            'blocked_ids': [], 'peak': 0, 'joined_ever': False, 'empty_since': 0.0, 'created_at': 1.0}


def recorded(path):
    nonce = reservations.reserve_reviewed(path, 1, 'valorant', 2, 1, 25, guarded=True)
    reservations.begin_guarded_create(path, 1, 'valorant', nonce)
    reservations.record_created(path, 1, 'valorant', nonce, room(), guarded=True)
    return nonce


def test_confirmed_deletion_atomically_releases_exact_record(migrated_db):
    nonce = recorded(migrated_db)
    assert reservations.inspect_recorded_for_deletion(migrated_db, 1, 'valorant', 10, 2) == nonce
    reservations.record_confirmed_deletion(migrated_db, 1, 'valorant', 10, 2, nonce)
    assert reservations.lookup(migrated_db, 1, 'valorant') is None
    with sqlite3.connect(migrated_db) as conn:
        assert conn.execute('SELECT COUNT(*) FROM game_rooms').fetchone()[0] == 0
    assert reservations.reserve_reviewed(migrated_db, 1, 'valorant', 2, 1, 25, guarded=True)


def test_stale_guard_or_failed_transaction_keeps_both_records(migrated_db):
    nonce = recorded(migrated_db)
    with pytest.raises(reservations.RoomReservationConflict):
        reservations.record_confirmed_deletion(migrated_db, 1, 'valorant', 10, 2, 'f' * 32)
    with sqlite3.connect(migrated_db) as conn:
        conn.execute("CREATE TRIGGER deny_intent_delete BEFORE DELETE ON game_room_reservations "
                     "BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        reservations.record_confirmed_deletion(migrated_db, 1, 'valorant', 10, 2, nonce)
    assert reservations.lookup(migrated_db, 1, 'valorant') == ('recorded', nonce, 10)
    with sqlite3.connect(migrated_db) as conn:
        assert conn.execute('SELECT COUNT(*) FROM game_rooms').fetchone()[0] == 1


def test_room_delete_fails_closed_on_stale_snapshot_or_discord_error(migrated_db):
    async def run():
        recorded(migrated_db)
        guild = SimpleNamespace(id=1)
        vc = MagicMock(spec=discord.VoiceChannel)
        vc.id, vc.guild = 10, guild
        vc.delete = AsyncMock(side_effect=OSError('synthetic failure'))
        guild.get_channel = lambda _: vc
        with (patch.object(bot.C, 'DB_FILE', migrated_db), patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(bot.bot, 'get_guild', return_value=guild)):
            assert not await bot.delete_game_room({**room(), 'owner_id': 3})
            vc.delete.assert_not_awaited()
            assert not await bot.delete_game_room(room())
            vc.delete.assert_awaited_once()
        assert reservations.lookup(migrated_db, 1, 'valorant')[0] == 'recorded'
    asyncio.run(run())


def test_room_delete_success_removes_room_and_reservation(migrated_db):
    async def run():
        recorded(migrated_db)
        guild = SimpleNamespace(id=1)
        vc = MagicMock(spec=discord.VoiceChannel)
        vc.id, vc.guild = 10, guild
        vc.delete = AsyncMock()
        guild.get_channel = lambda _: vc
        with (patch.object(bot.C, 'DB_FILE', migrated_db), patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(bot.bot, 'get_guild', return_value=guild),
              patch.object(bot.F, 'send_after_action_card', new=AsyncMock()),
              patch.object(bot, '_send_server_log', new=AsyncMock())):
            assert await bot.delete_game_room(room())
        vc.delete.assert_awaited_once()
        assert reservations.lookup(migrated_db, 1, 'valorant') is None
    asyncio.run(run())


def test_changed_owner_and_unresolved_guard_block_deletion(migrated_db):
    nonce = recorded(migrated_db)
    with sqlite3.connect(migrated_db) as conn:
        conn.execute('UPDATE game_rooms SET owner_id=3 WHERE channel_id=10')
    with pytest.raises(reservations.RoomReservationConflict):
        reservations.record_confirmed_deletion(migrated_db, 1, 'valorant', 10, 2, nonce)
    with sqlite3.connect(migrated_db) as conn:
        conn.execute('UPDATE game_rooms SET owner_id=2 WHERE channel_id=10')
        conn.execute("INSERT INTO game_room_creation_guards VALUES (1,'valorant',?,'dispatching')", (nonce,))
    with pytest.raises(reservations.RoomReservationConflict):
        reservations.inspect_recorded_for_deletion(migrated_db, 1, 'valorant', 10, 2)
    assert reservations.lookup(migrated_db, 1, 'valorant') == ('recorded', nonce, 10)


def test_database_failure_after_discord_success_retains_records(migrated_db):
    async def run():
        nonce = recorded(migrated_db)
        with sqlite3.connect(migrated_db) as conn:
            conn.execute("CREATE TRIGGER deny_intent_delete BEFORE DELETE ON game_room_reservations "
                         "BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
        guild = SimpleNamespace(id=1)
        vc = MagicMock(spec=discord.VoiceChannel)
        vc.id, vc.guild = 10, guild
        vc.delete = AsyncMock()
        guild.get_channel = lambda _: vc
        with (patch.object(bot.C, 'DB_FILE', migrated_db), patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(bot.bot, 'get_guild', return_value=guild)):
            assert not await bot.delete_game_room(room())
        vc.delete.assert_awaited_once()
        assert reservations.lookup(migrated_db, 1, 'valorant') == ('recorded', nonce, 10)
        with sqlite3.connect(migrated_db) as conn:
            assert conn.execute('SELECT COUNT(*) FROM game_rooms').fetchone()[0] == 1
    asyncio.run(run())


def test_guarded_creation_uses_phase8_fence_and_records_room(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1)
        vc = MagicMock(spec=discord.VoiceChannel)
        vc.id, vc.guild = 10, guild
        vc.send = AsyncMock(return_value=SimpleNamespace(id=99))
        guild.get_channel = lambda _: None
        guild.create_voice_channel = AsyncMock(return_value=vc)
        owner = SimpleNamespace(id=2, display_name='Synthetic', mention='owner', voice=None)
        with (sqlite3.connect(migrated_db) as conn,
              patch.object(bot.C, 'DB_FILE', migrated_db), patch.object(bot, '_db', conn),
              patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(bot, '_gr_canonical_game', return_value=('x', 'Valorant')),
              patch.object(bot, '_gr_find_active_game_room', return_value=(None, None)),
              patch.object(bot, '_gr_build_overwrites', return_value={}),
              patch.object(bot, 'find_category', return_value=None),
              patch.object(bot, '_gr_apply_status', new=AsyncMock()),
              patch.object(bot, '_gr_save_preset'), patch.object(bot, '_gr_panel_embed', return_value=discord.Embed())):
            result, error = await bot.create_game_room(guild, owner, 'Valorant', 'x', 'general', auto_move=False)
            assert not error
            assert result['channel_id'] == 10
            row = conn.execute('SELECT state,channel_id FROM game_room_reservations').fetchone()
            assert row == ('recorded', 10)
            assert conn.execute('SELECT COUNT(*) FROM game_room_creation_guards').fetchone()[0] == 0
            assert conn.execute('SELECT COUNT(*) FROM game_rooms').fetchone()[0] == 1
            guild.create_voice_channel.assert_awaited_once()
        bot._GR_COOLDOWN.clear()
    asyncio.run(run())


def test_guarded_creation_timeout_stays_dispatching_and_never_retries(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, create_voice_channel=AsyncMock(side_effect=TimeoutError('synthetic')),
                                get_channel=lambda _: None)
        owner = SimpleNamespace(id=2, display_name='Synthetic', mention='owner', voice=None)
        with (sqlite3.connect(migrated_db) as conn,
              patch.object(bot.C, 'DB_FILE', migrated_db), patch.object(bot, '_db', conn),
              patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(bot, '_gr_canonical_game', return_value=('x', 'Valorant')),
              patch.object(bot, '_gr_find_active_game_room', return_value=(None, None)),
              patch.object(bot, '_gr_build_overwrites', return_value={}),
              patch.object(bot, 'find_category', return_value=None)):
            first, _ = await bot.create_game_room(guild, owner, 'Valorant', 'x', 'general', auto_move=False)
            second, _ = await bot.create_game_room(guild, owner, 'Valorant', 'x', 'general', auto_move=False)
            assert first is None and second is None
            assert conn.execute('SELECT state FROM game_room_reservations').fetchone() == ('reserved',)
            assert conn.execute('SELECT state FROM game_room_creation_guards').fetchone() == ('dispatching',)
            guild.create_voice_channel.assert_awaited_once()
        bot._GR_COOLDOWN.clear()
    asyncio.run(run())



def test_legacy_mode_refuses_migrated_or_partial_schema(migrated_db, tmp_path):
    assert not reservations.legacy_creation_permitted(migrated_db)
    fresh = str(tmp_path / 'legacy.sqlite')
    with sqlite3.connect(fresh):
        pass
    assert reservations.legacy_creation_permitted(fresh)
    with sqlite3.connect(fresh) as conn:
        conn.execute('CREATE TABLE game_room_creation_guards (id INTEGER)')
    assert not reservations.legacy_creation_permitted(fresh)
    with pytest.raises(sqlite3.Error):
        reservations.legacy_creation_permitted(str(tmp_path / 'missing.sqlite'))
    assert not (tmp_path / 'missing.sqlite').exists()


def test_legacy_mode_never_bypasses_migrated_ledger(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, create_voice_channel=AsyncMock())
        owner = SimpleNamespace(id=2)
        with (patch.object(bot.C, 'DB_FILE', migrated_db),
              patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', False)):
            result, error = await bot.create_game_room(guild, owner, 'Valorant', 'x', 'general', auto_move=False)
        assert result is None
        assert 'Guarded reservation mode required' in error
        guild.create_voice_channel.assert_not_awaited()
    asyncio.run(run())


def test_guarded_mode_is_off_without_exact_opt_in():
    import os
    import subprocess
    import sys

    env = {key: value for key, value in os.environ.items() if key != 'GAME_ROOM_RESERVATIONS_ENABLED'}
    for value, expected in ((None, 'False'), ('0', 'False'), ('true', 'False'), ('1', 'True')):
        if value is None:
            env.pop('GAME_ROOM_RESERVATIONS_ENABLED', None)
        else:
            env['GAME_ROOM_RESERVATIONS_ENABLED'] = value
        result = subprocess.run([sys.executable, '-c', 'import config; print(config.GAME_ROOM_RESERVATIONS_ENABLED)'],
                                env=env, text=True, capture_output=True, check=True)
        assert result.stdout.strip() == expected


def test_mode_switch_blocks_legacy_with_unresolved_dispatch(migrated_db):
    async def run():
        nonce = reservations.reserve_reviewed(migrated_db, 1, 'valorant', 2, 1, 25, guarded=True)
        reservations.begin_guarded_create(migrated_db, 1, 'valorant', nonce)
        guild = SimpleNamespace(id=1, create_voice_channel=AsyncMock())
        owner = SimpleNamespace(id=2)
        with (patch.object(bot.C, 'DB_FILE', migrated_db),
              patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', False)):
            result, _ = await bot.create_game_room(guild, owner, 'Valorant', 'x', 'general', auto_move=False)
        assert result is None
        guild.create_voice_channel.assert_not_awaited()
        assert reservations.lookup(migrated_db, 1, 'valorant') == ('reserved', nonce, None)
        with sqlite3.connect(migrated_db) as conn:
            assert conn.execute('SELECT state FROM game_room_creation_guards').fetchone() == ('dispatching',)
    asyncio.run(run())
