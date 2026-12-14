"""Transactional XP primitives, without Discord or implicit schema changes.

SQLite serializes writers only when every operation's balance check and mutation
are in the same transaction. Associated business state and idempotency must be
handled by callers within that transaction.
"""
import os
import sqlite3
from contextlib import closing
from urllib.parse import quote


# إصلاح H23: اتصالات xp المستقلة (تُستخدم أيضًا من db/gifts و db/daily و db/maintenance)
# خارج قفل SharedConnection عمدًا (حدّ معروف)؛ تعتمد على قفل كتابة SQLite نفسه
# مع busy_timeout=15000 كي لا تفشل فورًا تحت التزاحم.
_BUSY_TIMEOUT_MS = 15000

# عصر ندفة ديسكورد بالمللي ثانية (نفس الثابت في db/wipe.py) لتحويل أزمنة الأحداث
# إلى نطاق الندفة عند مقارنة جدار xp_wipe_epochs الزمني.
DISCORD_EPOCH_MS = 1420070400000


class InsufficientXP(ValueError):
    """A debit exceeds the current transaction's balance."""


def connect(path):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=rw'
    conn = sqlite3.connect(uri, uri=True, timeout=15, isolation_level=None)
    # صريح وليس ضمنيًا عبر timeout فقط، كي لا يتغير السلوك إذا تغيّر المحرك
    conn.execute(f'PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}')
    return conn


def adjust_locked(conn, guild_id, user_id, delta, month, week):
    """Adjust total and period XP symmetrically within the caller's write transaction.

    The caller must have acquired BEGIN IMMEDIATE before the balance read, and
    must commit/roll back. Never perform network I/O inside that transaction.

    إصلاح H22: الطرح يُطبَّق الآن على xp و xp_month و xp_week في المعاملة نفسها
    (كان يُخصم من الإجمالي فقط)؛ أرصدة الفترات لا تنخفض أبدًا تحت الصفر
    (تتوقف عند 0)، ومحو الفترات القديمة لا يجعل الخصم يرفض المعاملة.
    """
    if not conn.in_transaction:
        raise RuntimeError('An existing write transaction is required')
    if (type(guild_id) is not int or guild_id <= 0 or type(user_id) is not int or user_id <= 0
            or type(delta) is not int
            or not isinstance(month, str) or not month
            or not isinstance(week, str) or not week):
        raise ValueError('Invalid XP adjustment')
    row = conn.execute('SELECT xp FROM xp WHERE guild_id=? AND user_id=?', (guild_id, user_id)).fetchone()
    old = row[0] if row else 0
    if type(old) is not int or old < 0:
        raise ValueError('Invalid XP balance')
    new = old + delta
    # حماية القيد xp >= 0 على طبقة الكتابة: أي خصم يتجاوز الرصيد يُرفض صراحةً
    if new < 0:
        raise InsufficientXP('Insufficient XP')
    conn.execute('INSERT INTO xp (guild_id,user_id,xp) VALUES (?,?,?) '
                 'ON CONFLICT(guild_id,user_id) DO UPDATE SET xp=excluded.xp', (guild_id, user_id, new))
    for table, column, period in (('xp_month', 'month', month), ('xp_week', 'week', week)):
        if delta > 0:
            conn.execute(f'INSERT INTO {table} (guild_id,user_id,{column},xp) VALUES (?,?,?,?) '  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                         f'ON CONFLICT(guild_id,user_id,{column}) DO UPDATE SET xp={table}.xp+excluded.xp',
                         (guild_id, user_id, period, delta))
        else:
            # الطرح متماثل: MAX(...,0) يمنع رصيد فترة سالب حتى لو حُمحت صفوف الفترة القديمة
            conn.execute(f'UPDATE {table} SET xp=MAX(xp+?,0) '  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                         f'WHERE guild_id=? AND user_id=? AND {column}=? AND xp>0',
                         (delta, guild_id, user_id, period))
    return old, new


def adjust(path, guild_id, user_id, delta, month, week):
    """Execute one standalone adjustment in a serialized SQLite transaction."""
    with closing(connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            result = adjust_locked(conn, guild_id, user_id, delta, month, week)
            conn.commit()
            return result
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


class StaleInteraction(ValueError):
    """Interaction predates or coincides with a committed wipe fence."""


def check_epoch_locked(conn, guild_id, interaction_id):
    if not conn.in_transaction or type(interaction_id) is not int or interaction_id < 0:
        raise ValueError('Invalid interaction or transaction')
    row = conn.execute('SELECT cutoff_snowflake FROM xp_wipe_epochs WHERE guild_id=?', (guild_id,)).fetchone()
    if row and interaction_id <= row[0]:
        raise StaleInteraction('Interaction predates wipe')


def read_balance(conn, guild_id, user_id):
    """Read the legacy balance without opening a connection or modifying state."""
    row = conn.execute("SELECT xp FROM xp WHERE guild_id=? AND user_id=?", (guild_id, user_id)).fetchone()
    return row[0] if row else 0


def guild_balances(conn, guild_id):
    """Read level-sync candidates without changing balances."""
    return conn.execute('SELECT user_id,xp FROM xp WHERE guild_id=?', (guild_id,)).fetchall()
