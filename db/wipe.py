"""Guild-local SQLite wipe, serialized with gift and cosmetic receipts."""
import time
from contextlib import closing

import migration_readiness
from db import xp

DISCORD_EPOCH_MS = 1420070400000
# إصلاح C6: القائمة كانت تترك 27 جدول سجل/حالة لكل سيرفر دون مسح — اللوحات المسجلة
# تظل محجوبة، والمحتوى يظل مفعّلًا نحو قنوات محذوفة، وحجوزات الغرف تمنع الإنشاء نهائيًا.
# القائمة الآن مبنية من تعداد آلي لكل جدول يملك عمود guild_id في المخطط الكامل.
# ملاحظة: xp_wipe_epochs ليس هنا عمدًا — صف الحاجز نفسه يجب أن يبقى ليعمل الجدار الزمني.
TABLES = (
    'guild_cfg', 'warnings', 'xp', 'xp_month', 'xp_week', 'member_history',
    'welcome_greets', 'services', 'streamers', 'suggestions', 'temp_voices',
    'smart_rooms', 'game_rooms', 'game_room_presets', 'room_instance_intents',
    'invite_cache', 'invite_stats',
    'personal_invites', 'invite_members', 'intro_done', 'daily_streak', 'vouches',
    'verification_events', 'anti_nuke_events', 'admin_daily_summary_receipts',
    'ticket_lifecycle', 'ticket_rating_requests',
    'profanity_strikes', 'shop_deals', 'clip_marks', 'after_action_reports',
    'after_action_gg_votes', 'daily_quests', 'gift_daily', 'gift_transfers',
    'cosmetic_purchase_receipts', 'salutes', 'scheduled_sessions', 'sticky_state',
    'user_cosmetics', 'mvp_period_runs', 'voice_pairs',
    'wildcard_challenges',  # I8: حالة تحدي السكواد في cogs/social.py (لها عمود guild_id)
    # سجلات «تم التطبيق/المُرسل» والحالة لكل سيرفر (كانت غائبة — C6)
    'applied_updates', 'trusted_staff_roles', 'protected_role_ids', 'panel_publish_attempts',
    'admin_reconciliation_audit', 'shop_service_controls', 'shop_service_attempts',
    'streamer_applications', 'streamer_channels', 'streamer_platform_state',
    'streamer_effect_intents', 'legacy_effect_intents',
    'temp_voice_delete_intents',
    'content_outbox', 'guild_content_settings', 'guild_content_game_preferences',
    'member_content_subscriptions', 'member_content_notification_receipts',
    'guild_dynamic_news_games',
    'free_game_sync_state', 'free_game_posts',
    'game_room_reservations', 'game_room_owner_reservations',
    'game_room_creation_guards', 'game_room_cleanup_attempts', 'game_room_recovery_audit',
    'lfg_interests', 'lfg_notification_receipts',
)


def preflight(path):
    with closing(xp.connect(path)) as conn:
        for name in (*TABLES, 'xp_wipe_epochs'):
            conn.execute(f'SELECT guild_id FROM {name} LIMIT 0')  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
        expected = migration_readiness._proposed_schema()
        for name in ('gift_transfers', 'xp_wipe_epochs', 'cosmetic_purchase_receipts',
                     'verification_events', 'anti_nuke_events', 'admin_daily_summary_receipts',
                     'ticket_lifecycle', 'ticket_rating_requests'):
            row = conn.execute('SELECT type,sql FROM sqlite_master WHERE name=?', (name,)).fetchone()
            if (row is None or row[0] != 'table' or
                    migration_readiness._sql_tokens(row[1]) != migration_readiness._sql_tokens(expected[name][1])):
                raise ValueError('Receipt or epoch schema differs from proposal')


def clear(path, guild_id, wipe_interaction_id):
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError('Invalid guild')
    if type(wipe_interaction_id) is not int or not (1 << 22) <= wipe_interaction_id < (1 << 63):
        raise ValueError('Invalid wipe interaction snowflake')
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            # Include the entire later millisecond, regardless of per-ID sequence bits.
            # The Discord timestamp protects at least through the confirmation; a
            # slow host clock still cannot fence later in-flight interactions.
            host_ms = time.time_ns() // 1_000_000 - DISCORD_EPOCH_MS
            cutoff = ((max(host_ms, wipe_interaction_id >> 22) + 1) << 22) - 1
            if cutoff >= 1 << 63:
                raise ValueError('Wipe cutoff out of range')
            conn.execute('INSERT INTO xp_wipe_epochs VALUES (?,?) ON CONFLICT(guild_id) '
                         'DO UPDATE SET cutoff_snowflake=MAX(cutoff_snowflake,excluded.cutoff_snowflake)',
                         (guild_id, cutoff))
            for name in TABLES:
                conn.execute(f'DELETE FROM {name} WHERE guild_id=?', (guild_id,))  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
