"""Durable ROB RUN snapshots and review workflow; never installs its own schema.

All database work requires the manually approved phase-17 proposal to have been
installed beforehand. Network/Discord I/O must happen outside these transactions.
"""
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit


SECTIONS = ("collections", "database", "maps")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_ERROR_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_MAX_CONTENT_CHARS = 30_000
_MAX_DIFF_CHARS = 3_000


class RobRunStateError(RuntimeError):
    """A state proposal or required schema could not be safely used."""


class RobRunStateConflict(RobRunStateError):
    """The reviewed/source state changed concurrently or needs human review."""


class RobRunSourceChanged(RobRunStateConflict):
    """A configured endpoint differs from the endpoint already baselined."""


class RobRunReviewStale(RobRunStateConflict):
    """A review candidate is stale or its previous Discord edit is unresolved."""


def _guild(value):
    if type(value) is not int or value <= 0:
        raise ValueError("Invalid guild ID")
    return value


def _section(value):
    if not isinstance(value, str) or value not in SECTIONS:
        raise ValueError("Invalid ROB RUN section")
    return value


def _digest(value, label="digest"):
    if not isinstance(value, str) or not _DIGEST_RE.fullmatch(value):
        raise ValueError(f"Invalid {label}")
    return value


def _timestamp(value, label="timestamp"):
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not 0 < value < 2**40):
        raise ValueError(f"Invalid {label}")
    return float(value)


def _fingerprint(value):
    return _digest(value, "source fingerprint")


def _validator(value, limit, label):
    if value is not None and (not isinstance(value, str) or len(value) > limit
                              or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError(f"Invalid {label}")
    return value


def _database_path(path):
    if not isinstance(path, str) or not path or path == ":memory:":
        raise ValueError("An explicit existing database path is required")


def _open(path, *, readonly=False):
    _database_path(path)
    mode = "ro" if readonly else "rw"
    uri = "file:" + quote(os.path.abspath(path), safe="/") + f"?mode={mode}"
    return sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)


def _expected_schema_objects():
    migration = Path(__file__).resolve().parent / "migrations" / "phase17_rob_run_sync.sql"
    script = migration.read_text(encoding="utf-8")
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(script)
        rows = conn.execute(
            "SELECT name,type,sql FROM sqlite_master WHERE name IN ("
            "'rob_run_sync_state','rob_run_snapshots','rob_run_reviews',"
            "'rob_run_reviews_pending_section','rob_run_snapshot_history',"
            "'rob_run_snapshot_history_recent')"
        ).fetchall()
    return {name: (kind, sql) for name, kind, sql in rows}


def schema_status(path):
    """Read-only readiness probe; never creates a DB or runs a migration."""
    try:
        with closing(_open(path, readonly=True)) as conn:
            objects = {
                (name, kind) for name, kind in conn.execute(
                    "SELECT name, type FROM sqlite_master WHERE name IN ("
                    "'rob_run_sync_state','rob_run_snapshots','rob_run_reviews',"
                    "'rob_run_reviews_pending_section','rob_run_snapshot_history',"
                    "'rob_run_snapshot_history_recent')")
            }
            expected_objects = {
                ("rob_run_sync_state", "table"),
                ("rob_run_snapshots", "table"),
                ("rob_run_reviews", "table"),
                ("rob_run_reviews_pending_section", "index"),
                ("rob_run_snapshot_history", "table"),
                ("rob_run_snapshot_history_recent", "index"),
            }
            if not expected_objects <= objects:
                return (False, "schema_mismatch") if objects & expected_objects else (False, "required_manual_migration_missing")
            expected_columns = {
                "rob_run_sync_state": {
                    "guild_id", "source_fingerprint", "last_attempt_at", "last_success_at",
                    "last_error_at", "last_error_code", "consecutive_failures", "etag",
                    "last_modified", "feed_hash", "feed_generated_at", "updated_at",
                },
                "rob_run_snapshots": {
                    "guild_id", "section", "content_hash", "title", "content_text",
                    "source_url", "checked_at", "changed_at", "approved_by",
                },
                "rob_run_reviews": {
                    "review_id", "guild_id", "section", "base_hash", "candidate_hash",
                    "latest_hash_seen", "latest_seen_at", "title", "candidate_text", "source_url",
                    "diff_summary", "state", "delivery_state", "delivery_attempts",
                    "last_delivery_at", "delivery_error_code", "created_at", "review_due_at",
                    "decided_by", "decided_at",
                },
                "rob_run_snapshot_history": {
                    "history_id", "guild_id", "section", "old_hash", "new_hash", "old_title",
                    "new_title", "source_url", "diff_summary", "changed_at", "reviewer_id",
                },
            }
            for table, expected in expected_columns.items():
                present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                if present != expected:
                    return False, "schema_mismatch"
            expected_schema = _expected_schema_objects()
            actual_schema = {
                name: (kind, sql) for name, kind, sql in conn.execute(
                    "SELECT name,type,sql FROM sqlite_master WHERE name IN ("
                    "'rob_run_sync_state','rob_run_snapshots','rob_run_reviews',"
                    "'rob_run_reviews_pending_section','rob_run_snapshot_history',"
                    "'rob_run_snapshot_history_recent')")
            }
            if actual_schema != expected_schema:
                return False, "schema_mismatch"
    except (sqlite3.Error, OSError, ValueError):
        return False, "database_unavailable"
    return True, "ready"


_BIDI_OVERRIDE_CLASSES = {"RLE", "LRE", "RLO", "LRO", "PDF", "RLI", "LRI", "FSI", "PDI"}


def _invalid_text_character(char, *, allow_layout=False):
    category = unicodedata.category(char)
    if category in ("Cs", "Cc"):
        return not (allow_layout and char in "\n\t")
    return unicodedata.bidirectional(char) in _BIDI_OVERRIDE_CLASSES or char in "\u061c\u200e\u200f"


def _safe_source_url(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 512 or value != value.strip()
            or any(ord(char) < 33 or ord(char) == 127 for char in value) or "\\" in value):
        raise ValueError("Invalid source URL")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError as exc:
        raise ValueError("Invalid source URL") from exc
    if (parts.scheme != "https" or not host or parts.username is not None or parts.password is not None
            or port not in (None, 443) or not parts.path.startswith("/") or parts.query or parts.fragment):
        raise ValueError("Invalid source URL")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("IP-literal source links are not allowed")
    path = unquote(parts.path)
    if any(segment in (".", "..") for segment in path.split("/")):
        raise ValueError("Invalid source URL path")
    return parts.geturl()


def _validate_section_payload(row):
    if not isinstance(row, dict) or set(row) != {
            "section", "content_hash", "title", "content_text", "source_url"}:
        raise ValueError("Invalid normalized section")
    section = _section(row["section"])
    content_hash = _digest(row["content_hash"])
    title = row["title"]
    content = row["content_text"]
    source_url = row["source_url"]
    if (not isinstance(title, str) or not title.strip() or len(title) > 256
            or any(_invalid_text_character(char) for char in title)):
        raise ValueError("Invalid section title")
    if (not isinstance(content, str) or not content.strip() or len(content) > _MAX_CONTENT_CHARS
            or any(_invalid_text_character(char, allow_layout=True) for char in content)):
        raise ValueError("Invalid or oversized section content")
    title = title.strip()
    source_url = _safe_source_url(source_url)
    canonical = json.dumps(
        {"id": section, "title": title, "content": content, "source_url": source_url},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    if hashlib.sha256(canonical).hexdigest() != content_hash:
        raise ValueError("Section digest does not match normalized content")
    return {"section": section, "content_hash": content_hash, "title": title,
            "content_text": content, "source_url": source_url}


def begin_attempt(path, guild_id, source_fingerprint, *, now):
    """Record one scheduled attempt, rejecting silent source endpoint replacement."""
    guild_id = _guild(guild_id)
    source_fingerprint = _fingerprint(source_fingerprint)
    now = _timestamp(now)
    with closing(_open(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT source_fingerprint FROM rob_run_sync_state WHERE guild_id=?", (guild_id,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO rob_run_sync_state "
                    "(guild_id, source_fingerprint, last_attempt_at, updated_at) VALUES (?, ?, ?, ?)",
                    (guild_id, source_fingerprint, now, now),
                )
            elif row[0] != source_fingerprint:
                raise RobRunSourceChanged("Configured source changed; explicit re-baseline review required")
            else:
                conn.execute(
                    "UPDATE rob_run_sync_state SET last_attempt_at=?, updated_at=? WHERE guild_id=?",
                    (now, now, guild_id),
                )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def mark_failure(path, guild_id, source_fingerprint, *, now, error_code):
    """Record a bounded error code only; preserve all last-known-good snapshots."""
    guild_id = _guild(guild_id)
    source_fingerprint = _fingerprint(source_fingerprint)
    now = _timestamp(now)
    if not isinstance(error_code, str) or not _ERROR_CODE_RE.fullmatch(error_code):
        raise ValueError("Invalid sync error code")
    with closing(_open(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT source_fingerprint, consecutive_failures FROM rob_run_sync_state WHERE guild_id=?",
                (guild_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO rob_run_sync_state "
                    "(guild_id, source_fingerprint, last_attempt_at, last_error_at, last_error_code, "
                    "consecutive_failures, updated_at) VALUES (?, ?, ?, ?, ?, 1, ?)",
                    (guild_id, source_fingerprint, now, now, error_code, now),
                )
            else:
                if row[0] != source_fingerprint:
                    raise RobRunSourceChanged("Configured source changed; explicit re-baseline review required")
                conn.execute(
                    "UPDATE rob_run_sync_state SET last_attempt_at=?, last_error_at=?, last_error_code=?, "
                    "consecutive_failures=?, updated_at=? WHERE guild_id=?",
                    (now, now, error_code, row[1] + 1, now, guild_id),
                )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _diff_summary(old_text, new_text, *, old_title="", new_title="", old_url="", new_url=""):
    import difflib

    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    removed, added = [], []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed.extend(line.strip() for line in old_lines[i1:i2] if line.strip())
        if tag in ("replace", "insert"):
            added.extend(line.strip() for line in new_lines[j1:j2] if line.strip())
    lines = [f"Changed lines: −{len(removed)}, +{len(added)}."]
    if old_title != new_title:
        lines.extend((f"Title: {old_title[:160]}", f"→ {new_title[:160]}"))
    if old_url != new_url:
        lines.append("Source link changed; verify the new canonical source URL.")
    for line in removed[:6]:
        lines.append("− " + line[:220])
    for line in added[:6]:
        lines.append("+ " + line[:220])
    if len(removed) > 6 or len(added) > 6:
        lines.append("… additional line changes omitted")
    result = "\n".join(lines)
    return result[:_MAX_DIFF_CHARS]


def _prune_history(conn, guild_id, now, *, retention_seconds, per_section):
    cutoff = now - retention_seconds
    conn.execute(
        "DELETE FROM rob_run_snapshot_history WHERE guild_id=? AND changed_at<?",
        (guild_id, cutoff),
    )
    for section in SECTIONS:
        conn.execute(
            "DELETE FROM rob_run_snapshot_history WHERE history_id IN ("
            "SELECT history_id FROM rob_run_snapshot_history WHERE guild_id=? AND section=? "
            "ORDER BY changed_at DESC, history_id DESC LIMIT -1 OFFSET ?)",
            (guild_id, section, per_section),
        )
    # Candidate bodies are removed at decision time. Resolved metadata is retained
    # for at most the configured period; pending reviews are never auto-deleted.
    conn.execute(
        "DELETE FROM rob_run_reviews WHERE guild_id=? AND state<>'pending' AND decided_at<?",
        (guild_id, cutoff),
    )


def apply_feed(path, guild_id, source_fingerprint, sections, *, now, feed_hash,
               generated_at, etag=None, last_modified=None,
               retention_seconds=90 * 86400, history_per_section=20,
               review_due_seconds=24 * 3600):
    """Stage the first baseline and later changes without publishing source data.

    An initial baseline is stored unapproved only as a private review anchor;
    changed candidates remain separate. A human must approve before the caller
    edits an existing bot-owned card and calls ``approve_review``.
    """
    guild_id = _guild(guild_id)
    source_fingerprint = _fingerprint(source_fingerprint)
    now = _timestamp(now)
    generated_at = _timestamp(generated_at, "feed generation timestamp")
    feed_hash = _digest(feed_hash, "feed digest")
    etag = _validator(etag, 512, "ETag")
    last_modified = _validator(last_modified, 128, "Last-Modified")
    if (not isinstance(sections, (tuple, list)) or len(sections) != len(SECTIONS)
            or not isinstance(retention_seconds, int) or retention_seconds < 86400
            or not isinstance(history_per_section, int) or not 1 <= history_per_section <= 100
            or not isinstance(review_due_seconds, int) or not 3600 <= review_due_seconds <= 7 * 86400):
        raise ValueError("Invalid feed inventory or retention policy")
    normalized = [_validate_section_payload(row) for row in sections]
    if {row["section"] for row in normalized} != set(SECTIONS):
        raise ValueError("The complete ROB RUN section set is required")
    normalized.sort(key=lambda row: row["section"])
    canonical_feed = json.dumps(
        [{"section": row["section"], "content_hash": row["content_hash"]} for row in normalized],
        ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("ascii")
    if hashlib.sha256(canonical_feed).hexdigest() != feed_hash:
        raise ValueError("Feed digest does not match normalized sections")

    result = {"baseline": [], "unchanged": [], "staged": [], "pending": [],
              "source_advanced": [], "rejected": []}
    with closing(_open(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            state = conn.execute(
                "SELECT source_fingerprint FROM rob_run_sync_state WHERE guild_id=?", (guild_id,)
            ).fetchone()
            if state is None or state[0] != source_fingerprint:
                raise RobRunSourceChanged("Sync attempt is missing or source identity changed")

            for candidate in normalized:
                section = candidate["section"]
                current = conn.execute(
                    "SELECT content_hash, title, content_text, source_url FROM rob_run_snapshots "
                    "WHERE guild_id=? AND section=?", (guild_id, section),
                ).fetchone()
                if current is None:
                    prior = conn.execute(
                        "SELECT state FROM rob_run_reviews WHERE guild_id=? AND section=? AND candidate_hash=?",
                        (guild_id, section, candidate["content_hash"]),
                    ).fetchone()
                    if prior is not None:
                        if prior[0] == "rejected":
                            result["rejected"].append(section)
                            continue
                        raise RobRunStateConflict("A prior review exists without its baseline snapshot")
                    conn.execute(
                        "INSERT INTO rob_run_snapshots "
                        "(guild_id, section, content_hash, title, content_text, source_url, checked_at, changed_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (guild_id, section, candidate["content_hash"], candidate["title"],
                         candidate["content_text"], candidate["source_url"], now, now),
                    )
                    initial_summary = (
                        "Initial baseline candidate: review the complete source data and canonical link "
                        "before any source-derived content is shown in Discord."
                    )
                    conn.execute(
                        "INSERT INTO rob_run_reviews "
                        "(guild_id, section, base_hash, candidate_hash, latest_hash_seen, latest_seen_at, "
                        "title, candidate_text, source_url, diff_summary, state, delivery_state, created_at, review_due_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'ready', ?, ?)",
                        (guild_id, section, candidate["content_hash"], candidate["content_hash"],
                         candidate["content_hash"], now, candidate["title"], candidate["content_text"],
                         candidate["source_url"], initial_summary, now, now + review_due_seconds),
                    )
                    result["baseline"].append(section)
                    result["staged"].append(section)
                    continue

                current_hash, current_title, current_text, current_url = current
                pending = conn.execute(
                    "SELECT review_id, base_hash, candidate_hash FROM rob_run_reviews "
                    "WHERE guild_id=? AND section=? AND state='pending'",
                    (guild_id, section),
                ).fetchone()
                if pending is not None:
                    review_id, base_hash, pending_hash = pending
                    if base_hash != current_hash:
                        raise RobRunStateConflict("Pending review no longer matches its base snapshot")
                    conn.execute(
                        "UPDATE rob_run_reviews SET latest_hash_seen=?, latest_seen_at=? WHERE review_id=?",
                        (candidate["content_hash"], now, review_id),
                    )
                    if pending_hash == candidate["content_hash"]:
                        result["pending"].append(section)
                    else:
                        result["source_advanced"].append(section)
                    continue

                if current_hash == candidate["content_hash"]:
                    conn.execute(
                        "UPDATE rob_run_snapshots SET checked_at=? WHERE guild_id=? AND section=? "
                        "AND content_hash=?",
                        (now, guild_id, section, current_hash),
                    )
                    result["unchanged"].append(section)
                    continue

                prior = conn.execute(
                    "SELECT state FROM rob_run_reviews "
                    "WHERE guild_id=? AND section=? AND candidate_hash=?",
                    (guild_id, section, candidate["content_hash"]),
                ).fetchone()
                if prior is not None:
                    prior_state = prior[0]
                    if prior_state == "rejected":
                        result["rejected"].append(section)
                        continue
                    if prior_state == "approved" and current_hash == candidate["content_hash"]:
                        result["unchanged"].append(section)
                        continue
                    raise RobRunStateConflict("A prior review conflicts with the current snapshot")

                summary = _diff_summary(
                    current_text, candidate["content_text"], old_title=current_title,
                    new_title=candidate["title"], old_url=current_url, new_url=candidate["source_url"],
                )
                conn.execute(
                    "INSERT INTO rob_run_reviews "
                    "(guild_id, section, base_hash, candidate_hash, latest_hash_seen, latest_seen_at, "
                    "title, candidate_text, source_url, diff_summary, state, delivery_state, created_at, review_due_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'ready', ?, ?)",
                    (guild_id, section, current_hash, candidate["content_hash"], candidate["content_hash"], now,
                     candidate["title"], candidate["content_text"], candidate["source_url"], summary,
                     now, now + review_due_seconds),
                )
                result["staged"].append(section)

            conn.execute(
                "UPDATE rob_run_sync_state SET last_success_at=?, last_error_at=NULL, last_error_code=NULL, "
                "consecutive_failures=0, etag=?, last_modified=?, feed_hash=?, feed_generated_at=?, "
                "updated_at=? WHERE guild_id=? AND source_fingerprint=?",
                (now, etag, last_modified, feed_hash, generated_at, now, guild_id, source_fingerprint),
            )
            _prune_history(conn, guild_id, now, retention_seconds=retention_seconds,
                           per_section=history_per_section)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return result


def get_sync_state(path, guild_id):
    guild_id = _guild(guild_id)
    with closing(_open(path, readonly=True)) as conn:
        row = conn.execute(
            "SELECT source_fingerprint, last_attempt_at, last_success_at, last_error_at, "
            "last_error_code, consecutive_failures, etag, last_modified, feed_hash, feed_generated_at "
            "FROM rob_run_sync_state WHERE guild_id=?", (guild_id,),
        ).fetchone()
    if row is None:
        return None
    return dict(zip(("source_fingerprint", "last_attempt_at", "last_success_at", "last_error_at",
                     "last_error_code", "consecutive_failures", "etag", "last_modified",
                     "feed_hash", "feed_generated_at"), row))


def get_snapshot(path, guild_id, section):
    guild_id = _guild(guild_id)
    section = _section(section)
    with closing(_open(path, readonly=True)) as conn:
        row = conn.execute(
            "SELECT content_hash, title, content_text, source_url, checked_at, changed_at, approved_by "
            "FROM rob_run_snapshots WHERE guild_id=? AND section=?", (guild_id, section),
        ).fetchone()
    if row is None:
        return None
    return dict(zip(("content_hash", "title", "content_text", "source_url", "checked_at", "changed_at",
                     "approved_by"), row))


def pending_count(path, guild_id):
    guild_id = _guild(guild_id)
    with closing(_open(path, readonly=True)) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM rob_run_reviews WHERE guild_id=? AND state='pending'", (guild_id,)
        ).fetchone()[0]


def list_reviews(path, guild_id, *, limit=10):
    guild_id = _guild(guild_id)
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("Invalid review limit")
    with closing(_open(path, readonly=True)) as conn:
        rows = conn.execute(
            "SELECT review_id, section, base_hash, candidate_hash, latest_hash_seen, latest_seen_at, "
            "title, candidate_text, source_url, diff_summary, delivery_state, delivery_attempts, "
            "last_delivery_at, delivery_error_code, created_at, review_due_at "
            "FROM rob_run_reviews WHERE guild_id=? AND state='pending' "
            "ORDER BY created_at, review_id LIMIT ?", (guild_id, limit),
        ).fetchall()
    fields = ("review_id", "section", "base_hash", "candidate_hash", "latest_hash_seen",
              "latest_seen_at", "title", "candidate_text", "source_url", "diff_summary",
              "delivery_state", "delivery_attempts", "last_delivery_at", "delivery_error_code",
              "created_at", "review_due_at")
    return [dict(zip(fields, row)) for row in rows]


def get_review(path, guild_id, review_id):
    guild_id = _guild(guild_id)
    if type(review_id) is not int or review_id <= 0:
        raise ValueError("Invalid review ID")
    with closing(_open(path, readonly=True)) as conn:
        row = conn.execute(
            "SELECT review_id, section, base_hash, candidate_hash, latest_hash_seen, latest_seen_at, "
            "title, candidate_text, source_url, diff_summary, delivery_state, delivery_attempts, "
            "last_delivery_at, delivery_error_code, created_at, review_due_at, state "
            "FROM rob_run_reviews WHERE guild_id=? AND review_id=?",
            (guild_id, review_id),
        ).fetchone()
    if row is None:
        return None
    fields = ("review_id", "section", "base_hash", "candidate_hash", "latest_hash_seen",
              "latest_seen_at", "title", "candidate_text", "source_url", "diff_summary",
              "delivery_state", "delivery_attempts", "last_delivery_at", "delivery_error_code",
              "created_at", "review_due_at", "state")
    return dict(zip(fields, row))


def _review_for_update(conn, guild_id, review_id):
    review = conn.execute(
        "SELECT section, base_hash, candidate_hash, latest_hash_seen, title, candidate_text, "
        "source_url, diff_summary, state, delivery_state, delivery_attempts, last_delivery_at "
        "FROM rob_run_reviews WHERE guild_id=? AND review_id=?",
        (guild_id, review_id),
    ).fetchone()
    if review is None:
        raise RobRunStateConflict("Review no longer exists")
    fields = ("section", "base_hash", "candidate_hash", "latest_hash_seen", "title", "candidate_text",
              "source_url", "diff_summary", "state", "delivery_state", "delivery_attempts", "last_delivery_at")
    return dict(zip(fields, review))


def begin_delivery(path, guild_id, review_id, *, reviewer_id, now, max_source_age,
                   retry_unknown=False, decision="approve"):
    """Lease one explicit human decision; no Discord request occurs in the transaction."""
    guild_id = _guild(guild_id)
    if type(review_id) is not int or review_id <= 0 or type(reviewer_id) is not int or reviewer_id <= 0:
        raise ValueError("Invalid reviewer or review ID")
    now = _timestamp(now)
    if (type(max_source_age) is not int or not 60 <= max_source_age <= 24 * 3600
            or type(retry_unknown) is not bool or decision not in ("approve", "reject")):
        raise ValueError("Invalid source freshness limit or review decision")
    with closing(_open(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            review = _review_for_update(conn, guild_id, review_id)
            if review["state"] != "pending" or review["candidate_text"] is None:
                raise RobRunStateConflict("Review is no longer pending")
            if decision == "approve":
                if review["latest_hash_seen"] != review["candidate_hash"]:
                    raise RobRunReviewStale("Source changed after this candidate; refresh before deciding")
                sync = conn.execute(
                    "SELECT last_success_at FROM rob_run_sync_state WHERE guild_id=?", (guild_id,)
                ).fetchone()
                if (sync is None or sync[0] is None or now < sync[0] - 300
                        or now - sync[0] > max_source_age):
                    raise RobRunReviewStale("Latest successful source check is too old; wait for the next check")
            current = conn.execute(
                "SELECT content_hash FROM rob_run_snapshots WHERE guild_id=? AND section=?",
                (guild_id, review["section"]),
            ).fetchone()
            if current is None or current[0] != review["base_hash"]:
                raise RobRunStateConflict("Current snapshot no longer matches the review base")
            delivery_state = review["delivery_state"]
            if delivery_state in ("in_progress", "unknown") and not retry_unknown:
                raise RobRunReviewStale("A prior Discord edit may be partial; explicit retry confirmation is required")
            conn.execute(
                "UPDATE rob_run_reviews SET delivery_state='in_progress', delivery_attempts=delivery_attempts+1, "
                "last_delivery_at=?, delivery_error_code=NULL WHERE guild_id=? AND review_id=? AND state='pending'",
                (now, guild_id, review_id),
            )
            conn.commit()
            review["delivery_attempts"] += 1
            review["delivery_state"] = "in_progress"
            review["last_delivery_at"] = now
            return review
        except BaseException:
            conn.rollback()
            raise


def mark_delivery_unknown(path, guild_id, review_id, *, now, error_code):
    guild_id = _guild(guild_id)
    if type(review_id) is not int or review_id <= 0:
        raise ValueError("Invalid review ID")
    now = _timestamp(now)
    if not isinstance(error_code, str) or not _ERROR_CODE_RE.fullmatch(error_code):
        raise ValueError("Invalid delivery error code")
    with closing(_open(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            updated = conn.execute(
                "UPDATE rob_run_reviews SET delivery_state='unknown', last_delivery_at=?, "
                "delivery_error_code=? WHERE guild_id=? AND review_id=? AND state='pending' "
                "AND delivery_state='in_progress'",
                (now, error_code, guild_id, review_id),
            ).rowcount
            if updated != 1:
                raise RobRunStateConflict("Review delivery state changed")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def approve_review(path, guild_id, review_id, *, reviewer_id, now,
                   retention_seconds=90 * 86400, history_per_section=20):
    """Commit a reviewer-approved candidate after tracked Discord edits succeeded."""
    guild_id = _guild(guild_id)
    if type(review_id) is not int or review_id <= 0 or type(reviewer_id) is not int or reviewer_id <= 0:
        raise ValueError("Invalid reviewer or review ID")
    now = _timestamp(now)
    if (not isinstance(retention_seconds, int) or retention_seconds < 86400
            or not isinstance(history_per_section, int) or not 1 <= history_per_section <= 100):
        raise ValueError("Invalid retention policy")
    with closing(_open(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            review = _review_for_update(conn, guild_id, review_id)
            if (review["state"] != "pending" or review["delivery_state"] != "in_progress"
                    or review["candidate_text"] is None
                    or review["latest_hash_seen"] != review["candidate_hash"]):
                raise RobRunStateConflict("Review changed or delivery was not active")
            snapshot = conn.execute(
                "SELECT content_hash, title, approved_by FROM rob_run_snapshots "
                "WHERE guild_id=? AND section=?",
                (guild_id, review["section"]),
            ).fetchone()
            if snapshot is None or snapshot[0] != review["base_hash"]:
                raise RobRunStateConflict("Snapshot changed before review commit")
            changed_at = _timestamp(review["last_delivery_at"], "delivery timestamp")
            initial_baseline = snapshot[2] is None
            if not initial_baseline:
                conn.execute(
                    "INSERT INTO rob_run_snapshot_history "
                    "(guild_id, section, old_hash, new_hash, old_title, new_title, source_url, "
                    "diff_summary, changed_at, reviewer_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (guild_id, review["section"], review["base_hash"], review["candidate_hash"],
                     snapshot[1], review["title"], review["source_url"], review["diff_summary"],
                     changed_at, reviewer_id),
                )
            conn.execute(
                "UPDATE rob_run_snapshots SET content_hash=?, title=?, content_text=?, source_url=?, "
                "checked_at=?, changed_at=?, approved_by=? "
                "WHERE guild_id=? AND section=? AND content_hash=?",
                (review["candidate_hash"], review["title"], review["candidate_text"],
                 review["source_url"], changed_at, changed_at, reviewer_id,
                 guild_id, review["section"], review["base_hash"]),
            )
            conn.execute(
                "UPDATE rob_run_reviews SET state='approved', candidate_text=NULL, delivery_state='complete', "
                "decided_by=?, decided_at=?, delivery_error_code=NULL WHERE guild_id=? AND review_id=? "
                "AND state='pending'",
                (reviewer_id, now, guild_id, review_id),
            )
            _prune_history(conn, guild_id, now, retention_seconds=retention_seconds,
                           per_section=history_per_section)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def reject_review(path, guild_id, review_id, *, reviewer_id, now, restored=False,
                  retention_seconds=90 * 86400, history_per_section=20):
    """Reject without changing the approved snapshot; restore cards first if edits were uncertain."""
    guild_id = _guild(guild_id)
    if type(review_id) is not int or review_id <= 0 or type(reviewer_id) is not int or reviewer_id <= 0:
        raise ValueError("Invalid reviewer or review ID")
    now = _timestamp(now)
    if type(restored) is not bool:
        raise ValueError("Invalid restoration acknowledgement")
    with closing(_open(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            review = _review_for_update(conn, guild_id, review_id)
            if review["state"] != "pending" or review["candidate_text"] is None:
                raise RobRunStateConflict("Review is no longer pending")
            if review["delivery_state"] in ("in_progress", "unknown") and not restored:
                raise RobRunReviewStale("Restore tracked cards before rejecting this uncertain edit")
            if restored and review["delivery_state"] != "in_progress":
                raise RobRunStateConflict("Tracked-card restoration was not reserved")
            snapshot = conn.execute(
                "SELECT content_hash, approved_by FROM rob_run_snapshots "
                "WHERE guild_id=? AND section=?",
                (guild_id, review["section"]),
            ).fetchone()
            discard_unapproved = (
                snapshot is not None and snapshot[0] == review["base_hash"] and snapshot[1] is None
            )
            conn.execute(
                "UPDATE rob_run_reviews SET state='rejected', candidate_text=NULL, "
                "delivery_state=?, decided_by=?, decided_at=?, delivery_error_code=NULL "
                "WHERE guild_id=? AND review_id=? AND state='pending'",
                ("complete" if restored else review["delivery_state"], reviewer_id, now, guild_id, review_id),
            )
            if discard_unapproved:
                removed = conn.execute(
                    "DELETE FROM rob_run_snapshots WHERE guild_id=? AND section=? "
                    "AND content_hash=? AND approved_by IS NULL",
                    (guild_id, review["section"], review["base_hash"]),
                ).rowcount
                if removed != 1:
                    raise RobRunStateConflict("Unapproved baseline changed while being rejected")
            _prune_history(conn, guild_id, now, retention_seconds=retention_seconds,
                           per_section=history_per_section)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def recent_history(path, guild_id, *, limit=3):
    """Read a small bounded set of reviewer-approved change summaries."""
    guild_id = _guild(guild_id)
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError("Invalid history limit")
    with closing(_open(path, readonly=True)) as conn:
        rows = conn.execute(
            "SELECT section, old_hash, new_hash, old_title, new_title, source_url, "
            "diff_summary, changed_at, reviewer_id FROM rob_run_snapshot_history "
            "WHERE guild_id=? ORDER BY changed_at DESC, history_id DESC LIMIT ?",
            (guild_id, limit),
        ).fetchall()
    fields = ("section", "old_hash", "new_hash", "old_title", "new_title", "source_url",
              "diff_summary", "changed_at", "reviewer_id")
    return [dict(zip(fields, row)) for row in rows]


def snapshot_inventory(path, guild_id):
    """Read a compact status inventory without returning full source text."""
    guild_id = _guild(guild_id)
    with closing(_open(path, readonly=True)) as conn:
        rows = conn.execute(
            "SELECT section, content_hash, title, source_url, checked_at, changed_at "
            "FROM rob_run_snapshots WHERE guild_id=? ORDER BY section", (guild_id,),
        ).fetchall()
    return [dict(zip(("section", "content_hash", "title", "source_url", "checked_at", "changed_at"), row))
            for row in rows]


__all__ = [
    "SECTIONS", "RobRunStateError", "RobRunStateConflict", "RobRunSourceChanged", "RobRunReviewStale",
    "schema_status", "begin_attempt", "mark_failure", "apply_feed", "get_sync_state", "get_snapshot",
    "pending_count", "list_reviews", "get_review", "begin_delivery", "mark_delivery_unknown",
    "approve_review", "reject_review", "recent_history", "snapshot_inventory",
]
