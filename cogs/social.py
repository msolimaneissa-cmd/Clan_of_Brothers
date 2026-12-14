"""Social interactions, with per-Cog dependencies and caches.

No connection is opened at import; database and host services are supplied by
bootstrap. Discord side effects and SQLite transactions retain their legacy order.
"""
import asyncio
import json
import os
import logging
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config as C
import runtime_cache
from db import gifts, receipts, xp, xp_actions

log = logging.getLogger(__name__)


def _check_cooldown(store: dict, user_id: int, ttl: int) -> int:
    """[إصلاح M-3] كولداون لكل مستخدم مع تنظيف ذاتي للمخزن — يرجع الثواني المتبقية (0 = مسموح)."""
    now = time.time()
    if len(store) > 4096:
        cutoff = now - max(ttl, 60) * 2
        for k in [k for k, ts in store.items() if ts < cutoff]:
            store.pop(k, None)
    last = store.get(user_id, 0.0)
    if now - last < ttl:
        return max(1, int(ttl - (now - last)))
    store[user_id] = now
    return 0


def _central_game_room_entry(guild):
    """Return the central game-room channel only when its cached identity is unique."""
    channels = [channel for channel in getattr(guild, "text_channels", ())
                if getattr(channel, "name", None) == C.CH_GAME_PLAY]
    # الخطة المعتمدة: مدخل إنشاء الروومات في قسم Community (CATEGORY_CHANNEL_PLAN)
    categories = [category for category in getattr(guild, "categories", ())
                  if getattr(category, "name", None) == C.CAT_COMMUNITY]
    if (len(channels) != 1 or len(categories) != 1
            or getattr(channels[0], "category_id", None) != getattr(categories[0], "id", None)):
        return None
    return channels[0]


def _build_components(social, _SafeView, _SafeModal):
    """Bind UI callbacks and helpers to exactly one Social instance."""
    def prune_feature_caches(now: float | None = None) -> int:
        """ينظّف القواميس المؤقتة في features.py للحفاظ على الذاكرة تحت حد 256MB RAM."""
        now = time.time() if now is None else now
        removed = 0
        for k in [k for k, ts in social._CLIP_CD.items() if now - ts > 1800]:
            social._CLIP_CD.pop(k, None)
            removed += 1
        for d, limit in ((social._SPY_ROUNDS, 40), (social._WILDCARD_VOTES, 60)):
            if len(d) > limit:
                for k in list(d.keys())[:len(d) - limit]:
                    d.pop(k, None)
                    removed += 1
        for cid, task in list(social._STICKY_TASKS.items()):
            if task.done():
                social._STICKY_TASKS.pop(cid, None)
                removed += 1
        return removed

    social.prune_feature_caches = prune_feature_caches


    def init_feature_tables(db):
        """إنشاء الجداول الإضافية الخفيفة داخل نفس قاعدة SQLite WAL."""
        db.execute("""CREATE TABLE IF NOT EXISTS voice_pairs (
            guild_id INTEGER NOT NULL,
            user_a INTEGER NOT NULL,
            user_b INTEGER NOT NULL,
            minutes INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_a, user_b))""")
        db.execute("""CREATE TABLE IF NOT EXISTS salutes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            from_id INTEGER NOT NULL,
            to_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at REAL NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS user_cosmetics (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            streak_shield INTEGER NOT NULL DEFAULT 0,
            frame_style TEXT NOT NULL DEFAULT 'gold',
            owned_frames TEXT NOT NULL DEFAULT '["gold"]',
            custom_title TEXT NOT NULL DEFAULT '',
            gg_points INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS after_action_reports (
            guild_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            participant_ids TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (guild_id, message_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS after_action_gg_votes (
            guild_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (guild_id, message_id, user_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS daily_quests (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            day_key TEXT NOT NULL,
            q1_done INTEGER NOT NULL DEFAULT 0,
            q2_done INTEGER NOT NULL DEFAULT 0,
            q3_done INTEGER NOT NULL DEFAULT 0,
            bonus_claimed INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id, day_key))""")
        db.execute("""CREATE TABLE IF NOT EXISTS scheduled_sessions (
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
            maybe_json TEXT NOT NULL DEFAULT '[]')""")
        db.execute("""CREATE TABLE IF NOT EXISTS clip_marks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            streamer_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            offset_sec INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS sticky_state (
            channel_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            message_id INTEGER NOT NULL DEFAULT 0)""")
        db.execute("""CREATE TABLE IF NOT EXISTS gift_daily (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            day_key TEXT NOT NULL,
            amount INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id, day_key))""")
        # I8: حالة تحدي السكواد تُخزَّن هنا حتى يبقى الزر قابلًا للإكمال بعد إعادة
        # التشغيل، والعمود rewarded يجعل منح الـ+25XP متطابقًا (مرة واحدة لكل رسالة).
        db.execute("""CREATE TABLE IF NOT EXISTS wildcard_challenges (
            guild_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            owner_id INTEGER NOT NULL,
            game TEXT NOT NULL DEFAULT '',
            participants TEXT NOT NULL DEFAULT '[]',
            rewarded INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL DEFAULT 0,
            expires_at REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, message_id))""")
        for ddl in (
            "CREATE INDEX IF NOT EXISTS idx_salutes_to ON salutes(guild_id, to_id)",
            "CREATE INDEX IF NOT EXISTS idx_salutes_from ON salutes(guild_id, from_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_vpairs_a ON voice_pairs(guild_id, user_a, minutes DESC)",
            "CREATE INDEX IF NOT EXISTS idx_vpairs_b ON voice_pairs(guild_id, user_b, minutes DESC)",
            "CREATE INDEX IF NOT EXISTS idx_sessions_due ON scheduled_sessions(opened, start_ts)",
            "CREATE INDEX IF NOT EXISTS idx_clips_streamer ON clip_marks(guild_id, streamer_id, created_at DESC)",
        ):
            db.execute(ddl)
        db.commit()

    social.init_feature_tables = init_feature_tables


    # ══════════════════════ أدوات مساعدة للبيانات ══════════════════════
    def _today_key() -> str:
        return C.now_cairo().strftime("%Y-%m-%d")

    social._today_key = _today_key


    def _ensure_cosmetics_row(guild_id: int, user_id: int) -> dict:
        row = social.db.execute(
            "SELECT streak_shield, frame_style, owned_frames, custom_title, gg_points "
            "FROM user_cosmetics WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)).fetchone()
        if row is None:
            social.db.execute(
                "INSERT OR IGNORE INTO user_cosmetics (guild_id, user_id) VALUES (?,?)",
                (guild_id, user_id))
            social.db.commit()
            return {"streak_shield": 0, "frame_style": "gold", "owned_frames": ["gold"],
                    "custom_title": "", "gg_points": 0}
        try:
            owned = json.loads(row[2] or '["gold"]')
        except Exception:  # noqa: BLE001 — legacy behavior
            owned = ["gold"]
        return {
            "streak_shield": int(row[0] or 0),
            "frame_style": row[1] or "gold",
            "owned_frames": owned if isinstance(owned, list) else ["gold"],
            "custom_title": row[3] or "",
            "gg_points": int(row[4] or 0),
        }

    social._ensure_cosmetics_row = _ensure_cosmetics_row


    def get_user_profile_extras(guild_id: int, user_id: int, member: discord.Member | None = None) -> dict:
        """يرجع بيانات الشرف واللقب والإطار وشرائط الخدمة ونقاط GG لعرضها على كارت /profile."""
        c = social._ensure_cosmetics_row(guild_id, user_id)
        honor = social.db.execute(
            "SELECT COUNT(*) FROM salutes WHERE guild_id=? AND to_id=?",
            (guild_id, user_id)).fetchone()[0]
        auto_title = ""
        for req, ttl in C.HONOR_TITLES:
            if honor >= req:
                auto_title = ttl
                break
        title = c["custom_title"] or auto_title
        service_bars = 0
        if member and getattr(member, "joined_at", None):
            try:
                days = max(0, (discord.utils.utcnow() - member.joined_at).days)
                service_bars = min(days // 90, 8)
            except Exception:  # noqa: BLE001 — legacy behavior
                service_bars = 0
        return {
            "honor": honor,
            "title": title,
            "frame_style": c["frame_style"],
            "streak_shield": c["streak_shield"],
            "gg_points": c["gg_points"],
            "service_bars": service_bars,
        }

    social.get_user_profile_extras = get_user_profile_extras


    # L6: دالة consume_streak_shield المكررة حُذفت من هنا — استهلاك حرس الستريك
    # يتم حصريًا داخل db/daily.py (db.daily.claim) في نفس معاملة XP الذرية.


    def record_voice_pairs(guild_id: int, member_ids: list[int]):
        """يسجل دقائق اللعب المشترك (لـ /salute و /squad) ويكمل مهمة الفويس اليومية."""
        if len(member_ids) < 2:
            return
        now = time.time()
        # M21: نعتمد ترتيب الحضور الفعلي في الفويس كما يصل من voice_states بلا أي
        # تحيّز لأصغر المعرّفات، والسقف 50 يغطي أي روم فويس واقعية ويحفظ حدود الذاكرة.
        ids = list(dict.fromkeys(member_ids))[:50]
        for i in range(len(ids)):
            social.mark_quest_done(guild_id, ids[i], 2)
            for j in range(i + 1, len(ids)):
                a, b = ids[i], ids[j]
                social.db.execute(
                    "INSERT INTO voice_pairs (guild_id, user_a, user_b, minutes, updated_at) "
                    "VALUES (?,?,?,1,?) ON CONFLICT(guild_id, user_a, user_b) DO UPDATE SET "
                    "minutes = minutes + 1, updated_at = excluded.updated_at",
                    (guild_id, a, b, now))
        social.db.commit()

    social.record_voice_pairs = record_voice_pairs


    def shared_voice_minutes(guild_id: int, uid1: int, uid2: int) -> int:
        a, b = (uid1, uid2) if uid1 < uid2 else (uid2, uid1)
        row = social.db.execute(
            "SELECT minutes FROM voice_pairs WHERE guild_id=? AND user_a=? AND user_b=?",
            (guild_id, a, b)).fetchone()
        return int(row[0]) if row else 0

    social.shared_voice_minutes = shared_voice_minutes


    _QUEST_SLOT_SQL: dict[int, str] = {
        1: ("INSERT INTO daily_quests (guild_id, user_id, day_key, q1_done) VALUES (?,?,?,1) "
            "ON CONFLICT(guild_id, user_id, day_key) DO UPDATE SET q1_done=1"),
        2: ("INSERT INTO daily_quests (guild_id, user_id, day_key, q2_done) VALUES (?,?,?,1) "
            "ON CONFLICT(guild_id, user_id, day_key) DO UPDATE SET q2_done=1"),
        3: ("INSERT INTO daily_quests (guild_id, user_id, day_key, q3_done) VALUES (?,?,?,1) "
            "ON CONFLICT(guild_id, user_id, day_key) DO UPDATE SET q3_done=1"),
    }

    social._QUEST_SLOT_SQL = _QUEST_SLOT_SQL


    def mark_quest_done(guild_id: int, user_id: int, slot: int):
        """slot 1 = مشاركة/شات/ترحيب • slot 2 = فويس مع الإخوة • slot 3 = تزكية/ميعاد/تفاعل."""
        sql = social._QUEST_SLOT_SQL.get(slot)
        if sql is None:
            return
        social.db.execute(sql, (guild_id, user_id, social._today_key()))
        social.db.commit()

    social.mark_quest_done = mark_quest_done


    def get_top_wingman(guild_id: int, user_id: int) -> tuple[int, int] | None:
        """يرجع (partner_id, minutes) لأقرب رفيق لعب في الفويس أو None."""
        row = social.db.execute(
            "SELECT CASE WHEN user_a=? THEN user_b ELSE user_a END AS partner, minutes "
            "FROM voice_pairs WHERE guild_id=? AND (user_a=? OR user_b=?) "
            "ORDER BY minutes DESC LIMIT 1",
            (user_id, guild_id, user_id, user_id)).fetchone()
        if row and row[1] > 0:
            return int(row[0]), int(row[1])
        return None

    social.get_top_wingman = get_top_wingman


    def grant_mvp_reward(
        guild_id: int, user_id: int, period_kind: str, *, period_key: str | None = None
    ) -> str:
        """مكافأة تلقائية لنجم الأسبوع / الشهر: درع ستريك + نقاط GG (وإطار إضافي للشهري)."""
        # H16: كل المكافآت تمر عبر دفتر mvp_period_runs — المسار القديم بدون period_key
        # يشتق مفتاح فترة ثابتًا (نفس صيغ /mvp) فلا تُمنح المكافأة مرتين لنفس الفترة+الفائز.
        if period_kind not in ("weekly", "monthly"):
            raise ValueError("period_kind must be weekly or monthly")
        legacy_call = period_key is None
        if legacy_call:
            now = C.now_cairo()
            period_key = (now.strftime("%Y-%m") if period_kind == "monthly"
                          else now.strftime("%G-W%V"))
        social.db.execute("BEGIN IMMEDIATE")
        try:
            run = social.db.execute(
                "SELECT winner_id, status, reward_applied, legacy_reward_unknown "
                "FROM mvp_period_runs "
                "WHERE guild_id=? AND period_kind=? AND period_key=?",
                (guild_id, period_kind, period_key),
            ).fetchone()
            if run is None and legacy_call:
                # المسار اليدوي: النشر تم للتو عبر /mvp بدون تسجيل فترة في الدفتر؛
                # نفتح صفًا بحالة 'sent' بأول كتابة فقط (نفس دلالات db.mvp_runs.create
                # لكن على نفس الاتصال تفاديًا لقفل مزدوج) ثم نُكمل بقواعد الدفتر نفسها.
                social.db.execute(
                    "INSERT OR IGNORE INTO mvp_period_runs "
                    "(guild_id, period_kind, period_key, winner_id, points, "
                    "announcement_channel_id, status, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,0,'sent',?,?)",
                    (guild_id, period_kind, period_key, user_id, 0, time.time(), time.time()),
                )
                run = social.db.execute(
                    "SELECT winner_id, status, reward_applied, legacy_reward_unknown "
                    "FROM mvp_period_runs "
                    "WHERE guild_id=? AND period_kind=? AND period_key=?",
                    (guild_id, period_kind, period_key),
                ).fetchone()
            if run is None or int(run[0]) != int(user_id):
                raise RuntimeError("MVP period state is missing or belongs to another winner")
            if run[1] not in ("sent", "done"):
                raise RuntimeError("MVP announcement must be sent before granting its reward")
            if run[3]:
                raise RuntimeError("legacy reward is ambiguous and cannot be reissued automatically")
            if run[2]:
                social.db.commit()
                return "تم منح المكافأة لهذه الفترة مسبقًا"

            social.db.execute(
                "INSERT OR IGNORE INTO user_cosmetics (guild_id, user_id) VALUES (?,?)",
                (guild_id, user_id),
            )
            extra_frame = ""
            if period_kind == "monthly":
                row = social.db.execute(
                    "SELECT owned_frames FROM user_cosmetics WHERE guild_id=? AND user_id=?",
                    (guild_id, user_id),
                ).fetchone()
                try:
                    owned = json.loads(row[0] or '["gold"]') if row else ["gold"]
                except Exception:  # noqa: BLE001 — legacy behavior
                    owned = ["gold"]
                if not isinstance(owned, list):
                    owned = ["gold"]
                for cand in ("fire", "crimson", "rgb"):
                    if cand in C.PROFILE_FRAMES and cand not in owned:
                        owned.append(cand)
                        extra_frame = f" + فتح إطار **{C.PROFILE_FRAMES[cand][0]}**"
                        break
                social.db.execute(
                    "UPDATE user_cosmetics SET streak_shield=streak_shield+2, "
                    "gg_points=gg_points+100, owned_frames=? WHERE guild_id=? AND user_id=?",
                    (json.dumps(owned), guild_id, user_id),
                )
                reward_text = f"🛡️ **+2 درع ستريك** + ❤️ **+100 GG**{extra_frame}"
            else:
                social.db.execute(
                    "UPDATE user_cosmetics SET streak_shield=streak_shield+1, "
                    "gg_points=gg_points+35 WHERE guild_id=? AND user_id=?",
                    (guild_id, user_id),
                )
                reward_text = "🛡️ **+1 درع ستريك** + ❤️ **+35 GG**"

            updated = social.db.execute(
                "UPDATE mvp_period_runs SET reward_applied=1, updated_at=? "
                "WHERE guild_id=? AND period_kind=? AND period_key=? AND reward_applied=0",
                (time.time(), guild_id, period_kind, period_key),
            )
            if updated.rowcount != 1:
                raise RuntimeError("MVP reward state changed during its transaction")
            social.db.commit()
            return reward_text
        except Exception:
            social.db.rollback()
            if legacy_call:
                # استدعاء /mvp اليدوي يبتلع الاستثناءات في bot.py؛ نُسجل السبب هنا
                # كي لا يضيع رفض الدفتر في الصمت.
                log.exception("MVP reward (legacy call without period_key) refused or failed "
                              "guild=%s kind=%s key=%s", guild_id, period_kind, period_key)
            raise

    social.grant_mvp_reward = grant_mvp_reward


    def _parse_time_cairo(text: str) -> datetime | None:
        """يفهم صيغ الوقت الشائعة: 9pm • 21:30 • 9:30pm • 2026-12-05 21:00 بتوقيت مصر."""
        s = (text or "").strip().lower()
        now = C.now_cairo()
        for fmt in ("%Y-%m-%d %H:%M", "%d/%m %H:%M"):
            try:
                dt = datetime.strptime(s, fmt)
                if fmt == "%d/%m %H:%M":
                    dt = dt.replace(year=now.year)
                return dt.replace(tzinfo=C.BOT_TZ)
            except ValueError:
                pass
        m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm|ص|م)?$", s)
        if not m:
            return None
        hh = int(m.group(1))
        mm = int(m.group(2) or 0)
        ap = m.group(3)
        if ap in ("pm", "م") and hh < 12:
            hh += 12
        elif ap in ("am", "ص") and hh == 12:
            hh = 0
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        return dt

    social._parse_time_cairo = _parse_time_cairo


    # ══════════════════════ 1) نظام الـ Sticky Smart Guide لكل روم ══════════════════════
    _STICKY_DEFS = {
        "chat": (
            "💬 الساحة العامة",
            "cyan",
            ["تحدّث باحترام، واستخدم الأزرار لمعرفة مستواك ومهامك.",
             "الشرح يظهر لك وحدك ولا يزدحم به الشات."],
            "# 💬 دليل الساحة العامة\n"  # noqa: ISC004 — legacy behavior
            "- **📊 ملفي:** اعرض مستواك وخبرتك وشاراتك.\n"
            "- **🎁 المكافأة اليومية:** استلم مكافأتك وتابع سلسلة الحضور.\n"
            "- **📋 المهام:** أكمل المهام اليومية واحصل على مكافأة الإنجاز.\n"
            "- **🫡 تزكية زميل:** استخدم `/salute @عضو` بعد اللعب معه 15 دقيقة على الأقل.\n"
            "-# يُمنع السبام والروابط غير الموثوقة.",
        ),
        "intro": (
            "👋 عرّف نفسك",
            "green",
            ["اضغط زر التعريف لفتح النموذج.",
             "أول تعريف يمنحك +50 XP وبطاقة باسمك."],
            "# 👋 طريقة التعريف\n"  # noqa: ISC004 — legacy behavior
            "1. اضغط **عرّف نفسك الآن**.\n"
            "2. اكتب اسمك وبلدك وألعابك المفضلة ونبذة قصيرة.\n"
            "3. ينشر البوت بطاقة تعريفك ويمنحك **+50 XP** لأول تعريف.\n"
            "التعريف يتم من الزر فقط — الروم للعرض والقراءة.",
        ),
        "suggestions": (
            "💡 الاقتراحات",
            "gold",
            ["اضغط زر «قدّم اقتراحًا» لفتح النموذج.",
             "يتحوّل الاقتراح إلى بطاقة تصويت للأعضاء."],
            "# 💡 طريقة تقديم اقتراح\n"  # noqa: ISC004 — legacy behavior
            "- اضغط **قدّم اقتراحًا** لفتح النموذج.\n"
            "- يصوّت الأعضاء على الاقتراح، وتراجعه الإدارة.\n"
            "- اذكر المشكلة والحل المقترح باختصار.",
        ),
        "media": (
            "🖼️ الصور والفيديو",
            "purple",
            ["معرض عرض — الرفع للإدارة والبوت.",
             "شارك لقطاتك مع لاعبيك داخل الغرف المؤقتة."],
            "# 🖼️ قناة الوسائط\n"  # noqa: ISC004 — legacy behavior
            "- معرض عرض: البوت والإدارة ينشرون الميديا المميزة هنا للجميع.\n"
            "- لمشاركة لقطاتك مع لاعبيك: استخدم شات الغرفة المؤقتة داخل الفويس.\n"
            "- ممنوع في كل الأحوال: الروابط المجهولة ودعوات السيرفرات.",
        ),
        "clan": (
            "⚔️ شات الكلان",
            "gold",
            ["هذه القناة لأعضاء الكلان والإدارة.",
             "نظّم موعد اللعب أو زكِّ زميلك من الأزرار."],
            "# ⚔️ أدوات الكلان\n"  # noqa: ISC004 — legacy behavior
            "- **🫡 تزكية زميل (`/salute @عضو`):** زكِّ عضوًا لعبت معه 15 دقيقة على الأقل.\n"
            "- **🧬 زملاء اللعب (`/squad`):** اعرض أكثر الأعضاء لعبًا معك.\n"
            "- **🕘 موعد لعب (`/when`):** حدّد اللعبة والوقت ودَع المهتمين يسجّلون حضورهم.\n"
            "هذه القناة خاصة بأعضاء الكلان والإدارة.",
        ),
        "gaming": (
            "🎮 ساحة الألعاب",
            "blue",
            ["أنشئ رومًا من لوحة الألعاب أو نظّم موعدًا.",
             "تجد أدوات إدارة الروم داخل قناة اللعب الصوتية."],
            "# 🎮 طريقة اللعب\n"  # noqa: ISC004 — legacy behavior
            "1. أنشئ رومًا صوتيًا من لوحة الألعاب أو ادخل قناة **ادخل للعب**.\n"
            "2. استخدم `/gameroom` أو أزرار الروم لتغيير الإعدادات.\n"
            "3. نظّم موعدًا مسبقًا من زر **موعد لعب** أو الأمر `/when`.\n"
            "قد تُغلق الرومات الخالية حسب إعدادات السيرفر.",
        ),
        "streams": (
            # إصلاح L5: تعريف لصق streams مقصود غير مرتبط بقناة — لا تُرجع
            # _sticky_kind_for_channel قيمة "streams" أبدًا؛ يُستهلك فقط عبر زر
            # sg_help_streams في أشرطة أخرى. إعادة ربطه بقناة قرار موثّق مستقبلي.
            "📺 البث المباشر",
            "red",
            ["تابع صناع محتوى الكلان واختر من تريد متابعته.",
             "للانضمام كصانع محتوى، قدّم طلبًا عبر قناة الدعم."],
            "# 📺 دليل البث وصنّاع المحتوى\n"  # noqa: ISC004 — legacy behavior
            "- لكل صانع قناة منفصلة لكل منصة مرتبطة؛ فيديوهات YouTube لها قناة مستقلة عن البث المباشر.\n"
            "- تظهر قنوات الصانع والمنصة تلقائيًا بعد ربط الحساب من `/creator`.\n"
            "- لإدارة الحسابات والقالب ومعاينة التنبيه، استخدم `/creator`؛ وللتقديم افتح تذكرة صانع محتوى.",
        ),
    }

    social._STICKY_DEFS = _STICKY_DEFS


    def _sticky_kind_for_channel(ch: discord.TextChannel) -> str | None:
        nm = ch.name
        if nm == C.CH_CHAT:
            return "chat"
        if nm == C.CH_INTRO:
            return "intro"
        if nm == C.CH_SUGGESTIONS:
            return "suggestions"
        if nm in (C.CH_MEDIA, C.GAM_CLIPS):
            return "media"
        # [إصلاح I20] حسم sticky_clan الميتة: قناة ⚔️・clan-chat ليست في الخطة المعتمدة
        # (CATEGORY_CHANNEL_PLAN — 26 قناة) فلا تُنشأ أبدًا، وكان الربط هنا يضيف شريطًا
        # لا يمكن أن يُنشر أصلًا (خانة ميتة في الكتالوج). تعريف النص "clan" يبقى في
        # _STICKY_DEFS لأن زر «دليل الكلان» في أشرطة أخرى يستهلكه.
        if nm == C.GAM_CHAT:
            return "gaming"
        return None

    social._sticky_kind_for_channel = _sticky_kind_for_channel


    def _build_sticky_embed(kind: str) -> discord.Embed:
        title, color_name, quick_lines, _ = social._STICKY_DEFS[kind]
        colors = {
            "cyan": 0x00D4FF, "green": 0x2ECC71, "gold": 0xF1C40F,
            "purple": 0x9B59B6, "blue": 0x5865F2, "red": 0xFF325F,
        }
        e = discord.Embed(
            title=title,
            description=(
                f"{C.ansi_box('دليل سريع', quick_lines, color_name)}\n\n"
                "-# ✦ اختر زرًا بالأسفل لفتح شرح خاص أو تنفيذ المهمة."
            ),
            color=colors.get(color_name, 0x00D4FF))
        return C.bidi_fix_embed(e)

    social._build_sticky_embed = _build_sticky_embed


    class IntroModal(_SafeModal, title="✨ عرّف نفسك للإخوة | Introduce Yourself"):
        name_in = discord.ui.Label(text="اسمك أو لقبك | Name / Nickname", component=discord.ui.TextInput(
                                       placeholder="مثال: سام / Sam", max_length=50))
        country_in = discord.ui.Label(text="بلدك | Country", component=discord.ui.TextInput(
                                          placeholder="مثال: مصر 🇪🇬", max_length=40))
        games_in = discord.ui.Label(text="ألعابك المفضلة | Favorite Games", component=discord.ui.TextInput(
                                        placeholder="مثال: Valorant, CS2, Minecraft, FC", max_length=120))
        bio_in = discord.ui.Label(text="نبذة سريعة عنك | Short Bio", component=discord.ui.TextInput(
                                      style=discord.TextStyle.paragraph,
                                      placeholder="قول كلمة حلوة للإخوة...", max_length=300))

        async def on_submit(self, interaction: discord.Interaction):
            guild = interaction.guild
            member = interaction.user
            ch = interaction.channel
            if guild is None or not isinstance(member, discord.Member) or not isinstance(ch, discord.TextChannel):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            # [إصلاح M-2] حقول التعريف نصوص عضو — تنقية قبل النشر في البطاقة العامة.
            intro_name = C.safe_external_text(self.name_in.component.value, limit=50)
            intro_country = C.safe_external_text(self.country_in.component.value, limit=40)
            intro_games = C.safe_external_text(self.games_in.component.value, limit=120)
            intro_bio = C.safe_external_text(self.bio_in.component.value, limit=300)
            await interaction.response.defer(ephemeral=True)
            e = discord.Embed(
                description=(
                    f"# 👋 أهلاً بـ {member.mention} في **Clan of Brothers**!\n"
                    f"{C.ansi_box('بطاقة عضو جديد • Member Intro', [f'الاسم: {intro_name}', f'البلد: {intro_country}'], 'green')}"
                    f"🎮 **الألعاب:** {intro_games}\n"
                    f"💬 **نبذة:** {intro_bio}\n"
                    "-# ✦ رحّبوا بأخوكم الجديد بـ ❤️"
                ),
                color=0x1ABC9C, timestamp=discord.utils.utcnow())
            e.set_thumbnail(url=member.display_avatar.url)
            msg = await ch.send(embed=e)
            try:
                await msg.add_reaction("❤️")
                await msg.add_reaction("🔥")
            except Exception:  # noqa: BLE001 — legacy behavior
                log.warning("Social operation failed; legacy fallback used")
            # مكافأة التعريف مرة واحدة
            got_bonus = ""
            now = C.now_cairo()
            try:
                claimed, old, new = await asyncio.to_thread(
                    xp_actions.intro, C.DB_FILE, guild.id, member.id, time.time(), C.INTRO_XP_BONUS,
                    now.strftime("%Y-%m"), now.strftime("%G-W%V"), interaction.id)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.exception("Intro reward outcome unknown")
                return await interaction.followup.send(
                    "⚠️ البطاقة نُشرت لكن تعذّر تأكيد المكافأة؛ راجع رصيدك | Outcome unknown.", ephemeral=True)
            if claimed:
                got_bonus = f" واخدت **+{C.INTRO_XP_BONUS} XP** مكافأة التعريف!"
                try:
                    if social.services["level_of"](new) > social.services["level_of"](old):
                        await social.services["grant_level_roles"](member, social.services["level_of"](new))
                except Exception:
                    log.exception("Intro role update failed after commit")
            social.mark_quest_done(guild.id, member.id, 1)
            social.schedule_sticky_refresh(ch, immediate=True)
            await interaction.followup.send(f"✅ نزّلت بطاقة تعريفك بنجاح{got_bonus}", ephemeral=True)

    social.IntroModal = IntroModal


    class SuggestModal(_SafeModal, title="💡 قدّم اقتراح جديد | New Suggestion"):
        title_in = discord.ui.Label(text="عنوان الفكرة | Idea Title", component=discord.ui.TextInput(
                                        placeholder="مثال: إضافة روم للعبة جديدة", max_length=90))
        body_in = discord.ui.Label(text="تفاصيل الاقتراح | Details", component=discord.ui.TextInput(
                                       style=discord.TextStyle.paragraph,
                                       placeholder="اشرح فكرتك ببساطة...", max_length=600))

        async def on_submit(self, interaction: discord.Interaction):
            guild = interaction.guild
            ch = interaction.channel
            if guild is None or not isinstance(ch, discord.TextChannel):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            # [إصلاح M-3] كولداون لكل مستخدم ضد سبام بطاقات الاقتراحات.
            wait = _check_cooldown(social._SUGGEST_CD, interaction.user.id, C.SUGGEST_COOLDOWN)
            if wait:
                return await interaction.response.send_message(
                    f"⏳ تقديم الاقتراحات متاح مرة كل **{C.SUGGEST_COOLDOWN // 60} دقائق** — حاول بعد **{wait} ثانية**.",
                    ephemeral=True)
            # [إصلاح M-2] عنوان ونص الاقتراح نصوص عضو — تنقية قبل النشر.
            sug_title = C.safe_external_text(self.title_in.component.value, limit=90, collapse=True)
            sug_body = C.safe_external_text(self.body_in.component.value, limit=600)
            await interaction.response.defer(ephemeral=True)
            e = discord.Embed(
                description=(
                    f"## 💡 {sug_title}\n"
                    f"> {sug_body}\n\n"
                    f"👤 **مقترح من:** {interaction.user.mention}\n"
                    "-# ✦ صوّت تحت — أعلى الاقتراحات بتتنفّذ من الإدارة"
                ),
                color=0xF1C40F, timestamp=discord.utils.utcnow())
            e.set_thumbnail(url=interaction.user.display_avatar.url)
            view_cls = social.services.get("SuggestionView")
            sent = await ch.send(embed=e, view=view_cls() if view_cls else None)
            try:
                social.db.execute(
                    "INSERT OR IGNORE INTO suggestions (guild_id, message_id, author_id) "
                    "VALUES (?,?,?)",
                    (guild.id, sent.id, interaction.user.id))
                social.db.commit()
            except Exception:
                try:
                    social.db.rollback()
                except Exception:  # noqa: BLE001 — legacy behavior
                    log.warning("Social operation failed; legacy fallback used")
                log.exception("Unable to save suggestion for guild %s", guild.id)
                try:
                    await sent.delete()
                except Exception:  # noqa: BLE001 — legacy behavior
                    try:
                        await sent.edit(content="⚠️ تعذر حفظ الاقتراح؛ التصويت غير متاح.",
                                        embed=None, view=None)
                    except Exception:
                        log.exception("Unable to remove untracked suggestion card %s", sent.id)
                return await interaction.followup.send(
                    "⚠️ مقدرناش نحفظ الاقتراح، فملغيناش النشر. حاول تاني بعد شوية.",
                    ephemeral=True)
            social.mark_quest_done(guild.id, interaction.user.id, 1)
            social.schedule_sticky_refresh(ch, immediate=True)
            await interaction.followup.send("✅ تم نشر اقتراحك للتصويت!", ephemeral=True)

    social.SuggestModal = SuggestModal


    class QuickWhenModal(_SafeModal, title="🕘 اعمل ميعاد سهرة | Schedule Gaming Session"):
        game_in = discord.ui.Label(text="اسم اللعبة | Game Name", component=discord.ui.TextInput(
                                       placeholder="مثال: Valorant أو PUBG أو Minecraft", max_length=50))
        time_in = discord.ui.Label(text="الساعة بتوقيت مصر | Time (Cairo)", component=discord.ui.TextInput(
                                       placeholder="مثال: 10pm أو 22:30", max_length=30))

        async def on_submit(self, interaction: discord.Interaction):
            # [إصلاح M-2] اسم اللعبة/الوقت نصوص عضوية — تنقية قبل إنشاء بطاقة الميعاد.
            game_txt = C.safe_external_text(self.game_in.component.value, limit=50, collapse=True)
            time_txt = C.safe_external_text(self.time_in.component.value, limit=30, collapse=True)
            await social._create_scheduled_session(interaction, game_txt, time_txt)

    social.QuickWhenModal = QuickWhenModal


    class StickyGuideView(_SafeView):
        """أزرار تفاعلية ثابتة أسفل كل روم — كل زر مخصّص لمهمة الروم فقط (الأوامر في روم الأوامر فقط!)."""
        def __init__(self, kind: str = "chat"):
            super().__init__(timeout=None)
            self.kind = kind
            if kind == "all":
                # One global recovery view covers legacy sticky messages without duplicate IDs.
                for label, style, custom_id in (
                    ("✨ عرّف نفسك الآن", discord.ButtonStyle.success, "sg_intro_open"),
                    ("❓ إزاي أعرّف نفسي؟", discord.ButtonStyle.secondary, "sg_help_intro"),
                    ("💡 قدّم اقتراح جديد", discord.ButtonStyle.success, "sg_sugg_open"),
                    ("❓ كيف تعمل الاقتراحات؟", discord.ButtonStyle.secondary, "sg_help_suggestions"),
                    ("📌 شروط الميديا والروابط", discord.ButtonStyle.primary, "sg_help_media"),
                    ("🧬 الدوو الذهبي", discord.ButtonStyle.primary, "sg_squad"),
                    ("🕘 اعمل ميعاد سهرة", discord.ButtonStyle.success, "sg_when_open"),
                    ("❓ دليل الكلان", discord.ButtonStyle.secondary, "sg_help_clan"),
                    ("❓ دليل الألعاب", discord.ButtonStyle.secondary, "sg_help_gaming"),
                    ("❓ كيف أتابع وأقدّم كستريمر؟", discord.ButtonStyle.primary, "sg_help_streams"),
                    ("📋 مهامي اليوم", discord.ButtonStyle.success, "sg_quests"),
                    ("🛡️ زينة وحرس الستريك", discord.ButtonStyle.secondary, "sg_cosmetics"),
                    ("❓ دليل الروم", discord.ButtonStyle.secondary, "sg_help_chat"),
                ):
                    self._add_btn(label, style, custom_id)
            elif kind == "intro":
                self._add_btn("✨ عرّف نفسك الآن", discord.ButtonStyle.success, "sg_intro_open")
                self._add_btn("❓ إزاي أعرّف نفسي؟", discord.ButtonStyle.secondary, "sg_help_intro")
            elif kind == "suggestions":
                self._add_btn("💡 قدّم اقتراح جديد", discord.ButtonStyle.success, "sg_sugg_open")
                self._add_btn("❓ كيف تعمل الاقتراحات؟", discord.ButtonStyle.secondary, "sg_help_suggestions")
            elif kind == "media":
                self._add_btn("📌 شروط الميديا والروابط", discord.ButtonStyle.primary, "sg_help_media")
            elif kind == "clan":
                self._add_btn("🧬 الدوو الذهبي", discord.ButtonStyle.primary, "sg_squad")
                self._add_btn("🕘 اعمل ميعاد سهرة", discord.ButtonStyle.success, "sg_when_open")
                self._add_btn("❓ دليل الكلان", discord.ButtonStyle.secondary, "sg_help_clan")
            elif kind == "gaming":
                self._add_btn("🕘 اعمل ميعاد سهرة", discord.ButtonStyle.success, "sg_when_open")
                self._add_btn("🧬 الدوو الذهبي", discord.ButtonStyle.primary, "sg_squad")
                self._add_btn("❓ دليل الألعاب", discord.ButtonStyle.secondary, "sg_help_gaming")
            elif kind == "streams":
                self._add_btn("❓ كيف أتابع وأقدّم كستريمر؟", discord.ButtonStyle.primary, "sg_help_streams")
            else:
                # chat (الساحة العامة)
                self._add_btn("📋 مهامي اليوم", discord.ButtonStyle.success, "sg_quests")
                self._add_btn("🧬 الدوو الذهبي", discord.ButtonStyle.primary, "sg_squad")
                self._add_btn("🛡️ زينة وحرس الستريك", discord.ButtonStyle.secondary, "sg_cosmetics")
                self._add_btn("❓ دليل الروم", discord.ButtonStyle.secondary, "sg_help_chat")

        def _add_btn(self, label: str, style: discord.ButtonStyle, cid: str):
            btn = discord.ui.Button(label=label, style=style, custom_id=cid)
            btn.callback = self._dispatch
            self.add_item(btn)

        async def _dispatch(self, interaction: discord.Interaction):
            cid = interaction.data.get("custom_id", "") if isinstance(interaction.data, dict) else ""
            if cid == "sg_intro_open":
                return await interaction.response.send_modal(social.IntroModal())
            if cid == "sg_sugg_open":
                return await interaction.response.send_modal(social.SuggestModal())
            if cid == "sg_when_open":
                return await interaction.response.send_modal(social.QuickWhenModal())
            if cid == "sg_quests":
                return await social._send_quests_response(interaction)
            if cid == "sg_squad":
                return await social._send_squad_response(interaction)
            if cid == "sg_cosmetics":
                return await social._send_cosmetics_response(interaction)
            # إصلاح L5: فروا sg_my_cmds/sg_my_level كانا ميتين — services ما يسجلش
            # المفاتيح دي إطلاقًا، والأزرار نفسها ما تُنشأش؛ المسار الشغّال هو sg_help_*.
            if cid.startswith("sg_help_"):
                k = cid.replace("sg_help_", "")
                if k in social._STICKY_DEFS:
                    e = discord.Embed(description=social._STICKY_DEFS[k][3], color=0x00D4FF)
                    e.set_footer(text="هذا الشرح ظاهر لك وحدك.")
                    return await interaction.response.send_message(
                        embed=C.bidi_fix_embed(e), ephemeral=True)
            await interaction.response.send_message("ℹ️ استخدم `/help` لعرض دليل البوت الكامل.", ephemeral=True)

    social.StickyGuideView = StickyGuideView


    def _is_bot_sticky_msg(msg: discord.Message) -> bool:
        """يتحقق هل الرسالة هي شريط Sticky قديم مرسل من البوت نفسه فقط (لا يلمس رسائل الأعضاء أبدًا)."""
        if social.bot is None or social.bot.user is None or msg.author.id != social.bot.user.id:
            return False
        for emb in msg.embeds:
            if emb.description and any(
                    marker in emb.description
                    for marker in ("دليل الروم السريع • Quick Room Bar", "دليل سريع")):
                return True
        return False

    social._is_bot_sticky_msg = _is_bot_sticky_msg


    _STICKY_REFRESH_LOCKS: dict[int, asyncio.Lock] = {}

    social._STICKY_REFRESH_LOCKS = _STICKY_REFRESH_LOCKS


    async def _post_or_refresh_sticky(ch: discord.TextChannel, kind: str, force_replace: bool = False) -> bool:
        """يحافظ على الشريط المسجّل ويعدّله في مكانه دون حذف أو إعادة نشر تلقائية."""
        lock = runtime_cache.get_or_create_lock(social._STICKY_REFRESH_LOCKS, ch.id, max_entries=512)
        async with lock:
            guild = ch.guild
            old_id = social._STICKY_MSG_IDS.get(ch.id)
            if not old_id:
                row = social.db.execute("SELECT message_id FROM sticky_state WHERE channel_id=? AND guild_id=?",
                                  (ch.id, guild.id)).fetchone()
                old_id = row[0] if row else 0
            if old_id:
                try:
                    current = await ch.fetch_message(old_id)
                except discord.NotFound:
                    current = None
                except Exception as ex:  # noqa: BLE001 — legacy behavior
                    log.warning("تعذّر جلب Sticky المسجّلة في %s؛ لم تُنشر نسخة: %s", ch.id, ex)
                    return False
                if current is not None:
                    if not social._is_bot_sticky_for_kind(current, kind):
                        log.warning("Sticky المسجّلة في %s غير مؤكّدة؛ تُركت دون تغيير", ch.id)
                        return False
                    runtime_cache.bounded_store(social._STICKY_MSG_IDS, ch.id, old_id, max_entries=1024)
                    runtime_cache.bounded_store(social._STICKY_COUNTERS, ch.id, 0, max_entries=1024)
                    if not force_replace:
                        return False
                    try:
                        await current.edit(embed=social._build_sticky_embed(kind), view=social._build_sticky_view(kind),
                                           allowed_mentions=discord.AllowedMentions.none())
                        return True
                    except Exception as ex:  # noqa: BLE001 — legacy behavior
                        log.warning("تعذّر تعديل Sticky في %s؛ بقيت القديمة: %s", ch.id, ex)
                        return False
            # M19: الرسالة المسجّلة مفقودة (حُذفت مثلًا) — نعيد نشر الدليل بنفس مسار
            # الإرسال أدناه ونحدّث sticky_state، بدل الاكتفاء بالتسجيل والعودة.
            if old_id:
                log.warning("Sticky المسجّلة في %s مفقودة؛ ستُعاد نشر نسخة جديدة وتُحدّث الحالة", ch.id)
            # نسخ غير مسجّلة قد تكون موجودة؛ الفحص المقيد (200 رسالة) يمنع النشر المكرر،
            # والفحص الفاشل يغلق المسار دون إرسال أعمى.
            try:
                async for candidate in ch.history(limit=200):
                    if social._is_bot_sticky_for_kind(candidate, kind):
                        log.warning("وُجد شريط غير مسجّل في %s؛ يحتاج مراجعة دون نشر أو حذف", ch.id)
                        return False
            except Exception as ex:  # noqa: BLE001 — legacy behavior
                log.warning("تعذّر فحص سجل Sticky في %s؛ لم تُنشر نسخة: %s", ch.id, ex)
                return False
            try:
                sent = await ch.send(embed=social._build_sticky_embed(kind), view=social._build_sticky_view(kind),
                                     allowed_mentions=discord.AllowedMentions.none())
                # F-09 ملاحظة: كتابة الحالة تُبقى متزامنة عمدًا — ترددها منخفض (كل 4 رسائل)
                # وبعض مسارات الاختبار تستخدم اتصالات عادية بلا check_same_thread=False.
                social.db.execute(
                    "INSERT INTO sticky_state (channel_id, guild_id, kind, message_id) VALUES (?,?,?,?) "
                    "ON CONFLICT(channel_id) DO UPDATE SET kind=excluded.kind, message_id=excluded.message_id",
                    (ch.id, guild.id, kind, sent.id))
                social.db.commit()
            except Exception as ex:  # noqa: BLE001 — legacy behavior
                log.warning("تعذر نشر/حفظ Sticky في %s: %s", ch.id, ex)
                return False
            runtime_cache.bounded_store(social._STICKY_MSG_IDS, ch.id, sent.id, max_entries=1024)
            runtime_cache.bounded_store(social._STICKY_COUNTERS, ch.id, 0, max_entries=1024)
            return True

    social._post_or_refresh_sticky = _post_or_refresh_sticky


    def _sticky_task_done(task: asyncio.Task) -> None:
        """[إصلاح F-16] استرجاع استثناء مهام الشريط كي لا تموت في صمت
        بـ Task exception was never retrieved (نفس حارس rooms)._"""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("Sticky refresh task failed: %s", exc)

    social._sticky_task_done = _sticky_task_done


    def _spawn_sticky_task(ch_id: int, coro):
        """[إصلاح F-16] تشغيل موحّد لمهام الشريط (مطابق لـ _spawn_background في rooms):
        مرجع حي في _STICKY_TASKS + استرجاع استثناء عبر _sticky_task_done
        كي لا تموت المهمة في صمت (Task exception was never retrieved)."""
        task = asyncio.create_task(coro)
        task.add_done_callback(social._sticky_task_done)
        social._STICKY_TASKS[ch_id] = task
        return task


    def schedule_sticky_refresh(ch: discord.TextChannel, immediate: bool = False):
        """جدولة فحص الشريط دون إعادة نشره أو حذف النسخ تلقائيًا."""
        kind = social._sticky_kind_for_channel(ch)
        if kind is None:
            return
        cnt = social._STICKY_COUNTERS.get(ch.id, 0) + 1
        runtime_cache.bounded_store(social._STICKY_COUNTERS, ch.id, cnt, max_entries=1024)
        if ch.id not in social._STICKY_TASKS and len(social._STICKY_TASKS) >= 512:
            social.prune_feature_caches()
            if len(social._STICKY_TASKS) >= 512:
                return
        if not immediate and cnt < 4:
            # لو أول رسالة بعد فترة، نجدول تحديث هادئ بعد 22 ثانية
            if ch.id not in social._STICKY_TASKS or social._STICKY_TASKS[ch.id].done():
                async def _delayed():
                    try:
                        await asyncio.sleep(22)
                        if social._STICKY_COUNTERS.get(ch.id, 0) > 0:
                            await social._post_or_refresh_sticky(ch, kind)
                            await social._maybe_purge_sticky_duplicates(ch, kind)
                    except asyncio.CancelledError:
                        pass
                    except RuntimeError:  # noqa: BLE001 — CacheCapacityError وأمثالها
                        log.exception("Sticky refresh (delayed) failed safely for channel %s", ch.id)
                _spawn_sticky_task(ch.id, _delayed())
            return
        # وصل 4 رسايل أو طلب فوري → نلغي المؤقت المؤجل ونحدّث بعد ثانية ونصف
        t = social._STICKY_TASKS.get(ch.id)
        if t and not t.done():
            t.cancel()

        async def _quick():
            try:
                await asyncio.sleep(1.5)
                await social._post_or_refresh_sticky(ch, kind)
                await social._maybe_purge_sticky_duplicates(ch, kind)
            except asyncio.CancelledError:
                pass
            except RuntimeError:  # noqa: BLE001 — CacheCapacityError وأمثالها
                log.exception("Sticky refresh (quick) failed safely for channel %s", ch.id)
        _spawn_sticky_task(ch.id, _quick())

    social.schedule_sticky_refresh = schedule_sticky_refresh


    async def _maybe_purge_sticky_duplicates(ch: discord.TextChannel, kind: str) -> None:
        """إصلاح L5: تنظيف أشرطة Sticky المكررة بعد التحديث — فقط عند تفعيل العلم البيئي."""
        if not social._LEGACY_STICKY_CLEANUP_ENABLED:
            return
        keep_id = social._STICKY_MSG_IDS.get(ch.id)
        if not keep_id:
            return
        try:
            await social._purge_duplicate_stickies(ch, kind, keep_id)
        except Exception:
            log.exception("Sticky duplicate cleanup failed")


    def _is_creator_stream_channel(ch: discord.TextChannel) -> bool:
        """لا تستهدف Sticky قنوات الصنّاع حتى لو صادف أن لها اسم قناة متقاعدة."""
        if "creator_id=" in str(getattr(ch, "topic", "") or ""):
            return True
        category = getattr(ch, "category", None)
        category_name = C.normalize_discord_name(getattr(category, "name", ""))
        if any(
            category_name.startswith(C.normalize_discord_name(prefix) + " —")
            for prefix in C.LEGACY_STREAM_CATEGORY_PREFIXES
        ):
            return True
        guild_id = getattr(getattr(ch, "guild", None), "id", None)
        if social.db is None or guild_id is None:
            return False
        try:
            return social.db.execute(
                "SELECT 1 FROM streamer_channels WHERE guild_id=? AND channel_id=? "
                "UNION ALL SELECT 1 FROM streamers WHERE guild_id=? "
                "AND (ch_live=? OR ch_yt=? OR ch_fans=?) LIMIT 1",
                (guild_id, ch.id, guild_id, ch.id, ch.id, ch.id),
            ).fetchone() is not None
        except Exception:  # noqa: BLE001 — legacy behavior
            # عند تعذّر التحقق، نفضّل عدم لمس رسالة أو قناة قد تكون لصانع محتوى.
            return True

    social._is_creator_stream_channel = _is_creator_stream_channel


    async def deploy_all_sticky_guides(guild: discord.Guild, force_replace: bool = False) -> int:
        """ينشر/يحدّث شريط الدليل الذكي الثابت في كل الرومات التفاعلية فقط عند النقص أو التحديث القسري (صفر إشعارات غير ضرورية)."""
        done = 0
        for ch in guild.text_channels:
            if social._is_creator_stream_channel(ch):
                continue
            kind = social._sticky_kind_for_channel(ch)
            if kind and await social._post_or_refresh_sticky(ch, kind, force_replace=force_replace):
                done += 1
                await asyncio.sleep(0.35)
        return done

    social.deploy_all_sticky_guides = deploy_all_sticky_guides


    def _build_sticky_view(kind: str) -> discord.ui.View:
        """يبني واجهة Sticky بنفس تنسيق RTL/LTR المستخدم عند إرسال اللوحات الأخرى."""
        view = social.StickyGuideView(kind)
        formatter = social.services.get("format_outgoing_view")
        if formatter:
            formatter(view)
        return view

    social._build_sticky_view = _build_sticky_view


    def _sticky_view_matches(msg: discord.Message, kind: str) -> bool:
        """يقارن مكوّنات شريط الدليل المسجّل بالواجهة المطلوبة دون اعتبار رسالة مختلفة مطابقة."""
        expected_view = social._build_sticky_view(kind)
        actual = [
            child for row in (getattr(msg, "components", ()) or ())
            for child in (getattr(row, "children", ()) or ())
        ]
        expected = list(expected_view.children)
        if len(actual) != len(expected):
            return False
        signature = social.services.get("panel_component_signature")
        if signature:
            return [signature(child) for child in actual] == [signature(child) for child in expected]
        for got, want in zip(actual, expected, strict=False):
            if (getattr(got, "custom_id", None) != getattr(want, "custom_id", None)
                    or (getattr(got, "label", None) or "") != (getattr(want, "label", None) or "")
                    or str(getattr(got, "style", "")) != str(getattr(want, "style", ""))
                    or bool(getattr(got, "disabled", False)) != bool(getattr(want, "disabled", False))):
                return False
        return True

    social._sticky_view_matches = _sticky_view_matches


    def _is_bot_sticky_for_kind(message: discord.Message, kind: str) -> bool:
        """يتعرف على نسخة Sticky قديمة بالهوية الثابتة لأزرارها، لا بنصها أو تسمياتها المتغيرة."""
        own_id = getattr(getattr(social.bot, "user", None), "id", None)
        author_id = getattr(getattr(message, "author", None), "id", None)
        if own_id is None or author_id != own_id:
            return False

        expected_view = social.StickyGuideView(kind)
        expected_ids = {
            str(custom_id)
            for child in expected_view.children
            if (custom_id := getattr(child, "custom_id", None))
        }
        actual_ids = {
            str(custom_id)
            for row in (getattr(message, "components", ()) or ())
            for child in (getattr(row, "children", ()) or ())
            if (custom_id := getattr(child, "custom_id", None))
        }
        if expected_ids & actual_ids:
            return True
        # توافق مع نسخ أقدم من Sticky لم تُسجّل custom_id لبعض المكونات.
        return social._is_bot_sticky_msg(message)

    social._is_bot_sticky_for_kind = _is_bot_sticky_for_kind


    # إصلاح L5: مسار تنظيف أشرطة Sticky المكررة كان معطلًا بعلم False بلا أي مستدعي؛
    # الآن علم بيئة مقروء (الافتراضي معطل) وموصول بدورة تحديث الشريط عند التفعيل.
    _LEGACY_STICKY_CLEANUP_ENABLED = os.environ.get(
        "LEGACY_STICKY_CLEANUP_ENABLED", "").strip() == "1"

    social._LEGACY_STICKY_CLEANUP_ENABLED = _LEGACY_STICKY_CLEANUP_ENABLED


    async def _purge_duplicate_stickies(
        channel: discord.TextChannel, kind: str, keep_id: int, *, limit: int = 100
    ) -> int:
        """يحذف أشرطة Sticky المكررة من البوت فقط، ويبقي الرسالة المعتمدة كما هي."""
        if not social._LEGACY_STICKY_CLEANUP_ENABLED:
            return 0
        removed = 0
        inspected_ids: set[int] = set()

        async def _inspect(message):
            nonlocal removed
            message_id = getattr(message, "id", None)
            if message_id is not None:
                if message_id in inspected_ids:
                    return
                inspected_ids.add(message_id)
            if message_id == keep_id or not social._is_bot_sticky_for_kind(message, kind):
                return
            try:
                await message.delete()
                removed += 1
            except (discord.Forbidden, discord.HTTPException):
                pass

        try:
            async for message in channel.history(limit=max(1, min(limit, 100))):
                await _inspect(message)
        except (discord.Forbidden, discord.HTTPException):
            pass
        except Exception:  # noqa: BLE001 — legacy behavior
            log.warning("Social operation failed; legacy fallback used")

        pins = getattr(channel, "pins", None)
        if pins is not None:
            try:
                for message in await pins():
                    await _inspect(message)
            except (discord.Forbidden, discord.HTTPException):
                pass
            except Exception:  # noqa: BLE001 — legacy behavior
                log.warning("Social operation failed; legacy fallback used")
        return removed

    social._purge_duplicate_stickies = _purge_duplicate_stickies


    async def _find_existing_sticky(channel: discord.TextChannel, kind: str, *, limit: int = 100):
        """يجد أحدث Sticky موجودة عند غياب المعرّف المحفوظ، دون إنشاء رسالة بديلة."""
        try:
            async for message in channel.history(limit=max(1, min(limit, 100))):
                if social._is_bot_sticky_for_kind(message, kind):
                    return message
        except (discord.Forbidden, discord.HTTPException):
            pass
        except Exception:  # noqa: BLE001 — legacy behavior
            log.warning("Social operation failed; legacy fallback used")

        pins = getattr(channel, "pins", None)
        if pins is not None:
            try:
                for message in await pins():
                    if social._is_bot_sticky_for_kind(message, kind):
                        return message
            except (discord.Forbidden, discord.HTTPException):
                pass
            except Exception:  # noqa: BLE001 — legacy behavior
                log.warning("Social operation failed; legacy fallback used")
        return None

    social._find_existing_sticky = _find_existing_sticky


    async def refresh_sticky_guides_diff(guild: discord.Guild) -> tuple[int, int, list[str]]:
        """يعدّل أشرطة البوت المسجّلة في مكانها، دون حذف النسخ الملتبسة."""
        changed = 0
        unchanged = 0
        errors: list[str] = []
        if social.db is None:
            return 0, 0, ["قاعدة بيانات الخصائص غير مهيّأة"]

        for channel in guild.text_channels:
            if social._is_creator_stream_channel(channel):
                continue
            kind = social._sticky_kind_for_channel(channel)
            if kind is None:
                continue
            lock = runtime_cache.get_or_create_lock(social._STICKY_REFRESH_LOCKS, channel.id, max_entries=512)
            async with lock:
                row = social.db.execute(
                    "SELECT message_id FROM sticky_state WHERE channel_id=? AND guild_id=?",
                    (channel.id, guild.id),
                ).fetchone()
                message_id = int(row[0]) if row and row[0] else social._STICKY_MSG_IDS.get(channel.id, 0)
                message = None
                if message_id:
                    try:
                        message = await channel.fetch_message(message_id)
                    except discord.NotFound:
                        message = None
                    except Exception as ex:  # noqa: BLE001 — legacy behavior
                        errors.append(f"{channel.name}: تعذّر جلب الشريط المحفوظ: {ex}")
                        continue

                bad_saved_message = message is not None and not social._is_bot_sticky_for_kind(message, kind)
                if bad_saved_message:
                    log.warning("sticky_state for %s points to a non-sticky/non-bot message; leaving it untouched", channel.id)
                    message = None

                if message is None:
                    # المعرف المفقود أو الملتبس يحتاج مراجعة؛ المطابقة بالنص/الأزرار وحدها غير كافية.
                    if message_id or bad_saved_message:
                        errors.append(f"{channel.name}: الشريط المسجّل غير متاح أو لا يطابق البوت؛ لم نغيّره")
                    continue

                try:
                    desired = social._build_sticky_embed(kind)
                    current_payload = message.embeds[0].to_dict() if len(message.embeds) == 1 else {}
                    desired_payload = desired.to_dict()
                    for payload in (current_payload, desired_payload):
                        payload.pop("type", None)
                        payload.pop("flags", None)
                    if current_payload == desired_payload and social._sticky_view_matches(message, kind):
                        unchanged += 1
                        runtime_cache.bounded_store(social._STICKY_MSG_IDS, channel.id, message.id, max_entries=1024)
                    else:
                        await message.edit(embed=desired, view=social._build_sticky_view(kind),
                                           allowed_mentions=discord.AllowedMentions.none())
                        runtime_cache.bounded_store(social._STICKY_MSG_IDS, channel.id, message.id, max_entries=1024)
                        changed += 1
                except Exception as ex:  # noqa: BLE001 — legacy behavior
                    errors.append(f"{channel.name}: {ex}")
                    continue

                # لا نفعّل تنظيف النسخ المكتشفة قبل اختبار وموافقة صريحة.
        return changed, unchanged, errors

    social.refresh_sticky_guides_diff = refresh_sticky_guides_diff


    async def send_quests_ephemeral(interaction: discord.Interaction):
        """واجهة عامة لعرض مهام اليوم للعضو (Ephemeral) من أزرار لوحات bot.py."""
        await social._send_quests_response(interaction)

    social.send_quests_ephemeral = send_quests_ephemeral


    # ══════════════════════ 2) التزكية الموثّقة (/salute) + دفتر الدوو (/squad) ══════════════════════
    class SaluteReasonModal(_SafeModal, title="🫡 تزكية شرف موثّقة | Verified Salute"):
        reason_in = discord.ui.Label(text="السبب — سينشر مع اسمي واسم المستلم علنًا", component=discord.ui.TextInput(
            placeholder="مثال: أحلى قائد سكواد ومش بيسيب صحابه!",
            max_length=160))

        def __init__(self, target: discord.Member):
            super().__init__()
            self.target = target

        async def on_submit(self, interaction: discord.Interaction):
            guild = interaction.guild
            if guild is None:
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            # [إصلاح M-2] سبب التزكية يُنشر علنًا — تنقية قبل الحفظ والنشر.
            reason = C.safe_external_text(self.reason_in.component.value, limit=160)
            now = time.time()
            # [إصلاح M-4] الحصص الأسبوعية/الشهرية + الإدراج في معاملة واحدة ذرية —
            # كانا منفصلين (فحص في /salute والإدراج هنا) فكان فتح عدة مودالات
            # وتنفيذها معًا يتجاوز الحد (سباق TOCTOU).
            def _record(db):
                db.execute("BEGIN IMMEDIATE")
                try:
                    week = db.execute(
                        "SELECT COUNT(*) FROM salutes WHERE guild_id=? AND from_id=? AND created_at >= ?",
                        (guild.id, interaction.user.id, now - 7 * 86400)).fetchone()[0]
                    if week >= C.SALUTE_WEEKLY_LIMIT:
                        db.rollback()
                        return "week_limit", 0
                    month_same = db.execute(
                        "SELECT 1 FROM salutes WHERE guild_id=? AND from_id=? AND to_id=? AND created_at >= ?",
                        (guild.id, interaction.user.id, self.target.id,
                         now - C.SALUTE_MONTH_SAME_DAYS * 86400)).fetchone()
                    if month_same:
                        db.rollback()
                        return "month_limit", 0
                    db.execute(
                        "INSERT INTO salutes (guild_id, from_id, to_id, reason, created_at) VALUES (?,?,?,?,?)",
                        (guild.id, interaction.user.id, self.target.id, reason, now))
                    total = db.execute(
                        "SELECT COUNT(*) FROM salutes WHERE guild_id=? AND to_id=?",
                        (guild.id, self.target.id)).fetchone()[0]
                    db.commit()
                    return "ok", total
                except BaseException:
                    db.rollback()
                    raise
            try:
                status, total = _record(social.db)
            except sqlite3.Error:
                log.exception("Salute recording failed")
                return await interaction.response.send_message(
                    "⚠️ تعذّر تسجيل التزكية — حاول بعد قليل.", ephemeral=True)
            if status == "week_limit":
                return await interaction.response.send_message(
                    "⏳ وصلت للحد الأسبوعي (3 تزكيات في الأسبوع).", ephemeral=True)
            if status == "month_limit":
                return await interaction.response.send_message(
                    f"⏳ زكّيت **{self.target.display_name}** خلال آخر 30 يوم — تقدر تزكّي أخ تاني!",
                    ephemeral=True)
            new_title = next((t for req, t in C.HONOR_TITLES if total == req), None)
            unlock_txt = f"\n🏆 **فتح لقب جديد:** {new_title}!" if new_title else ""
            e = discord.Embed(
                description=(
                    f"## 🫡 تزكية شرف موثّقة!\n"
                    f"{C.ansi_box('شرف أخوة الكلان • Clan Honor', [f'من: {interaction.user.display_name}', f'إلى: {self.target.display_name}', f'السبب: {reason}'], 'gold')}"
                    f"🎖️ إجمالي شرف **{self.target.display_name}**: **`{total}`**{unlock_txt}"
                ),
                color=0xF1C40F, timestamp=discord.utils.utcnow())
            await interaction.response.send_message(
                embed=e, allowed_mentions=discord.AllowedMentions.none())

    social.SaluteReasonModal = SaluteReasonModal


    async def _send_squad_response(interaction: discord.Interaction):
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        rows = social.db.execute(
            "SELECT CASE WHEN user_a=? THEN user_b ELSE user_a END AS partner, minutes "
            "FROM voice_pairs WHERE guild_id=? AND (user_a=? OR user_b=?) "
            "ORDER BY minutes DESC LIMIT 5",
            (member.id, guild.id, member.id, member.id)).fetchall()
        if rows:
            lines = []
            for idx, (pid, mins) in enumerate(rows, 1):
                partner = guild.get_member(pid)
                name = partner.display_name if partner else "عضو سابق"
                duration = f"{mins // 60} س {mins % 60} د" if mins >= 60 else f"{mins} دقيقة"
                lines.append(f"**{idx}. {name}** — `{duration}` لعبتماها سويًا")
            body = "\n".join(lines)
        else:
            body = "لا توجد دقائق لعب مشتركة مسجّلة لك بعد."
        personal_duo = social.db.execute(
            "SELECT CASE WHEN user_a=? THEN user_b ELSE user_a END AS partner, minutes "
            "FROM voice_pairs WHERE guild_id=? AND (user_a=? OR user_b=?) "
            "ORDER BY minutes DESC LIMIT 1",
            (member.id, guild.id, member.id, member.id),
        ).fetchone()
        duo_line = ""
        if personal_duo and personal_duo[1] >= 5:
            partner = guild.get_member(personal_duo[0])
            name = partner.display_name if partner else "عضو سابق"
            duo_line = f"\n\n👑 **أقرب زميل لعب لك:** {name} (`{personal_duo[1]}` دقيقة)"
        embed = discord.Embed(
            title="🧬 سجل فريقك الخاص",
            description=(
                "🔒 هذه الإحصاءات تخصك أنت فقط.\n\n"
                f"{body}{duo_line}\n\n"
                "-# 15 دقيقة لعب مشتركة تتيح لك إرسال تزكية `/salute`."
            ),
            color=0x00D4FF,
        )
        await interaction.response.send_message(
            embed=embed, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    social._send_squad_response = _send_squad_response


    # ══════════════════════ 3) الميعاد (/when) — بدون منشن مزعج! ══════════════════════
    def _session_embed(host_id: int, game: str, start_ts: float,
                       going: list[int], maybe: list[int], closed: bool = False) -> discord.Embed:
        dt = datetime.fromtimestamp(start_ts, tz=C.BOT_TZ)
        status_line = "🟢 بدأت السهرة." if closed else "⏳ التذكير خاص بالمشاركين قبل الموعد بـ 10 دقائق."
        return discord.Embed(
            description=(
                f"## 🕘 ميعاد سهرة: {game}\n"
                f"{C.ansi_box('تنظيم سهرة بدون إزعاج • Zero-Noise Session', [f'اللعبة: {game}', f'عدد المهتمين: {len(going)} حاضر | {len(maybe)} ربما'], 'green')}\n"
                f"👑 **المنظّم:** <@{host_id}>\n"
                f"🕒 **الميعاد بتوقيتك:** {C.discord_ts_full(dt)}\n"
                f"✅ **حاضر:** `{len(going)}` • 🤔 **ربما:** `{len(maybe)}`\n"
                f"🔒 أسماء المشاركين لا تظهر في الإعلان العام.\n"
                f"-# ✦ {status_line}"
            ),
            color=0x2ECC71 if not closed else 0x95A5A6)

    social._session_embed = _session_embed


    # M20: أقفال لكل رسالة ميعاد لتسلسل قراءة-كتابة عدّادات الحضور عند النقر المتزامن.
    _RSVP_LOCKS: dict[int, asyncio.Lock] = {}

    social._RSVP_LOCKS = _RSVP_LOCKS


    class SessionRSVPView(_SafeView):
        def __init__(self):
            super().__init__(timeout=None)

        async def _toggle(self, interaction: discord.Interaction, mode: str):
            # M20: القراءة ثم التعديل ثم الكتابة تحدث داخل قفل رسالة واحد حتى لا
            # يفقد نقران متزامنان أصواتًا فوق بعضهما (read-modify-write race).
            lock = runtime_cache.get_or_create_lock(
                social._RSVP_LOCKS, interaction.message.id, max_entries=512)
            async with lock:
                row = social.db.execute(
                    "SELECT id, host_id, game, start_ts, going_json, maybe_json, opened "
                    "FROM scheduled_sessions WHERE message_id=?",
                    (interaction.message.id,)).fetchone()
                if not row:
                    return await interaction.response.send_message("❌ الميعاد ده انتهى.", ephemeral=True)
                sid, host_id, game, start_ts, gj, mj, opened = row
                if opened:
                    return await interaction.response.send_message("ℹ️ السهرة بدأت بالفعل!", ephemeral=True)
                going = json.loads(gj or "[]")
                maybe = json.loads(mj or "[]")
                uid = interaction.user.id
                if mode == "cancel":
                    if uid != host_id and social.services["staff_level"](interaction.user) < 3:
                        return await interaction.response.send_message("❌ الإلغاء لصاحب الميعاد فقط.", ephemeral=True)
                    social.db.execute("DELETE FROM scheduled_sessions WHERE id=?", (sid,))
                    social.db.commit()
                    try:
                        await interaction.message.edit(content="❌ **تم إلغاء الميعاد.**", embed=None, view=None)
                    except Exception:  # noqa: BLE001 — legacy behavior
                        log.warning("Social operation failed; legacy fallback used")
                    return await interaction.response.send_message("✅ تم إلغاء الميعاد.", ephemeral=True)
                if mode == "going":
                    if uid in going:
                        going.remove(uid)
                    else:
                        if len(going) >= 25:
                            return await interaction.response.send_message(
                                "ℹ️ اكتمل الحد الآمن للمشاركين في هذه السهرة (25 شخصًا).",
                                ephemeral=True,
                            )
                        going.append(uid)
                        if uid in maybe:
                            maybe.remove(uid)
                        social.mark_quest_done(interaction.guild_id, uid, 3)
                else:
                    if uid in maybe:
                        maybe.remove(uid)
                    else:
                        if len(maybe) >= 25:
                            return await interaction.response.send_message(
                                "ℹ️ اكتمل حد قائمة «ربما» (25 شخصًا).",
                                ephemeral=True,
                            )
                        maybe.append(uid)
                        if uid in going:
                            going.remove(uid)
                social.db.execute(
                    "UPDATE scheduled_sessions SET going_json=?, maybe_json=? WHERE id=?",
                    (json.dumps(going), json.dumps(maybe), sid))
                social.db.commit()
                emb = social._session_embed(host_id, game, start_ts, going, maybe)
                await interaction.response.edit_message(embed=emb, view=self)

        @discord.ui.button(label="✅ جاي", style=discord.ButtonStyle.success, custom_id="when_going")
        async def going_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._toggle(interaction, "going")

        @discord.ui.button(label="🤔 يمكن", style=discord.ButtonStyle.secondary, custom_id="when_maybe")
        async def maybe_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._toggle(interaction, "maybe")

        @discord.ui.button(label="❌ إلغاء", style=discord.ButtonStyle.danger, custom_id="when_cancel")
        async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._toggle(interaction, "cancel")

    social.SessionRSVPView = SessionRSVPView


    async def _create_scheduled_session(interaction: discord.Interaction, game: str, time_str: str):
        guild = interaction.guild
        if guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        # [إصلاح M-3] كولداون لكل مستخدم ضد سبام بطاقات المواعيد (/when + زر الميعاد).
        wait = _check_cooldown(social._WHEN_CD, interaction.user.id, C.WHEN_COOLDOWN)
        if wait:
            return await interaction.response.send_message(
                f"⏳ نشر المواعيد متاح مرة كل **{C.WHEN_COOLDOWN // 60} دقائق** — حاول بعد **{wait} ثانية**.",
                ephemeral=True)
        dt = social._parse_time_cairo(time_str)
        if dt is None:
            return await interaction.response.send_message(
                "❌ صيغة الوقت مش واضحة — اكتب مثلًا: `10pm` أو `22:30` أو `2026-12-05 21:00` (بتوقيت مصر).",
                ephemeral=True)
        ch = social.services["find_text_channel"](guild, C.GAM_CHAT) or interaction.channel
        if not isinstance(ch, discord.TextChannel):
            return await interaction.response.send_message("❌ مش لاقي قناة مناسبة لنشر الميعاد.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        going = [interaction.user.id]
        emb = social._session_embed(interaction.user.id, game.strip()[:50], dt.timestamp(), going, [])
        sent = await ch.send(embed=emb, view=social.SessionRSVPView(), allowed_mentions=discord.AllowedMentions.none())
        social.db.execute(
            "INSERT INTO scheduled_sessions (guild_id, channel_id, message_id, host_id, game, start_ts, going_json) "
            "VALUES (?,?,?,?,?,?,?)",
            (guild.id, ch.id, sent.id, interaction.user.id, game.strip()[:50], dt.timestamp(), json.dumps(going)))
        social.db.commit()
        social.mark_quest_done(guild.id, interaction.user.id, 3)
        await interaction.followup.send(
            f"✅ تم نشر ميعاد **{game}** في {ch.mention} ({C.discord_ts_full(dt)}) بدون أي منشن مزعج!",
            ephemeral=True)

    social._create_scheduled_session = _create_scheduled_session


    async def _notify_session_members(guild: discord.Guild, member_ids: list[int], content: str):
        """يرسل تذكيرات اختيارية على الخاص دون نشر أسماء المشاركين في القناة أو الثريد."""
        semaphore = asyncio.Semaphore(4)

        async def _send_one(member_id: int):
            member = guild.get_member(member_id)
            if member is None:
                return
            async with semaphore:
                try:
                    await member.send(
                        content,
                        allowed_mentions=discord.AllowedMentions.none(),
                        delete_after=300,  # [إصلاح F-18] تذكير المواعيد في الخاص مؤقت
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

        await asyncio.gather(*(_send_one(member_id) for member_id in member_ids[:25]))

    social._notify_session_members = _notify_session_members


    @tasks.loop(seconds=45)
    async def session_scheduler_task():
        """يرسل تذكيرًا خاصًا للمشاركين قبل الموعد ويفتح روم اللعبة عند بدايته."""
        if social.bot is None or social.db is None:
            return
        try:
            now = time.time()
            rows = social.db.execute(
                "SELECT id, guild_id, channel_id, message_id, host_id, game, start_ts, reminded, opened, going_json, maybe_json "
                "FROM scheduled_sessions WHERE opened=0 AND start_ts <= ?",
                (now + 620,)).fetchall()
        except Exception:  # noqa: BLE001 — خطأ DB ما يوقفش جدولة المواعيد نهائيًا
            log.exception("Session scheduler DB read failed")
            return
        for sid, gid, cid, mid, host_id, game, start_ts, reminded, _opened, gj, mj in rows:
            # حماية لكل صف: صف تالف (JSON مشوه/DB busy) ما يوقفش باقي المواعيد
            try:
                guild = social.bot.get_guild(gid)
                if guild is None:
                    # M19: سيرفر لم يعد البوت موجودًا فيه — نحذف صفوف ميعاديه مرة واحدة
                    # بدل إعادة قراءتها في كل نبضة كل 45 ثانية.
                    try:
                        social.db.execute("DELETE FROM scheduled_sessions WHERE guild_id=?", (gid,))
                        social.db.commit()
                    except Exception:  # noqa: BLE001 — legacy behavior
                        log.exception("Scheduled sessions cleanup failed for guild %s", gid)
                    continue
                ch = guild.get_channel(cid)
                try:
                    going = json.loads(gj or "[]")
                    maybe = json.loads(mj or "[]")
                except (ValueError, TypeError):
                    going, maybe = [], []
                    log.warning("Session %s has corrupt participant JSON — treating as empty", sid)
                # 1) تذكير خاص لمن اختار «حاضر»؛ لا نكشف المشاركين بمنشن داخل القناة.
                if not reminded and start_ts - now <= 600 and start_ts > now - 60:
                    social.db.execute("UPDATE scheduled_sessions SET reminded=1 WHERE id=?", (sid,))
                    social.db.commit()
                    if going:
                        await social._notify_session_members(
                            guild,
                            going,
                            f"⏰ فاضل 10 دقائق على سهرة **{game}** في {ch.mention if ch else 'السيرفر'}. "
                            "التذكير خاص بك لأنك اخترت «حاضر»؛ أنشئ غرفة الفريق من المدخل المركزي عند الموعد.",
                        )
                # 2) Mark the session started, but keep room creation at the single game-rooms entry.
                if start_ts <= now:
                    social.db.execute("UPDATE scheduled_sessions SET opened=1 WHERE id=?", (sid,))
                    social.db.commit()
                    room_entry = _central_game_room_entry(guild)
                    if isinstance(ch, discord.TextChannel):
                        try:
                            msg = await ch.fetch_message(mid)
                            await msg.edit(
                                embed=social._session_embed(host_id, game, start_ts, going, maybe, closed=True),
                                view=None,
                            )
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                            pass
                    if going:
                        entry_text = (
                            f"افتح لوحة إنشاء فرق اللعبة من {room_entry.mention}."
                            if room_entry is not None else
                            f"افتح قناة `{C.CH_GAME_PLAY}` وأنشئ غرفة فريق."
                        )
                        await social._notify_session_members(
                            guild,
                            going,
                            f"🚀 بدأت سهرة **{game}** الآن!\n"
                            f"{entry_text}\n"
                            f"الإعلان: {ch.mention if ch else 'غير متاح'}",
                        )
            except Exception:  # noqa: BLE001 — خطأ غير متوقع في صف ما يوقفش اللوب
                log.exception("Session scheduler row %s (guild %s) failed", sid, gid)
        # M20: تنظيف دوري محدود للسجلات القديمة (أقدم من 14 يومًا) في مسار التكت
        # الحالي، كي لا تنمو جداول العلامات/المواعيد بلا حدود. يتجاهل بيانات الشرف
        # (salutes) ودقائق اللعب (voice_pairs) لأنها إحصاءات ظاهرة للأعضاء.
        if now - social._LAST_MARKS_CLEANUP >= social._MARKS_CLEANUP_INTERVAL:
            social._LAST_MARKS_CLEANUP = now
            try:
                cutoff_ts = now - 14 * 86400
                day_cutoff = (C.now_cairo() - timedelta(days=14)).strftime("%Y-%m-%d")
                social.db.execute("DELETE FROM clip_marks WHERE created_at < ?", (cutoff_ts,))
                social.db.execute("DELETE FROM after_action_reports WHERE created_at < ?", (cutoff_ts,))
                social.db.execute("DELETE FROM after_action_gg_votes WHERE created_at < ?", (cutoff_ts,))
                social.db.execute("DELETE FROM scheduled_sessions WHERE opened=1 OR start_ts < ?", (cutoff_ts,))
                social.db.execute("DELETE FROM daily_quests WHERE day_key < ?", (day_cutoff,))
                social.db.execute("DELETE FROM gift_daily WHERE day_key < ?", (day_cutoff,))
                social.db.execute("DELETE FROM wildcard_challenges WHERE created_at < ?", (cutoff_ts,))
                social.db.commit()
            except Exception:  # noqa: BLE001 — legacy behavior
                log.exception("Social marks cleanup tick failed")

    social.session_scheduler_task = session_scheduler_task


    @session_scheduler_task.before_loop
    async def _wait_sess_sched():
        await social.bot.wait_until_ready()

    social._wait_sess_sched = _wait_sess_sched


    # ══════════════════════ 4) تحدي السكواد 🎲 + مين الجاسوس 🕵️ + ملخص السهرة GG ❤️ ══════════════════════
    # H15: ثوابت حماية تحدي السكواد من فارمنج الـ XP.
    _WILDCARD_CD_SECONDS = 600   # H15-b: تهدئة 10 دقائق لكل مالك تحدي في السيرفر
    _WILDCARD_TTL_SECONDS = 600  # I8: عمر التحدي 10 دقائق قبل اعتباره منتهيًا
    _GG_DAILY_CAP = 3            # M20: أقصى عدد مكافآت GG يوميًا لكل عضو
    _MARKS_CLEANUP_INTERVAL = 6 * 3600  # M20: نبضة تنظيف السجلات القديمة كل 6 ساعات

    social._WILDCARD_CD_SECONDS = _WILDCARD_CD_SECONDS
    social._WILDCARD_TTL_SECONDS = _WILDCARD_TTL_SECONDS
    social._GG_DAILY_CAP = _GG_DAILY_CAP
    social._MARKS_CLEANUP_INTERVAL = _MARKS_CLEANUP_INTERVAL


    def _current_voice_member_ids(vc) -> list[int]:
        """H15: المؤهلون هم الموجودون الآن في روم الفويس نفسها (channel.voice_states) بلا بوتات."""
        states = getattr(vc, "voice_states", None) or {}
        get_member = getattr(getattr(vc, "guild", None), "get_member", None)
        if get_member is None:
            return []
        member_ids: list[int] = []
        for uid, _state in states.items():
            member = get_member(uid)
            if member is None or getattr(member, "bot", False):
                continue
            member_ids.append(uid)
        return member_ids

    social._current_voice_member_ids = _current_voice_member_ids


    def _cleanup_wildcard(guild_id: int, msg_id: int):
        """I8: حذف تحدي منتهٍ من الذاكرة ومن SQLite حتى لا يبقى زر ميت أو صف قديم."""
        social._WILDCARD_VOTES.pop(msg_id, None)
        try:
            social.db.execute(
                "DELETE FROM wildcard_challenges WHERE guild_id=? AND message_id=?",
                (guild_id, msg_id))
            social.db.commit()
        except sqlite3.Error:
            log.exception("Wildcard challenge cleanup failed for message %s", msg_id)

    social._cleanup_wildcard = _cleanup_wildcard


    def _unclaim_wildcard(guild_id: int, msg_id: int):
        """تراجع علم المكافأة في SQLite بعد فشل لم يُلزم شيئًا، ليبقى التحدي قابلًا لإعادة المحاولة."""
        try:
            social.db.execute(
                "UPDATE wildcard_challenges SET rewarded=0 "
                "WHERE guild_id=? AND message_id=?", (guild_id, msg_id))
            social.db.commit()
        except sqlite3.Error:
            log.exception("Wildcard reward unclaim failed for message %s", msg_id)
        social._WILDCARD_DONE.pop(msg_id, None)

    social._unclaim_wildcard = _unclaim_wildcard


    async def _resume_wildcard_state(interaction: discord.Interaction):
        """I8: حالة التحدي ضاعت من الذاكرة (إعادة تشغيل) — نحمّلها من SQLite أو نوضّح انتهاءه."""
        guild_id = interaction.guild_id
        msg_id = interaction.message.id
        try:
            row = social.db.execute(
                "SELECT owner_id, game, participants, rewarded, expires_at "
                "FROM wildcard_challenges WHERE guild_id=? AND message_id=?",
                (guild_id, msg_id)).fetchone()
        except sqlite3.Error:
            log.exception("Wildcard challenge lookup failed for message %s", msg_id)
            row = None
        if row is None:
            await interaction.response.send_message("ℹ️ التحدي ده انتهى بالفعل.", ephemeral=True)
            return None
        owner_id, game, participants_json, rewarded, expires_at = row
        if rewarded:
            await interaction.response.send_message("ℹ️ التحدي ده انتهى بالفعل.", ephemeral=True)
            return None
        if time.time() > float(expires_at or 0):
            social._cleanup_wildcard(guild_id, msg_id)
            await interaction.response.send_message(
                "⌛ انتهى التحدي — التحديات مدتها 10 دقائق، ابدأ واحدًا جديدًا!", ephemeral=True)
            return None
        try:
            participants = json.loads(participants_json or "[]")
        except Exception:  # noqa: BLE001 — legacy behavior
            participants = []
        st = {
            "voters": set(), "done": False, "title": game or "التحدي",
            "guild_id": guild_id, "owner_id": owner_id,
            "eligible": [int(p) for p in participants if isinstance(p, int)],
            "expires_at": float(expires_at or 0),
        }
        runtime_cache.bounded_store(social._WILDCARD_VOTES, msg_id, st, max_entries=60)
        return st

    social._resume_wildcard_state = _resume_wildcard_state


    async def _grant_wildcard_reward(interaction: discord.Interaction, st: dict, confirmed: set[int]) -> bool:
        """H15-c/I8: منح +25 XP مرة واحدة لكل رسالة تحدي — عبر علم rewarded في SQLite
        ومجموعة معرّفات مقيدة في الذاكرة؛ النقر المتكرر أو التأكيد الثاني لا يضاعف المكافأة.
        يرجع True فقط عند نجاح المنح ليُعدّل البوت رسالة التحدي."""
        msg_id = interaction.message.id
        guild_id = int(st.get("guild_id") or interaction.guild_id or 0)
        try:
            cursor = social.db.execute(
                "UPDATE wildcard_challenges SET rewarded=1 "
                "WHERE guild_id=? AND message_id=? AND rewarded=0", (guild_id, msg_id))
            social.db.commit()
            if cursor.rowcount != 1:
                row = social.db.execute(
                    "SELECT rewarded FROM wildcard_challenges WHERE guild_id=? AND message_id=?",
                    (guild_id, msg_id)).fetchone()
                if row is not None and row[0]:
                    # نقرة ثانية متزامنة خدت الادّعاء قبلنا — لا منح مزدوج أبدًا.
                    await interaction.response.send_message("ℹ️ مكافأة التحدي دي اتوزعت بالفعل.", ephemeral=True)
                    return False
                # لا يوجد صف (مثلًا بعد /wipe أو فشل تسجيل قديم مسجّل): نعتمد حارس الذاكرة ونكمل.
        except sqlite3.Error:
            log.exception("Wildcard reward claim failed for message %s", msg_id)
            await interaction.response.send_message("⚠️ تعذّر تأكيد المكافأة | Outcome unknown.", ephemeral=True)
            return False
        runtime_cache.bounded_store(social._WILDCARD_DONE, msg_id, True, max_entries=256)
        st["done"] = True
        await interaction.response.defer()
        now = C.now_cairo()
        try:
            rewards = await asyncio.to_thread(
                xp_actions.wildcard, C.DB_FILE, guild_id, sorted(confirmed), interaction.id,
                now.strftime("%Y-%m"), now.strftime("%G-W%V"))
        except xp.StaleInteraction:
            social._unclaim_wildcard(guild_id, msg_id)
            st["done"] = False
            await interaction.followup.send("❌ التفاعل قبل المسح | Interaction predates wipe.", ephemeral=True)
            return False
        except (sqlite3.Error, OSError, ValueError, TypeError):
            social._unclaim_wildcard(guild_id, msg_id)
            st["done"] = False
            log.exception("Wildcard reward outcome unknown")
            await interaction.followup.send("⚠️ تعذّر تأكيد المكافأة | Outcome unknown.", ephemeral=True)
            return False
        guild = interaction.guild
        for uid, old, new in rewards:
            member = guild.get_member(uid) if guild else None
            try:
                if member and social.services["level_of"](new) > social.services["level_of"](old):
                    await social.services["grant_level_roles"](member, social.services["level_of"](new))
            except Exception:
                log.exception("Wildcard role update failed after commit")
        return True

    social._grant_wildcard_reward = _grant_wildcard_reward


    class WildcardDoneView(_SafeView):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="✅ نفّذنا التحدي! (+25 XP)", style=discord.ButtonStyle.success, custom_id="wc_done")
        async def done_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            st = social._WILDCARD_VOTES.get(interaction.message.id)
            if st is None:
                # I8: التحدي غير معروف في الذاكرة — نحمّله من SQLite ونكمله بشكل متطابق.
                st = await social._resume_wildcard_state(interaction)
                if st is None:
                    return
            if st.get("done"):
                return await interaction.response.send_message("ℹ️ التحدي ده انتهى بالفعل.", ephemeral=True)
            expires_at = st.get("expires_at")
            if expires_at and time.time() > expires_at:
                social._cleanup_wildcard(interaction.guild_id, interaction.message.id)
                return await interaction.response.send_message(
                    "⌛ انتهى التحدي — التحديات مدتها 10 دقائق، ابدأ واحدًا جديدًا!", ephemeral=True)
            # H15-a: التأكيد داخل روم الفويس نفسها فقط، والناخبون مؤهلون من voice_states الحالية.
            vc = interaction.channel
            if not isinstance(vc, discord.VoiceChannel):
                return await interaction.response.send_message(
                    "❌ تأكيد التحدي متاح داخل روم الفويس فقط.", ephemeral=True)
            eligible = social._current_voice_member_ids(vc)
            if interaction.user.id not in eligible:
                return await interaction.response.send_message(
                    "❌ لازم تكون جوه روم الفويس مع السكواد وقت التأكيد!", ephemeral=True)
            need = max(2, (len(eligible) + 1) // 2)  # H15-a: العتبة لا تنزل عن 2 أبدًا
            st["voters"].add(interaction.user.id)
            # من يتأكد ثم يخرج من الفويس يخرج تصوبيته من العد والمنح معًا.
            confirmed = st["voters"] & set(eligible)
            if len(confirmed) >= need:
                granted = await social._grant_wildcard_reward(interaction, st, confirmed)
                if granted:
                    await interaction.edit_original_response(
                        content=f"🏆 **كفو يا أبطال!** تم تنفيذ التحدي **{st['title']}** وحصل المشاركون على **+25 XP**!",
                        view=None)
            else:
                await interaction.response.send_message(
                    f"✅ تم تسجيل تأكيدك (`{len(confirmed)}/{need}`) — محتاجين تأكيد باقي السكواد!",
                    ephemeral=True)

    social.WildcardDoneView = WildcardDoneView


    async def launch_squad_wildcard(interaction: discord.Interaction):
        # H15-b: تهدئة لكل مالك تحدي في السيرفر (10 دقائق) قبل إطلاق أي تحدي جديد.
        cd_key = (interaction.guild_id, interaction.user.id)
        now_ts = time.time()
        last = social._WILDCARD_CD.get(cd_key, 0)
        if now_ts - last < social._WILDCARD_CD_SECONDS:
            remain = int((social._WILDCARD_CD_SECONDS - (now_ts - last)) // 60) + 1
            return await interaction.response.send_message(
                f"⏳ أنت أطلقت تحديًا مؤخرًا! استنى **{remain} دقيقة** قبل تحدي جديد — "
                "حماية للسكواد من تكرار النقاط 😄",
                ephemeral=True)
        runtime_cache.bounded_store(social._WILDCARD_CD, cd_key, now_ts, max_entries=2048)
        title, desc = random.choice(C.SQUAD_WILDCARDS)
        e = discord.Embed(
            description=(
                f"## 🎲 تحدي السكواد العشوائي!\n"
                f"{C.ansi_box(title, [desc], 'purple')}"
                "-# ✦ بعد ما تنفّذوه اضغطوا «✅ نفّذنا التحدي!» عشان تاخدوا +25 XP"
            ),
            color=0x9B59B6)
        await interaction.response.send_message(embed=e, view=social.WildcardDoneView())
        try:
            msg = await interaction.original_response()
            expires_at = now_ts + social._WILDCARD_TTL_SECONDS
            eligible = (social._current_voice_member_ids(interaction.channel)
                        if isinstance(interaction.channel, discord.VoiceChannel) else [])
            runtime_cache.bounded_store(social._WILDCARD_VOTES, msg.id, {
                "voters": set(), "done": False, "title": title, "guild_id": interaction.guild_id,
                "owner_id": interaction.user.id, "eligible": eligible, "expires_at": expires_at,
            }, max_entries=60)
            # I8: نسجّل التحدي في SQLite كي يظل قابلًا للإكمال بعد إعادة التشغيل.
            social.db.execute(
                "INSERT OR IGNORE INTO wildcard_challenges "
                "(guild_id, message_id, owner_id, game, participants, rewarded, created_at, expires_at) "
                "VALUES (?,?,?,?,?,0,?,?)",
                (interaction.guild_id, msg.id, interaction.user.id, title,
                 json.dumps(eligible), now_ts, expires_at))
            social.db.commit()
        except Exception:  # noqa: BLE001 — legacy behavior
            log.exception("Wildcard challenge registration failed")

    social.launch_squad_wildcard = launch_squad_wildcard


    class SpyGameView(_SafeView):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="👁️ اكشف دورك (سري)", style=discord.ButtonStyle.primary, custom_id="spy_reveal")
        async def reveal(self, interaction: discord.Interaction, button: discord.ui.Button):
            st = social._SPY_ROUNDS.get(interaction.message.id)
            if not st:
                # I8: حالة اللعبة في الذاكرة فقط — بعد إعادة التشغيل نوضّح ذلك للعضو بوضوح.
                return await interaction.response.send_message(
                    "ℹ️ الجلسة انتهت بعد إعادة التشغيل — الجولة القديمة لم تعد متاحة.", ephemeral=True)
            uid = interaction.user.id
            if uid not in st["players"]:
                return await interaction.response.send_message("❌ الجولة دي للاعبين اللي كانوا جوه الفويس وقت البدء.", ephemeral=True)
            if uid == st["spy_id"]:
                msg = (
                    "🕵️ **أنت الجاسوس! (You are the SPY)**\n"
                    f"📂 التلميح الوحيد (التصنيف): **`{st['cat']}`**\n"
                    "💡 اسمع أسئلة صحابك وحاول تستنتج الكلمة من غير ما يكشفوك!"
                )
            else:
                msg = (
                    f"✅ **أنت من الإخوة (بريء)** — الكلمة السرية هي:\n"
                    f"# 🔑 `{st['word']}`\n"
                    f"-# التصنيف: {st['cat']} — اسأل أسئلة ذكية تكشف الجاسوس من غير ما تحرق الكلمة!"
                )
            await interaction.response.send_message(msg, ephemeral=True)

        @discord.ui.button(label="🔓 إنهاء وكشف الجاسوس", style=discord.ButtonStyle.danger, custom_id="spy_end")
        async def end_round(self, interaction: discord.Interaction, button: discord.ui.Button):
            st = social._SPY_ROUNDS.get(interaction.message.id)
            if not st:
                # I8: بعد إعادة التشغيل الحالة مفقودة — لا نكشف شيئًا ونوضّح السبب.
                return await interaction.response.send_message(
                    "ℹ️ الجلسة انتهت بعد إعادة التشغيل — الجولة القديمة لم تعد متاحة.", ephemeral=True)
            # M20: إنهاء الجولة وكشف الجاسوس لصاحب الجولة أو الإدارة (level >= 2) فقط.
            if interaction.user.id != st.get("owner_id") and social.services["staff_level"](interaction.user) < 2:
                return await interaction.response.send_message(
                    "❌ إنهاء الجولة وكشف الجاسوس لصاحب الجولة أو الإدارة فقط!", ephemeral=True)
            social._SPY_ROUNDS.pop(interaction.message.id, None)
            await interaction.response.edit_message(
                embed=discord.Embed(
                    description=(
                        f"## 🕵️ انتهت جولة مين الجاسوس!\n"
                        f"🎯 **الجاسوس كان:** <@{st['spy_id']}>\n"
                        f"🔑 **الكلمة السرية:** **`{st['word']}`** (`{st['cat']}`)"
                    ),
                    color=0xE74C3C),
                view=None)

    social.SpyGameView = SpyGameView


    async def launch_spy_game(interaction: discord.Interaction, vc: discord.VoiceChannel):
        humans = [m for m in vc.members if not m.bot]
        if len(humans) < 3:
            return await interaction.response.send_message(
                "🕵️ لعبة **مين الجاسوس** محتاجة **3 لاعبين على الأقل** داخل الفويس!", ephemeral=True)
        word, cat = random.choice(C.SPY_WORDS)
        spy = random.choice(humans)
        e = discord.Embed(
            description=(
                f"## 🕵️ بدأت لعبة: مين الجاسوس؟!\n"
                f"{C.ansi_box('جولة سهرة سرية • Who is the Spy', [f'اللاعبين: {len(humans)}', f'التصنيف: {cat}', 'واحد بس منكم الجاسوس ومعندوش الكلمة!'], 'red')}\n"
                "👇 كل لاعب يضغط **«👁️ اكشف دورك»** (هيظهرله في رسالة سرية له وحده!)"
            ),
            color=0xE74C3C)
        await interaction.response.send_message(embed=e, view=social.SpyGameView())
        try:
            msg = await interaction.original_response()
            runtime_cache.bounded_store(social._SPY_ROUNDS, msg.id, {
                "word": word, "cat": cat, "spy_id": spy.id,
                "owner_id": interaction.user.id,  # M20: صاحب الجولة فقط (أو الإدارة) ينهيها
                "players": {m.id for m in humans},
            }, max_entries=40)
        except Exception:  # noqa: BLE001 — legacy behavior
            log.warning("Social operation failed; legacy fallback used")

    social.launch_spy_game = launch_spy_game


    class AfterActionGGView(_SafeView):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="❤️ GG للسكواد!", style=discord.ButtonStyle.success, custom_id="aa_gg_btn")
        async def gg_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            guild_id = interaction.guild_id
            message_id = interaction.message.id
            user_id = interaction.user.id
            report_missing = False
            duplicate = False
            rewarded_keys: list[tuple[str, int]] = []
            try:
                with social.db:
                    row = social.db.execute(
                        "SELECT participant_ids FROM after_action_reports "
                        "WHERE guild_id=? AND message_id=?",
                        (guild_id, message_id)).fetchone()
                    if row is None:
                        report_missing = True
                        count = 0
                    else:
                        participants = json.loads(row[0])
                        if not isinstance(participants, list):
                            raise ValueError("Invalid After-Action participants")
                        cursor = social.db.execute(
                            "INSERT OR IGNORE INTO after_action_gg_votes "
                            "(guild_id, message_id, user_id, created_at) VALUES (?,?,?,?)",
                            (guild_id, message_id, user_id, time.time()))
                        duplicate = cursor.rowcount == 0
                        if not duplicate:
                            day_key = social._today_key()
                            for participant_id in dict.fromkeys(int(uid) for uid in participants):
                                if participant_id == user_id:
                                    continue
                                # M20: حد يومي لاستقبال مكافآت GG (3 مكافآت/يوم لكل عضو)
                                # عبر قاموس مقيّد بمفتاح اليوم — بعد الالتزام نسجّل الاستهلاك.
                                cap_key = (day_key, participant_id)
                                if social._GG_DAILY.get(cap_key, 0) >= social._GG_DAILY_CAP:
                                    continue
                                social.db.execute(
                                    "INSERT OR IGNORE INTO user_cosmetics (guild_id, user_id) "
                                    "VALUES (?,?)", (guild_id, participant_id))
                                social.db.execute(
                                    "UPDATE user_cosmetics SET gg_points=gg_points+1 "
                                    "WHERE guild_id=? AND user_id=?",
                                    (guild_id, participant_id))
                                rewarded_keys.append(cap_key)
                        count = social.db.execute(
                            "SELECT COUNT(*) FROM after_action_gg_votes "
                            "WHERE guild_id=? AND message_id=?",
                            (guild_id, message_id)).fetchone()[0]
            except Exception:
                try:
                    social.db.rollback()
                except Exception:  # noqa: BLE001 — legacy behavior
                    log.warning("Social operation failed; legacy fallback used")
                log.exception("Unable to record After-Action GG vote for message %s", message_id)
                return await interaction.response.send_message(
                    "⚠️ مقدرناش نسجل GG دلوقتي؛ حاول تاني بعد شوية.", ephemeral=True)
            if report_missing:
                return await interaction.response.send_message(
                    "⚠️ الملخص ده قديم أو غير مسجل؛ مفيش نقطة GG اتحسبت.", ephemeral=True)
            if duplicate:
                return await interaction.response.send_message("❤️ أنت قلت GG للسهرة دي بالفعل!", ephemeral=True)
            # نسجّل استهلاك الحد اليومي فقط بعد نجاح التزام SQLite.
            for cap_key in rewarded_keys:
                runtime_cache.bounded_store(
                    social._GG_DAILY, cap_key, social._GG_DAILY.get(cap_key, 0) + 1, max_entries=2048)
            button.label = f"❤️ GG للسكواد! ({count})"
            await interaction.response.edit_message(view=self)

    social.AfterActionGGView = AfterActionGGView


    async def send_after_action_card(guild: discord.Guild, room: dict, dur_min: int, participant_ids: list[int]):
        """ملخص السهرة تلقائيًا في شات الألعاب لو السهرة استمرت ≥ 5 دقايق ومع شخصين فأكثر."""
        if dur_min < 5 or len(participant_ids) < 2:
            return
        ch = social.services["find_text_channel"](guild, C.GAM_CHAT)
        if ch is None:
            return
        names = "، ".join(
            (guild.get_member(u).display_name if guild.get_member(u) else f"#{u}")
            for u in participant_ids[:8])
        peak_n = room.get("peak", len(participant_ids))
        e = discord.Embed(
            description=(
                f"### 📜 ملخص سهرة {room['emoji']} {room['game']}\n"
                f"{C.ansi_box('After-Action Report', [f'المدة: {dur_min} دقيقة | الذروة: {peak_n} لاعبين', f'الإخوة: {names}'], 'gold')}"
                "-# ✦ اضغط ❤️ GG تحت لإضافة نقطة GG لبروفايل إخوتك في السهرة"
            ),
            color=0xF1C40F, timestamp=discord.utils.utcnow())
        sent = None
        try:
            sent = await ch.send(embed=e, view=social.AfterActionGGView())
            participants = list(dict.fromkeys(int(uid) for uid in participant_ids))
            with social.db:
                social.db.execute(
                    "INSERT INTO after_action_reports "
                    "(guild_id, message_id, participant_ids, created_at) VALUES (?,?,?,?)",
                    (guild.id, sent.id, json.dumps(participants, separators=(",", ":")),
                     time.time()))
        except Exception:
            log.exception("Unable to publish or save After-Action report for guild %s", guild.id)
            if sent is not None:
                try:
                    await sent.delete()
                except Exception:  # noqa: BLE001 — legacy behavior
                    try:
                        await sent.edit(view=None)
                    except Exception:
                        log.exception("Unable to disable unsaved After-Action card %s", sent.id)

    social.send_after_action_card = send_after_action_card


    # ══════════════════════ 5) لحظة البث (Clip Vault 🎬) للستريمرز ══════════════════════
    async def handle_clip_mark(interaction: discord.Interaction):
        guild = interaction.guild
        ch = interaction.channel
        if guild is None or ch is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        row = social.db.execute(
            "SELECT user_id, last_live_ts FROM streamers WHERE guild_id=? AND (chat_ch_id=? OR announce_ch_id=?)",
            (guild.id, ch.id, ch.id)).fetchone()
        if not row:
            return await interaction.response.send_message("❌ الزر ده خاص بقنوات الستريمرز فقط.", ephemeral=True)
        streamer_id, last_live_ts = row[0], float(row[1] or 0)
        now = time.time()
        cd_key = (guild.id, interaction.user.id)
        if now - social._CLIP_CD.get(cd_key, 0) < 30:
            return await interaction.response.send_message("⏳ استنى 30 ثانية قبل تسجيل لحظة جديدة!", ephemeral=True)
        runtime_cache.bounded_store(social._CLIP_CD, cd_key, now, max_entries=2048)
        offset = int(now - last_live_ts) if (last_live_ts and now - last_live_ts < 8 * 3600) else 0
        social.db.execute(
            "INSERT INTO clip_marks (guild_id, streamer_id, channel_id, user_id, offset_sec, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (guild.id, streamer_id, ch.id, interaction.user.id, offset, now))
        social.db.commit()
        if offset > 0:
            h, rem = divmod(offset, 3600)
            m, s = divmod(rem, 60)
            ts_txt = f"`{h:02d}:{m:02d}:{s:02d}` من بداية البث"
        else:
            ts_txt = f"الساعة `{C.now_cairo().strftime('%H:%M:%S')}` بتوقيت مصر"
        await interaction.response.send_message(
            f"🎬 **تم حفظ اللحظة!** ({ts_txt})\nالستريمر هيشوف أكتر الدقائق اللي الجمهور ضغط فيها عشان المونتاج!",
            ephemeral=True)

    social.handle_clip_mark = handle_clip_mark


    async def handle_clip_summary(interaction: discord.Interaction):
        guild = interaction.guild
        ch = interaction.channel
        if guild is None or ch is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        row = social.db.execute(
            "SELECT user_id FROM streamers WHERE guild_id=? AND (chat_ch_id=? OR announce_ch_id=?)",
            (guild.id, ch.id, ch.id)).fetchone()
        if not row:
            return await interaction.response.send_message("❌ مش لاقي بيانات ستريمر للقناة دي.", ephemeral=True)
        streamer_id = row[0]
        if interaction.user.id != streamer_id and social.services["staff_level"](interaction.user) < 3:
            return await interaction.response.send_message("❌ قائمة لحظات المونتاج لصاحب القناة فقط.", ephemeral=True)
        since = time.time() - 24 * 3600
        rows = social.db.execute(
            "SELECT offset_sec, created_at FROM clip_marks WHERE guild_id=? AND streamer_id=? AND created_at >= ? "
            "ORDER BY created_at DESC LIMIT 200",
            (guild.id, streamer_id, since)).fetchall()
        if not rows:
            return await interaction.response.send_message(
                "📭 مفيش لحظات مسجّلة في آخر 24 ساعة — خلّي جمهورك يضغط «🎬 لحظة» وقت البث!", ephemeral=True)
        # تجميع الدقائق الساخنة (كل نافذة دقيقتين)
        buckets: dict[str, int] = {}
        for off, ts in rows:
            if off > 0:
                bm = (off // 120) * 2
                lbl = f"الدقيقة {bm:02d}:00 – {bm + 2:02d}:00 من البث"
            else:
                dt = datetime.fromtimestamp(ts, tz=C.BOT_TZ)
                lbl = f"الساعة {dt.strftime('%H:%M')} (مصر)"
            buckets[lbl] = buckets.get(lbl, 0) + 1
        top = sorted(buckets.items(), key=lambda x: x[1], reverse=True)[:8]
        lines = [f"`{i}.` 🔥 **{lbl}** — `{cnt}` ضغطة جمهور" for i, (lbl, cnt) in enumerate(top, 1)]
        e = discord.Embed(
            title="🎬 أفضل لحظات البث للمونتاج (آخر 24 ساعة)",
            description="\n".join(lines),
            color=0xFF325F)
        await interaction.response.send_message(embed=e, ephemeral=True)

    social.handle_clip_summary = handle_clip_summary


    # ══════════════════════ 6) المهام اليومية (/quests) + الزينة وحرس الستريك (/cosmetics) ══════════════════════
    class QuestsClaimView(_SafeView):
        def __init__(self, can_claim: bool):
            super().__init__(timeout=180)
            btn = discord.ui.Button(
                label="🎁 استلم بونص المهام (+150 XP)" if can_claim else "🔒 أكمل المهام الـ 3 أولًا",
                style=discord.ButtonStyle.success if can_claim else discord.ButtonStyle.secondary,
                disabled=not can_claim)
            btn.callback = self._claim
            self.add_item(btn)

        async def _claim(self, interaction: discord.Interaction):
            now = C.now_cairo()
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                status, old, new = await asyncio.to_thread(
                    xp_actions.quest, C.DB_FILE, interaction.guild_id, interaction.user.id,
                    now.strftime("%Y-%m-%d"), now.strftime("%Y-%m"), now.strftime("%G-W%V"), interaction.id)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.exception("Quest claim outcome unknown")
                return await interaction.followup.send("⚠️ تعذّر تأكيد المكافأة؛ راجع رصيدك | Outcome unknown.", ephemeral=True)
            if status != "ok":
                return await interaction.followup.send(
                    "❌ لسه ما كمّلتش المهام!" if status == "incomplete" else "ℹ️ استلمت البونص بالفعل!",
                    ephemeral=True)
            if interaction.guild and isinstance(interaction.user, discord.Member):
                try:
                    if social.services["level_of"](new) > social.services["level_of"](old):
                        await social.services["grant_level_roles"](interaction.user, social.services["level_of"](new))
                except Exception:
                    log.exception("Quest role update failed after commit")
            await interaction.followup.send("🎉 أكملت مهامك واستلمت **+150 XP**!", ephemeral=True)

    social.QuestsClaimView = QuestsClaimView



    async def _send_quests_response(interaction: discord.Interaction):
        day = social._today_key()
        row = social.db.execute(
            "SELECT q1_done, q2_done, q3_done, bonus_claimed FROM daily_quests "
            "WHERE guild_id=? AND user_id=? AND day_key=?",
            (interaction.guild_id, interaction.user.id, day)).fetchone()
        q1, q2, q3, claimed = row if row else (0, 0, 0, 0)
        done_cnt = int(bool(q1)) + int(bool(q2)) + int(bool(q3))
        # S6: تذكير ذكي هادئ قبل ضياع الستريك اليومي (فقط لو الستريك >= 3 ولم يستلم /daily اليوم)
        streak_hint = ""
        try:
            st_row = social.db.execute(
                "SELECT last_claim, streak FROM daily_streak WHERE guild_id=? AND user_id=?",
                (interaction.guild_id, interaction.user.id)).fetchone()
            if st_row and st_row[0] != day and int(st_row[1] or 0) >= 3:
                streak_hint = f"\n> 🔥 **تذكير هادئ:** ستريكك اليومي **{st_row[1]} أيام** — لا تنسَ `/daily` قبل منتصف الليل!"
        except Exception:  # noqa: BLE001 — legacy behavior
            log.warning("Social operation failed; legacy fallback used")
        e = discord.Embed(
            description=(
                f"## 📋 مهامك اليومية ({done_cnt}/3)\n"
                f"{'✅' if q1 else '⬜'} **1. شارك في السيرفر:** اكتب رسالة أو رحّب بعضو جديد أو اقتراح\n"
                f"{'✅' if q2 else '⬜'} **2. سهرة مع الإخوة:** اقعد في أي فويس مع أخ ليك\n"
                f"{'✅' if q3 else '⬜'} **3. روح الكلان:** اعمل `/salute` أو اضغط `✅ جاي` على ميعاد `/when`\n\n"
                f"🎁 **مكافأة الإكمال:** **`+150 XP`**"
                + (" (✅ تم الاستلام اليوم!)" if claimed else "")
                + streak_hint
            ),
            color=0x2ECC71 if done_cnt == 3 else 0x00D4FF)
        await interaction.response.send_message(
            embed=e, view=social.QuestsClaimView(done_cnt == 3 and not claimed), ephemeral=True)

    social._send_quests_response = _send_quests_response


    async def _purchase_cosmetic(interaction, kind, value, price):
        now = C.now_cairo()
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await asyncio.to_thread(xp_actions.purchase, C.DB_FILE, interaction.guild_id,
                                             interaction.user.id, kind, value, price,
                                             now.strftime("%Y-%m"), now.strftime("%G-W%V"), interaction.id)
        except xp.StaleInteraction:
            await interaction.followup.send("❌ العملية قبل المسح | Interaction predates wipe.", ephemeral=True)
            return False, None
        except xp.InsufficientXP:
            await interaction.followup.send("❌ رصيد XP غير كافٍ | Insufficient XP.", ephemeral=True)
            return False, None
        except (sqlite3.Error, OSError, ValueError, TypeError):
            log.exception("Cosmetic purchase outcome unknown")
            await interaction.followup.send("⚠️ تعذّر تأكيد الشراء؛ راجع رصيدك وزينتك | Outcome unknown.", ephemeral=True)
            return False, None
        return True, result

    social._purchase_cosmetic = _purchase_cosmetic


    class CustomTitleModal(_SafeModal, title="🏷️ لقبك الخاص على البروفايل"):
        title_in = discord.ui.Label(text="اكتب لقبك الجديد (حد 22 حرف)", component=discord.ui.TextInput(
            placeholder="مثال: أسطورة السكواد 🔥", max_length=22))

        async def on_submit(self, interaction: discord.Interaction):
            # [إصلاح M-2] اللقب المخصص يظهر على البروفايل — تنقية قبل الحفظ.
            title = C.safe_external_text(self.title_in.component.value, limit=22)
            ok, _ = await social._purchase_cosmetic(interaction, "title", title, C.CUSTOM_TITLE_PRICE)
            if ok:
                await interaction.followup.send(f"✅ تم شراء وتفعيل لقبك: **`{title}`**!", ephemeral=True)

    social.CustomTitleModal = CustomTitleModal



    class CosmeticsView(_SafeView):
        def __init__(self, owned: list[str], current_frame: str):
            super().__init__(timeout=180)
            opts = []
            for key, (label, price, _) in C.PROFILE_FRAMES.items():
                tag = "✅ مُفعّل" if key == current_frame else ("مملوك — اضغط للتفعيل" if key in owned else f"{price} XP")
                opts.append(discord.SelectOption(label=label, value=key, description=tag))
            sel = discord.ui.Select(placeholder="🎨 اشتري أو بدّل إطار كارت /profile", options=opts, row=0)
            sel.callback = self._pick_frame
            self.add_item(sel)

        @discord.ui.button(label=f"🛡️ اشتري حرس الستريك ({C.STREAK_SHIELD_PRICE} XP)",
                           style=discord.ButtonStyle.success, row=1)
        async def buy_shield(self, interaction: discord.Interaction, button: discord.ui.Button):
            ok, shields = await social._purchase_cosmetic(interaction, "shield", "", C.STREAK_SHIELD_PRICE)
            if ok:
                await interaction.followup.send(f"🛡️ تم شراء حرس الستريك! معاك **`{shields}`** درع.", ephemeral=True)

        @discord.ui.button(label=f"🏷️ لقب مخصّص ({C.CUSTOM_TITLE_PRICE} XP)",
                           style=discord.ButtonStyle.primary, row=1)
        async def buy_title(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.send_modal(social.CustomTitleModal())

        async def _pick_frame(self, interaction: discord.Interaction):
            key = interaction.data["values"][0]
            if key not in C.PROFILE_FRAMES:
                return await interaction.response.send_message("❌ إطار غير معروف.", ephemeral=True)
            label, price, _ = C.PROFILE_FRAMES[key]
            ok, _ = await social._purchase_cosmetic(interaction, "frame", key, price)
            if ok:
                await interaction.followup.send(f"🎨 تم تفعيل إطار **{label}**!", ephemeral=True)

    social.CosmeticsView = CosmeticsView



    async def _send_cosmetics_response(interaction: discord.Interaction):
        gid, uid = interaction.guild_id, interaction.user.id
        xp = social.services["get_xp"](gid, uid)
        c = social._ensure_cosmetics_row(gid, uid)
        fr_lbl = C.PROFILE_FRAMES.get(c["frame_style"], C.PROFILE_FRAMES["gold"])[0]
        shields = c["streak_shield"]
        e = discord.Embed(
            description=(
                f"## 🛡️ متجر الزينة وحرس الستريك\n"
                f"{C.ansi_box('رصيدك ومقتنياتك • Your Cosmetics', [f'رصيدك: {xp:,} XP', f'درع حرس الستريك: {shields}', f'الإطار الحالي: {fr_lbl}'], 'purple')}\n"
                f"- **🛡️ حرس الستريك (`{C.STREAK_SHIELD_PRICE} XP`):** يحمي ستريك `/daily` تلقائيًا لو غبت يوم!\n"
                f"- **🎨 إطارات `/profile` (`400–500 XP`):** نيون RGB، ناري، سماوي، بنفسجي ملكي.\n"
                f"- **🏷️ لقب مخصّص (`{C.CUSTOM_TITLE_PRICE} XP`):** يظهر مباشرة على كارت بروفايلك!"
            ),
            color=0x9B59B6)
        await interaction.response.send_message(
            embed=e, view=social.CosmeticsView(c["owned_frames"], c["frame_style"]), ephemeral=True)

    social._send_cosmetics_response = _send_cosmetics_response


    # ══════════════════════ تسجيل كل الأوامر والـ Views على البوت ══════════════════════
    def register_features(bot, db, hooks: dict):
        """يربط كل الأوامر السلاش والـ Context Menu والـ Persistent Views بـ bot.py."""
        social.init_feature_tables(db)

        @bot.tree.command(name="salute", description="🫡 أرسل تزكية شرف عامة لزميل لعبت معه 15+ دقيقة")
        @app_commands.guild_only()
        @app_commands.describe(member="الأخ اللي عايز تزكّيه")
        async def salute_cmd(interaction: discord.Interaction, member: discord.Member):
            if member.bot or member.id == interaction.user.id:
                return await interaction.response.send_message("❌ مش ينفع تزكّي نفسك أو بوت!", ephemeral=True)
            mins = social.shared_voice_minutes(interaction.guild_id, interaction.user.id, member.id)
            if mins < 15:
                return await interaction.response.send_message(
                    f"🛡️ **التزكية موثّقة لمنع الفارمنج:** لازم تكونوا قعدتوا في نفس الفويس سوا **15 دقيقة** على الأقل.\n"
                    f"⏱️ وقتكم المسجّل سوا حاليًا: **`{mins}` دقيقة** (فاضل `{15 - mins}` دقيقة).",
                    ephemeral=True)
            now = time.time()
            week_cnt = social.db.execute(
                "SELECT COUNT(*) FROM salutes WHERE guild_id=? AND from_id=? AND created_at >= ?",
                (interaction.guild_id, interaction.user.id, now - 7 * 86400)).fetchone()[0]
            if week_cnt >= 3:
                return await interaction.response.send_message("⏳ وصلت للحد الأسبوعي (3 تزكيات في الأسبوع).", ephemeral=True)
            month_same = social.db.execute(
                "SELECT 1 FROM salutes WHERE guild_id=? AND from_id=? AND to_id=? AND created_at >= ?",
                (interaction.guild_id, interaction.user.id, member.id, now - 30 * 86400)).fetchone()
            if month_same:
                return await interaction.response.send_message(
                    f"⏳ زكّيت **{member.display_name}** خلال آخر 30 يوم — تقدر تزكّي أخ تاني!", ephemeral=True)
            await interaction.response.send_modal(social.SaluteReasonModal(member))

        @bot.tree.command(name="squad", description="🧬 وقت اللعب المشترك مع زملائك — يظهر لك فقط")
        @app_commands.guild_only()
        async def squad_cmd(interaction: discord.Interaction):
            await social._send_squad_response(interaction)

        @bot.tree.command(name="when", description="🕘 انشر سهرة عامة؛ تظهر الأعداد فقط ولا تُكشف أسماء المشاركين")
        @app_commands.guild_only()
        @app_commands.describe(game="اسم اللعبة", time_cairo="الساعة بتوقيت مصر (مثل 10pm أو 22:30)")
        async def when_cmd(interaction: discord.Interaction, game: str, time_cairo: str):
            await social._create_scheduled_session(interaction, game, time_cairo)

        @bot.tree.command(name="quests", description="📋 مهامك اليومية الـ 3 وبونص +150 XP")
        @app_commands.guild_only()
        async def quests_cmd(interaction: discord.Interaction):
            await social._send_quests_response(interaction)

        @bot.tree.command(name="cosmetics", description="🛡️ متجر الزينة: حرس الستريك وإطارات RGB وألقاب البروفايل")
        @app_commands.guild_only()
        async def cosmetics_cmd(interaction: discord.Interaction):
            await social._send_cosmetics_response(interaction)

        @bot.tree.command(name="gift", description="🎁 إهداء نقاط XP لأخ في السيرفر (بضريبة 5% لحماية الاقتصاد)")
        @app_commands.guild_only()
        @app_commands.describe(member="الأخ المستلم", amount="الكمية (من 50 إلى 2000)")
        async def gift_cmd(interaction: discord.Interaction, member: discord.Member, amount: int):
            if member.bot or member.id == interaction.user.id:
                return await interaction.response.send_message("❌ اختار عضو حقيقي غيرك!", ephemeral=True)
            if amount < 50 or amount > C.GIFT_DAILY_LIMIT:
                return await interaction.response.send_message(
                    f"❌ الكمية لازم تكون بين `50` و `{C.GIFT_DAILY_LIMIT}` XP.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            now = C.now_cairo()
            tax = max(1, int(round(amount * C.GIFT_TAX_RATE)))  # noqa: RUF046 — legacy behavior
            net = amount - tax
            try:
                status, detail, old, new = await asyncio.to_thread(
                    gifts.transfer, C.DB_FILE, interaction.guild_id, interaction.id,
                    interaction.user.id, member.id, amount, net, C.GIFT_DAILY_LIMIT,
                    now.strftime("%Y-%m-%d"), now.strftime("%Y-%m"), now.strftime("%G-W%V"))
            except xp.StaleInteraction:
                return await interaction.followup.send(
                    "❌ الهدية قبل المسح | Interaction predates wipe.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            except (sqlite3.Error, OSError, ValueError, gifts.GiftConflict):
                log.exception("Gift transaction failed or outcome unknown")
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد الهدية؛ راجع الإدارة قبل تكرارها | Outcome unknown; check before retry.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if status == "limit":
                return await interaction.followup.send(
                    f"⏳ الحد اليومي للإهداء `{C.GIFT_DAILY_LIMIT} XP` — فاضلك `{detail} XP`.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if status == "balance":
                return await interaction.followup.send(
                    f"❌ رصيدك الحالي `{detail:,} XP` أقل من المبلغ المطلوب.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if status == "replay":
                return await interaction.followup.send(
                    "✅ الهدية دي مسجلة بالفعل | Gift already recorded.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            # Role updates are external and happen only after commit; failures do not
            # roll back XP and must not trigger a second transfer.
            level_of = social.services.get("level_of")
            grant_roles = social.services.get("grant_level_roles")
            if level_of and grant_roles and level_of(new) > level_of(old):
                try:
                    await grant_roles(member, level_of(new))
                except (discord.HTTPException, discord.ClientException):
                    log.exception("Gift committed but level role update failed")
            receipt = discord.Embed(
                title="🎁 تم إرسال الهدية",
                description=(
                    f"أُرسل إلى **{member.display_name}** صافي **`{net:,} XP`**.\n"
                    f"**المخصوم من رصيدك:** `{amount:,} XP`\n"
                    f"**ضريبة حماية الاقتصاد:** `{tax:,} XP`"
                ),
                color=0x2ECC71,
            )
            recipient_notice = discord.Embed(
                title="🎁 وصلتك هدية نقاط",
                description=(
                    f"أرسل لك **{interaction.user.display_name}** صافي **`{net:,} XP`**.\n"
                    "🔒 تفاصيل رصيدك لا تظهر للآخرين."
                ),
                color=0x2ECC71,
            )
            await interaction.followup.send(
                embed=receipt,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            try:
                await member.send(
                    embed=recipient_notice,
                    allowed_mentions=discord.AllowedMentions.none(),
                    delete_after=300,  # [إصلاح F-18] إشعار استلام الهدية مؤقت
                )
            except (discord.Forbidden, discord.HTTPException):
                pass

        @bot.tree.command(name="receipts", description="🧾 إيصالاتك الأخيرة | Your recent receipts")
        @app_commands.guild_only()
        async def receipts_cmd(interaction: discord.Interaction):
            if interaction.guild_id is None:
                return await interaction.response.send_message(
                    "❌ للسيرفرات فقط | Server only.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                rows = await asyncio.to_thread(receipts.recent, C.DB_FILE, interaction.guild_id, interaction.user.id)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.warning("Personal receipts are unavailable")
                return await interaction.followup.send(
                    "⚠️ الإيصالات مش متاحة | Receipts unavailable.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            labels = {"sent": "🎁 هدية أرسلتها", "received": "🎁 هدية استلمتها",
                      "purchase": "🛍️ زينة — السعر المسجّل"}
            if not rows:
                text = "🧾 مفيش إيصالات مسجّلة | No receipts found."
            else:
                text = "🧾 **آخر إيصالاتك | Your recent receipts**\n" + "\n".join(
                    f"• {labels[category]}: `{amount:,} XP`" for _, category, amount in rows)
                text += ("\nسعر الزينة مسجّل بالسعر الأصلي؛ مش بالضرورة المبلغ المخصوم. "
                         "السجل محدود وقد يُمسح عند المسح | Listed price may differ from debit.")
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @bot.tree.command(name="whenis", description="⏰ حوّل أي وقت بتوقيت مصر لتوقيت ديسكورد يظهر لكل عضو بتوقيت بلده")
        @app_commands.describe(time_cairo="الوقت بتوقيت مصر (مثال: 9pm أو 21:30)")
        async def whenis_cmd(interaction: discord.Interaction, time_cairo: str):
            dt = social._parse_time_cairo(time_cairo)
            if dt is None:
                return await interaction.response.send_message(
                    "❌ صيغة غير مفهومة — اكتب مثلًا: `9pm` أو `21:30` أو `2026-12-05 21:00`.", ephemeral=True)
            ts = int(dt.timestamp())
            await interaction.response.send_message(
                f"⏰ **التوقيت بتوقيتك المحلي:** <t:{ts}:F> (<t:{ts}:R>)\n"
                f"📋 **انسخ الكود ده لأي رسالة:** ``<t:{ts}:F> (<t:{ts}:R>)``",
                ephemeral=True)

        @bot.tree.context_menu(name="🔖 احفظ في الخاص")
        async def bookmark_ctx(interaction: discord.Interaction, message: discord.Message):
            e = discord.Embed(
                title=f"🔖 رسالة محفوظة من {interaction.guild.name if interaction.guild else 'السيرفر'}",
                description=(message.content or "*رسالة تحتوي على مرفق/إيمبد*")[:3500],
                color=0x00D4FF, timestamp=message.created_at)
            e.set_author(name=message.author.display_name, icon_url=message.author.display_avatar.url)
            e.add_field(name="🔗 رابط الرسالة الأصلية", value=f"[اضغط للانتقال للرسالة]({message.jump_url})", inline=False)
            try:
                await interaction.user.send(embed=e)
                await interaction.response.send_message("✅ بعتلك نسخة من الرسالة في الخاص (DM)!", ephemeral=True)
            except Exception:  # noqa: BLE001 — legacy behavior
                await interaction.response.send_message("❌ مقدرتش أبعتلك رسالة خاصة — افتح الـ DM من إعدادات السيرفر.", ephemeral=True)

    social.register_features = register_features


    def register_persistent_views(bot):
        """تسجيل كل الـ Persistent Views الخاصة بـ features.py داخل setup_hook."""
        bot.add_view(social.StickyGuideView("all"))
        bot.add_view(social.SessionRSVPView())
        bot.add_view(social.WildcardDoneView())
        bot.add_view(social.SpyGameView())
        bot.add_view(social.AfterActionGGView())
        if not social.session_scheduler_task.is_running():
            social.session_scheduler_task.start()

    social.register_persistent_views = register_persistent_views


class Social(commands.Cog):
    """Social commands, persistent UI, scheduler and per-instance state."""

    def __init__(self, bot, db, services, safe_view, safe_modal):
        self.bot = bot
        self.db = db
        self.services = dict(services)
        self._STICKY_MSG_IDS = {}
        self._STICKY_COUNTERS = {}
        self._STICKY_TASKS = {}
        self._CLIP_CD = {}
        self._SPY_ROUNDS = {}
        self._WILDCARD_VOTES = {}
        # H15/I8/M20: حالة مقيدة في الذاكرة للتهدئة والمكافآت الممنوحة وحد GG اليومي.
        self._WILDCARD_CD = {}
        self._WILDCARD_DONE = {}
        self._GG_DAILY = {}
        # [إصلاح M-3] كولداون لكل مستخدم لـ /when والاقتراحات ضد فيضان البطاقات.
        self._WHEN_CD = {}
        self._SUGGEST_CD = {}
        self._LAST_MARKS_CLEANUP = 0.0
        _build_components(self, safe_view, safe_modal)
        self.register_features(bot, db, self.services)
        self._commands = tuple(
            (kind, bot.tree.get_command(name, type=kind)) for name, kind in (
                *((name, discord.AppCommandType.chat_input) for name in
                  ("salute", "squad", "when", "quests", "cosmetics", "gift", "receipts", "whenis")),
                ("🔖 احفظ في الخاص", discord.AppCommandType.message),
            )
        )

    async def cog_load(self):
        # Commands are registered during bootstrap to preserve the existing tree
        # contract. Re-register them after a Cog reload only if no one replaced them.
        for kind, command in self._commands:
            existing = self.bot.tree.get_command(command.name, type=kind)
            if existing is not None and existing is not command:
                raise RuntimeError("Social command name is already registered")
        for kind, command in self._commands:
            if self.bot.tree.get_command(command.name, type=kind) is None:
                self.bot.tree.add_command(command)

    def cog_unload(self):
        for kind, command in self._commands:
            if self.bot.tree.get_command(command.name, type=kind) is command:
                self.bot.tree.remove_command(command.name, type=kind)
        self.session_scheduler_task.cancel()
        for task in self._STICKY_TASKS.values():
            task.cancel()
