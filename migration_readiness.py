"""Read-only comparison with the proposed SQLite objects; never migrates data.

Matching SQL is only a schema hint, not evidence of compatible data, safety or
approval to migrate. Existing objects with different SQL require review even if
SQLite would consider them equivalent. No production path is opened at import.
"""
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

_MIGRATIONS = (
    'phase1_panel_publish_attempts.sql', 'phase2_room_reservations.sql',
    'phase3_content_outbox.sql', 'phase4_content_settings.sql',
    'phase5_content_game_preferences.sql', 'phase6_gift_transfers.sql',
    'phase7_xp_receipts_and_epoch.sql', 'phase8_room_recovery.sql',
    'phase9_room_cleanup_lfg.sql', 'phase11_dynamic_news.sql', 'phase12_shop_control.sql',
    'phase13_admin_reconciliation.sql', 'phase14_legacy_effect_intents.sql',
    'phase15_streamer_effect_intents.sql', 'phase16_operations_and_ticket_feedback.sql',
    'phase18_temp_voice_delete_intents.sql', 'phase19_member_content_notifications.sql',
    'phase20_shop_service_attempts_key.sql', 'phase21_room_reservations_multi_team.sql',
)
_MIGRATION_FILENAME = re.compile(r"phase([1-9][0-9]*)_[a-z0-9_]+\.sql")
_BASE_OBJECTS = {"streamers", "streamer_channels", "streamer_platform_state"}
_SQLITE_INTERNAL_OBJECTS = {"sqlite_sequence"}

_OBJECTS = {
    'panel_publish_attempts': 'table',
    'game_room_reservations': 'table',
    'game_room_owner_reservations': 'table',
    'game_room_reservations_channel_unique': 'index',
    'content_outbox': 'table',
    'content_outbox_message_unique': 'index',
    'guild_content_settings': 'table',
    'guild_content_game_preferences': 'table',
    'gift_transfers': 'table',
    'xp_wipe_epochs': 'table',
    'cosmetic_purchase_receipts': 'table',
    'game_room_creation_guards': 'table',
    'game_room_recovery_audit': 'table',
    'game_room_cleanup_attempts': 'table',
    'lfg_interests': 'table',
    'lfg_notification_receipts': 'table',
    'guild_dynamic_news_games': 'table',
    'shop_service_controls': 'table',
    'shop_service_attempts': 'table',
    'shop_service_attempts_service': 'index',
    'admin_reconciliation_audit': 'table',
    'legacy_effect_intents': 'table',
    'streamer_effect_intents': 'table',
    'streamer_effect_open_resource': 'index',
    'streamer_effect_intent_history': 'index',
    'streamer_effect_guard_streamers_insert': 'trigger',
    'streamer_effect_guard_streamers_update': 'trigger',
    'streamer_effect_guard_streamers_delete': 'trigger',
    'streamer_effect_guard_channels_insert': 'trigger',
    'streamer_effect_guard_channels_update': 'trigger',
    'streamer_effect_guard_channels_delete': 'trigger',
    'streamer_effect_guard_state_insert': 'trigger',
    'streamer_effect_guard_state_update': 'trigger',
    'streamer_effect_guard_state_delete': 'trigger',
    'verification_events': 'table',
    'anti_nuke_events': 'table',
    'admin_daily_summary_receipts': 'table',
    'ticket_lifecycle': 'table',
    'ticket_rating_requests': 'table',
    'idx_verification_events_day': 'index',
    'idx_anti_nuke_events_day': 'index',
    'idx_ticket_lifecycle_day': 'index',
    'idx_ticket_ratings_state': 'index',
    'temp_voice_delete_intents': 'table',
    'temp_voice_delete_intents_channel_history': 'index',
    'temp_voice_delete_intents_open_channel': 'index',
    'member_content_subscriptions': 'table',
    'member_content_subscriptions_game': 'index',
    'member_content_notification_receipts': 'table',
    'member_content_notification_user_rate': 'index',
    'member_content_notification_guild_rate': 'index',
}


def validate_migration_inventory(directory=None):
    """Fail if a migration SQL file is missing, unlisted, duplicated or unordered."""
    directory = Path(directory) if directory is not None else Path(__file__).resolve().parent / 'migrations'
    paths = list(directory.glob('*.sql'))
    phases = []
    for path in paths:
        match = _MIGRATION_FILENAME.fullmatch(path.name)
        if match is None:
            raise RuntimeError(f'Unrecognized migration SQL filename: {path.name}')
        phases.append((int(match.group(1)), path.name))
    if len({phase for phase, _name in phases}) != len(phases):
        raise RuntimeError('Duplicate migration phase number')
    actual = tuple(name for _phase, name in sorted(phases))
    expected = tuple(_MIGRATIONS)
    if len(set(expected)) != len(expected) or actual != expected:
        missing = sorted(set(expected) - set(actual))
        unlisted = sorted(set(actual) - set(expected))
        raise RuntimeError(
            f'Migration inventory mismatch; missing files={missing}, unlisted files={unlisted}'
        )
    return actual


def _proposed_schema(directory=None):
    directory = Path(directory) if directory is not None else Path(__file__).resolve().parent / 'migrations'
    migrations = validate_migration_inventory(directory)
    with closing(sqlite3.connect(':memory:')) as conn:
        # Phase15 guards the core streamer tables; create a minimal synthetic
        # application schema here so proposal comparison remains offline.
        conn.executescript('''
            CREATE TABLE streamers (
                guild_id INTEGER, user_id INTEGER, followers_role_id INTEGER,
                category_id INTEGER, ch_live INTEGER, ch_yt INTEGER, ch_fans INTEGER,
                PRIMARY KEY (guild_id,user_id));
            CREATE TABLE streamer_channels (
                guild_id INTEGER, user_id INTEGER, platform TEXT, kind TEXT,
                channel_id INTEGER, active INTEGER,
                PRIMARY KEY (guild_id,user_id,platform,kind));
            CREATE TABLE streamer_platform_state (
                guild_id INTEGER, user_id INTEGER, platform TEXT,
                PRIMARY KEY (guild_id,user_id,platform));
        ''')
        for name in migrations:
            conn.executescript((directory / name).read_text(encoding='utf-8'))
        rows = conn.execute(
            "SELECT name,type,sql FROM sqlite_master WHERE sql IS NOT NULL",
        ).fetchall()
        proposed = {
            name: (kind, sql) for name, kind, sql in rows
            if name not in _BASE_OBJECTS and name not in _SQLITE_INTERNAL_OBJECTS
        }
        if set(proposed) != set(_OBJECTS):
            missing = sorted(set(_OBJECTS) - set(proposed))
            unlisted = sorted(set(proposed) - set(_OBJECTS))
            raise RuntimeError(
                f'Proposed object inventory mismatch; missing={missing}, unlisted={unlisted}'
            )
        wrong_types = sorted(
            name for name, (kind, _sql) in proposed.items() if kind != _OBJECTS[name]
        )
        if wrong_types:
            raise RuntimeError(f'Proposed object type mismatch: {wrong_types}')
        return proposed


# Preserve quoted strings/identifiers exactly: their case and whitespace can
# change semantics. Unquoted ASCII words are case-insensitive to SQLite.
_SQL_TOKEN = re.compile(r"(?:'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|\[[^]]*\]|--[^\n]*|/\*[\s\S]*?\*/|[A-Za-z0-9_]+|[^\s])")


def _sql_tokens(sql):
    if not isinstance(sql, str):
        return None
    tokens = []
    for match in _SQL_TOKEN.finditer(sql):
        token = match.group()
        if token.startswith(('--', '/*')):
            continue
        if token[0] not in "'\"`[":
            token = token.translate(str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'))
        tokens.append(token)
    return tuple(tokens)


def inspect(path):
    """Return (object name, state) pairs from a single existing DB snapshot.

    SQLite may require access to WAL/SHM files even for a read-only connection;
    this function must not be used on frozen forensic evidence. It performs no
    data scans and must never be used as authorization for migrations.
    """
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('Explicit existing database path required')
    expected = _proposed_schema()
    if set(expected) != set(_OBJECTS):
        raise RuntimeError('Proposed schema incomplete')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as conn:
        conn.execute('BEGIN')
        try:
            rows = conn.execute(
                "SELECT name,type,sql FROM sqlite_master WHERE name COLLATE NOCASE IN (" +  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                ','.join('?' for _ in _OBJECTS) + ')', tuple(_OBJECTS)).fetchall()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    actual = {name.casefold(): (name, kind, sql) for name, kind, sql in rows}
    return [(name, 'missing' if name.casefold() not in actual else
             'matching' if (actual[name.casefold()][0].lower() == name.lower()
                           and actual[name.casefold()][1] == expected[name][0]
                           and _sql_tokens(actual[name.casefold()][2]) == _sql_tokens(expected[name][1])) else 'review')
            for name in _OBJECTS]
