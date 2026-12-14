"""Bounded MVP audit uses synthetic migrated SQLite only."""
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import bot
from db import mvp_audit, schema


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text(encoding='utf-8'))
        schema.initialize_schema(conn, bot.C.PLATFORM_META)
        for guild, key, state, attempted in [(1, 'a', 'sending', 1), (1, 'b', 'pending', 1),
                                              (1, 'c', 'pending', None), (2, 'd', 'sending', 1)]:
            conn.execute('INSERT INTO mvp_period_runs(guild_id,period_kind,period_key,winner_id,points,'
                         'announcement_channel_id,status,send_attempted_at,created_at,updated_at) '
                         'VALUES(?,\'weekly\',?,2,3,4,?,?,1,1)', (guild, key, state, attempted))
    return path


def test_cases_are_guild_scoped_bounded_and_read_only(database):
    assert [row[1] for row in mvp_audit.pending_cases(database, 1)[0]] == ['a', 'b']
    rows, truncated = mvp_audit.pending_cases(database, 1, 1)
    assert len(rows) == 1 and truncated
    assert [row[1] for row in mvp_audit.pending_cases(database, 2)[0]] == ['d']
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM mvp_period_runs WHERE status='sending'").fetchone() == (2,)


def test_missing_db_and_schema_fail(database, tmp_path):
    missing = str(tmp_path / 'missing')
    with pytest.raises(sqlite3.OperationalError):
        mvp_audit.pending_cases(missing, 1)
    assert not Path(missing).exists()
    with sqlite3.connect(database) as conn:
        conn.execute('DROP TABLE mvp_period_runs')
    with pytest.raises(sqlite3.OperationalError):
        mvp_audit.pending_cases(database, 1)


@pytest.mark.asyncio
async def test_preview_is_private_and_does_not_reconcile(database):
    interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                  response=SimpleNamespace(defer=AsyncMock()),
                                  followup=SimpleNamespace(send=AsyncMock()))
    with patch.object(bot.C, 'DB_FILE', database):
        await bot.update_cmd.callback(interaction, scope='preview_mvp')
    message = interaction.followup.send.await_args.args[0]
    assert 'weekly' in message and 'لا توجد أداة تسوية' in message
    assert interaction.followup.send.await_args.kwargs['ephemeral']
    assert not interaction.followup.send.await_args.kwargs['allowed_mentions'].everyone
