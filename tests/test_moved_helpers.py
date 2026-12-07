"""Only synthetic SQLite and mocked network are used in these extraction tests."""
import asyncio
import gzip
import sqlite3
from unittest.mock import MagicMock, patch

import discord
import pytest

from cogs import streamers
from db import backup


def test_legacy_backup_refuses_direct_use_without_guard(tmp_path):
    directory = tmp_path / 'backups'
    with pytest.raises(RuntimeError, match='disabled'):
        backup.legacy_snapshot_and_compress(str(directory / 'x.db'), True, str(directory), 7, lambda _: None)
    assert not directory.exists()


def test_legacy_compression_with_synthetic_snapshot_only(tmp_path):
    source = tmp_path / 'source.sqlite'
    directory = tmp_path / 'output'
    target = directory / 'snapshot.db'
    with sqlite3.connect(source) as conn:
        conn.execute('CREATE TABLE fixture (n INTEGER)')
        conn.execute('INSERT INTO fixture VALUES (7)')
    result = backup.legacy_snapshot_and_compress(
        str(target), True, str(directory), 7,
        lambda dest: backup.snapshot(str(source), dest), enabled=True)
    assert result is not None
    assert gzip.decompress(result) == target.read_bytes()
    with sqlite3.connect(target) as conn:
        assert conn.execute('SELECT n FROM fixture').fetchone() == (7,)
    assert source.exists()


def test_streamer_fetch_uses_mocked_urlopen_and_bounded_read():
    async def run():
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b'ok'
        bindings = {'need_level': lambda _: lambda func: func, '_HTTP_UA': {'User-Agent': 'test'},
                    '_MAX_HTTP_BYTES': 4096}
        subsystem = streamers.Streamers(bindings, discord.ui.View, discord.ui.Modal)
        with patch.object(streamers.urllib.request, 'urlopen', return_value=response) as request:
            assert await subsystem.components._fetch_text('https://example.test/path') == 'ok'
        request.assert_called_once()
        response.read.assert_called_once_with(4096)
        assert request.call_args.kwargs['context'] is streamers._TLS
    asyncio.run(run())
