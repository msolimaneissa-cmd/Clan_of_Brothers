"""Cleanup claims against synthetic migrated databases, never live Discord."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import aiohttp
import re
import pytest
from test_room_confirmed_deletion import migrated_db as migrated_db  # noqa: PLC0414
from test_room_confirmed_deletion import recorded

import game_room_reservations as reservations
from db import room_cleanup


def test_claim_blocks_manual_delete_and_new_creations_then_finishes(migrated_db):
    nonce = recorded(migrated_db)
    saved_nonce, attempt = room_cleanup.prepare(migrated_db, 1, 'valorant', 10, 2)
    assert saved_nonce == nonce
    with pytest.raises(reservations.RoomReservationConflict):
        reservations.record_confirmed_deletion(migrated_db, 1, 'valorant', 10, 2, nonce)
    with pytest.raises(reservations.RoomReservationConflict):
        reservations.reserve_reviewed(migrated_db, 1, 'valorant', 3, 1, 25, guarded=True)
    room_cleanup.dispatch(migrated_db, 1, 'valorant', 10, 2, nonce, attempt)
    with pytest.raises(reservations.RoomReservationConflict):
        room_cleanup.dispatch(migrated_db, 1, 'valorant', 10, 2, nonce, attempt)
    room_cleanup.finish(migrated_db, 1, 'valorant', 10, 2, nonce, attempt)
    assert reservations.lookup(migrated_db, 1, 'valorant') is None
    assert not room_cleanup.has_pending(migrated_db, 1, 10)


def test_parallel_claim_and_unknown_outcome_retained(migrated_db):
    nonce = recorded(migrated_db)
    def claim(_):
        try:
            return room_cleanup.prepare(migrated_db, 1, 'valorant', 10, 2)
        except (reservations.RoomReservationConflict, sqlite3.IntegrityError):
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, range(2)))
    successful = [r for r in results if r]
    assert len(successful) == 1
    attempt = successful[0][1]
    room_cleanup.dispatch(migrated_db, 1, 'valorant', 10, 2, nonce, attempt)
    assert room_cleanup.has_pending(migrated_db, 1, 10)
    assert reservations.lookup(migrated_db, 1, 'valorant') == ('recorded', nonce, 10)
    with pytest.raises(reservations.RoomReservationConflict):
        room_cleanup.prepare(migrated_db, 1, 'valorant', 10, 2)


def test_active_reservation_or_missing_schema_fails_closed(migrated_db):
    recorded(migrated_db)
    reservations.reserve(migrated_db, 1, 'minecraft')
    with pytest.raises(reservations.RoomReservationConflict):
        room_cleanup.prepare(migrated_db, 1, 'valorant', 10, 2)
    with sqlite3.connect(migrated_db) as conn:
        conn.execute('DROP TABLE game_room_cleanup_attempts')
    with pytest.raises((sqlite3.Error, reservations.RoomReservationConflict)):
        room_cleanup.prepare(migrated_db, 1, 'valorant', 10, 2)


def test_cleanup_cycle_grace_rejoin_and_timeout(migrated_db):
    import asyncio
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    import discord

    import bot

    async def run():
        nonce = recorded(migrated_db)
        guild = SimpleNamespace(id=1, unavailable=False)
        vc = MagicMock(spec=discord.VoiceChannel)
        vc.id, vc.guild, vc.members, vc.delete = 10, guild, [], AsyncMock()
        guild.get_channel = lambda _: vc
        clock = SimpleNamespace(monotonic=MagicMock(return_value=100.0), time=time.time)
        cleanup = bot._rooms_subsystem.components
        cleanup.clear_cleanup_observations()
        with (patch.object(bot.C, 'DB_FILE', migrated_db), patch.object(bot.C, 'GAME_ROOM_CLEANUP_ENABLED', True),
              patch.object(bot.C, 'GAME_ROOM_CLEANUP_GRACE_SECONDS', 60),
              patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True), patch.object(bot, 'time', clock),
              patch.object(bot.bot, 'get_guild', return_value=guild), patch.object(bot.bot, 'is_ready', return_value=True),
              patch.object(bot.F, 'send_after_action_card', new=AsyncMock()),
              patch.object(bot, '_send_server_log', new=AsyncMock())):
            await cleanup.guarded_cleanup_pass()
            clock.monotonic.return_value = 159
            await cleanup.guarded_cleanup_pass()
            vc.delete.assert_not_awaited()
            vc.members = [SimpleNamespace(id=3)]
            clock.monotonic.return_value = 160
            await cleanup.guarded_cleanup_pass()
            vc.delete.assert_not_awaited()
            vc.members = []
            await cleanup.guarded_cleanup_pass()
            clock.monotonic.return_value = 219
            await cleanup.guarded_cleanup_pass()
            vc.delete.assert_not_awaited()
            clock.monotonic.return_value = 220
            await cleanup.guarded_cleanup_pass()
            vc.delete.assert_awaited_once()
            assert reservations.lookup(migrated_db, 1, 'valorant') is None
            assert not room_cleanup.has_pending(migrated_db, 1, 10)
        assert nonce
        cleanup.clear_cleanup_observations()
    asyncio.run(run())


def test_cleanup_rejoin_during_dispatch_retains_claim_without_delete(migrated_db):
    import asyncio
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    import discord

    import bot

    async def run():
        recorded(migrated_db)
        guild = SimpleNamespace(id=1, unavailable=False)
        vc = MagicMock(spec=discord.VoiceChannel)
        vc.id, vc.guild, vc.members, vc.delete = 10, guild, [], AsyncMock()
        guild.get_channel = lambda _: vc
        clock = SimpleNamespace(monotonic=MagicMock(return_value=100.0), time=time.time)
        cleanup = bot._rooms_subsystem.components
        cleanup.clear_cleanup_observations()
        original = room_cleanup.dispatch
        def rejoin(*args):
            original(*args)
            vc.members = [SimpleNamespace(id=3)]
        with (patch.object(bot.C, 'DB_FILE', migrated_db), patch.object(bot.C, 'GAME_ROOM_CLEANUP_ENABLED', True),
              patch.object(bot.C, 'GAME_ROOM_CLEANUP_GRACE_SECONDS', 60),
              patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True), patch.object(bot, 'time', clock),
              patch.object(bot.bot, 'get_guild', return_value=guild), patch.object(bot.bot, 'is_ready', return_value=True),
              patch.object(room_cleanup, 'dispatch', side_effect=rejoin)):
            await cleanup.guarded_cleanup_pass()
            clock.monotonic.return_value = 160
            await cleanup.guarded_cleanup_pass()
            vc.delete.assert_not_awaited()
            assert room_cleanup.has_pending(migrated_db, 1, 10)
            await cleanup.guarded_cleanup_pass()
            vc.delete.assert_not_awaited()
        cleanup.clear_cleanup_observations()
    asyncio.run(run())


@pytest.mark.parametrize("failure", [TimeoutError, aiohttp.ServerDisconnectedError])
def test_cleanup_discord_timeout_keeps_claim_no_retry(migrated_db, failure):
    import asyncio
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    import discord

    import bot

    async def run():
        recorded(migrated_db)
        guild = SimpleNamespace(id=1, unavailable=False)
        vc = MagicMock(spec=discord.VoiceChannel)
        vc.id, vc.guild, vc.members = 10, guild, []
        vc.delete = AsyncMock(side_effect=failure('synthetic'))
        guild.get_channel = lambda _: vc
        clock = SimpleNamespace(monotonic=MagicMock(return_value=100.0), time=time.time)
        cleanup = bot._rooms_subsystem.components
        cleanup.clear_cleanup_observations()
        with (patch.object(bot.C, 'DB_FILE', migrated_db), patch.object(bot.C, 'GAME_ROOM_CLEANUP_ENABLED', True),
              patch.object(bot.C, 'GAME_ROOM_CLEANUP_GRACE_SECONDS', 60),
              patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True), patch.object(bot, 'time', clock),
              patch.object(bot.bot, 'get_guild', return_value=guild), patch.object(bot.bot, 'is_ready', return_value=True)):
            await cleanup.guarded_cleanup_pass()
            clock.monotonic.return_value = 160
            await cleanup.guarded_cleanup_pass()
            assert room_cleanup.has_pending(migrated_db, 1, 10)
            assert reservations.lookup(migrated_db, 1, 'valorant')[0] == 'recorded'
            await cleanup.guarded_cleanup_pass()
            vc.delete.assert_awaited_once()
        cleanup.clear_cleanup_observations()
    asyncio.run(run())


def test_all_migrations_on_empty_database(tmp_path):
    from pathlib import Path

    migrations = sorted(Path('migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1)))
    assert any(p.name == 'phase9_room_cleanup_lfg.sql' for p in migrations)
    with sqlite3.connect(tmp_path / 'empty.sqlite') as conn:
        # These are pre-existing application tables referenced by phase15 guards.
        conn.executescript('''
            CREATE TABLE streamers (
                guild_id INTEGER, user_id INTEGER, followers_role_id INTEGER, category_id INTEGER,
                ch_live INTEGER, ch_yt INTEGER, ch_fans INTEGER,
                PRIMARY KEY (guild_id,user_id));
            CREATE TABLE streamer_channels (
                guild_id INTEGER, user_id INTEGER, platform TEXT, kind TEXT,
                channel_id INTEGER, active INTEGER,
                PRIMARY KEY (guild_id,user_id,platform,kind));
            CREATE TABLE streamer_platform_state (
                guild_id INTEGER, user_id INTEGER, platform TEXT,
                PRIMARY KEY (guild_id,user_id,platform));
        ''')
        for migration in migrations:
            conn.executescript(migration.read_text(encoding='utf-8'))
        assert conn.execute('PRAGMA integrity_check').fetchone() == ('ok',)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {'game_room_cleanup_attempts', 'lfg_interests', 'lfg_notification_receipts'} <= tables


def test_claim_blocks_stale_room_writes_and_resurrection(migrated_db):
    from unittest.mock import patch

    from test_room_confirmed_deletion import room

    import bot

    nonce = recorded(migrated_db)
    with sqlite3.connect(migrated_db) as conn, patch.object(bot, '_db', conn), patch.object(
        bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True
    ):
        bot._gr_save(room())
        _, attempt = room_cleanup.prepare(migrated_db, 1, 'valorant', 10, 2)
        with pytest.raises(reservations.RoomReservationConflict):
            bot._gr_save(room())
        room_cleanup.dispatch(migrated_db, 1, 'valorant', 10, 2, nonce, attempt)
        room_cleanup.finish(migrated_db, 1, 'valorant', 10, 2, nonce, attempt)
        with pytest.raises(reservations.RoomReservationConflict):
            bot._gr_save(room())
        assert conn.execute('SELECT count(*) FROM game_rooms').fetchone() == (0,)


def test_disconnect_resets_observed_grace(migrated_db):
    import asyncio
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    import discord

    import bot

    async def run():
        recorded(migrated_db)
        guild = SimpleNamespace(id=1, unavailable=False)
        vc = MagicMock(spec=discord.VoiceChannel)
        vc.id, vc.guild, vc.members, vc.delete = 10, guild, [], AsyncMock()
        guild.get_channel = lambda _: vc
        clock = SimpleNamespace(monotonic=MagicMock(return_value=100.0), time=time.time)
        cleanup = bot._rooms_subsystem.components
        cleanup.clear_cleanup_observations()
        with (patch.object(bot.C, 'DB_FILE', migrated_db), patch.object(bot.C, 'GAME_ROOM_CLEANUP_ENABLED', True),
              patch.object(bot.C, 'GAME_ROOM_CLEANUP_GRACE_SECONDS', 60),
              patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True), patch.object(bot, 'time', clock),
              patch.object(bot.bot, 'get_guild', return_value=guild), patch.object(bot.bot, 'is_ready', return_value=True)):
            await cleanup.guarded_cleanup_pass()
            clock.monotonic.return_value = 159
            await bot._rooms_subsystem.on_disconnect()
            await cleanup.guarded_cleanup_pass()
            clock.monotonic.return_value = 160
            await cleanup.guarded_cleanup_pass()
            vc.delete.assert_not_awaited()
            assert not room_cleanup.has_pending(migrated_db, 1, 10)
        cleanup.clear_cleanup_observations()
    asyncio.run(run())
