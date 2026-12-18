//! Verbatim catalog of identity constants — 1:1 mirror of `config.py`.
//!
//! Parity rule: every string/number here is copied exactly from the Python
//! source of truth (`config.py` HEAD 91078cd) and guarded by tests. Role,
//! category and channel names are the **current** names; `/setup` creates
//! exactly these. Unicode formatting characters (𝐂𝐥𝐚𝐧…, ┇, ・) are part of
//! the contract and must never be normalized.

// ─────────────────────────── identity ───────────────────────────

/// Decorated server name (`config.SERVER_NAME`).
pub const SERVER_NAME: &str = "𝐂𝐥𝐚𝐧 𝐨𝐟 𝐁𝐫𝐨𝐭𝐡𝐞𝐫𝐬";
/// Plain server name (`config.SERVER_NAME_PLAIN`).
pub const SERVER_NAME_PLAIN: &str = "Clan of Brothers";
/// Bot footer signature used by `panel_footer`.
pub const PANEL_SIGNATURE: &str = "صنع بـ ❤️ من Sam Official • #1_sam";

// ─────────────────────────── staff roles ───────────────────────────

/// Staff role definitions in `/setup` creation order
/// (`config.ROLE_HIERARCHY` / `STAFF_ROLE_DEFS`): (name, color, hoist).
pub const STAFF_ROLE_DEFS: [(&str, u32, bool); 6] = [
    ("👑 ┇ المؤسس", 0xF1C40F, true),
    ("⚙️ ┇ نظام الكلان", 0xFF8C2A, false),
    ("⚜️ ┇ نائب المؤسس", 0xE67E22, true),
    ("🛡️ ┇ رئيس الإدارة", 0xE74C3C, true),
    ("⚔️ ┇ مشرف", 0x3498DB, true),
    ("🎧 ┇ الدعم الفني", 0x9B59B6, true),
];

/// Staff levels map (`config.STAFF_LEVELS`): role name → level.
pub const STAFF_LEVELS: [(&str, u8); 5] = [
    ("👑 ┇ المؤسس", 5),
    ("⚜️ ┇ نائب المؤسس", 4),
    ("🛡️ ┇ رئيس الإدارة", 4),
    ("⚔️ ┇ مشرف", 3),
    ("🎧 ┇ الدعم الفني", 2),
];

/// Special (non-staff) role definitions: (name, color).
pub const SPECIAL_ROLE_DEFS: [(&str, u32); 15] = [
    ("🔥 ┇ أخوة الكلان", 0xC0392B),
    ("💎 ┇ نخبة السيرفر", 0x00D1FF),
    ("🎥 ┇ صانع محتوى", 0x9146FF),
    ("🌸 ┇ أميرات الكلان", 0xFF69B4),
    ("🌟 ┇ أسطورة الكلان", 0xFFD700),
    ("🦁 ┇ من الإخوة", 0xE74C3C),
    ("🎯 ┇ محترف", 0xF97316),
    ("⚡ ┇ متفاعل", 0x2ECC71),
    ("🎮 ┇ لاعب", 0x5865F2),
    ("✅ ┇ عضو موثّق", 0x2ECC71),
    ("🤖 ┇ البوتات", 0x00D4FF),
    ("🌍 ┇ عالمي", 0x95A5A6),
    ("📢 ┇ إشعارات الأخبار", 0x1ABC9C),
    ("🔔 ┇ تنبيهات عامة", 0xF1C40F),
    ("🚚 ┇ ناقل الأعضاء", 0x16A085),
];

/// Roles grantable by `/giverank` / `/takerank` (`config.GRANTABLE`).
pub const GRANTABLE_ROLES: [&str; 5] = [
    "🔥 ┇ أخوة الكلان",
    "💎 ┇ نخبة السيرفر",
    "🎥 ┇ صانع محتوى",
    "🌸 ┇ أميرات الكلان",
    "🌍 ┇ عالمي",
];

/// Verified member role (`config.VERIFIED_ROLE`).
pub const VERIFIED_ROLE: &str = "✅ ┇ عضو موثّق";
/// Bots role (`config.BOTS_ROLE`).
pub const BOTS_ROLE: &str = "🤖 ┇ البوتات";
/// Member mover role (`config.MOVER_ROLE`).
pub const MOVER_ROLE: &str = "🚚 ┇ ناقل الأعضاء";
/// News ping role (`config.NEWS_ROLE`).
pub const NEWS_ROLE: &str = "📢 ┇ إشعارات الأخبار";
/// General alerts role (`config.PINGS_ROLE`).
pub const PINGS_ROLE: &str = "🔔 ┇ تنبيهات عامة";

// ─────────────────────────── categories & channels ───────────────────────────

/// Main categories in `/setup` order (`config.MAIN_CATEGORIES`).
pub const MAIN_CATEGORIES: [&str; 9] = [
    "🚪 ┇ البوابة",
    "📣 ┇ الأخبار والإنجازات",
    "📺 ┇ صنّاع المحتوى",
    "💬 ┇ العام",
    "🌐 ┇ المجتمع",
    "🎮 ┇ الألعاب",
    "🛒 ┇ السوق والدعم",
    "🔐 ┇ إدارة الطاقم",
    "🔇 ┇ الغياب",
];

/// Canonical channel-name constants (`config.CH_*`).
pub mod chan {
    pub const RULES: &str = "📜・القوانين";
    pub const VERIFY: &str = "✅・التحقق";
    pub const WELCOME: &str = "🎉・الترحيب";
    pub const ROLES: &str = "🎭・الرتب";
    pub const TRAP: &str = "🚨・لا-تكتب";
    pub const ANNOUNCE: &str = "📢・الإعلانات";
    pub const LEVELUP: &str = "⭐・المستويات";
    pub const CHAT: &str = "💬・الدردشة-العامة";
    pub const COMMANDS: &str = "⌨️・الأوامر";
    pub const INVITES: &str = "🎟️・الدعوات";
    pub const INTRO: &str = "👋・التعارف";
    pub const MEDIA: &str = "🖼️・الوسائط";
    pub const SUGGESTIONS: &str = "💡・الاقتراحات";
    pub const STATS: &str = "👥・الأعضاء";
    pub const GAME_PLAY: &str = "🎮・غرف-الألعاب";
    pub const SMART_ROOM: &str = "🏠・غرف-التجمع";
    pub const GAM_CHAT: &str = "💬・شات-الألعاب";
    pub const GAM_NEWS: &str = "📰・أخبار-الألعاب";
    pub const GAM_FREE: &str = "🎁・الألعاب-المجانية";
    pub const TICKETS: &str = "🎫・تذاكر-الدعم";
    pub const SHOP: &str = "🛒・المتجر";
    pub const ADMIN: &str = "🔐・شات-الطاقم";
    pub const ADMIN_ROOMS: &str = "🛠️・إدارة-الرومات";
    pub const PUNISH_LOG: &str = "🔨・سجل-العقوبات";
    pub const SERVER_LOG: &str = "👁️・سجل-السيرفر";
    pub const AFK: &str = "🔇・الغياب";
    pub const SETUP: &str = "🔧・الإعداد";
}

/// Category constants (`config.CAT_*`).
pub mod cat {
    pub const GATEWAY: &str = "🚪 ┇ البوابة";
    pub const NEWS: &str = "📣 ┇ الأخبار والإنجازات";
    pub const CREATORS: &str = "📺 ┇ صنّاع المحتوى";
    pub const GENERAL: &str = "💬 ┇ العام";
    pub const COMMUNITY: &str = "🌐 ┇ المجتمع";
    pub const GAMES: &str = "🎮 ┇ الألعاب";
    pub const SHOP: &str = "🛒 ┇ السوق والدعم";
    pub const STAFF: &str = "🔐 ┇ إدارة الطاقم";
    pub const AWAY: &str = "🔇 ┇ الغياب";
}

/// Full `/setup` channel plan per category
/// (`config.CATEGORY_CHANNEL_PLAN`): (category, [(channel, is_voice)]).
pub const CATEGORY_CHANNEL_PLAN: [(&str, &[(&str, bool)]); 9] = [
    (
        cat::GATEWAY,
        &[
            (chan::RULES, false),
            (chan::VERIFY, false),
            (chan::WELCOME, false),
            (chan::ROLES, false),
            (chan::TRAP, false),
        ],
    ),
    (
        cat::NEWS,
        &[(chan::ANNOUNCE, false), (chan::LEVELUP, false)],
    ),
    (
        cat::GENERAL,
        &[
            (chan::CHAT, false),
            (chan::COMMANDS, false),
            (chan::INVITES, false),
            (chan::INTRO, false),
            (chan::MEDIA, false),
            (chan::SUGGESTIONS, false),
            (chan::STATS, true),
        ],
    ),
    (
        cat::COMMUNITY,
        &[(chan::GAME_PLAY, false), (chan::SMART_ROOM, false)],
    ),
    (
        cat::GAMES,
        &[
            (chan::GAM_CHAT, false),
            (chan::GAM_NEWS, false),
            (chan::GAM_FREE, false),
        ],
    ),
    (cat::SHOP, &[(chan::TICKETS, false), (chan::SHOP, false)]),
    (
        cat::STAFF,
        &[
            (chan::ADMIN, false),
            (chan::ADMIN_ROOMS, false),
            (chan::PUNISH_LOG, false),
            (chan::SERVER_LOG, false),
        ],
    ),
    (cat::AWAY, &[(chan::AFK, true)]),
    (cat::CREATORS, &[]),
];

/// Read-only text channels (`config.READONLY_CHANNELS`).
pub const READONLY_CHANNELS: [&str; 4] =
    [chan::RULES, chan::WELCOME, chan::ANNOUNCE, chan::GAM_FREE];

// ─────────────────────────── panel keys & colors ───────────────────────────

/// Persistent panel keys (`cogs/panels.py::_get_static_panel_specs` + guides).
pub mod panel_key {
    pub const RULES: &str = "rules";
    pub const GATE: &str = "gate";
    pub const INVITES_HUB: &str = "invites_hub";
    pub const TICKETS: &str = "tickets";
    pub const SHOP: &str = "shop";
    pub const GAME_HUB: &str = "game_hub";
    pub const SMART_HUB: &str = "smart_hub";
    pub const ADMIN_ROOMS: &str = "admin_rooms";
    pub const WELCOME_CARD: &str = "welcome_card";
    pub const COMMANDS_GUIDE: &str = "commands_guide";
    pub const LEVELUP_GUIDE: &str = "levelup_guide";
    pub const STAFF_OPS_GUIDE: &str = "staff_ops_guide";
    pub const TRAP_WARN: &str = "trap_warn";
    pub const ROLES_COUNTRIES: &str = "roles_countries";
    pub const ROLES_RANKS: &str = "roles_ranks";
    pub const ROLES_ALERTS: &str = "roles_alerts";
}

/// Panels publishable via `/panel_publish` (all except `rules` and sticky).
pub const PANEL_PUBLISH_KEYS: [&str; 13] = [
    panel_key::GATE,
    panel_key::INVITES_HUB,
    panel_key::TICKETS,
    panel_key::SHOP,
    panel_key::GAME_HUB,
    panel_key::SMART_HUB,
    panel_key::ADMIN_ROOMS,
    panel_key::WELCOME_CARD,
    panel_key::COMMANDS_GUIDE,
    panel_key::LEVELUP_GUIDE,
    panel_key::STAFF_OPS_GUIDE,
    panel_key::TRAP_WARN,
    panel_key::ROLES_RANKS,
];

/// Target channel for each panel key.
pub fn panel_target_channel(key: &str) -> Option<&'static str> {
    match key {
        panel_key::GATE => Some(chan::VERIFY),
        panel_key::RULES => Some(chan::RULES),
        panel_key::INVITES_HUB => Some(chan::INVITES),
        panel_key::TICKETS => Some(chan::TICKETS),
        panel_key::SHOP => Some(chan::SHOP),
        panel_key::GAME_HUB => Some(chan::GAME_PLAY),
        panel_key::SMART_HUB => Some(chan::SMART_ROOM),
        panel_key::ADMIN_ROOMS => Some(chan::ADMIN_ROOMS),
        panel_key::WELCOME_CARD => Some(chan::WELCOME),
        panel_key::COMMANDS_GUIDE => Some(chan::COMMANDS),
        panel_key::LEVELUP_GUIDE => Some(chan::LEVELUP),
        panel_key::STAFF_OPS_GUIDE => Some(chan::ADMIN),
        panel_key::TRAP_WARN => Some(chan::TRAP),
        panel_key::ROLES_COUNTRIES | panel_key::ROLES_RANKS | panel_key::ROLES_ALERTS => {
            Some(chan::ROLES)
        }
        _ => None,
    }
}

/// Panel embed colors (`panel_style.PANEL_COLORS`).
pub mod colors {
    pub const PRIMARY: u32 = 0x5865F2;
    pub const SUCCESS: u32 = 0x2ECC71;
    pub const WARNING: u32 = 0xF1C40F;
    pub const DANGER: u32 = 0xE74C3C;
    pub const INFO: u32 = 0x00D4FF;
    pub const SOCIAL: u32 = 0xFF69B4;
    pub const INVITE: u32 = 0xFFB830;
    pub const HANGOUT: u32 = 0x9B59B6;
    pub const ORANGE: u32 = 0xFF8C2A;
    pub const ROLES: u32 = 0x3498DB;
    pub const NEUTRAL: u32 = 0x95A5A6;
}

/// Platform colors (`cogs/streamers.py::PLATFORM_COLORS`).
pub const PLATFORM_COLORS: [(&str, u32); 5] = [
    ("youtube", 0xFF0000),
    ("kick", 0x53FC18),
    ("tiktok", 0x111111),
    ("facebook", 0x1877F2),
    ("twitch", 0x9146FF),
];

// ─────────────────────────── custom_id registry ───────────────────────────

/// Every persistent component `custom_id` used by published panels/DMs
/// (verified against all cogs; handlers must be registered for each).
pub mod cid {
    // Verification
    pub const GATE_VERIFY: &str = "gate_verify";
    // Rules
    pub const RULES_ACK: &str = "rules_ack";
    // Nations / roles
    pub const SEL_NATION_AR: &str = "sel_nation_ar";
    pub const SEL_NATION_FR: &str = "sel_nation_fr";
    pub const SEL_FOLLOW_STREAMER: &str = "sel_follow_streamer";
    pub const ROLE_APPLY_STREAMER: &str = "role_apply_streamer";
    pub const ROLE_APPLY_GIRLS: &str = "role_apply_girls";
    pub const ALERT_NEWS: &str = "alert_news";
    pub const ALERT_PINGS: &str = "alert_pings";
    pub const ROLE_GAMER_TOGGLE: &str = "role_gamer_toggle";
    // Shop
    pub const SHOP_CREATE: &str = "shop_create";
    pub const SHOP_SERVICE_LOOKUP: &str = "shop_service_lookup";
    pub const SHOP_DEAL: &str = "shop_deal";
    pub const SHOP_MINE: &str = "shop_mine";
    pub const SVC_DEAL: &str = "svc_deal";
    pub const SVC_CONTACT: &str = "svc_contact";
    pub const SVC_VOUCH: &str = "svc_vouch";
    pub const SVC_DELETE: &str = "svc_delete";
    pub const VOUCH_STARS: &str = "vouch_stars";
    pub const DEAL_CONFIRM: &str = "deal_confirm";
    pub const DEAL_DISPUTE: &str = "deal_dispute";
    pub const DEAL_CLOSE: &str = "deal_close";
    // Tickets
    pub const TICKET_SUPPORT: &str = "ticket_support";
    pub const TICKET_STREAMER: &str = "ticket_streamer";
    pub const TICKET_PRINCESS: &str = "ticket_princess";
    pub const TICKET_DEAL: &str = "ticket_deal";
    pub const TICKET_APPEAL: &str = "ticket_appeal";
    pub const TICKET_MINE: &str = "ticket_mine";
    pub const TICKET_CLOSE: &str = "ticket_close";
    pub const TICKET_STAFF_SUMMARY: &str = "ticket_staff_summary";
    pub const TICKET_ST_ACCEPT: &str = "ticket_st_accept";
    pub const TICKET_ST_REJECT: &str = "ticket_st_reject";
    /// Ratings use the prefix `ticket_rating:{stars}` (1–5).
    pub const TICKET_RATING_PREFIX: &str = "ticket_rating:";
    // Moderation
    pub const TRAP_UNMUTE: &str = "trap_unmute";
    pub const TRAP_BAN: &str = "trap_ban";
    pub const LOCKDOWN_END: &str = "lockdown_end";
    // Suggestions / community
    pub const SUG_UP: &str = "sug_up";
    pub const SUG_DOWN: &str = "sug_down";
    pub const SUG_ACCEPT: &str = "sug_accept";
    pub const SUG_REJECT: &str = "sug_reject";
    pub const WELCOME_GREET: &str = "welcome_greet_btn";
    // Quick guides
    pub const MQG_RANK_HELP: &str = "mqg_rank_help";
    pub const MQG_PROFILE: &str = "mqg_profile";
    pub const MQG_MY_LEVEL: &str = "mqg_my_level";
    pub const MQG_QUESTS: &str = "mqg_quests";
    pub const MQG_TOP: &str = "mqg_top";
    pub const MQG_DAILY: &str = "mqg_daily";
    pub const MQG_INVITES: &str = "mqg_invites";
    pub const MQG_ACTIVITIES: &str = "mqg_activities";
    pub const LVL_MY_LEVEL: &str = "lvl_my_level";
    pub const LVL_TOP: &str = "lvl_top";
    pub const LVL_PROFILE: &str = "lvl_profile";
    pub const LVL_DAILY: &str = "lvl_daily";
    pub const LVL_QUESTS: &str = "lvl_quests";
    pub const OPS_MY_CMDS: &str = "ops_my_cmds";
    pub const OPS_MATRIX: &str = "ops_matrix";
    pub const OPS_RANKS: &str = "ops_ranks";
    pub const OPS_HEALTH: &str = "ops_health";
    pub const OPS_ANNOUNCE: &str = "ops_announce";
    pub const OPS_MVP: &str = "ops_mvp";
    pub const OPS_RAIDMODE: &str = "ops_raidmode";
    pub const OPS_OWNER: &str = "ops_owner";
    // Invites hub
    pub const INV_HUB_MINE: &str = "inv_hub_mine";
    pub const INV_HUB_COPY: &str = "inv_hub_copy";
    pub const INV_HUB_REFRESH: &str = "inv_hub_refresh";
    pub const INV_HUB_TOP: &str = "inv_hub_top";
    pub const INV_LANG_AR: &str = "inv_lang_ar";
    pub const INV_LANG_EN: &str = "inv_lang_en";
    pub const INV_LANG_BOTH: &str = "inv_lang_both";
    pub const INV_COPY_LINK: &str = "inv_copy_link";
    // Social / sticky guides
    pub const SG_INTRO_OPEN: &str = "sg_intro_open";
    pub const SG_SUGG_OPEN: &str = "sg_sugg_open";
    pub const SG_WHEN_OPEN: &str = "sg_when_open";
    pub const SG_SQUAD: &str = "sg_squad";
    pub const SG_QUESTS: &str = "sg_quests";
    pub const SG_COSMETICS: &str = "sg_cosmetics";
    pub const SG_HELP_CHAT: &str = "sg_help_chat";
    pub const SG_HELP_INTRO: &str = "sg_help_intro";
    pub const SG_HELP_SUGGESTIONS: &str = "sg_help_suggestions";
    pub const SG_HELP_MEDIA: &str = "sg_help_media";
    pub const SG_HELP_CLAN: &str = "sg_help_clan";
    pub const SG_HELP_GAMING: &str = "sg_help_gaming";
    pub const SG_HELP_STREAMS: &str = "sg_help_streams";
    pub const WHEN_GOING: &str = "when_going";
    pub const WHEN_MAYBE: &str = "when_maybe";
    pub const WHEN_CANCEL: &str = "when_cancel";
    pub const WC_DONE: &str = "wc_done";
    pub const SPY_REVEAL: &str = "spy_reveal";
    pub const SPY_END: &str = "spy_end";
    pub const AA_GG: &str = "aa_gg_btn";
    // Rooms / hubs
    pub const HH_MY_PANEL: &str = "hh_my_panel";
    pub const HH_CREATE: &str = "hh_create";
    pub const HH_MY_ROOMS: &str = "hh_my_rooms";
    pub const HH_HOWTO: &str = "hh_howto";
    pub const GHUB_CREATE: &str = "ghub_create";
    pub const GHUB_AUTODETECT: &str = "ghub_autodetect";
    pub const GHUB_KNOCK: &str = "ghub_knock";
    pub const GHUB_MY_ROOMS: &str = "ghub_my_rooms";
    pub const GHUB_HOWTO: &str = "ghub_howto";
    pub const SR_CTL: &str = "sr_ctl";
    pub const SR_CLAIM: &str = "sr_claim";
    pub const GRK_ACCEPT: &str = "grk_accept";
    pub const GRK_DENY: &str = "grk_deny";
    // Game room panel
    pub const GRP_LOCK: &str = "grp_lock";
    pub const GRP_MODE: &str = "grp_mode";
    pub const GRP_CALL: &str = "grp_call";
    pub const GRP_DELETE: &str = "grp_delete";
    pub const GRP_NOTIFY: &str = "grp_notify_interested";
    pub const GRP_MORE: &str = "grp_more";
    // Owner control panel
    pub const CONTROL_SERVICE_ENABLE: &str = "control_service_enable";
    pub const CONTROL_SERVICE_DISABLE: &str = "control_service_disable";
    pub const CONTROL_SERVICE_TOOLS: &str = "control_service_tools";
}

// ─────────────────────────── game modes & identities ───────────────────────────

/// Game room modes (`config.GAME_ROOM_MODES`): (key, emoji, Arabic, limit, locked).
/// `limit = 0` means "use the game squad size".
pub const GAME_ROOM_MODES: [(&str, &str, &str, u32, bool); 5] = [
    ("general", "🌐", "عام", 0, false),
    ("squad", "⚔️", "سكواد", 0, false),
    ("trio", "🔺", "تريو", 3, false),
    ("duo", "✌️", "ديو", 2, false),
    ("solo", "🧍", "سولو", 1, true),
];

/// Known game identities (`game_room_identity`): (id, emoji, Arabic label, display).
pub const KNOWN_GAMES: [(&str, &str, &str, &str); 10] = [
    ("valorant", "🎯", "Valorant", "Valorant"),
    ("pubg-mobile", "🪖", "PUBG Mobile", "PUBG Mobile"),
    ("call-of-duty", "💣", "Call of Duty", "Call of Duty"),
    ("gta-v", "🚗", "GTA V", "GTA V"),
    ("ea-fc", "⚽", "EA Sports FC", "EA Sports FC"),
    ("fortnite", "🛡️", "Fortnite", "Fortnite"),
    ("free-fire", "🔥", "Free Fire", "Free Fire"),
    ("minecraft", "⛏️", "Minecraft", "Minecraft"),
    ("rocket-league", "🚀", "Rocket League", "Rocket League"),
    ("lol", "🐉", "League of Legends", "League of Legends"),
];

/// Game roles created by `/setup` (`config.GAME_ROLE_DEFS`).
pub const GAME_ROLE_DEFS: [(&str, &str); 10] = [
    ("valorant", "🎯 Valorant"),
    ("pubg-mobile", "🪖 PUBG Mobile"),
    ("call-of-duty", "💣 Call of Duty"),
    ("gta-v", "🚗 GTA V"),
    ("ea-fc", "⚽ EA Sports FC"),
    ("fortnite", "🛡️ Fortnite"),
    ("free-fire", "🔥 Free Fire"),
    ("minecraft", "⛏️ Minecraft"),
    ("rocket-league", "🚀 Rocket League"),
    ("lol", "🐉 League of Legends"),
];

/// Nation roles (`config.NATION_ROLES`): Arab countries then foreign ones.
pub const NATION_ROLES_AR: [&str; 22] = [
    "🇪🇬 مصر",
    "🇸🇦 السعودية",
    "🇦🇪 الإمارات",
    "🇰🇼 الكويت",
    "🇶🇦 قطر",
    "🇧🇭 البحرين",
    "🇴🇲 عُمان",
    "🇾🇪 اليمن",
    "🇯🇴 الأردن",
    "🇱🇧 لبنان",
    "🇸🇾 سوريا",
    "🇮🇶 العراق",
    "🇵🇸 فلسطين",
    "🇲🇦 المغرب",
    "🇩🇿 الجزائر",
    "🇹🇳 تونس",
    "🇱🇾 ليبيا",
    "🇸🇩 السودان",
    "🇲🇷 موريتانيا",
    "🇸🇴 الصومال",
    "🇩🇯 جيبوتي",
    "🇰🇲 جزر القمر",
];
pub const NATION_ROLES_FR: [&str; 24] = [
    "🇺🇸 أمريكا",
    "🇬🇧 بريطانيا",
    "🇫🇷 فرنسا",
    "🇩🇪 ألمانيا",
    "🇮🇹 إيطاليا",
    "🇪🇸 إسبانيا",
    "🇳🇱 هولندا",
    "🇧🇪 بلجيكا",
    "🇸🇪 السويد",
    "🇳🇴 النرويج",
    "🇩🇰 الدنمارك",
    "🇫🇮 فنلندا",
    "🇨🇭 سويسرا",
    "🇦🇹 النمسا",
    "🇵🇹 البرتغال",
    "🇬🇷 اليونان",
    "🇹🇷 تركيا",
    "🇷🇺 روسيا",
    "🇺🇦 أوكرانيا",
    "🇨🇦 كندا",
    "🇦🇺 أستراليا",
    "🇯🇵 اليابان",
    "🇰🇷 كوريا الجنوبية",
    "🇲🇽 المكسيك",
];

// ─────────────────────────── shared Arabic copy ───────────────────────────

/// Tree-wide denial strings (must stay verbatim).
pub mod msg {
    /// Staff-level gate.
    pub const NEED_LEVEL: &str = "❌ صلاحيتك مش كفاية للأمر ده.";
    /// Guild-only gate.
    pub const GUILD_ONLY: &str = "❌ الأمر ده للسيرفرات فقط.";
    /// Unverified member gate (full template).
    pub const UNVERIFIED: &str =
        "🔒 **لازم تفعّل حسابك الأول عشان تستخدم أوامر السيرفر!**\n> توجّه إلى قناة ✅・التحقق واضغط زر تفعيل عضويتي.";
    /// Verified role missing — fail-closed tree gate.
    pub const VERIFIED_ROLE_MISSING: &str =
        "⚠️ **رتبة التفعيل غير موجودة في السيرفر — شغّل `/setup` لإصلاح الهيكل.**\n> الأوامر معطّلة مؤقتًا حتى تهيئة السيرفر؛ بلّغ الإدارة.";
    /// Stale button click.
    pub const STALE_CLICK: &str = "⏳ الضغطة وصلت متأخرة — اضغط الزر تاني، لسه شغال.";
    /// Unexpected component error.
    pub const COMPONENT_ERROR: &str = "⚠️ حصل خطأ غير متوقع. جرّب تاني بعد شوية.";
    /// Unexpected command error.
    pub const COMMAND_ERROR: &str = "❌ حصل خطأ غير متوقع — جرّب تاني.";
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn role_names_are_exact() {
        assert_eq!(STAFF_ROLE_DEFS[0].0, "👑 ┇ المؤسس");
        assert_eq!(VERIFIED_ROLE, "✅ ┇ عضو موثّق");
        assert_eq!(MOVER_ROLE, "🚚 ┇ ناقل الأعضاء");
        assert_eq!(chan::GAME_PLAY, "🎮・غرف-الألعاب");
    }

    #[test]
    fn staff_levels_sum() {
        // founder 5, co-founder 4, head admin 4, moderator 3, support 2.
        let levels: [u8; 5] = [
            STAFF_LEVELS[0].1,
            STAFF_LEVELS[1].1,
            STAFF_LEVELS[2].1,
            STAFF_LEVELS[3].1,
            STAFF_LEVELS[4].1,
        ];
        assert_eq!(levels, [5, 4, 4, 3, 2]);
    }

    #[test]
    fn every_panel_publish_key_has_target_channel() {
        for key in PANEL_PUBLISH_KEYS {
            assert!(
                panel_target_channel(key).is_some(),
                "panel key {key} lacks a target channel"
            );
        }
    }

    #[test]
    fn game_modes_match_python() {
        let solo = &GAME_ROOM_MODES[4];
        assert_eq!(solo.0, "solo");
        assert_eq!(solo.3, 1);
        assert!(solo.4, "solo is locked");
        assert_eq!(GAME_ROOM_MODES.len(), 5);
    }

    #[test]
    fn nation_roles_complete() {
        assert_eq!(NATION_ROLES_AR.len(), 22);
        assert_eq!(NATION_ROLES_FR.len(), 24);
        assert_eq!(NATION_ROLES_AR[0], "🇪🇬 مصر");
        assert_eq!(NATION_ROLES_FR[23], "🇲🇽 المكسيك");
    }

    #[test]
    fn game_roles_cover_known_games() {
        assert_eq!(GAME_ROLE_DEFS.len(), KNOWN_GAMES.len());
        for (id, _) in GAME_ROLE_DEFS {
            assert!(
                KNOWN_GAMES.iter().any(|(gid, _, _, _)| *gid == id),
                "game role {id} has no known identity"
            );
        }
    }

    #[test]
    fn custom_ids_are_unique() {
        let ids = [
            cid::GATE_VERIFY,
            cid::RULES_ACK,
            cid::SEL_NATION_AR,
            cid::SEL_NATION_FR,
            cid::SEL_FOLLOW_STREAMER,
            cid::ROLE_APPLY_STREAMER,
            cid::ROLE_APPLY_GIRLS,
            cid::ALERT_NEWS,
            cid::ALERT_PINGS,
            cid::ROLE_GAMER_TOGGLE,
            cid::SHOP_CREATE,
            cid::SHOP_SERVICE_LOOKUP,
            cid::SHOP_DEAL,
            cid::SHOP_MINE,
            cid::SVC_DEAL,
            cid::SVC_CONTACT,
            cid::SVC_VOUCH,
            cid::SVC_DELETE,
            cid::VOUCH_STARS,
            cid::DEAL_CONFIRM,
            cid::DEAL_DISPUTE,
            cid::DEAL_CLOSE,
            cid::TICKET_SUPPORT,
            cid::TICKET_STREAMER,
            cid::TICKET_PRINCESS,
            cid::TICKET_DEAL,
            cid::TICKET_APPEAL,
            cid::TICKET_MINE,
            cid::TICKET_CLOSE,
            cid::TICKET_STAFF_SUMMARY,
            cid::TICKET_ST_ACCEPT,
            cid::TICKET_ST_REJECT,
            cid::TRAP_UNMUTE,
            cid::TRAP_BAN,
            cid::LOCKDOWN_END,
            cid::SUG_UP,
            cid::SUG_DOWN,
            cid::SUG_ACCEPT,
            cid::SUG_REJECT,
            cid::WELCOME_GREET,
            cid::INV_HUB_MINE,
            cid::INV_HUB_COPY,
            cid::INV_HUB_REFRESH,
            cid::INV_HUB_TOP,
            cid::WHEN_GOING,
            cid::WHEN_MAYBE,
            cid::WHEN_CANCEL,
            cid::WC_DONE,
            cid::SPY_REVEAL,
            cid::SPY_END,
            cid::AA_GG,
            cid::HH_CREATE,
            cid::GHUB_CREATE,
            cid::GHUB_AUTODETECT,
            cid::GHUB_KNOCK,
            cid::SR_CTL,
            cid::SR_CLAIM,
            cid::GRK_ACCEPT,
            cid::GRK_DENY,
            cid::GRP_LOCK,
            cid::GRP_MODE,
            cid::GRP_CALL,
            cid::GRP_DELETE,
            cid::GRP_NOTIFY,
            cid::GRP_MORE,
        ];
        let mut sorted = ids.to_vec();
        sorted.sort();
        let len = sorted.len();
        sorted.dedup();
        assert_eq!(sorted.len(), len, "duplicate custom_id detected");
    }
}
