"""Streamer registry isolation on synthetic migrated SQLite databases."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import bot
from db import schema, streamer_registry as registry


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('*.sql')):
            conn.executescript(migration.read_text(encoding='utf-8'))
        schema.initialize_schema(conn, bot.C.PLATFORM_META)
    return path


def test_concurrent_role_registration_compare_and_set(database):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda role: registry.register_role(database, 1, 2, None, role), (10, 20)))
    assert sorted(results) == [False, True]
    role = registry.follower_role_row(database, 1, 2)
    assert role in ((10,), (20,))
    assert registry.register_role(database, 1, 2, None, role[0])
    assert not registry.register_role(database, 1, 2, None, 30)


def test_theme_and_role_writes_preserve_other_fields_and_missing_accounts(database):
    assert not registry.set_theme(database, 1, 2, 'dark')
    assert registry.register_role(database, 1, 2, None, 10)
    with sqlite3.connect(database) as conn:
        conn.execute('UPDATE streamers SET platforms=? WHERE guild_id=1 AND user_id=2', ('{"twitch":"x"}',))
    assert registry.set_theme(database, 1, 2, 'dark')
    assert registry.theme_row(database, 1, 2) == ('dark',)
    assert registry.platform_row(database, 1, 2) == ('{"twitch":"x"}',)
    assert registry.register_role(database, 1, 2, (10,), 20)
    assert registry.theme_row(database, 1, 2) == ('dark',)


def test_trigger_failure_rolls_back_and_missing_db_is_not_created(database, tmp_path):
    assert registry.register_role(database, 1, 2, None, 10)
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TRIGGER fail_registry BEFORE UPDATE ON streamers "
                     "BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError):
        registry.set_theme(database, 1, 2, 'dark')
    with pytest.raises(sqlite3.IntegrityError):
        registry.register_role(database, 1, 2, (10,), 20)
    assert registry.follower_role_row(database, 1, 2) == (10,)
    missing = str(tmp_path / 'missing.sqlite')
    with pytest.raises(sqlite3.OperationalError):
        registry.platform_row(missing, 1, 2)
    assert not Path(missing).exists()


def test_deleted_account_not_resurrected_by_stale_update(database):
    registry.register_role(database, 1, 2, None, 10)
    with sqlite3.connect(database) as conn:
        conn.execute('DELETE FROM streamers WHERE guild_id=1 AND user_id=2')
    assert not registry.register_role(database, 1, 2, (10,), 20)
    assert not registry.set_theme(database, 1, 2, 'dark')
    assert registry.follower_role_row(database, 1, 2) is None


@pytest.mark.asyncio
async def test_role_conflict_stops_before_followup_discord_actions(database):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    member = SimpleNamespace(display_name='creator', name='creator', roles=[])
    role = SimpleNamespace(id=10)
    guild = SimpleNamespace(id=1, get_member=lambda _: member, get_role=lambda _: None,
                            create_role=AsyncMock(return_value=role))

    async def create_with_competing_registration(**_kwargs):
        registry.register_role(database, 1, 2, None, 20)
        return role

    guild.create_role.side_effect = create_with_competing_registration
    with (patch.object(bot.C, 'DB_FILE', database),
          patch.object(bot, '_sync_streamer_platform_channels', new=AsyncMock()) as sync):
        result = await bot.create_streamer_hub(guild, 2)
    assert 'review role' in result
    assert registry.follower_role_row(database, 1, 2) == (20,)
    sync.assert_not_awaited()
