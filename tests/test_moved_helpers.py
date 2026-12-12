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


def test_streamer_fetch_uses_restricted_opener_and_bounded_read():
    async def run():
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b'ok'
        bindings = {'need_level': lambda _: lambda func: func, '_HTTP_UA': {'User-Agent': 'test'},
                    '_MAX_HTTP_BYTES': 4096}
        subsystem = streamers.Streamers(bindings, discord.ui.View, discord.ui.Modal)
        # الجلب الخارجي بيمر عبر فتّاح مقيّد: إعادة توجيه https بنفس المضيف فقط وبحد قفزات.
        assert any(isinstance(handler, streamers._SameOriginHTTPSRedirect)
                   for handler in streamers._FETCH_OPENER.handlers)
        with patch.object(streamers, '_FETCH_OPENER') as opener:
            opener.open.return_value = response
            assert await subsystem.components._fetch_text('https://example.test/path') == 'ok'
        opener.open.assert_called_once()
        response.read.assert_called_once_with(4096)
    asyncio.run(run())
