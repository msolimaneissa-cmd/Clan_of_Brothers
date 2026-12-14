"""Bootstrap the existing SQLite schema on an explicitly supplied connection.

Importing this module does not open or migrate a database.
"""

import json


def _migrate_mvp_period_schema(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(mvp_period_runs)")}
    if "announcement_channel_id" not in columns:
        db.execute(
            "ALTER TABLE mvp_period_runs ADD COLUMN announcement_channel_id INTEGER NOT NULL DEFAULT 0")
    if "legacy_reward_unknown" not in columns:
        db.execute(
            "ALTER TABLE mvp_period_runs ADD COLUMN legacy_reward_unknown INTEGER NOT NULL DEFAULT 0")
    if "channel_resolution_required" not in columns:
        db.execute(
            "ALTER TABLE mvp_period_runs ADD COLUMN channel_resolution_required INTEGER NOT NULL DEFAULT 0")
    # Open runs that have no recorded destination must not be allowed to dereference
    # channel ID 0. Pending/unattempted rows may bind the currently configured channel;
    # ambiguous in-flight rows require manual reconciliation instead.
    db.execute(
        "UPDATE mvp_period_runs SET channel_resolution_required=1 "
        "WHERE COALESCE(announcement_channel_id, 0)<=0 AND status IN ('pending', 'sending')")



def initialize_schema(db, platform_meta):
    """Apply the application bootstrap schema and legacy column upgrades."""
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA busy_timeout=15000")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("PRAGMA cache_size=-2000")
    # إصلاح H22: تفعيل فرض مفاتيح الأجلاء مبكرًا (آمن: لا توجد FKs في المخطط الحالي)،
    # فأي FK يُضاف مستقبلًا يُفرض من التشغيل الأول بدل أن يُتجاهل بصمت.
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("""CREATE TABLE IF NOT EXISTS guild_cfg (
        guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL DEFAULT '{}')""")




    db.execute("""CREATE TABLE IF NOT EXISTS mvp_period_runs (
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
        PRIMARY KEY (guild_id, period_kind, period_key))""")
    _migrate_mvp_period_schema(db)
    db.commit()
    db.execute("""CREATE TABLE IF NOT EXISTS warnings (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL, reason TEXT NOT NULL,
        by_id INTEGER NOT NULL, created_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS xp (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, xp INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS services (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        seller_id INTEGER NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
        price TEXT NOT NULL, contact TEXT NOT NULL,
        message_id INTEGER, channel_id INTEGER, created_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS streamers (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        followers_role_id INTEGER, category_id INTEGER,
        ch_live INTEGER, ch_yt INTEGER, ch_fans INTEGER, ch_ideas INTEGER,
        live_until REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id))""")
    _st_cols = {r[1] for r in db.execute("PRAGMA table_info(streamers)")}
    for _c, _ddl in (
        ("platforms", "ALTER TABLE streamers ADD COLUMN platforms TEXT NOT NULL DEFAULT '{}'"),
        ("is_live", "ALTER TABLE streamers ADD COLUMN is_live INTEGER NOT NULL DEFAULT 0"),
        ("auto_live", "ALTER TABLE streamers ADD COLUMN auto_live INTEGER NOT NULL DEFAULT 0"),
        ("live_platform", "ALTER TABLE streamers ADD COLUMN live_platform TEXT"),
        ("last_video_id", "ALTER TABLE streamers ADD COLUMN last_video_id TEXT"),
        ("theme_key", "ALTER TABLE streamers ADD COLUMN theme_key TEXT NOT NULL DEFAULT 'platform'"),
    ):
        if _c not in _st_cols:
            db.execute(_ddl)
    db.commit()
    db.execute("""CREATE TABLE IF NOT EXISTS streamer_applications (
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
    )""")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_streamer_applications_one_pending "
        "ON streamer_applications(guild_id,user_id) WHERE status IN ('pending','approving')"
    )
    db.commit()
    db.execute("""CREATE TABLE IF NOT EXISTS streamer_channels (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        platform TEXT NOT NULL,
        kind TEXT NOT NULL,
        channel_id INTEGER NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (guild_id, user_id, platform, kind),
        UNIQUE (channel_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS streamer_platform_state (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        platform TEXT NOT NULL,
        is_live INTEGER NOT NULL DEFAULT 0,
        auto_live INTEGER NOT NULL DEFAULT 0,
        live_until REAL NOT NULL DEFAULT 0,
        last_video_id TEXT,
        PRIMARY KEY (guild_id, user_id, platform)
    )""")
    # Migrate the former single-platform live state into a per-platform model so one
    # creator can be live on Facebook and Kick simultaneously without suppressing either alert.
    for _gid, _uid, _plats_json, _old_live, _old_auto, _old_plat, _old_until, _old_vid in db.execute(
            "SELECT guild_id,user_id,platforms,is_live,auto_live,live_platform,live_until,last_video_id "
            "FROM streamers").fetchall():
        try:
            _platform_keys = json.loads(_plats_json or "{}")
        except Exception:  # noqa: BLE001 — preserve legacy malformed-data handling
            _platform_keys = {}
        for _platform in _platform_keys:
            if _platform not in platform_meta:
                continue
            db.execute(
                "INSERT OR IGNORE INTO streamer_platform_state "
                "(guild_id,user_id,platform,is_live,auto_live,live_until,last_video_id) "
                "VALUES(?,?,?,?,?,?,?)",
                (_gid, _uid, _platform,
                 int(bool(_old_live) and _old_plat == _platform),
                 int(bool(_old_auto) and _old_plat == _platform),
                 float(_old_until or 0) if _old_plat == _platform else 0,
                 _old_vid if _platform == "youtube" else None),
            )
    db.commit()
    db.execute("""CREATE TABLE IF NOT EXISTS suggestions (
        guild_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
        author_id INTEGER NOT NULL, thread_id INTEGER,
        status TEXT NOT NULL DEFAULT 'open',
        up_votes TEXT NOT NULL DEFAULT '[]', down_votes TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY (guild_id, message_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS temp_voices (
        guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
        owner_id INTEGER NOT NULL, created_at REAL NOT NULL,
        PRIMARY KEY (guild_id, channel_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS smart_rooms (
        guild_id INTEGER NOT NULL, category_id INTEGER NOT NULL,
        chat_id INTEGER NOT NULL, voice_ids TEXT NOT NULL DEFAULT '[]',
        owner_id INTEGER NOT NULL, kind TEXT NOT NULL DEFAULT 'game',
        game TEXT NOT NULL DEFAULT '', limit_n INTEGER NOT NULL DEFAULT 0,
        locked INTEGER NOT NULL DEFAULT 0, peak INTEGER NOT NULL DEFAULT 0,
        card_id INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
        PRIMARY KEY (guild_id, category_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS invite_cache (
        guild_id INTEGER NOT NULL, code TEXT NOT NULL, uses INTEGER DEFAULT 0,
        inviter_id INTEGER DEFAULT 0,
        PRIMARY KEY (guild_id, code))""")
    db.execute("""CREATE TABLE IF NOT EXISTS invite_stats (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, uses INTEGER DEFAULT 0,
        PRIMARY KEY (guild_id, user_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS personal_invites (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        code TEXT NOT NULL, message_id INTEGER NOT NULL DEFAULT 0,
        channel_id INTEGER NOT NULL DEFAULT 0, tier TEXT NOT NULL DEFAULT 'member',
        total_joins INTEGER NOT NULL DEFAULT 0, real_joins INTEGER NOT NULL DEFAULT 0,
        left_joins INTEGER NOT NULL DEFAULT 0, fake_joins INTEGER NOT NULL DEFAULT 0,
        milestone_awarded INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS invite_members (
        guild_id INTEGER NOT NULL, member_id INTEGER NOT NULL,
        inviter_id INTEGER NOT NULL, code TEXT NOT NULL DEFAULT '',
        joined_at REAL NOT NULL DEFAULT 0,
        is_left INTEGER NOT NULL DEFAULT 0, is_fake INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, member_id))""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_personal_invites_code ON personal_invites(guild_id, code)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_invite_members_inviter ON invite_members(guild_id, inviter_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_warnings_guild_user ON warnings(guild_id, user_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS trusted_staff_roles (
        guild_id INTEGER NOT NULL,
        role_name TEXT NOT NULL,
        role_id INTEGER NOT NULL,
        PRIMARY KEY (guild_id, role_name),
        UNIQUE (guild_id, role_id)
    )""")
    # [إصلاح H-1] سجل معرّفات الأدوار المحمية (Verified/Mover/سلّم المستويات/الدول)
    # لكل سيرفر: الحل الأمني يعتمد المعرّف أولًا بدل الاسم القابل للانتحال.
    db.execute("""CREATE TABLE IF NOT EXISTS protected_role_ids (
        guild_id INTEGER NOT NULL,
        role_key TEXT NOT NULL,
        role_id INTEGER NOT NULL,
        PRIMARY KEY (guild_id, role_key),
        UNIQUE (guild_id, role_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS xp_month (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, month TEXT NOT NULL,
        xp INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, month))""")
    db.execute("""CREATE TABLE IF NOT EXISTS xp_week (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, week TEXT NOT NULL,
        xp INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, week))""")
    db.execute("""CREATE TABLE IF NOT EXISTS member_history (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        first_joined_at REAL NOT NULL, join_count INTEGER NOT NULL DEFAULT 1,
        last_left_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS welcome_greets (
        guild_id INTEGER NOT NULL, msg_id INTEGER NOT NULL,
        greeter_id INTEGER NOT NULL, day_key TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (guild_id, msg_id, greeter_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS intro_done (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (guild_id, user_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS daily_streak (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        last_claim TEXT NOT NULL DEFAULT '', streak INTEGER NOT NULL DEFAULT 0,
        total INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS vouches (
        guild_id INTEGER NOT NULL, service_id INTEGER NOT NULL,
        seller_id INTEGER NOT NULL, buyer_id INTEGER NOT NULL,
        stars INTEGER NOT NULL, created_at REAL NOT NULL,
        PRIMARY KEY (guild_id, service_id, buyer_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS profanity_strikes (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        strikes INTEGER NOT NULL DEFAULT 0,
        last_offense REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS shop_deals (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
        channel_id INTEGER NOT NULL, service_id INTEGER NOT NULL DEFAULT 0,
        buyer_id INTEGER NOT NULL, seller_id INTEGER NOT NULL DEFAULT 0,
        details TEXT NOT NULL DEFAULT '', price TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'open',
        buyer_ok INTEGER NOT NULL DEFAULT 0, seller_ok INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS game_rooms (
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
        created_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS game_room_presets (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        game TEXT NOT NULL DEFAULT 'General',
        emoji TEXT NOT NULL DEFAULT '🌐',
        mode TEXT NOT NULL DEFAULT 'squad',
        status_text TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL,
        PRIMARY KEY (guild_id, user_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS room_instance_intents (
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
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS applied_updates (

        guild_id INTEGER NOT NULL,
        update_id TEXT NOT NULL,
        applied_at REAL NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (guild_id, update_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS free_game_sync_state (
        guild_id INTEGER PRIMARY KEY,
        initial_scan_at REAL NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS free_game_posts (
        guild_id INTEGER NOT NULL,
        offer_id TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending',
        message_id INTEGER,
        first_seen_at REAL NOT NULL,
        posted_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, offer_id)
    )""")
    # فهارس ثانوية لتسريع الاستعلامات الساخنة تحت الضغط العالي
    for _idx_ddl in (
        "CREATE INDEX IF NOT EXISTS idx_services_msg ON services(message_id)",
        "CREATE INDEX IF NOT EXISTS idx_services_seller ON services(guild_id, seller_id)",
        "CREATE INDEX IF NOT EXISTS idx_deals_channel ON shop_deals(channel_id)",
        "CREATE INDEX IF NOT EXISTS idx_deals_buyer ON shop_deals(guild_id, buyer_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_warnings_user ON warnings(guild_id, user_id)",
        "CREATE INDEX IF NOT EXISTS idx_xp_rank ON xp(guild_id, xp DESC)",
        "CREATE INDEX IF NOT EXISTS idx_xp_month_rank ON xp_month(guild_id, month, xp DESC)",
        "CREATE INDEX IF NOT EXISTS idx_xp_week_rank ON xp_week(guild_id, week, xp DESC)",
        "CREATE INDEX IF NOT EXISTS idx_welcome_greets_day ON welcome_greets(guild_id, greeter_id, day_key)",
        "CREATE INDEX IF NOT EXISTS idx_smart_chat ON smart_rooms(chat_id)",
        "CREATE INDEX IF NOT EXISTS idx_smart_owner ON smart_rooms(guild_id, owner_id)",
        "CREATE INDEX IF NOT EXISTS idx_temp_voices_ch ON temp_voices(channel_id)",
        "CREATE INDEX IF NOT EXISTS idx_vouches_seller ON vouches(guild_id, seller_id)",
        "CREATE INDEX IF NOT EXISTS idx_invite_stats_top ON invite_stats(guild_id, uses DESC)",
        "CREATE INDEX IF NOT EXISTS idx_game_rooms_guild ON game_rooms(guild_id)",
        "CREATE INDEX IF NOT EXISTS idx_game_rooms_owner ON game_rooms(guild_id, owner_id)",
        "CREATE INDEX IF NOT EXISTS idx_room_instance_state "
        "ON room_instance_intents(guild_id, state, updated_at)",
    ):
        db.execute(_idx_ddl)
    db.commit()
