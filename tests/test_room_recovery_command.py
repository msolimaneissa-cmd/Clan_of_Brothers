"""Offline SQLite and Discord doubles; no live operations."""
import asyncio
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import re
import pytest

import bot
import game_room_reservations as reservations


class FakeMember:
    def __init__(self, uid, admin=True):
        self.id = uid
        self.guild_permissions = SimpleNamespace(administrator=admin)


class FakeVoice:
    def __init__(self, guild, name):
        self.guild, self.name = guild, name


class FakeStage(FakeVoice):
    pass


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        migrations = Path(__file__).resolve().parents[1] / 'migrations'
        for script in sorted(migrations.glob('phase*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if script.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(script.read_text())
        conn.execute('CREATE TABLE game_rooms (guild_id INTEGER, channel_id INTEGER, owner_id INTEGER, game TEXT)')
    return path


def setup_intent(path, *, stale=True, guarded=True):
    nonce = reservations.reserve_reviewed(path, 1, 'valorant', 2, 1, 10, guarded=guarded)
    if stale:
        with sqlite3.connect(path) as conn:
            conn.execute('UPDATE game_room_reservations SET updated_at=?', (time.time() - 600,))
    return nonce


def make_interaction(channels=None):
    guild = SimpleNamespace(id=1, owner_id=10, me=SimpleNamespace(guild_permissions=SimpleNamespace(administrator=True)))
    guild.fetch_channels = AsyncMock(return_value=channels or [])
    i = SimpleNamespace(guild=guild, user=FakeMember(10), response=SimpleNamespace(defer=AsyncMock(),
                        send_message=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
    return i


def run_command(path, i):
    async def run():
        with (patch.object(bot.C, 'DB_FILE', path), patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(bot.discord, 'Member', FakeMember), patch.object(bot.discord, 'VoiceChannel', FakeVoice),
              patch.object(bot.discord, 'StageChannel', FakeStage)):
            await bot.game_room_recover_cmd.callback(i, 'valorant', 'operator verified')
            view = i.followup.send.await_args.kwargs.get('view')
            if view:
                confirm = make_interaction(await i.guild.fetch_channels())
                await view.confirm.callback(confirm)
                return confirm
    return asyncio.run(run())


def test_stale_prepared_recovery_checks_live_and_audits(db_path):
    setup_intent(db_path)
    i = make_interaction()
    confirm = run_command(db_path, i)
    assert confirm is not None and 'تم تحرير الحجز' in confirm.followup.send.await_args.args[0]
    i.guild.fetch_channels.assert_awaited()
    confirm.guild.fetch_channels.assert_awaited_once()
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT count(*) FROM game_room_reservations').fetchone() == (0,)
        assert c.execute('SELECT count(*) FROM game_room_owner_reservations').fetchone() == (0,)
        assert c.execute('SELECT game_id,owner_id,operator_id,reason FROM game_room_recovery_audit').fetchone() == (
            'valorant', 2, 10, 'operator verified')


def test_recent_lock_refused(db_path):
    setup_intent(db_path, stale=False)
    i = make_interaction()
    assert run_command(db_path, i) is None
    assert 'لا توجد حالة قابلة للاستعادة' in i.followup.send.await_args.args[0]
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT count(*) FROM game_room_reservations').fetchone() == (1,)
        assert c.execute('SELECT count(*) FROM game_room_recovery_audit').fetchone() == (0,)


def test_existing_matching_live_channel_refused(db_path):
    setup_intent(db_path)
    i = make_interaction()
    i.guild.fetch_channels.return_value = [FakeVoice(i.guild, '🎯・𝗩𝗮𝗹𝗼𝗿𝗮𝗻𝘁 ｜ عام')]
    assert run_command(db_path, i) is None
    assert 'روم مطابقة موجودة' in i.followup.send.await_args.args[0]
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT count(*) FROM game_room_reservations').fetchone() == (1,)
        assert c.execute('SELECT count(*) FROM game_room_recovery_audit').fetchone() == (0,)


def test_dispatched_or_legacy_intents_never_released_by_operator(db_path):
    nonce = setup_intent(db_path)
    reservations.begin_guarded_create(db_path, 1, 'valorant', nonce)
    with pytest.raises(reservations.RoomReservationConflict):
        reservations.recovery_preview(db_path, 1, 'valorant')
    with sqlite3.connect(db_path) as c:
        c.execute('DELETE FROM game_room_creation_guards')
    with pytest.raises(reservations.RoomReservationConflict):
        reservations.recovery_preview(db_path, 1, 'valorant')


def test_recover_vs_dispatch_are_mutually_exclusive(db_path):
    nonce = setup_intent(db_path)
    owner, _, timestamp = reservations.recovery_preview(db_path, 1, 'valorant')
    def dispatch():
        try:
            reservations.begin_guarded_create(db_path, 1, 'valorant', nonce)
            return 'dispatch'
        except reservations.RoomReservationConflict:
            return 'blocked'
    def recover():
        try:
            reservations.recover_guarded(db_path, 1, 'valorant', owner, nonce, timestamp, 10, 'reviewed')
            return 'recover'
        except reservations.RoomReservationConflict:
            return 'blocked'
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(dispatch), pool.submit(recover)
        assert sorted((a.result(), b.result())) in (['blocked', 'dispatch'], ['blocked', 'recover'])


def test_confirmation_rechecks_live_channel_and_permission(db_path):
    async def run():
        setup_intent(db_path)
        i = make_interaction()
        with (patch.object(bot.C, 'DB_FILE', db_path), patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(bot.discord, 'Member', FakeMember), patch.object(bot.discord, 'VoiceChannel', FakeVoice),
              patch.object(bot.discord, 'StageChannel', FakeStage)):
            await bot.game_room_recover_cmd.callback(i, 'valorant', 'reviewed')
            view = i.followup.send.await_args.kwargs['view']
            confirm = make_interaction()
            confirm.guild.fetch_channels.return_value = [FakeVoice(confirm.guild, 'Valorant')]
            await view.confirm.callback(confirm)
            assert 'روم مطابقة موجودة' in confirm.followup.send.await_args.args[0]
        with sqlite3.connect(db_path) as c:
            assert c.execute('SELECT count(*) FROM game_room_recovery_audit').fetchone() == (0,)
            assert c.execute('SELECT count(*) FROM game_room_reservations').fetchone() == (1,)
    asyncio.run(run())


def test_recovery_audit_failure_rolls_back_everything(db_path):
    nonce = setup_intent(db_path)
    owner, _, stamp = reservations.recovery_preview(db_path, 1, 'valorant')
    with sqlite3.connect(db_path) as c:
        c.execute("CREATE TRIGGER deny_audit BEFORE INSERT ON game_room_recovery_audit "
                  "BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        reservations.recover_guarded(db_path, 1, 'valorant', owner, nonce, stamp, 10, 'reviewed')
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT count(*) FROM game_room_reservations').fetchone() == (1,)
        assert c.execute('SELECT count(*) FROM game_room_owner_reservations').fetchone() == (1,)
        assert c.execute('SELECT state FROM game_room_creation_guards').fetchone() == ('prepared',)


def test_guard_disabled_and_unauthorized_never_inspect_or_release(db_path):
    async def run():
        setup_intent(db_path)
        i = make_interaction()
        with patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', False):
            await bot.game_room_recover_cmd.callback(i, 'valorant', 'reviewed')
        i.guild.fetch_channels.assert_not_awaited()
        assert 'وضع الحجز الآمن معطّل' in i.response.send_message.await_args.args[0]
        i = make_interaction()
        i.user = FakeMember(11, admin=False)
        with (patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True), patch.object(bot.discord, 'Member', FakeMember),
              patch.object(bot, 'staff_level', return_value=1)):
            await bot.game_room_recover_cmd.callback(i, 'valorant', 'reviewed')
        i.guild.fetch_channels.assert_not_awaited()
        assert 'للمالك أو الأدمن المعتمد فقط' in i.response.send_message.await_args.args[0]
    asyncio.run(run())


def test_recorded_channel_is_reported_even_if_renamed(db_path):
    setup_intent(db_path)
    with sqlite3.connect(db_path) as c:
        c.execute("UPDATE game_room_reservations SET state='recorded',channel_id=42")
    i = make_interaction()
    channel = FakeVoice(i.guild, 'renamed-room')
    channel.id = 42
    i.guild.fetch_channels.return_value = [channel]
    assert run_command(db_path, i) is None
    assert 'روم مطابقة موجودة' in i.followup.send.await_args.args[0]


def test_confirm_rejects_revoked_authorization_after_live_scan(db_path):
    async def run():
        setup_intent(db_path)
        i = make_interaction()
        with (patch.object(bot.C, 'DB_FILE', db_path), patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(bot.discord, 'Member', FakeMember), patch.object(bot.discord, 'VoiceChannel', FakeVoice),
              patch.object(bot.discord, 'StageChannel', FakeStage), patch.object(bot, 'staff_level', return_value=4)):
            await bot.game_room_recover_cmd.callback(i, 'valorant', 'reviewed')
            view = i.followup.send.await_args.kwargs['view']
            confirm = make_interaction()
            confirm.guild.owner_id = 99
            async def revoked():
                confirm.user.guild_permissions.administrator = False
                return []
            confirm.guild.fetch_channels = AsyncMock(side_effect=revoked)
            await view.confirm.callback(confirm)
            assert 'صلاحيتك أو التأكيد تغيّر' in confirm.followup.send.await_args.args[0]
        with sqlite3.connect(db_path) as c:
            assert c.execute('SELECT count(*) FROM game_room_recovery_audit').fetchone() == (0,)
            assert c.execute('SELECT count(*) FROM game_room_reservations').fetchone() == (1,)
    asyncio.run(run())


def test_missing_guard_migration_fails_closed(db_path):
    with sqlite3.connect(db_path) as c:
        c.execute('DROP TABLE game_room_creation_guards')
    with pytest.raises(sqlite3.OperationalError):
        reservations.reserve_reviewed(db_path, 1, 'valorant', 2, 1, 10, guarded=True)
    with sqlite3.connect(db_path) as c:
        assert c.execute('SELECT count(*) FROM game_room_reservations').fetchone() == (0,)
        assert c.execute('SELECT count(*) FROM game_room_owner_reservations').fetchone() == (0,)


def test_legacy_release_cannot_bypass_prepared_guard(db_path):
    nonce = setup_intent(db_path)
    with pytest.raises(reservations.RoomReservationConflict, match='guarded recovery'):
        reservations.release_after_verified_absence(db_path, 1, 'valorant', 2, nonce)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute('SELECT count(*) FROM game_room_reservations').fetchone() == (1,)
