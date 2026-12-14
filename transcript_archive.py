"""Bounded, self-contained ticket evidence archives for Discord log channels."""

import asyncio
import io
import json
import logging
import re
import zipfile

import aiohttp

log = logging.getLogger(__name__)

# Stay below the ordinary Discord upload limit, even with ZIP headers.
MAX_ARCHIVE_BYTES = 7 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 6 * 1024 * 1024
ATTACHMENT_READ_TIMEOUT = 20
ARCHIVE_READ_TIMEOUT = 60
MAX_ATTACHMENTS = 100
# [إصلاح البند 13] الأرشفة تتقسم لأجزاء محدودة بدل رفض السجلات الأكبر:
# كل جزء يحترم نفس الحدود أعلاه، وإجمالي الأجزاء محدود كي يبقى الحمل ذا حدود.
MAX_ARCHIVE_PARTS = 4
TRANSCRIPT_PART_MESSAGES = 500
# [إصلاح تقسيم الأرشيف] ميزانية الجزء تحسب النص المتراكم أيضًا، لا المرفقات فقط:
# الهامش يغطي رؤوس ZIP وmanifest.json وفروق الانضمام بـ '\n' بين المجموعات،
# كي ينجح build_transcript_archive لكل جزء دائمًا بعد نجاح القسمة.
_SPLIT_HEADROOM_BYTES = 128 * 1024
_PART_BUDGET_BYTES = MAX_ARCHIVE_BYTES - _SPLIT_HEADROOM_BYTES


async def build_transcript_archive(messages, lines):
    """Return an in-memory ZIP, or fail before publication if evidence cannot be copied.

    Attachment sizes are checked before and after reading; real Discord CDN
    attachments are downloaded through a strictly bounded incremental reader.
    Stored ZIP entries have generated safe paths.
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
                    data = await _read_attachment_bounded(attachment, size)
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


async def _read_attachment_bounded(attachment, size):
    """[إصلاح البند 14] قراءة المرفق بسقف ذاكرة فعلي.

    المرفق الحقيقي من ديسكورد يُنزّل تدفقيًا عبر aiohttp مع حد صارم:
    أول بايت يتجاوز الحجم المعلن يُقطع التنزيل فورًا (فشل مغلق — لا رجوع).
    فشل الشبكة/CDN العابر يرجع لقارئ ديسكورد القياسي مع التحقق بعد القراءة
    (نفس ضمان الحجم القديم)، وكذلك المرفقات غير القياسية (بلا URL صالح).
    """
    url = getattr(attachment, 'url', None)
    if isinstance(url, str) and url.startswith(('http://', 'https://')):
        try:
            timeout = aiohttp.ClientTimeout(total=ATTACHMENT_READ_TIMEOUT)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as response:
                    response.raise_for_status()
                    chunks = []
                    received = 0
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        received += len(chunk)
                        if received > size:
                            raise ValueError('Attachment exceeded declared size during download')
                        chunks.append(chunk)
                    return b''.join(chunks)
        except ValueError:
            raise                      # انتهاك الحجم: فشل مغلق لا يُتجاوز
        except Exception:
            # فشل شبكي/CDN: القارئ القياسي مع فحص الحجم بعد القراءة يبقى آمنًا.
            log.warning("Bounded attachment fetch failed; falling back to the standard reader",
                        exc_info=True)
    return await asyncio.wait_for(attachment.read(), timeout=ATTACHMENT_READ_TIMEOUT)


def split_transcript_parts(messages, line_groups):
    """[إصلاح البند 13] قسّم (رسائل + سطورها) إلى أجزاء تحترم كل حدود الأرشفة.

    كل جزء يحمل حتى TRANSCRIPT_PART_MESSAGES رسالة ويحترم حدود المرفقات
    والنص والحجم. [إصلاح تقسيم الأرشيف] الميزانية تجمع النص المتراكم للجزء
    الحالي (cur_text_bytes) مع بايتات المرفقات — القسمة القديمة كانت تُحسب
    نص الرسالة الحالية فقط، فتتضخم الواحدة حتى يرفض بناؤها بدل تقسيمها.
    مرفق/رسالة واحدة تتجاوز الميزانية يرفض القسمة كلها (فشل آمن يُبقي القناة
    للمراجعة اليدوية). عدد الأجزاء محدود بـ MAX_ARCHIVE_PARTS.
    """
    if len(messages) != len(line_groups):
        raise ValueError('Message/line group count mismatch')
    parts = []
    cur_messages = []
    cur_lines = []
    cur_att_count = 0
    cur_att_bytes = 0
    cur_text_bytes = 0

    def _flush():
        nonlocal cur_messages, cur_lines, cur_att_count, cur_att_bytes, cur_text_bytes
        if cur_messages:
            parts.append((cur_messages, cur_lines))
        cur_messages = []
        cur_lines = []
        cur_att_count = 0
        cur_att_bytes = 0
        cur_text_bytes = 0

    for message, group in zip(messages, line_groups):
        attachments = list(getattr(message, 'attachments', None) or ())
        group_bytes = len(('\n'.join(group) + '\n').encode('utf-8'))
        message_att_bytes = 0
        for attachment in attachments:
            size = getattr(attachment, 'size', None)
            if type(size) is not int or size < 0:
                raise ValueError('Attachment size unavailable')
            if size > MAX_ATTACHMENT_BYTES:
                raise ValueError('Single attachment exceeds archive limit')
            message_att_bytes += size
        # عنصر واحد لا يُقسَّم أكثر: تجاوز ميزانية الجزء كاملًا = فشل مغلق صريح.
        if group_bytes + message_att_bytes > _PART_BUDGET_BYTES:
            raise ValueError('Single message exceeds the archive part budget')
        if cur_messages and (
                cur_att_count + len(attachments) > MAX_ATTACHMENTS
                or cur_att_bytes + message_att_bytes > MAX_ATTACHMENT_BYTES
                or cur_text_bytes + cur_att_bytes + group_bytes + message_att_bytes
                > _PART_BUDGET_BYTES
                or len(cur_messages) >= TRANSCRIPT_PART_MESSAGES):
            _flush()
        cur_messages.append(message)
        cur_lines.extend(group)
        cur_text_bytes += group_bytes
        cur_att_count += len(attachments)
        cur_att_bytes += message_att_bytes
    _flush()
    if not parts:
        parts = [([], [])]
    if len(parts) > MAX_ARCHIVE_PARTS:
        raise ValueError('Transcript exceeds the bounded part limit; manual archival required')
    return parts


async def build_transcript_archives(messages, line_groups):
    """ابنِ قائمة أرشيفات ZIP محدودة الأبعاد (جزء أو أكثر) بترتيب زمني.

    تفشل بالكامل قبل أي نشر إذا لم يمكن إقامة كل جزء ضمن الحدود.
    """
    parts = split_transcript_parts(messages, line_groups)
    return [await build_transcript_archive(part_messages, part_lines)
            for part_messages, part_lines in parts]
