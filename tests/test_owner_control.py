"""Owner control: synthetic identities, no Discord or production DB."""
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot
from db import control_access, schema


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('*.sql')):
            conn.executescript(migration.read_text(encoding='utf-8'))
        schema.initialize_schema(conn, bot.C.PLATFORM_META)
        conn.execute('INSERT INTO trusted_staff_roles(guild_id,role_name,role_id) VALUES(?,?,?)',
                     (1, bot.C.FOUNDER_ROLE, 42))
    return path


def member(uid, roles=()):
    item = MagicMock(spec=discord.Member)
    item.id = uid
    item.bot = False
    item.guild = SimpleNamespace(id=1)
    item.roles = [SimpleNamespace(id=role) for role in roles]
    return item


def interaction(user, guild=None):
    return SimpleNamespace(guild=guild or SimpleNamespace(id=1, owner_id=100), user=user,
                           response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


@pytest.mark.asyncio
async def test_owner_and_recorded_founder_only(database):
    check = bot._admin_subsystem.components.control_authorized
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [101])):
        assert await check(interaction(member(100)))
        assert await check(interaction(member(101)))
        assert await check(interaction(member(102, [42])))
        assert not await check(interaction(member(103, [43])))
        assert not await check(interaction(member(102, [42]), SimpleNamespace(id=2, owner_id=100)))
        assert not await check(interaction(member(102, [42])), requester_id=99)
        assert not await check(interaction(SimpleNamespace(id=100, roles=[], bot=False)))


@pytest.mark.asyncio
async def test_missing_database_does_not_authorize_fake_founder(tmp_path):
    path = str(tmp_path / 'missing')
    with (patch.object(bot.C, 'DB_FILE', path), patch.object(bot.C, 'OWNER_IDS', [])):
        assert not await bot._admin_subsystem.components.control_authorized(interaction(member(102, [42])))
    assert not Path(path).exists()


@pytest.mark.asyncio
async def test_command_and_button_recheck_authorization(database):
    cmd = bot._admin_subsystem.components.control_cmd
    view_cls = bot._admin_subsystem.components.OwnerControlView
    i = interaction(member(102, [42]))
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await cmd.callback(i)
        assert i.response.send_message.await_args.kwargs['ephemeral']
        view = i.response.send_message.await_args.kwargs['view']
        assert isinstance(view, view_cls)
        i.user.roles = []
        assert not await view.interaction_check(i)
        assert 'Owner only' in i.response.send_message.await_args.args[0]
        button = view.children[0]
        i.response.send_message.reset_mock()
        await button.callback(i)
        i.response.defer.assert_not_awaited()
        assert 'Owner only' in i.response.send_message.await_args.args[0]


def test_role_lookup_is_guild_scoped(database):
    assert control_access.founder_role_id(database, 1, bot.C.FOUNDER_ROLE) == 42
    assert control_access.founder_role_id(database, 2, bot.C.FOUNDER_ROLE) is None
    assert bot.bot.tree.get_command('control') is bot.control_cmd
