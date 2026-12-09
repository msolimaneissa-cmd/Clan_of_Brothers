"""Receipts are private, bounded, read-only and use the phase 1–8 schema."""
import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import re
import pytest
from discord.ext import commands

import config as C
from cogs.social import Social
from db import receipts


@pytest.fixture
def migrated_db(tmp_path):
    path = tmp_path / 'synthetic.sqlite'
    migrations = sorted(Path('migrations').glob('phase*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1)))
    assert {path.name.split('_', 1)[0] for path in migrations} >= {f'phase{i}' for i in range(1, 9)}
    with sqlite3.connect(path) as db:
        for migration in migrations:
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            db.executescript(migration.read_text())
        db.executemany('INSERT INTO gift_transfers VALUES (?,?,?,?,?,?,?)', [
            (1, 10, 2, 3, 100, 95, '2030-01-01'),
            (1, 11, 3, 2, 200, 190, '2030-01-01'),
            (1, 12, 3, 4, 300, 285, '2030-01-01'),
            (2, 13, 2, 3, 400, 380, '2030-01-01'),
        ])
        db.executemany('INSERT INTO cosmetic_purchase_receipts VALUES (?,?,?,?,?,?,?)', [
            (1, 20, 2, 'title', '@everyone', 50, None),
            (1, 21, 3, 'shield', '', 75, 1),
            (2, 22, 2, 'frame', 'gold', 200, None),
        ])
    return str(path)


def test_recent_scopes_identity_sorts_and_does_not_change_db(migrated_db):
    with sqlite3.connect(migrated_db) as db:
        before = list(db.iterdump())
    assert receipts.recent(migrated_db, 1, 2) == [(20, 'purchase', 50), (11, 'received', 190), (10, 'sent', 100)]
    assert receipts.recent(migrated_db, 1, 2, 1) == [(20, 'purchase', 50)]
    assert receipts.recent(migrated_db, 1, 9) == []
    with sqlite3.connect(migrated_db) as db:
        assert list(db.iterdump()) == before


def test_missing_database_or_tables_fail_without_creating(tmp_path):
    path = tmp_path / 'missing.sqlite'
    with pytest.raises(sqlite3.Error):
        receipts.recent(str(path), 1, 2)
    assert not path.exists()
    with sqlite3.connect(path):
        pass
    with pytest.raises(sqlite3.Error):
        receipts.recent(str(path), 1, 2)
    with pytest.raises(ValueError):
        receipts.recent(str(path), 1, 2, 21)


def test_malformed_amount_fails_closed(migrated_db):
    with sqlite3.connect(migrated_db) as db:
        db.execute("UPDATE gift_transfers SET amount='bad' WHERE interaction_id=10")
    with pytest.raises(ValueError):
        receipts.recent(migrated_db, 1, 2)


def test_command_is_ephemeral_personal_and_handles_missing_schema(migrated_db, tmp_path):
    async def run():
        bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        registration_db = sqlite3.connect(':memory:')
        try:
            Social(bot, registration_db, {}, discord.ui.View, discord.ui.Modal)
            command = bot.tree.get_command('receipts')
            assert command.guild_only
            assert list(command.parameters) == []
            interaction = SimpleNamespace(guild_id=1, user=SimpleNamespace(id=2),
                                          response=SimpleNamespace(defer=AsyncMock()),
                                          followup=SimpleNamespace(send=AsyncMock()))
            with patch.object(C, 'DB_FILE', migrated_db):
                await command.callback(interaction)
            interaction.response.defer.assert_awaited_once()
            text = interaction.followup.send.await_args.args[0]
            assert '190 XP' in text and '100 XP' in text and '50 XP' in text
            assert '@everyone' not in text and '400 XP' not in text
            assert interaction.followup.send.await_args.kwargs['ephemeral']
            assert not interaction.followup.send.await_args.kwargs['allowed_mentions'].everyone
            with patch.object(C, 'DB_FILE', str(tmp_path / 'missing.sqlite')):
                await command.callback(interaction)
            assert 'unavailable' in interaction.followup.send.await_args.args[0]
        finally:
            registration_db.close()
            await bot.close()
    asyncio.run(run())
