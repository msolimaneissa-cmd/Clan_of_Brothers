"""Only synthetic SQLite and mocked network are used in these extraction tests."""
import asyncio
from unittest.mock import MagicMock, patch

import discord

from cogs import streamers
from db import backup


def test_legacy_plaintext_helper_was_removed():
    # إصلاح L39: المساعد القديم للنسخ النصية كان ميتًا وغير قابل للوصول؛ حُذف
    # وما عدا ذلك دليل على زوال الرمز من الوحدة نهائيًا.
    assert not hasattr(backup, 'legacy_snapshot_and_compress')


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
