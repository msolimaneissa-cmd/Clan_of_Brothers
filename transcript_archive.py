"""Bounded, self-contained ticket evidence archives for Discord log channels."""

import asyncio
import io
import json
import re
import zipfile

# Stay below the ordinary Discord upload limit, even with ZIP headers.
MAX_ARCHIVE_BYTES = 7 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 6 * 1024 * 1024
ATTACHMENT_READ_TIMEOUT = 20
ARCHIVE_READ_TIMEOUT = 60
MAX_ATTACHMENTS = 100


async def build_transcript_archive(messages, lines):
    """Return an in-memory ZIP, or fail before publication if evidence cannot be copied.

    Attachment sizes are checked before and after reading; only Discord's own
    attachment reader is used. Stored ZIP entries have generated safe paths.
    """
    attachments = []
    total = 0
    for message_index, message in enumerate(messages):
        for attachment_index, attachment in enumerate(getattr(message, 'attachments', None) or ()):
            size = getattr(attachment, 'size', None)
            if type(size) is not int or size < 0 or size > MAX_ATTACHMENT_BYTES - total:
                raise ValueError('Attachment size unavailable or archive limit exceeded')
            total += size
            attachments.append((message_index, attachment_index, attachment, size))
            if len(attachments) > MAX_ATTACHMENTS:
                raise ValueError('Too many attachments for automatic archival')
    text = ('\n'.join(lines) or '(فارغة)').encode('utf-8')
    if len(text) + total > MAX_ARCHIVE_BYTES:
        raise ValueError('Transcript archive limit exceeded')
    out = io.BytesIO()
    try:
        with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_STORED) as archive:
            archive.writestr('transcript.txt', text)
            manifest = []
            async with asyncio.timeout(ARCHIVE_READ_TIMEOUT):
                for message_index, attachment_index, attachment, size in attachments:
                    data = await asyncio.wait_for(attachment.read(), timeout=ATTACHMENT_READ_TIMEOUT)
                    if not isinstance(data, bytes) or len(data) != size:
                        raise ValueError('Attachment size mismatch')
                    original = str(getattr(attachment, 'filename', 'attachment'))
                    safe = re.sub(r'[^A-Za-z0-9._-]', '_', original)[:100].strip('.').replace('..', '__') or 'attachment'
                    path = f'attachments/{message_index:04d}-{attachment_index:02d}-{safe}'
                    archive.writestr(path, data)
                    manifest.append({'message_index': message_index,
                                     'message_id': getattr(messages[message_index], 'id', None),
                                     'filename': original, 'path': path})
            archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False).encode('utf-8'))
            if out.tell() > MAX_ARCHIVE_BYTES:
                raise ValueError('Transcript archive limit exceeded')
        if out.tell() > MAX_ARCHIVE_BYTES:
            raise ValueError('Transcript archive limit exceeded')
        out.seek(0)
        return out
    except BaseException:
        out.close()
        raise


def format_embed_lines(message):
    """Serialize Discord-provided embed metadata; external image URLs are not copied."""
    return ["  EMBED " + json.dumps(embed.to_dict(), ensure_ascii=False, sort_keys=True)
            for embed in (getattr(message, 'embeds', None) or ())]
