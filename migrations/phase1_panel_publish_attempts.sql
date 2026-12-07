-- MANUAL ONLY. Never run automatically at import, startup, or command invocation.
-- Back up and test restoration, review, and obtain production migration approval first.
-- Successful/adopted rows are retained to prevent an automatic second publication.
CREATE TABLE panel_publish_attempts (
    guild_id INTEGER NOT NULL,
    panel_key TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'recorded', 'adopted')),
    message_id INTEGER,
    attempt_marker TEXT UNIQUE,
    CHECK (status = 'adopted' OR (attempt_marker IS NOT NULL AND length(attempt_marker) = 32)),
    PRIMARY KEY (guild_id, panel_key)
);
