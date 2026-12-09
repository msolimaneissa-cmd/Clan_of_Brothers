"""Atomic XP-backed feature operations; callers perform Discord effects later."""
import json
from contextlib import closing

from db import xp
from db.xp import DISCORD_EPOCH_MS


def quest(path, guild_id, user_id, day, month, week, interaction_id):
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            xp.check_epoch_locked(conn, guild_id, interaction_id)
            row = conn.execute('SELECT q1_done,q2_done,q3_done,bonus_claimed FROM daily_quests '
                               'WHERE guild_id=? AND user_id=? AND day_key=?',
                               (guild_id, user_id, day)).fetchone()
            if not row or not all(row[:3]):
                conn.rollback()
                return 'incomplete', 0, 0
            if row[3]:
                conn.rollback()
                return 'claimed', 0, 0
            old, new = xp.adjust_locked(conn, guild_id, user_id, 150, month, week)
            conn.execute('UPDATE daily_quests SET bonus_claimed=1 WHERE guild_id=? AND user_id=? AND day_key=?',
                         (guild_id, user_id, day))
            conn.commit()
            return 'ok', old, new
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def purchase(path, guild_id, user_id, kind, value, price, month, week, interaction_id):
    if kind not in ('title', 'shield', 'frame') or type(price) is not int or price < 0:
        raise ValueError('Invalid purchase')
    if not isinstance(value, str):
        raise TypeError('Invalid cosmetic')
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            xp.check_epoch_locked(conn, guild_id, interaction_id)
            receipt = conn.execute('SELECT user_id,kind,value,price,result FROM cosmetic_purchase_receipts '
                                   'WHERE guild_id=? AND interaction_id=?', (guild_id, interaction_id)).fetchone()
            if receipt is not None:
                if receipt[:4] != (user_id, kind, value, price):
                    raise ValueError('Purchase receipt conflict')
                conn.commit()
                return receipt[4]
            conn.execute('INSERT OR IGNORE INTO user_cosmetics (guild_id,user_id) VALUES (?,?)',
                         (guild_id, user_id))
            row = conn.execute('SELECT streak_shield,owned_frames FROM user_cosmetics '
                               'WHERE guild_id=? AND user_id=?', (guild_id, user_id)).fetchone()
            owned = json.loads(row[1])
            if not isinstance(owned, list) or any(not isinstance(k, str) for k in owned):
                raise ValueError('Invalid owned frames')
            debit = 0 if kind == 'frame' and value in owned else price
            if debit:
                xp.adjust_locked(conn, guild_id, user_id, -debit, month, week)
            if kind == 'title':
                conn.execute('UPDATE user_cosmetics SET custom_title=? WHERE guild_id=? AND user_id=?',
                             (value, guild_id, user_id))
            elif kind == 'shield':
                conn.execute('UPDATE user_cosmetics SET streak_shield=streak_shield+1 WHERE guild_id=? AND user_id=?',
                             (guild_id, user_id))
            else:
                if value not in owned:
                    owned.append(value)
                conn.execute('UPDATE user_cosmetics SET frame_style=?,owned_frames=? WHERE guild_id=? AND user_id=?',
                             (value, json.dumps(owned), guild_id, user_id))
            result = row[0] + 1 if kind == 'shield' else None
            conn.execute('INSERT INTO cosmetic_purchase_receipts VALUES (?,?,?,?,?,?,?)',
                         (guild_id, interaction_id, user_id, kind, value, price, result))
            conn.commit()
            return result
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def welcome(path, guild_id, message_id, user_id, day, timestamp, cap, amount, month, week, interaction_id):
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            xp.check_epoch_locked(conn, guild_id, interaction_id)
            exists = conn.execute('SELECT 1 FROM welcome_greets WHERE guild_id=? AND msg_id=? AND greeter_id=?',
                                  (guild_id, message_id, user_id)).fetchone()
            if exists:
                conn.rollback()
                return 'duplicate', 0, 0, 0, 0
            count = conn.execute('SELECT COUNT(*) FROM welcome_greets WHERE guild_id=? AND greeter_id=? AND day_key=?',
                                 (guild_id, user_id, day)).fetchone()[0]
            conn.execute('INSERT INTO welcome_greets (guild_id,msg_id,greeter_id,day_key,created_at) VALUES (?,?,?,?,?)',
                         (guild_id, message_id, user_id, day, timestamp))
            old, new = (xp.adjust_locked(conn, guild_id, user_id, amount, month, week)
                        if count < cap else (0, 0))
            total = conn.execute('SELECT COUNT(*) FROM welcome_greets WHERE guild_id=? AND msg_id=?',
                                 (guild_id, message_id)).fetchone()[0]
            conn.commit()
            return ('awarded' if count < cap else 'capped'), count, total, old, new
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def intro(path, guild_id, user_id, timestamp, amount, month, week, event_id):
    """Record and award a first introduction exactly once in one transaction."""
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            xp.check_epoch_locked(conn, guild_id, event_id)
            inserted = conn.execute(
                'INSERT OR IGNORE INTO intro_done (guild_id,user_id,created_at) VALUES (?,?,?)',
                (guild_id, user_id, timestamp)).rowcount
            if not inserted:
                conn.rollback()
                return False, 0, 0
            old, new = xp.adjust_locked(conn, guild_id, user_id, amount, month, week)
            conn.commit()
            return True, old, new
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def _replace_invite_cache(conn, guild_id, cached_snapshot, fresh_snapshot):
    current = conn.execute('SELECT code,uses,inviter_id FROM invite_cache WHERE guild_id=?',
                           (guild_id,)).fetchall()
    if sorted(current) != sorted(cached_snapshot):
        raise RuntimeError('Invite cache changed; attribution is ambiguous')
    conn.execute('DELETE FROM invite_cache WHERE guild_id=?', (guild_id,))
    conn.executemany('INSERT INTO invite_cache (guild_id,code,uses,inviter_id) VALUES (?,?,?,?)',
                     [(guild_id, *entry) for entry in fresh_snapshot])


def refresh_invite_cache(path, guild_id, cached_snapshot, fresh_snapshot):
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            _replace_invite_cache(conn, guild_id, cached_snapshot, fresh_snapshot)
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def _event_snowflake(timestamp):
    """حوّل زمن الحدث (ثوانٍ) إلى نطاق ندفة ديسكورد لمقارنة جدار المحو الزمني.

    جدار xp_wipe_epochs يخزّن أكبر ندفة وقت المحو؛ الأحداث التي وقعت عند المحو أو
    قبله تحمل ندفة <= الحاجز. نفس التحويل المستخدم في db/wipe.clear لحساب الحاجز.
    """
    if (not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool)
            or timestamp <= 0):
        raise ValueError('Invalid event timestamp')
    # قصّ عند صفر: الأزمنة التركيبية (قبل عصر ديسكورد في الاختبارات) تُعامل كأقدم ندفة
    # ممكنة بدل ندفة سالبة غير صالحة — أزمنة الإنتاج الحقيقية دائمًا موجبة.
    return max(0, int(timestamp * 1000) - DISCORD_EPOCH_MS) << 22


def invite(path, guild_id, member_id, owner_id, code, timestamp, is_fake, base_xp, milestones, month, week,
           cached_snapshot, fresh_snapshot):
    """Commit invite membership, counters and eligible XP/milestones together.

    base_xp=None means the inviter is not a current guild member; this retains
    the existing behavior of recording the join without awarding XP.

    إصلاح H24: الانضمام يخضع الآن لنفس جدار xp_wipe_epochs مثل باقي دوال المنح؛
    حدث الانضمام عند حاجز المحو أو قبله يُرفع StaleInteraction وتُتراجع المعاملة
    كلها بدل أن يعيد إحياء عدّادات/مكافآت سبق محوها.
    """
    event_snowflake = _event_snowflake(timestamp)
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            xp.check_epoch_locked(conn, guild_id, event_snowflake)
            _replace_invite_cache(conn, guild_id, cached_snapshot, fresh_snapshot)
            prev = conn.execute('SELECT inviter_id,is_left,is_fake FROM invite_members '
                                'WHERE guild_id=? AND member_id=?', (guild_id, member_id)).fetchone()
            if prev:
                if prev[1]:
                    conn.execute('UPDATE invite_members SET is_left=0,joined_at=? WHERE guild_id=? AND member_id=?',
                                 (timestamp, guild_id, member_id))
                    if not prev[2]:
                        conn.execute('UPDATE personal_invites SET real_joins=real_joins+1, '
                                     'left_joins=MAX(left_joins-1,0),updated_at=? WHERE guild_id=? AND user_id=?',
                                     (timestamp, guild_id, prev[0]))
                conn.commit()
                return [], None
            conn.execute('INSERT INTO invite_members (guild_id,member_id,inviter_id,code,joined_at,is_left,is_fake) '
                         'VALUES (?,?,?,?,?,0,?)', (guild_id, member_id, owner_id, code, timestamp, int(is_fake)))
            conn.execute('INSERT INTO invite_stats (guild_id,user_id,uses) VALUES (?,?,1) '
                         'ON CONFLICT(guild_id,user_id) DO UPDATE SET uses=uses+1', (guild_id, owner_id))
            conn.execute('UPDATE personal_invites SET total_joins=total_joins+1, '
                         'fake_joins=fake_joins+?, real_joins=real_joins+?,updated_at=? '
                         'WHERE guild_id=? AND user_id=?',
                         (int(is_fake), int(not is_fake), timestamp, guild_id, owner_id))
            rewards, levels = [], None
            if not is_fake and base_xp is not None:
                amounts = [base_xp]
                row = conn.execute('SELECT real_joins,milestone_awarded FROM personal_invites '
                                   'WHERE guild_id=? AND user_id=?', (guild_id, owner_id)).fetchone()
                if row:
                    last = row[1]
                    for target, bonus, label in sorted(milestones, key=lambda m: m[0]):
                        # إصلاح L35: الترتيب التصاعدي مفروض قبل المعالجة — إعداد غير مرتب
                        # كان يجعل مكافأة أقل تُضيّع إذا مرّت بعد عتبة أعلى في القائمة.
                        if row[0] >= target and last < target:
                            amounts.append(bonus)
                            rewards.append((target, bonus, label))
                            last = target
                    if last != row[1]:
                        conn.execute('UPDATE personal_invites SET milestone_awarded=? WHERE guild_id=? AND user_id=?',
                                     (last, guild_id, owner_id))
                levels = xp.adjust_locked(conn, guild_id, owner_id, sum(amounts), month, week)
            conn.commit()
            return rewards, levels
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def wildcard(path, guild_id, user_ids, interaction_id, month, week):
    """Award a completed wildcard in one epoch-guarded transaction."""
    if not user_ids or len(set(user_ids)) != len(user_ids):
        raise ValueError('Invalid wildcard participants')
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            xp.check_epoch_locked(conn, guild_id, interaction_id)
            result = [(uid, *xp.adjust_locked(conn, guild_id, uid, 25, month, week)) for uid in user_ids]
            conn.commit()
            return result
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
