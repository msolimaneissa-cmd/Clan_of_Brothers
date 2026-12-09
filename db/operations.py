"""Synthetic-friendly operational counters and at-most-once daily reports.

This module never opens a database at import or performs Discord I/O. Event
writes and report claims use short transactions; an uncertain report send is
left permanently fenced for manual review instead of being retried.
"""
import math
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import date
from urllib.parse import quote


_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_BUCKETS = frozenset({"infra", "mod"})

# إصلاح M26: حجز تقرير اليوم يحصل على مهلة إرسال؛ الحجز الذي تجاوز مهلته
# (updated_at + المدة < الآن) يصبح قابلًا للاستعادة بمحاولة جديدة داخل
# BEGIN IMMEDIATE. حالة unknown تبقى سورًا دائمًا بلا انتهاء.
_SEND_LEASE_SECONDS = 300.0


class SummaryConflict(RuntimeError):
    """A daily report or event changed and requires review."""


def _identity(guild_id, user_id=None):
    if type(guild_id) is not int or not 1 <= guild_id <= 2**63 - 1:
        raise ValueError("Invalid guild ID")
    if user_id is not None and (type(user_id) is not int or not 1 <= user_id <= 2**63 - 1):
        raise ValueError("Invalid user ID")


def _timestamp(value):
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(value) or not 0 < value < 2**40):
        raise ValueError("Invalid timestamp")
    return float(value)


def _day(value):
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        raise ValueError("Invalid report day")
    try:
        date.fromisoformat(value)
    except ValueError as ex:
        raise ValueError("Invalid report day") from ex
    return value


def _connect(path, *, readonly=False):
    if not isinstance(path, str) or not path or path == ":memory:":
        raise ValueError("An explicit existing database path is required")
    mode = "ro" if readonly else "rw"
    uri = "file:" + quote(os.path.abspath(path), safe="/") + f"?mode={mode}&immutable=0"
    try:
        return sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
    except sqlite3.OperationalError:
        if not readonly:
            raise
        # إصلاح L37 — مسار توافق موثّق: على بعض الأنظمة/التركيبات فشل mode=ro
        # للتخزين على WAL لأن SQLite يحتاج كتابة ملفي -shm/-wal حتى للقراءة.
        # نعيد المحاولة باتصال قراءة-كتابة عادي؛ القراءات هنا لا تعدّل بيانات،
        # والكتابة عبر هذا الاتصال غير مسموحة منطقيًا (استعلامات SELECT فقط).
        uri_rw = "file:" + quote(os.path.abspath(path), safe="/") + "?mode=rw&immutable=0"
        return sqlite3.connect(uri_rw, uri=True, isolation_level=None, timeout=5)


def record_verification(path, guild_id, user_id, verified_at=None):
    """Record the first verified-role grant seen by this application version."""
    _identity(guild_id, user_id)
    stamp = _timestamp(time.time() if verified_at is None else verified_at)
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            inserted = conn.execute(
                "INSERT OR IGNORE INTO verification_events (guild_id,user_id,verified_at) VALUES (?,?,?)",
                (guild_id, user_id, stamp),
            ).rowcount
            conn.commit()
            return inserted == 1
        except BaseException:
            conn.rollback()
            raise


def record_anti_nuke(path, guild_id, bucket, created_at=None):
    """Store one aggregate trigger event, without persisting the actor identity."""
    _identity(guild_id)
    if not isinstance(bucket, str) or bucket not in _BUCKETS:
        raise ValueError("Invalid Anti-Nuke bucket")
    stamp = _timestamp(time.time() if created_at is None else created_at)
    with closing(_connect(path)) as conn:
        # إصلاح M26: الإدراج داخل معاملة BEGIN IMMEDIATE صريحة مثل باقي المساعدات
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("INSERT INTO anti_nuke_events (guild_id,bucket,created_at) VALUES (?,?,?)",
                         (guild_id, bucket, stamp))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def read_summary(path, guild_id, since, until):
    """Read aggregate operational counts from one bounded, read-only snapshot."""
    _identity(guild_id)
    since, until = _timestamp(since), _timestamp(until)
    if since >= until:
        raise ValueError("Invalid summary interval")
    uri_path = path
    with closing(_connect(uri_path, readonly=True)) as conn:
        conn.execute("BEGIN")
        try:
            verified = conn.execute(
                "SELECT COUNT(*) FROM verification_events WHERE guild_id=? AND verified_at>=? AND verified_at<?",
                (guild_id, since, until),
            ).fetchone()[0]
            opened = conn.execute(
                "SELECT COUNT(*) FROM ticket_lifecycle WHERE guild_id=? AND opened_at>=? AND opened_at<?",
                (guild_id, since, until),
            ).fetchone()[0]
            closed = conn.execute(
                "SELECT COUNT(*) FROM ticket_lifecycle WHERE guild_id=? AND state='closed' "
                "AND closed_at>=? AND closed_at<?",
                (guild_id, since, until),
            ).fetchone()[0]
            open_ledger = conn.execute(
                "SELECT COUNT(*) FROM ticket_lifecycle WHERE guild_id=? AND state='open'", (guild_id,)
            ).fetchone()[0]
            unresolved_tickets = conn.execute(
                "SELECT COUNT(*) FROM ticket_lifecycle WHERE guild_id=? AND state IN ('closing','unknown')",
                (guild_id,),
            ).fetchone()[0]
            warnings = conn.execute(
                "SELECT COUNT(*) FROM warnings WHERE guild_id=? AND created_at>=? AND created_at<?",
                (guild_id, since, until),
            ).fetchone()[0]
            anti_nuke = conn.execute(
                "SELECT COUNT(*) FROM anti_nuke_events WHERE guild_id=? AND created_at>=? AND created_at<?",
                (guild_id, since, until),
            ).fetchone()[0]
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    values = {
        "verified_new": verified,
        "tickets_opened": opened,
        "tickets_closed": closed,
        "tickets_open_ledger": open_ledger,
        "tickets_unresolved": unresolved_tickets,
        "moderation_warnings": warnings,
        "anti_nuke_alerts": anti_nuke,
    }
    if any(type(value) is not int or value < 0 for value in values.values()):
        raise ValueError("Invalid operational count")
    return values


def claim_daily_summary(path, guild_id, day_key, *, created_at=None):
    """Claim one report per guild/local date before sending it to Discord.

    إصلاح M26: الحجز المحجوز له مهلة إرسال؛ صف reserved الذي تجاوز
    updated_at + _SEND_LEASE_SECONDS الوقت الحالي يُستعاد بمحاولة جديدة داخل
    المعاملة (بنمط lease_until في mvp_period_runs لكن على عمود updated_at
    الموجود أصلًا بدل إضافة عمود). محاولة الإرسال القديمة تفشل عند CAS
    (SummaryConflict) إن اكتملت بعد الاستعادة، لتُراجَع يدويًا.
    """
    _identity(guild_id)
    day_key = _day(day_key)
    stamp = _timestamp(time.time() if created_at is None else created_at)
    attempt = secrets.token_hex(16)
    lease_expired_before = stamp - _SEND_LEASE_SECONDS
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            inserted = conn.execute(
                "INSERT OR IGNORE INTO admin_daily_summary_receipts "
                "(guild_id,day_key,state,attempt_id,message_id,created_at,updated_at) "
                "VALUES (?,?,'reserved',?,NULL,?,?)",
                (guild_id, day_key, attempt, stamp, stamp),
            ).rowcount
            if inserted == 1:
                conn.commit()
                return attempt
            row = conn.execute(
                "SELECT state,updated_at FROM admin_daily_summary_receipts "
                "WHERE guild_id=? AND day_key=?", (guild_id, day_key),
            ).fetchone()
            if (row is None or row[0] != "reserved" or type(row[1]) not in (int, float)
                    or row[1] >= lease_expired_before):
                conn.commit()
                return None
            reclaimed = conn.execute(
                "UPDATE admin_daily_summary_receipts SET state='reserved',attempt_id=?,"
                "message_id=NULL,updated_at=? "
                "WHERE guild_id=? AND day_key=? AND state='reserved' AND updated_at<?",
                (attempt, stamp, guild_id, day_key, lease_expired_before),
            ).rowcount
            conn.commit()
            return attempt if reclaimed == 1 else None
        except BaseException:
            conn.rollback()
            raise


def read_daily_summary_receipt(path, guild_id, day_key):
    """Inspect one claim state without exposing its random attempt token."""
    _identity(guild_id)
    day_key = _day(day_key)
    with closing(_connect(path, readonly=True)) as conn:
        row = conn.execute(
            "SELECT state FROM admin_daily_summary_receipts WHERE guild_id=? AND day_key=?",
            (guild_id, day_key),
        ).fetchone()
    if row is None:
        return None
    if row[0] not in {"reserved", "sent", "unknown"}:
        raise ValueError("Invalid daily summary receipt")
    return row[0]


def mark_daily_summary_sent(path, guild_id, day_key, attempt, message_id, *, updated_at=None):
    """Record a verified Discord response for the matching one-shot attempt."""
    _identity(guild_id)
    day_key = _day(day_key)
    stamp = _timestamp(time.time() if updated_at is None else updated_at)
    if not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt):
        raise ValueError("Invalid report attempt")
    if type(message_id) is not int or not 1 <= message_id <= 2**63 - 1:
        raise ValueError("Invalid report message ID")
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.execute(
                "UPDATE admin_daily_summary_receipts SET state='sent',message_id=?,updated_at=? "
                "WHERE guild_id=? AND day_key=? AND state='reserved' AND attempt_id=?",
                (message_id, stamp, guild_id, day_key, attempt),
            ).rowcount
            if changed != 1:
                raise SummaryConflict("Daily summary claim changed")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def mark_daily_summary_unknown(path, guild_id, day_key, attempt, *, updated_at=None):
    """Fence a failed or uncertain report send; it must not be retried today."""
    _identity(guild_id)
    day_key = _day(day_key)
    stamp = _timestamp(time.time() if updated_at is None else updated_at)
    if not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt):
        raise ValueError("Invalid report attempt")
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.execute(
                "UPDATE admin_daily_summary_receipts SET state='unknown',message_id=NULL,updated_at=? "
                "WHERE guild_id=? AND day_key=? AND state='reserved' AND attempt_id=?",
                (stamp, guild_id, day_key, attempt),
            ).rowcount
            if changed != 1:
                raise SummaryConflict("Daily summary claim changed")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
