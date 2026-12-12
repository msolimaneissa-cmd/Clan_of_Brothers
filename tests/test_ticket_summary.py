"""Staff summary: isolated synthetic database and Discord doubles only."""
import asyncio
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import bot
from db import ticket_summary


@pytest.fixture
def summary_db(tmp_path):
    path = tmp_path / 'summary.sqlite'
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('phase*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text())
        conn.executescript('''
            CREATE TABLE xp (guild_id INTEGER, user_id INTEGER, xp INTEGER);
            CREATE TABLE warnings (guild_id INTEGER, user_id INTEGER);
            CREATE TABLE streamers (guild_id INTEGER, user_id INTEGER);
            INSERT INTO xp VALUES (1, 2, 450), (2, 2, 9999);
            INSERT INTO warnings VALUES (1, 2), (1, 2), (2, 2);
            INSERT INTO streamers VALUES (1, 2);
        ''')
    return str(path)


def test_summary_read_scoped_and_missing_database_fails_closed(summary_db, tmp_path):
    assert ticket_summary.read(summary_db, 1, 2) == (450, 2, True)
    assert ticket_summary.read(summary_db, 1, 3) == (0, 0, False)
    with pytest.raises(sqlite3.Error):
        ticket_summary.read(str(tmp_path / 'missing.sqlite'), 1, 2)
    assert not (tmp_path / 'missing.sqlite').exists()


def test_staff_summary_is_ephemeral_and_rechecks_authorization(summary_db):
    class Member:
        pass

    async def run():
        role = object()
        opener = SimpleNamespace(roles=[role])
        guild = SimpleNamespace(id=1, get_member=lambda uid: opener if uid == 2 else None)
        channel = SimpleNamespace(id=44, guild=guild, topic='ticket|2|support')
        interaction = SimpleNamespace(guild=guild, channel=channel, user=Member(),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        view = bot.TicketCloseView()
        button = next(item for item in view.children if item.custom_id == 'ticket_staff_summary')
        with (patch.object(bot.discord, 'Member', Member), patch.object(bot, 'staff_level', return_value=1),
              patch.object(ticket_summary, 'read') as read):
            await button.callback(interaction)
            read.assert_not_called()
            assert interaction.response.send_message.await_args.kwargs['ephemeral'] is True
            interaction.followup.send.assert_not_awaited()
        interaction.response.send_message.reset_mock()
        with (patch.object(bot.discord, 'Member', Member), patch.object(bot, 'staff_level', return_value=2),
              patch.object(bot, 'get_role', return_value=role), patch.object(bot.C, 'DB_FILE', summary_db)):
            await button.callback(interaction)
            assert interaction.response.defer.await_args.kwargs['ephemeral'] is True
            sent = interaction.followup.send.await_args.kwargs
            assert sent['ephemeral'] is True
            assert [field.value for field in sent['embed'].fields] == [str(bot.level_of(450)), 'نعم | Yes', '2', 'نعم | Yes']
            assert sent['allowed_mentions'].to_dict()['parse'] == []

            channel.topic = 'not-a-ticket|2|support'
            interaction.response.send_message.reset_mock()
            with patch.object(ticket_summary, 'read') as read:
                await button.callback(interaction)
                read.assert_not_called()
                assert interaction.response.send_message.await_args.kwargs['ephemeral'] is True
    asyncio.run(run())


def test_summary_unavailable_and_unknown_verification_are_private(summary_db, tmp_path):
    class Member:
        pass

    async def run():
        guild = SimpleNamespace(id=1, get_member=lambda _: None)
        channel = SimpleNamespace(id=44, guild=guild, topic='ticket|2|support')
        i = SimpleNamespace(guild=guild, channel=channel, user=Member(),
                            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                            followup=SimpleNamespace(send=AsyncMock()))
        button = next(item for item in bot.TicketCloseView().children if item.custom_id == 'ticket_staff_summary')
        with (patch.object(bot.discord, 'Member', Member), patch.object(bot, 'staff_level', return_value=2),
              patch.object(bot, 'get_role', return_value=None), patch.object(bot.C, 'DB_FILE', summary_db)):
            await button.callback(i)
            assert i.followup.send.await_args.kwargs['embed'].fields[1].value == 'غير معروف | Unknown'
            assert i.followup.send.await_args.kwargs['ephemeral'] is True
        i.response.send_message.reset_mock()
        with (patch.object(bot.discord, 'Member', Member), patch.object(bot, 'staff_level', return_value=2),
              patch.object(bot.C, 'DB_FILE', str(tmp_path / 'absent.sqlite'))):
            await button.callback(i)
            assert i.response.send_message.await_args.kwargs['ephemeral'] is True
    asyncio.run(run())


def test_real_staff_level_denies_regular_member_and_accepts_trusted_support(summary_db):
    class Member:
        def __init__(self, guild, user_id, roles):
            self.guild, self.id, self.roles = guild, user_id, roles

    async def run():
        guild = SimpleNamespace(id=1, owner_id=99, get_member=lambda _: None)
        channel = SimpleNamespace(id=44, guild=guild, topic='ticket|2|support')
        user = Member(guild, 3, [])
        interaction = SimpleNamespace(guild=guild, channel=channel, user=user,
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        button = next(item for item in bot.TicketCloseView().children if item.custom_id == 'ticket_staff_summary')
        with (patch.object(bot.discord, 'Member', Member),
              patch.object(bot, '_staff_role_records', return_value={bot.C.SUPPORT_ROLE: 42}),
              patch.object(bot.C, 'OWNER_IDS', set()), patch.object(bot.C, 'DB_FILE', summary_db),
              patch.object(bot, 'get_role', return_value=None), patch.object(ticket_summary, 'read', wraps=ticket_summary.read) as read):
            assert bot.staff_level(user) == 1
            await button.callback(interaction)
            read.assert_not_called()
            assert interaction.response.send_message.await_args.kwargs['ephemeral'] is True
            user.roles = [SimpleNamespace(id=42)]
            assert bot.staff_level(user) == 2
            await button.callback(interaction)
            read.assert_called_once()
            assert interaction.followup.send.await_args.kwargs['ephemeral'] is True
    asyncio.run(run())
