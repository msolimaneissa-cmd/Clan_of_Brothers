"""Small maintenance and cache snapshots; no Discord I/O.

إصلاح H25: PURGE_EXPIRED كان ينظّف welcome_greets و gift_daily فقط. الآن يُنظّف
كل جداول السجلات/السقوف منتهية الصلاحية وفق سياسات احتفاظ ثابتة، بقائمة معلوماتية
(جدول + شرط حذف)، وكل حذف يُتخطى بصمت إن لم يكن الجدول موجودًا (قواعد قديمة قبل
بعض المراحل). الحذف كله داخل معاملة BEGIN IMMEDIATE واحدة وعلى كل السيرفرات.
"""
import calendar
import time
from contextlib import closing
from datetime import date, timedelta

from db import xp


# أزمنة القص REAL تُشتق من cutoff_day عبر منتصف الليل UTC (كافية لأغراض الاحتفاظ).
def _cutoff_epoch(day):
    return calendar.timegm(time.strptime(day, "%Y-%m-%d"))


def _cutoff_day(day, days_ago):
    return (date.fromisoformat(day) - timedelta(days=days_ago)).isoformat()


# (جدول، شرط DELETE) — المُعاملات المسماة تُمرَّر مرة واحدة لكل التنفيذ.
# cutoff30_day/cutoff30_ts هما حد المتصل نفسه (30 يومًا)؛ بقية النوافذ مشتقة منه
# بافتراض أن cutoff_day = اليوم - 30 وفق عقد المتصل في bot.purge_expired_task.
_PURGE_EXPIRED_TABLES = (
    # المنطق الأصلي المحفوظ كما هو
    ('welcome_greets', 'day_key < :cutoff30_day'),
    ('gift_daily', 'day_key < :cutoff30_day'),
    # المهام اليومية القديمة (7 أيام)
    ('daily_quests', 'day_key < :cutoff7_day'),
    # إيصالات تحويل الهدايا (30 يومًا — مفتاح اليوم نصي ISO)
    ('gift_transfers', 'day_key < :cutoff30_day'),
    # التحذيرات (180 يومًا)
    ('warnings', 'created_at < :cutoff180_ts'),
    # سجلات التحقق والأحداث (30 يومًا)
    ('verification_events', 'verified_at < :cutoff30_ts'),
    ('anti_nuke_events', 'created_at < :cutoff30_ts'),
    ('admin_daily_summary_receipts', 'created_at < :cutoff30_ts'),
    # دورة حياة التذاكر: التذاكر المغلقة القديمة فقط (90 يومًا)؛ حالات
    # open/closing/unknown أسوار نتائج غير مؤكدة ولا تُحذف تلقائيًا أبدًا.
    ('ticket_lifecycle', "state='closed' AND closed_at IS NOT NULL AND closed_at < :cutoff90_ts"),
    # طلبات التقييم المحسومة (submitted/expired) الأقدم من 30 يومًا
    ('ticket_rating_requests', "state IN ('submitted','expired') AND created_at < :cutoff30_ts"),
    # إيصالات إشعارات LFG (7 أيام)
    ('lfg_notification_receipts', 'created_at < :cutoff7_ts'),
    # إيصالات محتوى الأعضاء المُسلّمة فقط (30 يومًا)؛ reserved/unknown أسوار إرسال
    ('member_content_notification_receipts', "state='sent' AND created_at < :cutoff30_ts"),
    # صندوق المحتوى المُرسل فقط (30 يومًا)؛ reserved/unknown أسوار إرسال
    ('content_outbox', "state='sent' AND updated_at < :cutoff30_ts"),
    # النوايا المكتملة (حالة نهائية done/deleted/cancelled) الأقدم من 7 أيام؛
    # reserved/unknown/dispatching أسوار نتائج ديسكورد غير مؤكدة ولا تنتهي تلقائيًا.
    ('streamer_effect_intents', "state='done' AND updated_at < :cutoff7_ts"),
    ('legacy_effect_intents', "state='done' AND updated_at < :cutoff7_ts"),
    ('temp_voice_delete_intents',
     "state IN ('deleted','cancelled') AND updated_at < :cutoff7_ts"),
    # سجلات التدقيق (180/30 يومًا)
    ('admin_reconciliation_audit', 'created_at < :cutoff180_ts'),
    ('game_room_recovery_audit', 'created_at < :cutoff30_ts'),
    # مخالفات اللغة القديمة (30 يومًا)؛ صفوف بلا زمن مخالفة (last_offense=0) تبقى
    ('profanity_strikes', 'last_offense > 0 AND last_offense < :cutoff30_ts'),
    # لوحات الفترات: يُحتفظ بأحدث 3 مفاتيح فترة فقط لكل جدول
    ('xp_month', 'month NOT IN (SELECT DISTINCT month FROM xp_month ORDER BY month DESC LIMIT 3)'),
    ('xp_week', 'week NOT IN (SELECT DISTINCT week FROM xp_week ORDER BY week DESC LIMIT 3)'),
)


def _table_exists(conn, name):
    """حارس وجود مشترك: قواعد legacy القديمة قد لا تملك بعض الجداول بعد."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def purge_expired(path, cutoff_day):
    """Delete expired rows from all retention-managed tables in one transaction.

    ``cutoff_day`` هو حد المتصل (اليوم - 30 يومًا وفق bot.purge_expired_task)؛
    يُستخدم كما هو لجداول مفتاح اليوم، وتُشتق منه نوافذ 7/90/180 يومًا وأزمنة
    القص REAL (منتصف ليل UTC لليوم الحدودي). الجداول الغائبة تُتخطى بصمت.
    """
    day = date.fromisoformat(cutoff_day).isoformat()
    # المرجع "اليوم" وفق عقد المتصل = cutoff_day + 30 يومًا؛ حد N يومًا =
    # cutoff_day + (30 - N) أيام. (_cutoff_day تطرح الأيام الموجبة)
    params = {
        'cutoff30_day': day,
        'cutoff7_day': _cutoff_day(day, -23),   # اليوم - 7 أيام
        'cutoff30_ts': _cutoff_epoch(day),
        'cutoff7_ts': _cutoff_epoch(_cutoff_day(day, -23)),
        'cutoff90_ts': _cutoff_epoch(_cutoff_day(day, 60)),    # اليوم - 90 يومًا
        'cutoff180_ts': _cutoff_epoch(_cutoff_day(day, 150)),  # اليوم - 180 يومًا
    }
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            for table, where in _PURGE_EXPIRED_TABLES:
                if not _table_exists(conn, table):
                    continue
                conn.execute(f'DELETE FROM {table} WHERE {where}', params)  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
            conn.execute('PRAGMA optimize')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def table_count(db):
    return db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]


def smart_room_categories(db):
    return {row[0] for row in db.execute('SELECT category_id FROM smart_rooms')}


def game_room_channels(db):
    return {row[0] for row in db.execute('SELECT channel_id FROM game_rooms')}


def table_names_count(db):
    """Preserve the boot path's original enumeration of schema names."""
    return len(list(db.execute("SELECT name FROM sqlite_master WHERE type='table'")))
