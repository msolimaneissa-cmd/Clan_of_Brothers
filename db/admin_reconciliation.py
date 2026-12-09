"""Explicit, auditable DB-only decisions; never initiates Discord I/O.

Callers must establish separately that no sender/worker remains in flight and
that evidence supports the decision. An expired lease or missing cached message
is not that evidence. A decision is terminal; no operation releases an outbox
intent or schedules an automatic retry.

Ticket lifecycle support (H14): record_type 'ticket_lifecycle' settles a stuck
'closing'/'unknown' record — 'confirm' marks it 'closed' (the admin verified the
channel is gone), 'fail' reopens it (the channel still exists). The key is
``(channel_id, kind)``. Note the phase13 audit schema's CHECK admits only
'mvp'/'outbox'/'shop'; settle() therefore verifies the deployed audit table
admits the record type before touching any row and fails closed (Conflict)
otherwise — extending that CHECK requires a schema proposal outside this module.
For the supported runtime path on the unmodified schema use
``db.ticket_lifecycle.settle_stuck``. 'ticket_rating_requests' is deliberately
NOT supported for settle: the phase16 CHECKs force reserved/unknown requests to
keep message_id NULL and forbid an expired tombstone, so neither 'confirm' nor
'fail' maps to a legal state transition there.
"""
import json
import os
import re
import sqlite3
import time
import unicodedata
from contextlib import closing
from urllib.parse import quote


_TICKET_KINDS = frozenset({'support', 'streamer', 'princess', 'appeal', 'deal'})


class Conflict(ValueError):
    """The reviewed record changed, was already settled, or is not eligible."""


def _connect(path):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('Explicit existing database required')
    return sqlite3.connect('file:' + quote(os.path.abspath(path), safe='/') + '?mode=rw',
                           uri=True, timeout=5, isolation_level=None)


def _id(n):
    if type(n) is not int or not 1 <= n <= 2**63 - 1:
        raise ValueError('Invalid ID')
    return n


def _text(value, maximum):
    if (not isinstance(value, str) or value != value.strip() or not value or len(value) > maximum
            or any(unicodedata.category(c) in ('Cc', 'Cf') for c in value)):
        raise ValueError('Invalid text')
    return value


def _key(kind, key):
    if not isinstance(key, tuple) or len(key) != 2:
        raise ValueError('Invalid identity')
    if kind == 'mvp':
        if key[0] not in ('weekly', 'monthly'):
            raise ValueError('Invalid period kind')
        _text(key[1], 80)
    elif kind == 'outbox':
        if not isinstance(key[0], str) or not re.fullmatch(r'[a-z0-9_-]{1,40}', key[0]):
            raise ValueError('Invalid source')
        _text(key[1], 200)
    elif kind == 'shop':
        _id(key[0])
        if not isinstance(key[1], str) or not re.fullmatch(r'[0-9a-f]{32}', key[1]):
            raise ValueError('Invalid attempt')
    elif kind == 'ticket_lifecycle':
        _id(key[0])
        if not isinstance(key[1], str) or key[1] not in _TICKET_KINDS:
            raise ValueError('Invalid ticket kind')
    else:
        raise ValueError('Invalid type')
    return json.dumps(key, ensure_ascii=True, separators=(',', ':'))


def _read(conn, guild_id, kind, key):
    if kind == 'mvp':
        return conn.execute('SELECT status,announcement_channel_id,message_id,send_attempted_at,lease_until, '
                            'reward_applied,legacy_reward_unknown,updated_at FROM mvp_period_runs '
                            'WHERE guild_id=? AND period_kind=? AND period_key=?', (guild_id, *key)).fetchone()
    if kind == 'outbox':
        return conn.execute('SELECT state,channel_id,message_id,attempt_nonce,updated_at FROM content_outbox '
                            'WHERE guild_id=? AND source=? AND external_id=?', (guild_id, *key)).fetchone()
    if kind == 'ticket_lifecycle':
        return conn.execute('SELECT opener_id,kind,state,close_attempted_at,closed_at FROM ticket_lifecycle '
                            'WHERE guild_id=? AND channel_id=?', (guild_id, key[0])).fetchone()
    return conn.execute('SELECT created_at FROM shop_service_attempts WHERE guild_id=? AND service_id=? '
                        'AND attempt_id=?', (guild_id, *key)).fetchone()


def read(path, guild_id, kind, key):
    _id(guild_id)
    _key(kind, key)
    with closing(_connect(path)) as conn:
        return _read(conn, guild_id, kind, key)


def settle(path, guild_id, actor_id, kind, key, expected, action, reason, evidence, *, message_id=None, now=None):
    """Apply one reviewed decision and write its audit row in one transaction.

    Confirm/fail MVP marks it done without awarding a potentially duplicate
    reward. Outbox fail keeps an unknown tombstone; confirm requires a verified
    message ID. Shop release removes only the exact reviewed attempt. Ticket
    lifecycle confirm/fail closes/reopens a stuck 'closing'/'unknown' record.
    No network activity is initiated. The actor authorization and worker
    quiescence are external preconditions, not claims established by this
    function.
    """
    _id(guild_id)
    _id(actor_id)
    record_key = _key(kind, key)
    _text(reason, 500)
    _text(evidence, 300)
    if len(reason) < 3 or len(evidence) < 3:
        raise ValueError('Reason and evidence identifier required')
    if action not in ({'confirm', 'fail'} if kind in ('mvp', 'outbox', 'ticket_lifecycle') else {'release'}):
        raise ValueError('Invalid action')
    if action == 'confirm':
        _id(message_id)
    elif message_id is not None:
        raise ValueError('Unexpected message ID')
    if not isinstance(expected, tuple):
        raise ValueError('Snapshot required')
    timestamp = time.time() if now is None else now
    if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool) or not 0 < timestamp < 1e12:
        raise ValueError('Invalid time')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            # [H14] The phase13 audit CHECK admits only ('mvp','outbox','shop'). A
            # settle of an extended record type must fail closed BEFORE any mutation
            # when the deployed audit schema cannot record it, instead of mutating
            # state and then rolling back on IntegrityError.
            if kind not in ('mvp', 'outbox', 'shop') and not _audit_admits(conn, kind):
                raise Conflict('Audit schema does not admit this record type')
            row = _read(conn, guild_id, kind, key)
            if row is None or row != expected:
                raise Conflict('Record changed since preview')
            if kind == 'mvp':
                status, channel, prior_message, attempted, lease, _, _, _ = row
                if (status not in ('pending', 'sending') or type(attempted) not in (int, float)
                        or not 0 < attempted <= timestamp or prior_message is not None
                        or type(lease) not in (int, float) or not 0 <= lease <= timestamp
                        or (action == 'confirm' and (type(channel) is not int or channel <= 0))):
                    raise Conflict('MVP not eligible')
                if message_id is not None and conn.execute(
                        'SELECT 1 FROM mvp_period_runs WHERE guild_id=? AND message_id=? '
                        'AND (period_kind<>? OR period_key<>?) LIMIT 1',
                        (guild_id, message_id, *key)).fetchone():
                    raise Conflict('MVP message already linked')
                attempt = repr(attempted)
                conn.execute("UPDATE mvp_period_runs SET status='done',message_id=?,lease_until=0, "
                             "legacy_reward_unknown=1, updated_at=? WHERE guild_id=? AND period_kind=? AND period_key=?",
                             (message_id, timestamp, guild_id, *key))
            elif kind == 'outbox':
                state, channel, prior_message, attempt, _ = row
                if (state not in ('reserved', 'unknown') or prior_message is not None or type(channel) is not int
                        or channel <= 0 or not isinstance(attempt, str) or not re.fullmatch(r'[0-9a-f]{32}', attempt)):
                    raise Conflict('Outbox intent not eligible')
                if message_id is not None and conn.execute(
                        'SELECT 1 FROM content_outbox WHERE guild_id=? AND message_id=? LIMIT 1',
                        (guild_id, message_id)).fetchone():
                    raise Conflict('Message already linked')
                state = 'sent' if action == 'confirm' else 'unknown'
                conn.execute('UPDATE content_outbox SET state=?,message_id=?,updated_at=? '
                             'WHERE guild_id=? AND source=? AND external_id=?',
                             (state, message_id, timestamp, guild_id, *key))
            elif kind == 'ticket_lifecycle':
                _opener, key_kind, state, attempted, closed_at = row
                if (state not in ('closing', 'unknown') or closed_at is not None
                        or key_kind != key[1] or type(attempted) not in (int, float)
                        or isinstance(attempted, bool) or not 0 < attempted <= timestamp):
                    raise Conflict('Ticket lifecycle record not eligible')
                attempt = repr(attempted)
                if action == 'confirm':
                    conn.execute("UPDATE ticket_lifecycle SET state='closed',closed_at=? "
                                 "WHERE guild_id=? AND channel_id=? AND state IN ('closing','unknown') "
                                 "AND closed_at IS NULL", (timestamp, guild_id, key[0]))
                else:
                    conn.execute("UPDATE ticket_lifecycle SET state='open',close_attempted_at=NULL,"
                                 "closed_at=NULL WHERE guild_id=? AND channel_id=? "
                                 "AND state IN ('closing','unknown') AND closed_at IS NULL",
                                 (guild_id, key[0]))
            else:
                attempt = key[1]
                conn.execute('DELETE FROM shop_service_attempts WHERE guild_id=? AND service_id=? AND attempt_id=?',
                             (guild_id, *key))
            try:
                conn.execute('INSERT INTO admin_reconciliation_audit '
                             '(guild_id,actor_id,record_type,record_key,attempt_id,action,message_id,reason,evidence,created_at) '
                             'VALUES (?,?,?,?,?,?,?,?,?,?)',
                             (guild_id, actor_id, kind, record_key, attempt, action, message_id, reason, evidence, timestamp))
            except sqlite3.IntegrityError as exc:
                raise Conflict('Decision already recorded or invalid') from exc
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def pending(path, guild_id, limit=10):
    """A bounded DB sample for manual review, never evidence of remote state.

    Keeps the legacy three-group shape ((mvp, outbox, shop), …) consumed by the
    control panel; stuck ticket lifecycle records are surfaced separately via
    :func:`pending_tickets` so existing callers stay untouched.
    """
    _id(guild_id)
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError('Invalid limit')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN')
        try:
            mvp = conn.execute("SELECT period_kind,period_key,status,send_attempted_at,lease_until "
                               "FROM mvp_period_runs WHERE guild_id=? AND status IN ('pending','sending') "
                               "AND send_attempted_at IS NOT NULL ORDER BY created_at LIMIT ?", (guild_id, limit + 1)).fetchall()
            outbox = conn.execute("SELECT source,external_id,state,attempt_nonce FROM content_outbox "
                                  "WHERE guild_id=? AND state IN ('reserved','unknown') ORDER BY updated_at LIMIT ?",
                                  (guild_id, limit + 1)).fetchall()
            shop = conn.execute('SELECT service_id,attempt_id,created_at FROM shop_service_attempts '
                                'WHERE guild_id=? ORDER BY created_at LIMIT ?', (guild_id, limit + 1)).fetchall()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return tuple((rows[:limit], len(rows) > limit) for rows in (mvp, outbox, shop))


def _audit_admits(conn, kind):
    """Whether the deployed audit table's CHECK can record ``kind``.

    The legacy kinds are admitted unconditionally. An extended record type is
    recorded only when the actual phase13 DDL of this deployment includes it in
    the record_type CHECK; otherwise settle fails closed before mutating.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='admin_reconciliation_audit'").fetchone()
    return bool(row) and f"'{kind}'" in str(row[0])


def pending_tickets(path, guild_id, limit=10):
    """Bounded sample of stuck ticket lifecycle records ('closing'/'unknown').

    Same shape and caveats as :func:`pending`: a DB-only sample for manual
    review, never evidence of the real Discord channel state.
    """
    _id(guild_id)
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError('Invalid limit')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN')
        try:
            rows = conn.execute("SELECT channel_id,kind,state,close_attempted_at FROM ticket_lifecycle "
                                "WHERE guild_id=? AND state IN ('closing','unknown') "
                                "ORDER BY close_attempted_at LIMIT ?", (guild_id, limit + 1)).fetchall()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return rows[:limit], len(rows) > limit


def recent(path, guild_id, limit=5):
    """Bounded durable decision history for operators, scoped to one guild."""
    _id(guild_id)
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError('Invalid limit')
    with closing(_connect(path)) as conn:
        rows = conn.execute('SELECT id,actor_id,record_type,record_key,attempt_id,action,message_id, '
                            'reason,evidence,created_at FROM admin_reconciliation_audit '
                            'WHERE guild_id=? ORDER BY id DESC LIMIT ?', (guild_id, limit + 1)).fetchall()
    return rows[:limit], len(rows) > limit
