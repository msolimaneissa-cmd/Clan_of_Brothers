-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
-- Reserved/unknown Discord effects never expire into an automatic retry.
CREATE TABLE IF NOT EXISTS streamer_effect_intents (
    intent_id TEXT NOT NULL,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN (
        'sync', 'register_role', 'remove', 'legacy_channel_delete', 'stale_channel_archive', 'retire_category'
    )),
    resource_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'unknown', 'done')),
    snapshot_hash TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (intent_id, resource_key)
);

CREATE UNIQUE INDEX IF NOT EXISTS streamer_effect_open_resource
ON streamer_effect_intents(guild_id, resource_key)
WHERE state IN ('reserved', 'unknown');

CREATE INDEX IF NOT EXISTS streamer_effect_intent_history
ON streamer_effect_intents(guild_id, user_id, updated_at DESC);

-- These guards coordinate the new workflows with every existing DB writer,
-- including older SQL paths. The finalizer marks its intent done inside the same
-- BEGIN IMMEDIATE transaction before applying its compare-and-set writes.
CREATE TRIGGER IF NOT EXISTS streamer_effect_guard_streamers_insert
BEFORE INSERT ON streamers
WHEN EXISTS (
    SELECT 1 FROM streamer_effect_intents i
    WHERE i.guild_id=NEW.guild_id AND i.state IN ('reserved','unknown') AND (
        (i.user_id>0 AND i.user_id=NEW.user_id)
        OR i.resource_key='category:' || NEW.category_id
        OR i.resource_key='channel:' || NEW.ch_live
        OR i.resource_key='channel:' || NEW.ch_yt
        OR i.resource_key='channel:' || NEW.ch_fans
        OR i.resource_key='role:' || NEW.followers_role_id
    )
)
BEGIN SELECT RAISE(ABORT, 'streamer effect requires manual review'); END;

CREATE TRIGGER IF NOT EXISTS streamer_effect_guard_streamers_update
BEFORE UPDATE ON streamers
WHEN EXISTS (
    SELECT 1 FROM streamer_effect_intents i
    WHERE i.state IN ('reserved','unknown') AND (
        (i.guild_id=OLD.guild_id AND (
            (i.user_id>0 AND i.user_id=OLD.user_id)
            OR i.resource_key='category:' || OLD.category_id
            OR i.resource_key='channel:' || OLD.ch_live
            OR i.resource_key='channel:' || OLD.ch_yt
            OR i.resource_key='channel:' || OLD.ch_fans
            OR i.resource_key='role:' || OLD.followers_role_id
        )) OR (i.guild_id=NEW.guild_id AND (
            (i.user_id>0 AND i.user_id=NEW.user_id)
            OR i.resource_key='category:' || NEW.category_id
            OR i.resource_key='channel:' || NEW.ch_live
            OR i.resource_key='channel:' || NEW.ch_yt
            OR i.resource_key='channel:' || NEW.ch_fans
            OR i.resource_key='role:' || NEW.followers_role_id
        ))
    )
)
BEGIN SELECT RAISE(ABORT, 'streamer effect requires manual review'); END;

CREATE TRIGGER IF NOT EXISTS streamer_effect_guard_streamers_delete
BEFORE DELETE ON streamers
WHEN EXISTS (
    SELECT 1 FROM streamer_effect_intents i
    WHERE i.guild_id=OLD.guild_id AND i.state IN ('reserved','unknown') AND (
        (i.user_id>0 AND i.user_id=OLD.user_id)
        OR i.resource_key='category:' || OLD.category_id
        OR i.resource_key='channel:' || OLD.ch_live
        OR i.resource_key='channel:' || OLD.ch_yt
        OR i.resource_key='channel:' || OLD.ch_fans
        OR i.resource_key='role:' || OLD.followers_role_id
    )
)
BEGIN SELECT RAISE(ABORT, 'streamer effect requires manual review'); END;

CREATE TRIGGER IF NOT EXISTS streamer_effect_guard_channels_insert
BEFORE INSERT ON streamer_channels
WHEN EXISTS (
    SELECT 1 FROM streamer_effect_intents i
    WHERE i.guild_id=NEW.guild_id AND i.state IN ('reserved','unknown') AND (
        (i.user_id>0 AND i.user_id=NEW.user_id)
        OR i.resource_key='channel:' || NEW.channel_id
    )
)
BEGIN SELECT RAISE(ABORT, 'streamer effect requires manual review'); END;

CREATE TRIGGER IF NOT EXISTS streamer_effect_guard_channels_update
BEFORE UPDATE ON streamer_channels
WHEN EXISTS (
    SELECT 1 FROM streamer_effect_intents i
    WHERE i.state IN ('reserved','unknown') AND (
        (i.guild_id=OLD.guild_id AND (
            (i.user_id>0 AND i.user_id=OLD.user_id)
            OR i.resource_key='channel:' || OLD.channel_id
        )) OR (i.guild_id=NEW.guild_id AND (
            (i.user_id>0 AND i.user_id=NEW.user_id)
            OR i.resource_key='channel:' || NEW.channel_id
        ))
    )
)
BEGIN SELECT RAISE(ABORT, 'streamer effect requires manual review'); END;

CREATE TRIGGER IF NOT EXISTS streamer_effect_guard_channels_delete
BEFORE DELETE ON streamer_channels
WHEN EXISTS (
    SELECT 1 FROM streamer_effect_intents i
    WHERE i.guild_id=OLD.guild_id AND i.state IN ('reserved','unknown') AND (
        (i.user_id>0 AND i.user_id=OLD.user_id)
        OR i.resource_key='channel:' || OLD.channel_id
    )
)
BEGIN SELECT RAISE(ABORT, 'streamer effect requires manual review'); END;

CREATE TRIGGER IF NOT EXISTS streamer_effect_guard_state_insert
BEFORE INSERT ON streamer_platform_state
WHEN EXISTS (
    SELECT 1 FROM streamer_effect_intents i
    WHERE i.guild_id=NEW.guild_id AND i.user_id>0 AND i.user_id=NEW.user_id
      AND i.state IN ('reserved','unknown')
)
BEGIN SELECT RAISE(ABORT, 'streamer effect requires manual review'); END;

CREATE TRIGGER IF NOT EXISTS streamer_effect_guard_state_update
BEFORE UPDATE ON streamer_platform_state
WHEN EXISTS (
    SELECT 1 FROM streamer_effect_intents i
    WHERE i.state IN ('reserved','unknown') AND i.user_id>0 AND (
        (i.guild_id=OLD.guild_id AND i.user_id=OLD.user_id)
        OR (i.guild_id=NEW.guild_id AND i.user_id=NEW.user_id)
    )
)
BEGIN SELECT RAISE(ABORT, 'streamer effect requires manual review'); END;

CREATE TRIGGER IF NOT EXISTS streamer_effect_guard_state_delete
BEFORE DELETE ON streamer_platform_state
WHEN EXISTS (
    SELECT 1 FROM streamer_effect_intents i
    WHERE i.guild_id=OLD.guild_id AND i.user_id=OLD.user_id
      AND i.user_id>0 AND i.state IN ('reserved','unknown')
)
BEGIN SELECT RAISE(ABORT, 'streamer effect requires manual review'); END;
