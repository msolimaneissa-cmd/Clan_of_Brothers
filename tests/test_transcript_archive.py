import asyncio
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest

import transcript_archive as archive
from cogs import shop, tickets


def test_archive_copies_attachment_bytes_and_safe_paths():
    async def run():
        attachment = SimpleNamespace(size=4, filename='../../proof.png', read=AsyncMock(return_value=b'test'))
        messages = [SimpleNamespace(attachments=[attachment])]
        with await archive.build_transcript_archive(messages, ['evidence']) as buf:
            with zipfile.ZipFile(buf) as result:
                assert result.read('transcript.txt') == b'evidence'
                manifest = json.loads(result.read('manifest.json'))
                path = manifest[0]['path']
                assert '..' not in path and path.startswith('attachments/')
                assert manifest[0]['filename'] == '../../proof.png'
                assert result.read(path) == b'test'
        attachment.read.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize('size,data', [(4, b'bad'), (-1, b''), (archive.MAX_ATTACHMENT_BYTES + 1, b'')])
def test_invalid_attachment_fails_closed(size, data):
    async def run():
        attachment = SimpleNamespace(size=size, filename='x', read=AsyncMock(return_value=data))
        with pytest.raises(ValueError):
            await archive.build_transcript_archive([SimpleNamespace(attachments=[attachment])], ['text'])
        if size < 0 or size > archive.MAX_ATTACHMENT_BYTES:
            attachment.read.assert_not_awaited()
    asyncio.run(run())


def test_attachment_failure_and_count_limit():
    async def run():
        failed = SimpleNamespace(size=1, filename='x', read=AsyncMock(side_effect=OSError('missing')))
        with pytest.raises(OSError):
            await archive.build_transcript_archive([SimpleNamespace(attachments=[failed])], ['text'])
        small = SimpleNamespace(size=0, filename='x', read=AsyncMock(return_value=b''))
        with patch.object(archive, 'MAX_ATTACHMENTS', 1), pytest.raises(ValueError, match='Too many'):
            await archive.build_transcript_archive([SimpleNamespace(attachments=[small, small])], ['text'])
        small.read.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize('module', [shop, tickets])
def test_embed_contents_in_transcript(module):
    message = SimpleNamespace(created_at=discord.utils.utcnow(), author='user', content='', attachments=[],
                              embeds=[discord.Embed(title='Payment', description='Evidence')])
    content = '\n'.join(module._format_transcript_lines([message]))
    assert 'Payment' in content and 'Evidence' in content
