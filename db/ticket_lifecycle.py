"""Durable ticket lifecycle counters; Discord effects stay outside SQLite locks.

Manual stuck-state resolution (H14): a close interrupted between begin_close and
finish_close leaves state 'closing'/'unknown' forever and blocks every later
close. Admins resolve it with ``settle_stuck`` after verifying the real channel
out-of-band (this module never performs Discord I/O itself):

    python -c "from db import ticket_lifecycle as t; \
        t.settle_stuck('clan.sqlite', GUILD_ID, CHANNEL_ID, ADMIN_ID, 'closed')"

- ``action='closed'``: the admin verified the channel is really gone → the
  record becomes terminal ('closed') so future flows start clean.
- ``action='open'``: the admin verified the channel still exists → the record
  returns to 'open' so the members can close it normally again.

Guards: the stuck state must be older than ``min_age`` (default 15 minutes) so
an in-flight close is never raced, the resolution is idempotent (a second call
on a non-stuck record raises TicketLifecycleConflict), and every write runs in
one BEGIN IMMEDIATE transaction that rolls back on failure.
"""
import math
import os
import sqlite3
import time
from contextlib import closing
from urllib.parse import quote

_KINDS = frozenset({"support", "streamer", "princess", "appeal", "deal"})

# الحد الأدنى لعمر الحالة العالقة قبل السماح بالتسوية اليدوية (15 دقيقة).
STUCK_MIN_AGE = 15 * 60


class TicketLifecycleConflict(RuntimeError):
    """A ticket identity or close attempt is ambiguous and needs review."""


def _connect(path):
    if not isinstance(path, str) or not path or path == ":memory:":
        raise ValueError("An explicit existing database path is required")
    uri = "file:" + quote(os.path.abspath(path), safe="/") + "?mode=rw"
    return sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)


def _id(value):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ValueError("Invalid ticket identity")
    return value


def _stamp(value, *, optional=False):
    if value is None and optional:
        return None
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(value) or not 0 < value < 2**40):
        raise ValueError("Invalid ticket timestamp")
    return float(value)


def schema_installed(path):
    """Return whether the manual lifecycle proposal is present; never creates it."""
    with closing(_connect(path)) as conn:
        return bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ticket_lifecycle'"
        ).fetchone())


def _values(guild_id, channel_id, opener_id, kind, source_id):
    _id(guild_id)
    _id(channel_id)
    _id(opener_id)
    if not isinstance(kind, str) or kind not in _KINDS:
        raise ValueError("Invalid ticket kind")
    if type(source_id) is not int or not 0 <= source_id <= 2**63 - 1:
        raise ValueError("Invalid ticket source")
    return guild_id, channel_id, opener_id, kind, source_id


def read_ticket(path, guild_id, channel_id):
    """Read durable channel identity and state without creating a schema or file."""
    _id(guild_id)
    _id(channel_id)
    with closing(_connect(path)) as conn:
        row = conn.execute(
            "SELECT opener_id,kind,source_id,opened_at,state "
            "FROM ticket_lifecycle WHERE guild_id=? AND channel_id=?",
            (guild_id, channel_id),
        ).fetchone()
    if row is None:
        return None
    opener_id, kind, source_id, opened_at, state = row
    _values(guild_id, channel_id, opener_id, kind, source_id)
    if opened_at is not None:
        _stamp(opened_at)
    if state not in {"open", "closing", "unknown", "closed"}:
        raise TicketLifecycleConflict("Ticket lifecycle state is invalid")
    return opener_id, kind, source_id, opened_at, state


def record_open(path, guild_id, channel_id, opener_id, kind, *, source_id=0, opened_at=None):
    """Register a successfully created channel once; no Discord operation is made."""
    values = _values(guild_id, channel_id, opener_id, kind, source_id)
    stamp = _stamp(time.time() if opened_at is None else opened_at)
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT opener_id,kind,source_id,state FROM ticket_lifecycle WHERE guild_id=? AND channel_id=?",
                (guild_id, channel_id),
            ).fetchone()
            if row is not None:
                if row[:3] != values[2:] or row[3] != "open":
                    raise TicketLifecycleConflict("Ticket channel already has a different or terminal record")
                conn.commit()
                return False
            conn.execute(
                "INSERT INTO ticket_lifecycle "
                "(guild_id,channel_id,opener_id,kind,source_id,opened_at,state,close_attempted_at,closed_at) "
                "VALUES (?,?,?,?,?,?,'open',NULL,NULL)",
                (*values, stamp),
            )
            conn.commit()
            return True
        except BaseException:
            conn.rollback()
            raise


def begin_close(path, guild_id, channel_id, opener_id, kind, *, source_id=0, opened_at=None,
                attempted_at=None):
    """Fence one close before channel deletion; unknown outcomes are non-retriable."""
    _values(guild_id, channel_id, opener_id, kind, source_id)
    attempted = _stamp(time.time() if attempted_at is None else attempted_at)
    opened = _stamp(opened_at, optional=True)
    if opened is not None and opened > attempted:
        raise ValueError("Close attempt precedes ticket opening")
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT opener_id,kind,source_id,opened_at,state FROM ticket_lifecycle "
                "WHERE guild_id=? AND channel_id=?",
                (guild_id, channel_id),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO ticket_lifecycle "
                    "(guild_id,channel_id,opener_id,kind,source_id,opened_at,state,close_attempted_at,closed_at) "
                    "VALUES (?,?,?,?,?,?,'closing',?,NULL)",
                    (guild_id, channel_id, opener_id, kind, source_id, opened, attempted),
                )
                conn.commit()
                return True
            if row[:3] != (opener_id, kind, source_id):
                raise TicketLifecycleConflict("Ticket identity changed")
            if row[4] != "open":
                conn.rollback()
                return False
            saved_opened = row[3] if row[3] is not None else opened
            conn.execute(
                "UPDATE ticket_lifecycle SET state='closing',opened_at=?,close_attempted_at=? "
                "WHERE guild_id=? AND channel_id=? AND state='open'",
                (saved_opened, attempted, guild_id, channel_id),
            )
            conn.commit()
            return True
        except BaseException:
            conn.rollback()
            raise


def finish_close(path, guild_id, channel_id, *, deleted, closed_at=None):
    """Finalize only a matching in-flight close; a failed delete becomes unknown."""
    _id(guild_id)
    _id(channel_id)
    if not isinstance(deleted, bool):
        raise TypeError("deleted must be boolean")
    stamp = _stamp(time.time() if closed_at is None else closed_at) if deleted else None
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            state = "closed" if deleted else "unknown"
            if deleted:
                row = conn.execute(
                    "SELECT opened_at,close_attempted_at FROM ticket_lifecycle "
                    "WHERE guild_id=? AND channel_id=? AND state='closing'",
                    (guild_id, channel_id),
                ).fetchone()
                if (row is None or row[1] is None
                        or (row[0] is not None and stamp < row[0]) or stamp < row[1]):
                    raise TicketLifecycleConflict("Close timestamp precedes the recorded lifecycle")
            changed = conn.execute(
                "UPDATE ticket_lifecycle SET state=?,closed_at=? "
                "WHERE guild_id=? AND channel_id=? AND state='closing'",
                (state, stamp, guild_id, channel_id),
            ).rowcount
            if changed != 1:
                raise TicketLifecycleConflict("Ticket close attempt is no longer current")
            conn.commit()
            return True
        except BaseException:
            conn.rollback()
            raise


def settle_stuck(path, guild_id, ticket_channel_id, actor_id, action, *,
                 now=None, min_age=STUCK_MIN_AGE):
    """Resolve one stuck lifecycle record ('closing'/'unknown') after review.

    [H14] يدوي بالكامل وبدون أي تأثير Discord: المتصل يجب أن يتحقق بنفسه من
    حالة القناة الحقيقية خارج هذه الوحدة قبل الاستدعاء. ``actor_id`` يُتحقق من
    شكله فقط — جدول lifecycle لا يحتوي عمود تدقيق، فالتوثيق مسؤولية أداة
    التشغيل (راجع db/admin_reconciliation.py).

    - ``action='closed'``: القناة مؤكدة المحذوفة → 'closed' بـ ``closed_at``.
    - ``action='open'``: القناة ما زالت موجودة → رجوع إلى 'open' (يُصفَّر
      ``close_attempted_at``) ويمكن للأعضاء إغلاقها طبيعيًا.

    Guards: min-age (``close_attempted_at`` أقدم من ``min_age``)، حالة عالقة
    فعلية ('closing'/'unknown' بدون ``closed_at``)، وidempotency (الاستدعاء
    الثاني على سجل غير عالق يرفض). كل شيء في معاملة BEGIN IMMEDIATE واحدة
    مع rollback عند أي فشل.
    """
    _id(guild_id)
    _id(ticket_channel_id)
    _id(actor_id)
    if action not in ("closed", "open"):
        raise ValueError("Invalid settle action")
    if type(min_age) is not int or min_age < 0:
        raise ValueError("Invalid minimum age")
    stamp = _stamp(time.time() if now is None else now)
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT state,close_attempted_at,closed_at FROM ticket_lifecycle "
                "WHERE guild_id=? AND channel_id=?",
                (guild_id, ticket_channel_id),
            ).fetchone()
            if (row is None or row[2] is not None
                    or row[0] not in ("closing", "unknown")):
                raise TicketLifecycleConflict("Ticket is not stuck in an interrupted close")
            attempted = row[1]
            if (type(attempted) not in (int, float) or isinstance(attempted, bool)
                    or not math.isfinite(attempted) or not 0 < attempted < 2**40
                    or stamp - attempted < min_age):
                raise TicketLifecycleConflict(
                    "Close attempt is too recent; wait before settling the stuck state")
            if action == "closed":
                changed = conn.execute(
                    "UPDATE ticket_lifecycle SET state='closed',closed_at=? "
                    "WHERE guild_id=? AND channel_id=? AND state IN ('closing','unknown') "
                    "AND closed_at IS NULL",
                    (stamp, guild_id, ticket_channel_id),
                ).rowcount
            else:
                changed = conn.execute(
                    "UPDATE ticket_lifecycle SET state='open',close_attempted_at=NULL,"
                    "closed_at=NULL WHERE guild_id=? AND channel_id=? "
                    "AND state IN ('closing','unknown') AND closed_at IS NULL",
                    (guild_id, ticket_channel_id),
                ).rowcount
            if changed != 1:
                raise TicketLifecycleConflict("Stuck state changed during settle")
            conn.commit()
            return True
        except BaseException:
            conn.rollback()
            raise
