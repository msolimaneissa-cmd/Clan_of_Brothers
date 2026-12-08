-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, after a verified backup.
-- ROB RUN sync never installs this schema; review its source and permission scope separately.
-- back up first, and obtain separate approval before any production migration.
-- Source content is bounded; pending reviewer candidates are retained until a
-- decision, while resolved candidate bodies are cleared and audit summaries age out.
CREATE TABLE IF NOT EXISTS rob_run_sync_state (
    guild_id INTEGER PRIMARY KEY CHECK (guild_id > 0),
    source_fingerprint TEXT NOT NULL CHECK (length(source_fingerprint) = 64),
    last_attempt_at REAL CHECK (last_attempt_at IS NULL OR last_attempt_at > 0),
    last_success_at REAL CHECK (last_success_at IS NULL OR last_success_at > 0),
    last_error_at REAL CHECK (last_error_at IS NULL OR last_error_at > 0),
    last_error_code TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    etag TEXT,
    last_modified TEXT,
    feed_hash TEXT CHECK (feed_hash IS NULL OR length(feed_hash) = 64),
    feed_generated_at REAL CHECK (feed_generated_at IS NULL OR feed_generated_at > 0),
    updated_at REAL NOT NULL CHECK (updated_at > 0)
);

CREATE TABLE IF NOT EXISTS rob_run_snapshots (
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    section TEXT NOT NULL CHECK (section IN ('collections', 'database', 'maps')),
    content_hash TEXT NOT NULL CHECK (length(content_hash) = 64),
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 256),
    content_text TEXT NOT NULL CHECK (length(content_text) BETWEEN 1 AND 30000),
    source_url TEXT NOT NULL CHECK (length(source_url) BETWEEN 1 AND 2048),
    checked_at REAL NOT NULL CHECK (checked_at > 0),
    changed_at REAL NOT NULL CHECK (changed_at > 0),
    approved_by INTEGER CHECK (approved_by IS NULL OR approved_by > 0),
    PRIMARY KEY (guild_id, section)
);

CREATE TABLE IF NOT EXISTS rob_run_reviews (
    review_id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    section TEXT NOT NULL CHECK (section IN ('collections', 'database', 'maps')),
    base_hash TEXT NOT NULL CHECK (length(base_hash) = 64),
    candidate_hash TEXT NOT NULL CHECK (length(candidate_hash) = 64),
    latest_hash_seen TEXT NOT NULL CHECK (length(latest_hash_seen) = 64),
    latest_seen_at REAL NOT NULL CHECK (latest_seen_at > 0),
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 256),
    candidate_text TEXT,
    source_url TEXT NOT NULL CHECK (length(source_url) BETWEEN 1 AND 2048),
    diff_summary TEXT NOT NULL CHECK (length(diff_summary) BETWEEN 1 AND 3000),
    state TEXT NOT NULL CHECK (state IN ('pending', 'approved', 'rejected')),
    delivery_state TEXT NOT NULL DEFAULT 'ready'
        CHECK (delivery_state IN ('ready', 'in_progress', 'unknown', 'complete')),
    delivery_attempts INTEGER NOT NULL DEFAULT 0 CHECK (delivery_attempts >= 0),
    last_delivery_at REAL CHECK (last_delivery_at IS NULL OR last_delivery_at > 0),
    delivery_error_code TEXT,
    created_at REAL NOT NULL CHECK (created_at > 0),
    review_due_at REAL NOT NULL CHECK (review_due_at > created_at),
    decided_by INTEGER CHECK (decided_by IS NULL OR decided_by > 0),
    decided_at REAL CHECK (decided_at IS NULL OR decided_at > 0),
    UNIQUE (guild_id, section, candidate_hash),
    CHECK ((state = 'pending' AND candidate_text IS NOT NULL AND decided_by IS NULL AND decided_at IS NULL)
        OR (state IN ('approved', 'rejected') AND candidate_text IS NULL
            AND decided_by IS NOT NULL AND decided_at IS NOT NULL)),
    CHECK (candidate_text IS NULL OR length(candidate_text) BETWEEN 1 AND 30000)
);

CREATE UNIQUE INDEX IF NOT EXISTS rob_run_reviews_pending_section
    ON rob_run_reviews(guild_id, section) WHERE state = 'pending';

CREATE TABLE IF NOT EXISTS rob_run_snapshot_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    section TEXT NOT NULL CHECK (section IN ('collections', 'database', 'maps')),
    old_hash TEXT NOT NULL CHECK (length(old_hash) = 64),
    new_hash TEXT NOT NULL CHECK (length(new_hash) = 64),
    old_title TEXT NOT NULL CHECK (length(old_title) BETWEEN 1 AND 256),
    new_title TEXT NOT NULL CHECK (length(new_title) BETWEEN 1 AND 256),
    source_url TEXT NOT NULL CHECK (length(source_url) BETWEEN 1 AND 2048),
    diff_summary TEXT NOT NULL CHECK (length(diff_summary) BETWEEN 1 AND 3000),
    changed_at REAL NOT NULL CHECK (changed_at > 0),
    reviewer_id INTEGER NOT NULL CHECK (reviewer_id > 0)
);

CREATE INDEX IF NOT EXISTS rob_run_snapshot_history_recent
    ON rob_run_snapshot_history(guild_id, section, changed_at DESC);
