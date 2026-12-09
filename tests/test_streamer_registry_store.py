"""Streamer registry isolation on synthetic migrated SQLite databases."""
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import bot
from db import schema, streamer_hub_sync, streamer_registry as registry


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text(encoding='utf-8'))
        schema.initialize_schema(conn, bot.C.PLATFORM_META)
        conn.executescript(Path('migrations/phase15_streamer_effect_intents.sql').read_text(encoding='utf-8'))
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

    streamer_role = SimpleNamespace(name=bot.C.STREAMER_ROLE)
    member = SimpleNamespace(display_name='creator', name='creator', roles=[streamer_role])
    role = SimpleNamespace(id=10)
    guild = SimpleNamespace(id=1, roles=[streamer_role], get_member=lambda _: member, get_role=lambda _: None,
                            fetch_member=AsyncMock(return_value=member), fetch_roles=AsyncMock(return_value=[]),
                            create_role=AsyncMock(return_value=role))

    async def create_with_competing_registration(**_kwargs):
        registry.register_role(database, 1, 2, None, 20)
        return role

    guild.create_role.side_effect = create_with_competing_registration
    with (patch.object(bot.C, 'DB_FILE', database),
          patch.object(bot, '_sync_streamer_platform_channels', new=AsyncMock()) as sync):
        result = await bot.create_streamer_hub(guild, 2)
    assert 'غير مؤكدة' in result
    assert registry.follower_role_row(database, 1, 2) is None
    assert streamer_hub_sync.creator_blocked(database, 1, 2)
    sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_role_cache_miss_is_verified_before_creating_a_replacement(database):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    with sqlite3.connect(database) as conn:
        conn.execute(
            "INSERT INTO streamers(guild_id,user_id,followers_role_id,platforms) "
            "VALUES(1,2,10,'{}')",
        )
    role = SimpleNamespace(
        id=10,
        name='💖・محبي-creator-0002｜Fans',
        colour=SimpleNamespace(value=0xE74C3C),
        mentionable=False,
        mention='<@&10>',
        edit=AsyncMock(),
    )
    streamer_role = SimpleNamespace(name=bot.C.STREAMER_ROLE, mention='<@&11>')
    member = SimpleNamespace(
        display_name='creator', name='creator', roles=[streamer_role], mention='<@2>',
    )
    guild = SimpleNamespace(
        id=1, roles=[streamer_role], get_member=lambda _: member, get_role=lambda _: None,
        fetch_member=AsyncMock(return_value=member), fetch_roles=AsyncMock(return_value=[role]),
        create_role=AsyncMock(side_effect=AssertionError('must not duplicate cached role')),
    )
    with (
        patch.object(bot.C, 'DB_FILE', database),
        patch.object(bot, '_sync_streamer_platform_channels', new=AsyncMock(return_value=[])),
        patch.object(bot, 'refresh_streamer_select', new=AsyncMock()),
    ):
        result = await bot.create_streamer_hub(guild, 2)

    assert '✅' in result
    guild.fetch_roles.assert_awaited_once()
    guild.create_role.assert_not_awaited()
    role.edit.assert_not_awaited()
    assert registry.follower_role_row(database, 1, 2) == (10,)
    assert streamer_hub_sync.creator_blocked(database, 1, 2) is False


@pytest.mark.asyncio
async def test_create_fetches_member_before_granting_cached_missing_streamer_role(database):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    cached_member = SimpleNamespace(display_name='creator', name='creator', roles=[])
    fresh_member = SimpleNamespace(
        display_name='creator', name='creator', roles=[], mention='<@2>',
        add_roles=AsyncMock(),
    )
    streamer_role = SimpleNamespace(id=99, name=bot.C.STREAMER_ROLE, mention='<@&99>')
    follower_role = SimpleNamespace(id=10, mention='<@&10>')
    guild = SimpleNamespace(
        id=1, roles=[], get_member=lambda _: cached_member, get_role=lambda _: None,
        fetch_roles=AsyncMock(return_value=[streamer_role]),
        fetch_member=AsyncMock(return_value=fresh_member),
        create_role=AsyncMock(return_value=follower_role),
    )
    with (
        patch.object(bot.C, 'DB_FILE', database),
        patch.object(bot, '_sync_streamer_platform_channels', new=AsyncMock(return_value=[])),
        patch.object(bot, 'refresh_streamer_select', new=AsyncMock()),
    ):
        result = await bot.create_streamer_hub(guild, 2)

    assert '✅' in result
    guild.fetch_member.assert_awaited_once_with(2)
    fresh_member.add_roles.assert_awaited_once_with(streamer_role, reason='اعتماد صانع محتوى')
    assert registry.follower_role_row(database, 1, 2) == (10,)


@pytest.mark.asyncio
async def test_removal_fetches_tracked_follower_role_when_cache_misses(database):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    with sqlite3.connect(database) as conn:
        conn.execute(
            "INSERT INTO streamers(guild_id,user_id,followers_role_id,platforms) "
            "VALUES(1,2,10,'{}')",
        )
    role = SimpleNamespace(id=10, delete=AsyncMock())
    streamer_role = SimpleNamespace(id=99, name=bot.C.STREAMER_ROLE)
    member = SimpleNamespace(roles=[streamer_role], remove_roles=AsyncMock())
    guild = SimpleNamespace(
        id=1, roles=[], get_role=lambda _: None, get_member=lambda _: None,
        fetch_roles=AsyncMock(return_value=[role, streamer_role]),
        fetch_member=AsyncMock(return_value=member),
    )
    with (
        patch.object(bot.C, 'DB_FILE', database),
        patch.object(bot, '_reconcile_streamer_hubs', new=AsyncMock(return_value=(0, 0, []))),
        patch.object(bot, 'refresh_streamer_select', new=AsyncMock()),
    ):
        result = await bot.remove_streamer_hub(guild, 2)

    assert '✅' in result
    guild.fetch_roles.assert_awaited_once()
    guild.fetch_member.assert_awaited_once_with(2)
    role.delete.assert_awaited_once()
    member.remove_roles.assert_awaited_once_with(streamer_role, reason='إزالة اعتماد صانع محتوى')
    assert registry.follower_role_row(database, 1, 2) is None


@pytest.mark.asyncio
async def test_missing_streamer_role_stops_before_any_discord_mutation(database):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    member = SimpleNamespace(display_name='creator', name='creator', roles=[])
    guild = SimpleNamespace(id=1, roles=[], get_member=lambda _: member, get_role=lambda _: None,
                            fetch_roles=AsyncMock(return_value=[]), create_role=AsyncMock())
    with patch.object(bot.C, 'DB_FILE', database):
        result = await bot.create_streamer_hub(guild, 2)
    assert 'رتبة صانع المحتوى غير موجودة' in result
    guild.create_role.assert_not_awaited()
    assert not streamer_hub_sync.creator_blocked(database, 1, 2)
