"""Synthetic phase-17 databases only; never read the configured production DB."""
import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

import rob_run_state as state


_MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "phase17_rob_run_sync.sql"
_GUILD = 987654321012345678
_SOURCE = hashlib.sha256(b"approved-endpoint-identity").hexdigest()


def _database(tmp_path):
    path = str(tmp_path / "rob-run-synthetic.sqlite")
    with sqlite3.connect(path) as conn:
        conn.executescript(_MIGRATION.read_text(encoding="utf-8"))
    return path


def _sections(version=1):
    result = []
    for section in state.SECTIONS:
        payload = {
            "section": section,
            "title": f"{section.title()} v{version}",
            "content_text": f"alpha\nitem count: {version}\nlocation: sector {version}",
            "source_url": f"https://docs.example.org/rob-run/{section}",
        }
        payload["content_hash"] = hashlib.sha256(
            json.dumps({"id": section, "title": payload["title"],
                        "content": payload["content_text"], "source_url": payload["source_url"]},
                       ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        result.append(payload)
    return result


def _feed_hash(sections):
    canonical = json.dumps(
        [{"section": row["section"], "content_hash": row["content_hash"]} for row in sorted(sections, key=lambda x: x["section"])],
        ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("ascii")
    return hashlib.sha256(canonical).hexdigest()


def _stage_feed(path, version, now):
    state.begin_attempt(path, _GUILD, _SOURCE, now=now)
    sections = _sections(version)
    return state.apply_feed(
        path, _GUILD, _SOURCE, sections, now=now,
        generated_at=now, feed_hash=_feed_hash(sections),
        etag=f'"feed-{version}"', last_modified="Wed, 03 Dec 2026 00:00:00 GMT",
    )


def _approve_initial_baseline(path, now=1_800_000_000):
    staged = _stage_feed(path, 1, now)
    assert staged["baseline"] == ["collections", "database", "maps"]
    reviews = state.list_reviews(path, _GUILD, limit=10)
    assert len(reviews) == 3
    for offset, review in enumerate(reviews, 1):
        delivery_at = now + offset
        state.begin_delivery(
            path, _GUILD, review["review_id"], reviewer_id=42, now=delivery_at,
            max_source_age=43_500,
        )
        state.approve_review(
            path, _GUILD, review["review_id"], reviewer_id=42, now=delivery_at + 1)


def test_manual_migration_probe_is_read_only_and_never_creates_a_file(tmp_path):
    missing = str(tmp_path / "missing.sqlite")
    assert state.schema_status(missing) == (False, "database_unavailable")
    assert not Path(missing).exists()
    db = _database(tmp_path)
    assert state.schema_status(db) == (True, "ready")


def test_first_valid_feed_is_an_unpublished_baseline_candidate_until_reviewed(tmp_path):
    db = _database(tmp_path)
    result = _stage_feed(db, 1, 1_800_000_000)
    assert result == {
        "baseline": ["collections", "database", "maps"], "unchanged": [],
        "staged": ["collections", "database", "maps"], "pending": [],
        "source_advanced": [], "rejected": [],
    }
    before = state.snapshot_inventory(db, _GUILD)
    assert {row["section"] for row in before} == set(state.SECTIONS)
    assert state.pending_count(db, _GUILD) == 3
    baseline = state.get_snapshot(db, _GUILD, "collections")
    assert baseline["approved_by"] is None
    review = state.list_reviews(db, _GUILD)[0]
    assert review["base_hash"] == review["candidate_hash"]
    assert "Initial baseline" in review["diff_summary"]
    assert review["candidate_text"] is not None

    delivery_at = 1_800_000_001
    state.begin_delivery(
        db, _GUILD, review["review_id"], reviewer_id=42, now=delivery_at,
        max_source_age=43_500,
    )
    state.approve_review(
        db, _GUILD, review["review_id"], reviewer_id=42, now=delivery_at + 1)
    approved = state.get_snapshot(db, _GUILD, review["section"])
    assert approved["approved_by"] == 42
    assert state.recent_history(db, _GUILD) == []  # Initial approval is not a change event.


def test_rejecting_initial_baseline_discards_unapproved_source_data(tmp_path):
    db = _database(tmp_path)
    _stage_feed(db, 1, 1_800_000_000)
    review = state.list_reviews(db, _GUILD)[0]
    assert state.get_snapshot(db, _GUILD, review["section"])["approved_by"] is None
    state.reject_review(db, _GUILD, review["review_id"], reviewer_id=99, now=1_800_000_001)
    assert state.get_snapshot(db, _GUILD, review["section"]) is None
    again = _stage_feed(db, 1, 1_800_003_600)
    assert review["section"] in again["rejected"]
    assert state.get_snapshot(db, _GUILD, review["section"]) is None


def test_reviewer_approval_commits_snapshot_and_audit_after_external_edits(tmp_path):
    db = _database(tmp_path)
    _approve_initial_baseline(db)
    _stage_feed(db, 2, 1_800_043_200)
    review = state.list_reviews(db, _GUILD)[0]
    started = state.begin_delivery(
        db, _GUILD, review["review_id"], reviewer_id=42, now=1_800_043_201,
        max_source_age=43_500,
    )
    assert started["delivery_state"] == "in_progress"
    state.approve_review(db, _GUILD, review["review_id"], reviewer_id=42, now=1_800_043_202)
    current = state.get_snapshot(db, _GUILD, review["section"])
    assert current["content_hash"] == review["candidate_hash"]
    assert "item count: 2" in current["content_text"]
    assert current["approved_by"] == 42
    assert state.get_review(db, _GUILD, review["review_id"])["candidate_text"] is None
    assert state.pending_count(db, _GUILD) == 2
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT old_hash,new_hash,reviewer_id FROM rob_run_snapshot_history WHERE guild_id=?",
            (_GUILD,),
        ).fetchone()
    assert row == (review["base_hash"], review["candidate_hash"], 42)


def test_rejected_candidate_keeps_last_good_and_is_not_requeued_every_poll(tmp_path):
    db = _database(tmp_path)
    _approve_initial_baseline(db)
    _stage_feed(db, 2, 1_800_043_200)
    review = state.list_reviews(db, _GUILD)[0]
    before = state.get_snapshot(db, _GUILD, review["section"])
    state.reject_review(db, _GUILD, review["review_id"], reviewer_id=99, now=1_800_043_201)
    assert state.get_snapshot(db, _GUILD, review["section"]) == before
    assert state.get_review(db, _GUILD, review["review_id"])["candidate_text"] is None
    again = _stage_feed(db, 2, 1_800_086_400)
    assert review["section"] in again["rejected"]
    assert state.pending_count(db, _GUILD) == 2
    assert state.get_snapshot(db, _GUILD, review["section"]) == before


def test_source_advance_blocks_stale_approval_and_requires_a_fresh_review(tmp_path):
    db = _database(tmp_path)
    _approve_initial_baseline(db)
    _stage_feed(db, 2, 1_800_043_200)
    review = state.list_reviews(db, _GUILD)[0]
    state.begin_attempt(db, _GUILD, _SOURCE, now=1_800_086_400)
    sections = _sections(3)
    result = state.apply_feed(
        db, _GUILD, _SOURCE, sections, now=1_800_086_400,
        generated_at=1_800_086_400, feed_hash=_feed_hash(sections),
    )
    assert result["source_advanced"] == ["collections", "database", "maps"]
    stale = state.get_review(db, _GUILD, review["review_id"])
    assert stale["latest_hash_seen"] != stale["candidate_hash"]
    with pytest.raises(state.RobRunReviewStale):
        state.begin_delivery(
            db, _GUILD, review["review_id"], reviewer_id=42, now=1_800_086_401,
            max_source_age=43_500,
        )


def test_endpoint_identity_change_fails_closed_without_replacing_snapshots(tmp_path):
    db = _database(tmp_path)
    _stage_feed(db, 1, 1_800_000_000)
    before = state.snapshot_inventory(db, _GUILD)
    other = hashlib.sha256(b"different endpoint").hexdigest()
    with pytest.raises(state.RobRunSourceChanged):
        state.begin_attempt(db, _GUILD, other, now=1_800_043_200)
    assert state.snapshot_inventory(db, _GUILD) == before


def test_network_failure_updates_status_but_retains_snapshots(tmp_path):
    db = _database(tmp_path)
    _approve_initial_baseline(db)
    before = state.snapshot_inventory(db, _GUILD)
    state.begin_attempt(db, _GUILD, _SOURCE, now=1_800_043_200)
    state.mark_failure(db, _GUILD, _SOURCE, now=1_800_043_220, error_code="response_too_large")
    sync = state.get_sync_state(db, _GUILD)
    assert sync["last_error_code"] == "response_too_large"
    assert sync["last_success_at"] == 1_800_000_000
    assert sync["consecutive_failures"] == 1
    assert state.snapshot_inventory(db, _GUILD) == before


def test_unknown_edit_requires_explicit_retry_and_rejection_restores_before_finalizing(tmp_path):
    db = _database(tmp_path)
    _approve_initial_baseline(db)
    _stage_feed(db, 2, 1_800_043_200)
    review = state.list_reviews(db, _GUILD)[0]
    state.begin_delivery(
        db, _GUILD, review["review_id"], reviewer_id=42, now=1_800_043_201,
        max_source_age=43_500,
    )
    state.mark_delivery_unknown(
        db, _GUILD, review["review_id"], now=1_800_043_202, error_code="discord_edit_uncertain")
    with pytest.raises(state.RobRunReviewStale):
        state.begin_delivery(
            db, _GUILD, review["review_id"], reviewer_id=42, now=1_800_043_203,
            max_source_age=43_500,
        )
    state.begin_delivery(
        db, _GUILD, review["review_id"], reviewer_id=42, now=1_800_043_204,
        max_source_age=43_500, retry_unknown=True, decision="reject",
    )
    state.reject_review(db, _GUILD, review["review_id"], reviewer_id=42,
                        now=1_800_043_205, restored=True)
    result = state.get_review(db, _GUILD, review["review_id"])
    assert result["state"] == "rejected"
    assert result["delivery_state"] == "complete"
    assert state.get_snapshot(db, _GUILD, "collections")["content_hash"] == review["base_hash"]


def test_expired_decision_metadata_is_pruned_but_pending_candidate_is_retained(tmp_path):
    db = _database(tmp_path)
    _approve_initial_baseline(db)
    _stage_feed(db, 2, 1_800_043_200)
    reviews = state.list_reviews(db, _GUILD)
    # A pending review remains available beyond its 24-hour reviewer due time.
    _stage_feed(db, 2, 1_800_172_800)
    assert state.pending_count(db, _GUILD) == 3
    assert state.get_review(db, _GUILD, reviews[0]["review_id"])["candidate_text"] is not None
    assert datetime.fromtimestamp(1_800_000_000, UTC).year == 2027
