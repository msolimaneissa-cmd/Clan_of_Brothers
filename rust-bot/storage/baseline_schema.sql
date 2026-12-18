-- Clan of Brothers — baseline SQLite schema.
-- Generated 1:1 from the live production database (ground truth for parity):
-- every CREATE TABLE / INDEX / TRIGGER with IF NOT EXISTS so the bootstrap is
-- idempotent. Order: tables, then indexes, then triggers.
-- Regenerate only with owner approval; the file is the parity contract.

CREATE TABLE IF NOT EXISTS admin_daily_summary_receipts (
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    day_key TEXT NOT NULL CHECK (
        length(day_key) = 10 AND day_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
    ),
    state TEXT NOT NULL CHECK (state IN ('reserved', 'sent', 'unknown')),
    attempt_id TEXT NOT NULL CHECK (length(attempt_id) = 32),
    message_id INTEGER,
    created_at REAL NOT NULL CHECK (created_at > 0),
    updated_at REAL NOT NULL CHECK (updated_at >= created_at),
    PRIMARY KEY (guild_id, day_key),
    UNIQUE (attempt_id),
    CHECK ((state = 'sent' AND message_id IS NOT NULL AND message_id > 0) OR
           (state IN ('reserved', 'unknown') AND message_id IS NULL))
);

CREATE TABLE IF NOT EXISTS admin_reconciliation_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    actor_id INTEGER NOT NULL,
    record_type TEXT NOT NULL CHECK (record_type IN ('mvp', 'outbox', 'shop')),
    record_key TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('confirm', 'fail', 'release')),
    message_id INTEGER,
    reason TEXT NOT NULL,
    evidence TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (guild_id, record_type, record_key, attempt_id)
);

CREATE TABLE IF NOT EXISTS after_action_gg_votes (
            guild_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (guild_id, message_id, user_id));

CREATE TABLE IF NOT EXISTS after_action_reports (
            guild_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            participant_ids TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (guild_id, message_id));

CREATE TABLE IF NOT EXISTS anti_nuke_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    bucket TEXT NOT NULL CHECK (bucket IN ('infra', 'mod')),
    created_at REAL NOT NULL CHECK (created_at > 0)
);

CREATE TABLE IF NOT EXISTS applied_updates (

        guild_id INTEGER NOT NULL,
        update_id TEXT NOT NULL,
        applied_at REAL NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (guild_id, update_id));

CREATE TABLE IF NOT EXISTS clip_marks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            streamer_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            offset_sec INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS content_outbox (
    guild_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'sent', 'unknown')),
    attempt_nonce TEXT NOT NULL,
    message_id INTEGER,
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, source, external_id),
    CHECK ((state = 'sent' AND message_id IS NOT NULL) OR
           (state IN ('reserved', 'unknown') AND message_id IS NULL))
);

CREATE TABLE IF NOT EXISTS cosmetic_purchase_receipts (
    guild_id INTEGER NOT NULL,
    interaction_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    price INTEGER NOT NULL,
    result INTEGER,
    PRIMARY KEY (guild_id, interaction_id)
);

CREATE TABLE IF NOT EXISTS daily_quests (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            day_key TEXT NOT NULL,
            q1_done INTEGER NOT NULL DEFAULT 0,
            q2_done INTEGER NOT NULL DEFAULT 0,
            q3_done INTEGER NOT NULL DEFAULT 0,
            bonus_claimed INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id, day_key));

CREATE TABLE IF NOT EXISTS daily_streak (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        last_claim TEXT NOT NULL DEFAULT '', streak INTEGER NOT NULL DEFAULT 0,
        total INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id));

CREATE TABLE IF NOT EXISTS free_game_posts (
        guild_id INTEGER NOT NULL,
        offer_id TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending',
        message_id INTEGER,
        first_seen_at REAL NOT NULL,
        posted_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, offer_id)
    );

CREATE TABLE IF NOT EXISTS free_game_sync_state (
        guild_id INTEGER PRIMARY KEY,
        initial_scan_at REAL NOT NULL
    );

CREATE TABLE IF NOT EXISTS game_room_cleanup_attempts (
    guild_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    owner_id INTEGER NOT NULL,
    reservation_nonce TEXT NOT NULL,
    attempt_nonce TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('prepared', 'dispatching')),
    created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, game_id),
    UNIQUE (guild_id, channel_id)
);

CREATE TABLE IF NOT EXISTS game_room_creation_guards (
    guild_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    attempt_nonce TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('prepared', 'dispatching')),
    PRIMARY KEY (guild_id, game_id)
);

CREATE TABLE IF NOT EXISTS game_room_owner_reservations (
    guild_id INTEGER NOT NULL,
    owner_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    attempt_nonce TEXT NOT NULL,
    PRIMARY KEY (guild_id, owner_id),
    UNIQUE (guild_id, game_id)
);

CREATE TABLE IF NOT EXISTS game_room_presets (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        game TEXT NOT NULL DEFAULT 'General',
        emoji TEXT NOT NULL DEFAULT '🌐',
        mode TEXT NOT NULL DEFAULT 'squad',
        status_text TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL,
        PRIMARY KEY (guild_id, user_id));

CREATE TABLE IF NOT EXISTS game_room_recovery_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    operator_id INTEGER NOT NULL,
    attempt_nonce TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS game_room_reservations (
    guild_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'recorded', 'unknown')),
    attempt_nonce TEXT NOT NULL,
    channel_id INTEGER,
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, game_id),
    CHECK ((state = 'recorded' AND channel_id IS NOT NULL) OR
           (state IN ('reserved', 'unknown') AND channel_id IS NULL))
);

CREATE TABLE IF NOT EXISTS game_rooms (
        channel_id INTEGER PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        owner_id INTEGER NOT NULL,
        game TEXT NOT NULL DEFAULT 'General',
        emoji TEXT NOT NULL DEFAULT '🌐',
        mode TEXT NOT NULL DEFAULT 'general',
        limit_n INTEGER NOT NULL DEFAULT 0,
        locked INTEGER NOT NULL DEFAULT 0,
        name_pinned INTEGER NOT NULL DEFAULT 0,
        status_text TEXT NOT NULL DEFAULT '',
        panel_msg_id INTEGER NOT NULL DEFAULT 0,
        lfg_msg_id INTEGER NOT NULL DEFAULT 0,
        lfg_channel_id INTEGER NOT NULL DEFAULT 0,
        permitted_ids TEXT NOT NULL DEFAULT '[]',
        blocked_ids TEXT NOT NULL DEFAULT '[]',
        peak INTEGER NOT NULL DEFAULT 0,
        joined_ever INTEGER NOT NULL DEFAULT 0,
        empty_since REAL NOT NULL DEFAULT 0,
        created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS gift_daily (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            day_key TEXT NOT NULL,
            amount INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id, day_key));

CREATE TABLE IF NOT EXISTS gift_transfers (
    guild_id INTEGER NOT NULL,
    interaction_id INTEGER NOT NULL,
    sender_id INTEGER NOT NULL,
    recipient_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    net INTEGER NOT NULL,
    day_key TEXT NOT NULL,
    PRIMARY KEY (guild_id, interaction_id)
);

CREATE TABLE IF NOT EXISTS guild_cfg (
        guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL DEFAULT '{}');

CREATE TABLE IF NOT EXISTS guild_content_game_preferences (
    guild_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    selected INTEGER NOT NULL CHECK (selected IN (0, 1)),
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, game_id)
);

CREATE TABLE IF NOT EXISTS guild_content_settings (
    guild_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    channel_id INTEGER,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, source)
);

CREATE TABLE IF NOT EXISTS guild_dynamic_news_games (
    guild_id INTEGER NOT NULL,
    app_id INTEGER NOT NULL CHECK (app_id BETWEEN 1 AND 4294967295),
    game_name TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, app_id)
);

CREATE TABLE IF NOT EXISTS intro_done (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (guild_id, user_id));

CREATE TABLE IF NOT EXISTS invite_cache (
        guild_id INTEGER NOT NULL, code TEXT NOT NULL, uses INTEGER DEFAULT 0,
        inviter_id INTEGER DEFAULT 0,
        PRIMARY KEY (guild_id, code));

CREATE TABLE IF NOT EXISTS invite_members (
        guild_id INTEGER NOT NULL, member_id INTEGER NOT NULL,
        inviter_id INTEGER NOT NULL, code TEXT NOT NULL DEFAULT '',
        joined_at REAL NOT NULL DEFAULT 0,
        is_left INTEGER NOT NULL DEFAULT 0, is_fake INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, member_id));

CREATE TABLE IF NOT EXISTS invite_stats (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, uses INTEGER DEFAULT 0,
        PRIMARY KEY (guild_id, user_id));

CREATE TABLE IF NOT EXISTS legacy_effect_intents (
    guild_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('invite_delete')),
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    user_id INTEGER,
    token TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved','unknown','done')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, kind, channel_id, message_id)
);

CREATE TABLE IF NOT EXISTS lfg_interests (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, user_id, game_id)
);

CREATE TABLE IF NOT EXISTS lfg_notification_receipts (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, channel_id, user_id)
);

CREATE TABLE IF NOT EXISTS member_content_notification_receipts (
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    user_id INTEGER NOT NULL CHECK (user_id > 0),
    game_id TEXT NOT NULL CHECK (game_id IN (
        'cs2', 'pubg-battlegrounds', 'apex-legends', 'overwatch-2', 'call-of-duty', 'gta-v')),
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'sent', 'unknown')),
    attempt_nonce TEXT NOT NULL CHECK (length(attempt_nonce) = 32),
    message_id INTEGER,
    created_at REAL NOT NULL CHECK (created_at > 0),
    updated_at REAL NOT NULL CHECK (updated_at > 0),
    PRIMARY KEY (guild_id, user_id, source, external_id),
    CHECK ((state = 'sent' AND message_id IS NOT NULL AND message_id > 0) OR
           (state IN ('reserved', 'unknown') AND message_id IS NULL))
);

CREATE TABLE IF NOT EXISTS member_content_subscriptions (
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    user_id INTEGER NOT NULL CHECK (user_id > 0),
    game_id TEXT NOT NULL CHECK (game_id IN (
        'cs2', 'pubg-battlegrounds', 'apex-legends', 'overwatch-2', 'call-of-duty', 'gta-v')),
    subscribed_at REAL NOT NULL CHECK (subscribed_at > 0),
    PRIMARY KEY (guild_id, user_id, game_id)
);

CREATE TABLE IF NOT EXISTS member_history (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        first_joined_at REAL NOT NULL, join_count INTEGER NOT NULL DEFAULT 1,
        last_left_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id));

CREATE TABLE IF NOT EXISTS mvp_period_runs (
        guild_id INTEGER NOT NULL,
        period_kind TEXT NOT NULL CHECK (period_kind IN ('weekly', 'monthly')),
        period_key TEXT NOT NULL,
        winner_id INTEGER NOT NULL,
        points INTEGER NOT NULL,
        announcement_channel_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'sending', 'sent', 'done')),
        message_id INTEGER,
        send_attempted_at REAL,
        lease_until REAL NOT NULL DEFAULT 0,
        reward_applied INTEGER NOT NULL DEFAULT 0,
        legacy_reward_unknown INTEGER NOT NULL DEFAULT 0,
        channel_resolution_required INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (guild_id, period_kind, period_key));

CREATE TABLE IF NOT EXISTS panel_publish_attempts (
    guild_id INTEGER NOT NULL,
    panel_key TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'recorded', 'adopted')),
    message_id INTEGER,
    attempt_marker TEXT UNIQUE,
    CHECK (status = 'adopted' OR (attempt_marker IS NOT NULL AND length(attempt_marker) = 32)),
    PRIMARY KEY (guild_id, panel_key)
);

CREATE TABLE IF NOT EXISTS personal_invites (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        code TEXT NOT NULL, message_id INTEGER NOT NULL DEFAULT 0,
        channel_id INTEGER NOT NULL DEFAULT 0, tier TEXT NOT NULL DEFAULT 'member',
        total_joins INTEGER NOT NULL DEFAULT 0, real_joins INTEGER NOT NULL DEFAULT 0,
        left_joins INTEGER NOT NULL DEFAULT 0, fake_joins INTEGER NOT NULL DEFAULT 0,
        milestone_awarded INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id));

CREATE TABLE IF NOT EXISTS profanity_strikes (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        strikes INTEGER NOT NULL DEFAULT 0,
        last_offense REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id));

CREATE TABLE IF NOT EXISTS protected_role_ids (
        guild_id INTEGER NOT NULL,
        role_key TEXT NOT NULL,
        role_id INTEGER NOT NULL,
        PRIMARY KEY (guild_id, role_key),
        UNIQUE (guild_id, role_id)
    );

CREATE TABLE IF NOT EXISTS room_instance_intents (
        guild_id INTEGER NOT NULL CHECK (guild_id > 0),
        owner_id INTEGER NOT NULL CHECK (owner_id > 0),
        attempt_nonce TEXT NOT NULL CHECK (length(attempt_nonce) = 32),
        game TEXT NOT NULL CHECK (length(game) BETWEEN 1 AND 100),
        state TEXT NOT NULL CHECK (state IN (
            'reserved', 'dispatching', 'unknown', 'recorded',
            'deleting', 'delete_unknown')),
        channel_id INTEGER CHECK (channel_id IS NULL OR channel_id > 0),
        created_at REAL NOT NULL CHECK (created_at > 0),
        updated_at REAL NOT NULL CHECK (updated_at >= created_at),
        PRIMARY KEY (guild_id, owner_id),
        UNIQUE (guild_id, attempt_nonce),
        UNIQUE (guild_id, channel_id),
        CHECK (state NOT IN ('recorded', 'deleting', 'delete_unknown') OR channel_id IS NOT NULL)
    );

CREATE TABLE IF NOT EXISTS salutes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            from_id INTEGER NOT NULL,
            to_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS scheduled_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            host_id INTEGER NOT NULL,
            game TEXT NOT NULL,
            start_ts REAL NOT NULL,
            reminded INTEGER NOT NULL DEFAULT 0,
            opened INTEGER NOT NULL DEFAULT 0,
            going_json TEXT NOT NULL DEFAULT '[]',
            maybe_json TEXT NOT NULL DEFAULT '[]');

CREATE TABLE IF NOT EXISTS schema_migrations (
    migration_name TEXT PRIMARY KEY,
    phase INTEGER NOT NULL UNIQUE CHECK (phase > 0),
    checksum TEXT NOT NULL CHECK (length(checksum) = 64),
    applied_at REAL NOT NULL CHECK (applied_at > 0)
);

CREATE TABLE IF NOT EXISTS services (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        seller_id INTEGER NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
        price TEXT NOT NULL, contact TEXT NOT NULL,
        message_id INTEGER, channel_id INTEGER, created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS shop_deals (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        channel_id INTEGER NOT NULL, service_id INTEGER NOT NULL DEFAULT 0,
        buyer_id INTEGER NOT NULL, seller_id INTEGER NOT NULL DEFAULT 0,
        details TEXT NOT NULL DEFAULT '', price TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'open',
        buyer_ok INTEGER NOT NULL DEFAULT 0, seller_ok INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS "shop_service_attempts" (
    guild_id INTEGER NOT NULL,
    service_id INTEGER NOT NULL,
    attempt_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, attempt_id)
);

CREATE TABLE IF NOT EXISTS shop_service_controls (
    guild_id INTEGER NOT NULL,
    service_id INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    PRIMARY KEY (guild_id, service_id)
);

CREATE TABLE IF NOT EXISTS smart_rooms (
        guild_id INTEGER NOT NULL, category_id INTEGER NOT NULL,
        chat_id INTEGER NOT NULL, voice_ids TEXT NOT NULL DEFAULT '[]',
        owner_id INTEGER NOT NULL, kind TEXT NOT NULL DEFAULT 'game',
        game TEXT NOT NULL DEFAULT '', limit_n INTEGER NOT NULL DEFAULT 0,
        locked INTEGER NOT NULL DEFAULT 0, peak INTEGER NOT NULL DEFAULT 0,
        card_id INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
        PRIMARY KEY (guild_id, category_id));

CREATE TABLE IF NOT EXISTS sticky_state (
            channel_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            message_id INTEGER NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS streamer_applications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        ticket_channel_id INTEGER NOT NULL UNIQUE,
        channel_url TEXT NOT NULL,
        followers TEXT NOT NULL,
        platforms_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'approving', 'approved', 'rejected', 'cancelled')),
        created_at REAL NOT NULL,
        reviewed_by INTEGER,
        reviewed_at REAL
    );

CREATE TABLE IF NOT EXISTS streamer_channels (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        platform TEXT NOT NULL,
        kind TEXT NOT NULL,
        channel_id INTEGER NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (guild_id, user_id, platform, kind),
        UNIQUE (channel_id)
    );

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

CREATE TABLE IF NOT EXISTS streamer_platform_state (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        platform TEXT NOT NULL,
        is_live INTEGER NOT NULL DEFAULT 0,
        auto_live INTEGER NOT NULL DEFAULT 0,
        live_until REAL NOT NULL DEFAULT 0,
        last_video_id TEXT,
        PRIMARY KEY (guild_id, user_id, platform)
    );

CREATE TABLE IF NOT EXISTS streamers (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        followers_role_id INTEGER, category_id INTEGER,
        ch_live INTEGER, ch_yt INTEGER, ch_fans INTEGER, ch_ideas INTEGER,
        live_until REAL NOT NULL DEFAULT 0, platforms TEXT NOT NULL DEFAULT '{}', is_live INTEGER NOT NULL DEFAULT 0, auto_live INTEGER NOT NULL DEFAULT 0, live_platform TEXT, last_video_id TEXT, theme_key TEXT NOT NULL DEFAULT 'platform',
        PRIMARY KEY (guild_id, user_id));

CREATE TABLE IF NOT EXISTS suggestions (
        guild_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
        author_id INTEGER NOT NULL, thread_id INTEGER,
        status TEXT NOT NULL DEFAULT 'open',
        up_votes TEXT NOT NULL DEFAULT '[]', down_votes TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY (guild_id, message_id));

CREATE TABLE IF NOT EXISTS temp_voice_delete_intents (
    intent_id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    channel_id INTEGER NOT NULL CHECK (channel_id > 0),
    owner_id INTEGER NOT NULL CHECK (owner_id > 0),
    channel_created_at REAL NOT NULL CHECK (channel_created_at > 0),
    attempt_nonce TEXT NOT NULL UNIQUE CHECK (length(attempt_nonce) = 32),
    state TEXT NOT NULL CHECK (state IN ('prepared', 'dispatching', 'unknown', 'deleted', 'cancelled')),
    prepared_at REAL NOT NULL CHECK (prepared_at > 0),
    attempted_at REAL CHECK (attempted_at IS NULL OR attempted_at > 0),
    updated_at REAL NOT NULL CHECK (updated_at >= prepared_at),
    error_code TEXT CHECK (error_code IS NULL OR length(error_code) BETWEEN 1 AND 64),
    CHECK ((state IN ('prepared', 'cancelled') AND attempted_at IS NULL) OR
           (state IN ('dispatching', 'unknown', 'deleted') AND attempted_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS temp_voices (
        guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
        owner_id INTEGER NOT NULL, created_at REAL NOT NULL,
        PRIMARY KEY (guild_id, channel_id));

CREATE TABLE IF NOT EXISTS ticket_lifecycle (
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    channel_id INTEGER NOT NULL CHECK (channel_id > 0),
    opener_id INTEGER NOT NULL CHECK (opener_id > 0),
    kind TEXT NOT NULL CHECK (kind IN ('support', 'streamer', 'princess', 'appeal', 'deal')),
    source_id INTEGER NOT NULL DEFAULT 0 CHECK (source_id >= 0),
    opened_at REAL CHECK (opened_at IS NULL OR opened_at > 0),
    state TEXT NOT NULL CHECK (state IN ('open', 'closing', 'unknown', 'closed')),
    close_attempted_at REAL CHECK (close_attempted_at IS NULL OR close_attempted_at > 0),
    closed_at REAL CHECK (closed_at IS NULL OR closed_at > 0),
    PRIMARY KEY (guild_id, channel_id),
    CHECK ((state = 'open' AND close_attempted_at IS NULL AND closed_at IS NULL) OR
           (state = 'closing' AND close_attempted_at IS NOT NULL AND closed_at IS NULL) OR
           (state = 'unknown' AND close_attempted_at IS NOT NULL AND closed_at IS NULL) OR
           (state = 'closed' AND close_attempted_at IS NOT NULL AND closed_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS ticket_rating_requests (
    token TEXT PRIMARY KEY CHECK (length(token) = 32),
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    channel_id INTEGER NOT NULL CHECK (channel_id > 0),
    user_id INTEGER NOT NULL CHECK (user_id > 0),
    service_id INTEGER NOT NULL CHECK (service_id <> 0),
    seller_id INTEGER NOT NULL CHECK (seller_id >= 0),
    created_at REAL NOT NULL CHECK (created_at > 0),
    expires_at REAL NOT NULL CHECK (expires_at > created_at),
    message_id INTEGER UNIQUE CHECK (message_id IS NULL OR message_id > 0),
    state TEXT NOT NULL CHECK (state IN ('reserved', 'sent', 'unknown', 'submitted', 'expired')),
    stars INTEGER,
    UNIQUE (guild_id, channel_id, user_id),
    CHECK ((service_id > 0 AND seller_id > 0) OR (service_id < 0 AND seller_id = 0)),
    CHECK ((state IN ('sent', 'submitted', 'expired') AND message_id IS NOT NULL) OR
           (state IN ('reserved', 'unknown') AND message_id IS NULL)),
    CHECK ((state = 'submitted' AND stars IS NOT NULL AND stars BETWEEN 1 AND 5) OR
           (state <> 'submitted' AND stars IS NULL))
);

CREATE TABLE IF NOT EXISTS trusted_staff_roles (
        guild_id INTEGER NOT NULL,
        role_name TEXT NOT NULL,
        role_id INTEGER NOT NULL,
        PRIMARY KEY (guild_id, role_name),
        UNIQUE (guild_id, role_id)
    );

CREATE TABLE IF NOT EXISTS user_cosmetics (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            streak_shield INTEGER NOT NULL DEFAULT 0,
            frame_style TEXT NOT NULL DEFAULT 'gold',
            owned_frames TEXT NOT NULL DEFAULT '["gold"]',
            custom_title TEXT NOT NULL DEFAULT '',
            gg_points INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id));

CREATE TABLE IF NOT EXISTS verification_events (
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    user_id INTEGER NOT NULL CHECK (user_id > 0),
    verified_at REAL NOT NULL CHECK (verified_at > 0),
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS voice_pairs (
            guild_id INTEGER NOT NULL,
            user_a INTEGER NOT NULL,
            user_b INTEGER NOT NULL,
            minutes INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_a, user_b));

CREATE TABLE IF NOT EXISTS vouches (
        guild_id INTEGER NOT NULL, service_id INTEGER NOT NULL,
        seller_id INTEGER NOT NULL, buyer_id INTEGER NOT NULL,
        stars INTEGER NOT NULL, created_at REAL NOT NULL,
        PRIMARY KEY (guild_id, service_id, buyer_id));

CREATE TABLE IF NOT EXISTS warnings (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL, reason TEXT NOT NULL,
        by_id INTEGER NOT NULL, created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS welcome_greets (
        guild_id INTEGER NOT NULL, msg_id INTEGER NOT NULL,
        greeter_id INTEGER NOT NULL, day_key TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (guild_id, msg_id, greeter_id));

CREATE TABLE IF NOT EXISTS wildcard_challenges (
            guild_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            owner_id INTEGER NOT NULL,
            game TEXT NOT NULL DEFAULT '',
            participants TEXT NOT NULL DEFAULT '[]',
            rewarded INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL DEFAULT 0,
            expires_at REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, message_id));

CREATE TABLE IF NOT EXISTS xp (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, xp INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id));

CREATE TABLE IF NOT EXISTS xp_month (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, month TEXT NOT NULL,
        xp INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, month));

CREATE TABLE IF NOT EXISTS xp_week (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, week TEXT NOT NULL,
        xp INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, week));

CREATE TABLE IF NOT EXISTS xp_wipe_epochs (
    guild_id INTEGER PRIMARY KEY,
    cutoff_snowflake INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS content_outbox_message_unique
    ON content_outbox (guild_id, message_id) WHERE message_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS game_room_reservations_channel_unique
    ON game_room_reservations (guild_id, channel_id) WHERE channel_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_anti_nuke_events_day
    ON anti_nuke_events(guild_id, created_at);
CREATE INDEX IF NOT EXISTS idx_clips_streamer ON clip_marks(guild_id, streamer_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_deals_buyer ON shop_deals(guild_id, buyer_id, status);
CREATE INDEX IF NOT EXISTS idx_deals_channel ON shop_deals(channel_id);
CREATE INDEX IF NOT EXISTS idx_game_rooms_guild ON game_rooms(guild_id);
CREATE INDEX IF NOT EXISTS idx_game_rooms_owner ON game_rooms(guild_id, owner_id);
CREATE INDEX IF NOT EXISTS idx_invite_members_inviter ON invite_members(guild_id, inviter_id);
CREATE INDEX IF NOT EXISTS idx_invite_stats_top ON invite_stats(guild_id, uses DESC);
CREATE INDEX IF NOT EXISTS idx_personal_invites_code ON personal_invites(guild_id, code);
CREATE INDEX IF NOT EXISTS idx_room_instance_state ON room_instance_intents(guild_id, state, updated_at);
CREATE INDEX IF NOT EXISTS idx_salutes_from ON salutes(guild_id, from_id, created_at);
CREATE INDEX IF NOT EXISTS idx_salutes_to ON salutes(guild_id, to_id);
CREATE INDEX IF NOT EXISTS idx_services_msg ON services(message_id);
CREATE INDEX IF NOT EXISTS idx_services_seller ON services(guild_id, seller_id);
CREATE INDEX IF NOT EXISTS idx_sessions_due ON scheduled_sessions(opened, start_ts);
CREATE INDEX IF NOT EXISTS idx_smart_chat ON smart_rooms(chat_id);
CREATE INDEX IF NOT EXISTS idx_smart_owner ON smart_rooms(guild_id, owner_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_streamer_applications_one_pending ON streamer_applications(guild_id,user_id) WHERE status IN ('pending','approving');
CREATE INDEX IF NOT EXISTS idx_temp_voices_ch ON temp_voices(channel_id);
CREATE INDEX IF NOT EXISTS idx_ticket_lifecycle_day
    ON ticket_lifecycle(guild_id, state, opened_at, closed_at);
CREATE INDEX IF NOT EXISTS idx_ticket_ratings_state
    ON ticket_rating_requests(guild_id, state, expires_at);
CREATE INDEX IF NOT EXISTS idx_verification_events_day
    ON verification_events(guild_id, verified_at);
CREATE INDEX IF NOT EXISTS idx_vouches_seller ON vouches(guild_id, seller_id);
CREATE INDEX IF NOT EXISTS idx_vpairs_a ON voice_pairs(guild_id, user_a, minutes DESC);
CREATE INDEX IF NOT EXISTS idx_vpairs_b ON voice_pairs(guild_id, user_b, minutes DESC);
CREATE INDEX IF NOT EXISTS idx_warnings_guild_user ON warnings(guild_id, user_id);
CREATE INDEX IF NOT EXISTS idx_warnings_user ON warnings(guild_id, user_id);
CREATE INDEX IF NOT EXISTS idx_welcome_greets_day ON welcome_greets(guild_id, greeter_id, day_key);
CREATE INDEX IF NOT EXISTS idx_xp_month_rank ON xp_month(guild_id, month, xp DESC);
CREATE INDEX IF NOT EXISTS idx_xp_rank ON xp(guild_id, xp DESC);
CREATE INDEX IF NOT EXISTS idx_xp_week_rank ON xp_week(guild_id, week, xp DESC);
CREATE INDEX IF NOT EXISTS member_content_notification_guild_rate
    ON member_content_notification_receipts (guild_id, created_at);
CREATE INDEX IF NOT EXISTS member_content_notification_user_rate
    ON member_content_notification_receipts (user_id, created_at);
CREATE INDEX IF NOT EXISTS member_content_subscriptions_game
    ON member_content_subscriptions (guild_id, game_id, user_id);
CREATE INDEX IF NOT EXISTS shop_service_attempts_service
    ON shop_service_attempts (guild_id, service_id);
CREATE INDEX IF NOT EXISTS streamer_effect_intent_history
ON streamer_effect_intents(guild_id, user_id, updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS streamer_effect_open_resource
ON streamer_effect_intents(guild_id, resource_key)
WHERE state IN ('reserved', 'unknown');
CREATE INDEX IF NOT EXISTS temp_voice_delete_intents_channel_history
    ON temp_voice_delete_intents (guild_id, channel_id, intent_id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS temp_voice_delete_intents_open_channel
    ON temp_voice_delete_intents (guild_id, channel_id)
    WHERE state IN ('prepared', 'dispatching', 'unknown');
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
CREATE TRIGGER IF NOT EXISTS streamer_effect_guard_state_delete
BEFORE DELETE ON streamer_platform_state
WHEN EXISTS (
    SELECT 1 FROM streamer_effect_intents i
    WHERE i.guild_id=OLD.guild_id AND i.user_id=OLD.user_id
      AND i.user_id>0 AND i.state IN ('reserved','unknown')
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
