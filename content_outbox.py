"""Proposed content outbox: DB-only primitives; no publisher is enabled here.

A reservation remains unresolved across crashes. An expired lease never permits
an automatic resend: only explicit review can reconcile an unknown result. The
schema migration is intentionally manual and not invoked by importing this file.
"""
import os
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from urllib.parse import quote


class OutboxConflict(RuntimeError):
    """An existing or changed intent requires manual review."""


def _connection(path):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=rw'
    return sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)


def _key(guild_id, source, external_id):
    if (not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0
            or not isinstance(source, str) or not re.fullmatch(r'[a-z0-9_-]{1,40}', source)
            or not isinstance(external_id, str) or not 1 <= len(external_id) <= 200
            or external_id != external_id.strip()
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in external_id)):
        raise ValueError('Invalid content identity')
    return guild_id, source, external_id


def get(path, guild_id, source, external_id):
    key = _key(guild_id, source, external_id)
    with closing(_connection(path)) as conn:
        return conn.execute(
            'SELECT channel_id, state, attempt_nonce, message_id FROM content_outbox '
            'WHERE guild_id=? AND source=? AND external_id=?', key).fetchone()


def get_unique(path, guild_id, source, external_id):
    """Read a reference and reject any shared message identity in one snapshot.

    Useful with older schemas that lack the optional unique index. This is a
    read-only check, not a lock spanning any subsequent external operation.
    """
    key = _key(guild_id, source, external_id)
    with closing(_connection(path)) as conn:
        conn.execute('BEGIN')
        try:
            row = conn.execute(
                'SELECT channel_id, state, attempt_nonce, message_id FROM content_outbox '
                'WHERE guild_id=? AND source=? AND external_id=?', key).fetchone()
            if row is not None and row[3] is not None:
                count = conn.execute(
                    'SELECT COUNT(*) FROM content_outbox WHERE guild_id=? AND message_id=?',
                    (guild_id, row[3])).fetchone()[0]
                if count != 1:
                    raise OutboxConflict('Message reference shared by multiple intents')
            conn.commit()
            return row
        except BaseException:
            conn.rollback()
            raise


def reserve(path, guild_id, source, external_id, channel_id, *, alternate_sources=()):
    """Reserve once, before sending; never automatically replace an intent."""
    key = _key(guild_id, source, external_id)
    if not isinstance(alternate_sources, tuple) or len(alternate_sources) > 10:
        raise ValueError('Invalid alternate sources')
    for alternate in alternate_sources:
        _key(guild_id, alternate, external_id)
        if alternate == source:
            raise ValueError('Duplicate alternate source')
    if not isinstance(channel_id, int) or isinstance(channel_id, bool) or channel_id <= 0:
        raise ValueError('Invalid channel')
    nonce = secrets.token_hex(16)
    with closing(_connection(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            found = conn.execute(
                'SELECT 1 FROM content_outbox WHERE guild_id=? AND source=? AND external_id=?', key
            ).fetchone()
            if found:
                raise OutboxConflict('Existing intent requires review; no resend')
            for alternate in alternate_sources:
                if conn.execute('SELECT 1 FROM content_outbox WHERE guild_id=? AND source=? AND external_id=?',
                                (guild_id, alternate, external_id)).fetchone():
                    raise OutboxConflict('Alternate intent requires review; no resend')
            conn.execute(
                'INSERT INTO content_outbox '
                '(guild_id, source, external_id, channel_id, state, attempt_nonce, updated_at) '
                "VALUES (?, ?, ?, ?, 'reserved', ?, ?)", (*key, channel_id, nonce, time.time()))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return nonce


def mark_unknown(path, guild_id, source, external_id, nonce):
    """Mark an uncertain send for review; never delete or release reservation."""
    _transition(path, guild_id, source, external_id, nonce, 'unknown', None, ('reserved',))


def release_known_unsent(path, guild_id, source, external_id, nonce):
    """Release a reserved intent only when the caller can prove no send occurred.

    Caller must authorize and establish that no request is in flight. Ambiguous
    results, timeouts, crashes and unknown intents are never safe for release.
    This primitive is not connected to a publisher or automated retry.
    """
    key = _key(guild_id, source, external_id)
    if not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce):
        raise ValueError('Invalid nonce')
    with closing(_connection(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            removed = conn.execute(
                "DELETE FROM content_outbox WHERE guild_id=? AND source=? AND external_id=? "
                "AND state='reserved' AND message_id IS NULL AND attempt_nonce=?",
                (*key, nonce)).rowcount
            if removed != 1:
                raise OutboxConflict('Intent changed or is not safely releasable')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def mark_sent(path, guild_id, source, external_id, nonce, channel_id, message_id):
    """Record a known send after external verification; caller owns authorization."""
    if not isinstance(channel_id, int) or isinstance(channel_id, bool) or channel_id <= 0:
        raise ValueError('Invalid channel')
    if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0:
        raise ValueError('Invalid message')
    _transition(path, guild_id, source, external_id, nonce, 'sent', message_id,
                ('reserved', 'unknown'), channel_id)


def _transition(path, guild_id, source, external_id, nonce, state, message_id, allowed, channel_id=None):
    key = _key(guild_id, source, external_id)
    if not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce):
        raise ValueError('Invalid nonce')
    with closing(_connection(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute(
                'SELECT channel_id, state, attempt_nonce, message_id FROM content_outbox '
                'WHERE guild_id=? AND source=? AND external_id=?', key).fetchone()
            if (row is None or row[1] not in allowed or row[2] != nonce
                    or (channel_id is not None and row[0] != channel_id)):
                raise OutboxConflict('Intent changed or does not match; review required')
            # A manual decision is terminal for this exact attempt. An old sender
            # can finish late; it must not overwrite an audited failed outcome.
            has_audit = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                     "AND name='admin_reconciliation_audit'").fetchone()
            record_key = json.dumps((source, external_id), ensure_ascii=True, separators=(',', ':'))
            if has_audit and conn.execute(
                    "SELECT 1 FROM admin_reconciliation_audit WHERE guild_id=? AND record_type='outbox' "
                    "AND record_key=? AND attempt_id=? LIMIT 1", (guild_id, record_key, nonce)).fetchone():
                raise OutboxConflict('Attempt already manually reconciled')
            if state == 'sent' and conn.execute(
                    'SELECT 1 FROM content_outbox WHERE guild_id=? AND message_id=? '
                    'AND (source<>? OR external_id<>?) LIMIT 1',
                    (guild_id, message_id, source, external_id)).fetchone():
                raise OutboxConflict('Message reference shared by multiple intents')
            conn.execute(
                'UPDATE content_outbox SET state=?, message_id=?, updated_at=? '
                'WHERE guild_id=? AND source=? AND external_id=?',
                (state, message_id, time.time(), *key))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def audit(path, guild_id, *, limit=2000):
    """Return counts from a bounded read-only snapshot, never message identities.

    Status and validity counts are sampled. Shared-message excess references
    are counted over the whole guild in the same snapshot. No result verifies
    Discord state or authorizes retry/recovery.
    """
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    if (not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0
            or not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 2000):
        raise ValueError('Invalid guild or limit')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as conn:
        conn.execute('BEGIN')
        try:
            rows = conn.execute(
                'SELECT source, external_id, channel_id, state, attempt_nonce, message_id '
                'FROM content_outbox WHERE guild_id=? ORDER BY source, external_id LIMIT ?',
                (guild_id, limit + 1)).fetchall()
            shared = conn.execute(
                "SELECT COALESCE(SUM(n - 1), 0) FROM ("
                "SELECT COUNT(*) AS n FROM content_outbox "
                "WHERE guild_id=? AND typeof(message_id)='integer' AND message_id>0 "
                "GROUP BY message_id HAVING COUNT(*)>1)", (guild_id,)).fetchone()[0]
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    result = {'reserved': 0, 'unknown': 0, 'sent': 0, 'invalid': 0, 'shared_message': shared}
    for source, external_id, channel_id, state, nonce, message_id in rows[:limit]:
        try:
            _key(guild_id, source, external_id)
            if (not isinstance(channel_id, int) or isinstance(channel_id, bool) or channel_id <= 0
                    or not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce)
                    or state not in ('reserved', 'unknown', 'sent')
                    or (state == 'sent' and (not isinstance(message_id, int)
                        or isinstance(message_id, bool) or message_id <= 0))
                    or (state in ('reserved', 'unknown') and message_id is not None)):
                raise ValueError('Malformed content intent')
        except (TypeError, ValueError):
            result['invalid'] += 1
            continue
        result[state] += 1
    return result, len(rows) > limit
