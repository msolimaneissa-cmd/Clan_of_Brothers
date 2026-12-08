"""Durable temp-voice delete intents; Discord I/O is always outside SQLite txns."""
import math
import re
import uuid


_NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
_ERROR_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_BLOCKING_STATES = {"dispatching", "unknown", "deleted"}


def _snapshot(guild_id, channel_id, owner_id, channel_created_at, now):
    ids = (guild_id, channel_id, owner_id)
    if any(type(value) is not int or value <= 0 for value in ids):
        raise ValueError("Invalid temporary voice identity")
    if (type(channel_created_at) not in (int, float) or not math.isfinite(channel_created_at)
            or channel_created_at <= 0 or type(now) not in (int, float)
            or not math.isfinite(now) or now <= 0):
        raise ValueError("Invalid temporary voice timestamp")
    return float(channel_created_at), float(now)


def _intent(intent_id, attempt_nonce):
    if type(intent_id) is not int or intent_id <= 0:
        raise ValueError("Invalid temporary voice intent ID")
    if not isinstance(attempt_nonce, str) or not _NONCE_RE.fullmatch(attempt_nonce):
        raise ValueError("Invalid temporary voice attempt nonce")


def _rollback(db):
    if db.in_transaction:
        db.rollback()


def prepare(db, guild_id, channel_id, owner_id, channel_created_at, *, now):
    """Reserve a fresh delete intent, recovering only a provably unsent prepare."""
    created_at, now = _snapshot(guild_id, channel_id, owner_id, channel_created_at, now)
    nonce = uuid.uuid4().hex
    db.execute("BEGIN IMMEDIATE")
    try:
        ledger = db.execute(
            "SELECT 1 FROM temp_voices WHERE guild_id=? AND channel_id=? "
            "AND owner_id=? AND created_at=?",
            (guild_id, channel_id, owner_id, created_at),
        ).fetchone()
        if ledger is None:
            db.rollback()
            return None

        prior = db.execute(
            "SELECT intent_id, state, updated_at FROM temp_voice_delete_intents "
            "WHERE guild_id=? AND channel_id=? ORDER BY intent_id DESC LIMIT 1",
            (guild_id, channel_id),
        ).fetchone()
        if prior is not None:
            prior_id, prior_state, prior_updated = prior
            if prior_state in _BLOCKING_STATES:
                db.rollback()
                return None
            if prior_state == "prepared":
                # The code invariant is that Discord I/O starts only after the
                # prepared row is durably changed to dispatching.
                db.execute(
                    "UPDATE temp_voice_delete_intents SET state='cancelled', error_code=?, updated_at=? "
                    "WHERE intent_id=? AND state='prepared'",
                    ("prepared_recovered", max(now, prior_updated), prior_id),
                )

        cursor = db.execute(
            "INSERT INTO temp_voice_delete_intents "
            "(guild_id, channel_id, owner_id, channel_created_at, attempt_nonce, state, "
            "prepared_at, attempted_at, updated_at) VALUES (?, ?, ?, ?, ?, 'prepared', ?, NULL, ?)",
            (guild_id, channel_id, owner_id, created_at, nonce, now, now),
        )
        intent_id = cursor.lastrowid
        db.commit()
        return {"intent_id": intent_id, "attempt_nonce": nonce}
    except BaseException:
        _rollback(db)
        raise


def cancel_prepared(db, intent_id, attempt_nonce, *, now, error_code="preflight_changed"):
    """Close a provably unsent intent when a fresh cache/ledger check changes."""
    _intent(intent_id, attempt_nonce)
    if (not isinstance(error_code, str) or not _ERROR_RE.fullmatch(error_code)
            or type(now) not in (int, float) or not math.isfinite(now) or now <= 0):
        raise ValueError("Invalid temporary voice cancellation")
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute(
            "SELECT prepared_at, updated_at FROM temp_voice_delete_intents "
            "WHERE intent_id=? AND attempt_nonce=? AND state='prepared'",
            (intent_id, attempt_nonce),
        ).fetchone()
        if row is None:
            db.rollback()
            return False
        changed = db.execute(
            "UPDATE temp_voice_delete_intents SET state='cancelled', error_code=?, updated_at=? "
            "WHERE intent_id=? AND attempt_nonce=? AND state='prepared'",
            (error_code, max(float(now), row[0], row[1]), intent_id, attempt_nonce),
        ).rowcount
        if changed != 1:
            db.rollback()
            return False
        db.commit()
        return True
    except BaseException:
        _rollback(db)
        raise


def mark_dispatching(db, intent_id, attempt_nonce, *, now):
    """Fence the channel before the Discord request; no request precedes this commit."""
    _intent(intent_id, attempt_nonce)
    if type(now) not in (int, float) or not math.isfinite(now) or now <= 0:
        raise ValueError("Invalid temporary voice timestamp")
    now = float(now)
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute(
            "SELECT guild_id, channel_id, owner_id, channel_created_at, prepared_at, state "
            "FROM temp_voice_delete_intents WHERE intent_id=? AND attempt_nonce=?",
            (intent_id, attempt_nonce),
        ).fetchone()
        if row is None or row[5] != "prepared":
            db.rollback()
            return False
        guild_id, channel_id, owner_id, created_at, prepared_at, _state = row
        current = db.execute(
            "SELECT 1 FROM temp_voices WHERE guild_id=? AND channel_id=? "
            "AND owner_id=? AND created_at=?",
            (guild_id, channel_id, owner_id, created_at),
        ).fetchone()
        if current is None:
            db.execute(
                "UPDATE temp_voice_delete_intents SET state='cancelled', error_code=?, updated_at=? "
                "WHERE intent_id=? AND state='prepared'",
                ("ledger_changed_before_dispatch", max(now, prepared_at), intent_id),
            )
            db.commit()
            return False
        updated = db.execute(
            "UPDATE temp_voice_delete_intents SET state='dispatching', attempted_at=?, updated_at=? "
            "WHERE intent_id=? AND attempt_nonce=? AND state='prepared'",
            (max(now, prepared_at), max(now, prepared_at), intent_id, attempt_nonce),
        ).rowcount
        if updated != 1:
            db.rollback()
            return False
        db.commit()
        return True
    except BaseException:
        _rollback(db)
        raise


def mark_unknown(db, intent_id, attempt_nonce, *, now, error_code="discord_delete_uncertain"):
    """Persist an uncertain Discord result as a permanent no-retry fence."""
    _intent(intent_id, attempt_nonce)
    if (not isinstance(error_code, str) or not _ERROR_RE.fullmatch(error_code)
            or type(now) not in (int, float) or not math.isfinite(now) or now <= 0):
        raise ValueError("Invalid temporary voice uncertainty record")
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute(
            "SELECT prepared_at, updated_at FROM temp_voice_delete_intents "
            "WHERE intent_id=? AND attempt_nonce=? AND state='dispatching'",
            (intent_id, attempt_nonce),
        ).fetchone()
        if row is None:
            db.rollback()
            return False
        updated_at = max(float(now), row[0], row[1])
        changed = db.execute(
            "UPDATE temp_voice_delete_intents SET state='unknown', error_code=?, updated_at=? "
            "WHERE intent_id=? AND attempt_nonce=? AND state='dispatching'",
            (error_code, updated_at, intent_id, attempt_nonce),
        ).rowcount
        if changed != 1:
            db.rollback()
            return False
        db.commit()
        return True
    except BaseException:
        _rollback(db)
        raise


def finalize_deleted(db, intent_id, attempt_nonce, *, now):
    """Record an acknowledged Discord delete and CAS-remove only its old ledger row.

    Returns True when that exact ledger snapshot was removed, False when Discord
    was recorded deleted but the application row had changed, and None if the
    intent could not be finalized. A transaction failure leaves dispatching as
    a fence, so a subsequent cleanup pass cannot repeat the Discord request.
    """
    _intent(intent_id, attempt_nonce)
    if type(now) not in (int, float) or not math.isfinite(now) or now <= 0:
        raise ValueError("Invalid temporary voice timestamp")
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute(
            "SELECT guild_id, channel_id, owner_id, channel_created_at, prepared_at, updated_at "
            "FROM temp_voice_delete_intents WHERE intent_id=? AND attempt_nonce=? AND state='dispatching'",
            (intent_id, attempt_nonce),
        ).fetchone()
        if row is None:
            db.rollback()
            return None
        guild_id, channel_id, owner_id, created_at, prepared_at, prior_updated = row
        updated = db.execute(
            "UPDATE temp_voice_delete_intents SET state='deleted', error_code=NULL, updated_at=? "
            "WHERE intent_id=? AND attempt_nonce=? AND state='dispatching'",
            (max(float(now), prepared_at, prior_updated), intent_id, attempt_nonce),
        ).rowcount
        if updated != 1:
            db.rollback()
            return None
        deleted = db.execute(
            "DELETE FROM temp_voices WHERE guild_id=? AND channel_id=? AND owner_id=? AND created_at=?",
            (guild_id, channel_id, owner_id, created_at),
        ).rowcount
        db.commit()
        return deleted == 1
    except BaseException:
        _rollback(db)
        raise


__all__ = ["prepare", "cancel_prepared", "mark_dispatching", "mark_unknown", "finalize_deleted"]
