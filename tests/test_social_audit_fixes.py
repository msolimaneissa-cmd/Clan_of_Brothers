"""Focused regressions for the audited social cog fixes (H15/H16/M19/M20/M21/I8).

Synthetic Discord doubles only; XP grants run against a disposable SQLite file
while the cog-owned state lives in an in-memory database, mirroring production
where both point at the same file.
"""
import asyncio
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

import config as C
from cogs.social import Social


class SafeView(discord.ui.View):
    pass


class SafeModal(discord.ui.Modal):
    pass


MVP_RUNS_DDL = """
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
    PRIMARY KEY (guild_id, period_kind, period_key))
"""


@pytest.fixture()
def social_env(tmp_path):
    """One Social instance per test: in-memory cog DB + disposable XP database."""
    async def _create():
        bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        db = sqlite3.connect(':memory:')
        services = {
            'level_of': lambda total: total // 100,
            'staff_level': lambda user: getattr(user, 'lvl', 1),
            'find_text_channel': lambda guild, name: None,
        }
        try:
            social = Social(bot, db, services, SafeView, SafeModal)
        except BaseException:
            await bot.close()
            db.close()
            raise
        return bot, db, social

    bot, db, social = asyncio.run(_create())
    try:
        yield SimpleNamespace(bot=bot, db=db, social=social, tmp_path=tmp_path)
    finally:
        db.close()
        asyncio.run(bot.close())


def _xp_database(tmp_path):
    path = str(Path(tmp_path) / 'xp.sqlite')
    with sqlite3.connect(path) as conn:
        conn.executescript('''
            CREATE TABLE xp (guild_id INTEGER, user_id INTEGER, xp INTEGER, PRIMARY KEY(guild_id,user_id));
            CREATE TABLE xp_month (guild_id INTEGER,user_id INTEGER,month TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,month));
            CREATE TABLE xp_week (guild_id INTEGER,user_id INTEGER,week TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,week));
            CREATE TABLE xp_wipe_epochs (guild_id INTEGER PRIMARY KEY, cutoff_snowflake INTEGER NOT NULL);
        ''')
    return path


def _voice_channel(member_bots=()):
    """MagicMock pinned to discord.VoiceChannel so isinstance() checks pass (H15-a)."""
    vc = MagicMock(spec=discord.VoiceChannel)
    bots = set(member_bots)

    def _get_member(uid):
        return SimpleNamespace(id=uid, bot=uid in bots, display_name=f'm-{uid}')

    vc.guild = SimpleNamespace(get_member=_get_member)
    return vc


def _launch_interaction(uid, guild_id, vc, msg_id):
    return SimpleNamespace(
        id=msg_id * 10,
        guild_id=guild_id,
        user=SimpleNamespace(id=uid, bot=False, display_name='owner'),
        channel=vc,
        response=SimpleNamespace(send_message=AsyncMock()),
        original_response=AsyncMock(return_value=SimpleNamespace(id=msg_id)),
    )


def _click_interaction(uid, guild_id, vc, msg_id, iid):
    return SimpleNamespace(
        id=iid,
        guild_id=guild_id,
        user=SimpleNamespace(id=uid, bot=False, display_name=f'u{uid}'),
        message=SimpleNamespace(id=msg_id),
        channel=vc,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
        guild=SimpleNamespace(get_member=lambda mid: SimpleNamespace(id=mid, bot=False)),
    )


def _xp_of(path, guild_id, user_id):
    with sqlite3.connect(path) as conn:
        row = conn.execute('SELECT xp FROM xp WHERE guild_id=? AND user_id=?',
                           (guild_id, user_id)).fetchone()
    return row[0] if row else 0


def _launch(env, vc, owner, msg_id, guild_id=88):
    """Launch one wildcard challenge through the real command path."""
    with patch.object(C, 'DB_FILE', str(Path(env.tmp_path) / 'unused.sqlite')):
        asyncio.run(env.social.launch_squad_wildcard(
            _launch_interaction(owner, guild_id, vc, msg_id)))


def _click(env, vc, msg_id, uid, iid, xp_path):
    with patch.object(C, 'DB_FILE', xp_path):
        asyncio.run(env.social.WildcardDoneView().children[0].callback(
            _click_interaction(uid, 88, vc, msg_id, iid)))


def test_wildcard_threshold_never_one_and_only_voice_members_can_vote(social_env):
    env = social_env
    xp_path = _xp_database(env.tmp_path)
    vc = _voice_channel(member_bots=(999,))
    vc.voice_states = {100: object(), 101: object(), 102: object(), 999: object()}
    _launch(env, vc, owner=100, msg_id=5001)

    row = env.db.execute(
        "SELECT owner_id, rewarded FROM wildcard_challenges WHERE guild_id=88 AND message_id=5001"
    ).fetchone()
    assert row == (100, 0)

    # عضو خارج روم الفويس يُرفض ولا يُحسب تصويته أبدًا (H15-a)
    _click(env, vc, 5001, uid=777, iid=1, xp_path=xp_path)
    reply = env.social.WildcardDoneView().children[0]  # keep view reference stable
    assert reply is not None
    assert env.social._WILDCARD_VOTES[5001]['voters'] == set()

    # 3 أعضاء داخل الفويس → العتبة 2 وليس 1 أبديًا (H15-a)
    _click(env, vc, 5001, uid=101, iid=2, xp_path=xp_path)
    st = env.social._WILDCARD_VOTES[5001]
    assert st['voters'] == {101} and not st['done']
    assert _xp_of(xp_path, 88, 101) == 0
    assert _xp_of(xp_path, 88, 102) == 0

    # ثاني تأكيد مكتمل: يُمنح +25XP للمؤهلين فقط (من تأكد وبقي في الفويس)
    _click(env, vc, 5001, uid=102, iid=3, xp_path=xp_path)
    assert env.social._WILDCARD_VOTES[5001]['done']
    assert _xp_of(xp_path, 88, 101) == 25
    assert _xp_of(xp_path, 88, 102) == 25
    assert _xp_of(xp_path, 88, 100) == 0
    assert env.db.execute(
        "SELECT rewarded FROM wildcard_challenges WHERE guild_id=88 AND message_id=5001"
    ).fetchone() == (1,)


def test_wildcard_launch_cooldown_is_per_owner(social_env):
    env = social_env
    vc = _voice_channel()
    vc.voice_states = {300: object(), 301: object()}
    _launch(env, vc, owner=300, msg_id=5101)

    # إطلاق ثانٍ لنفس المالك خلال 10 دقائق يُرفض برسالة عربية ودودة (H15-b)
    inter = _launch_interaction(300, 88, vc, 5102)
    asyncio.run(env.social.launch_squad_wildcard(inter))
    text = inter.response.send_message.await_args.args[0]
    assert '⏳' in text and 'دقيقة' in text
    assert inter.response.send_message.await_args.kwargs['ephemeral'] is True
    assert env.db.execute('SELECT COUNT(*) FROM wildcard_challenges').fetchone() == (1,)

    # مالك مختلف غير متأثر بالتهدئة
    _launch(env, vc, owner=301, msg_id=5103)
    assert env.db.execute('SELECT COUNT(*) FROM wildcard_challenges').fetchone() == (2,)


def test_wildcard_double_confirm_and_restart_cannot_double_grant(social_env):
    env = social_env
    xp_path = _xp_database(env.tmp_path)
    vc = _voice_channel()
    vc.voice_states = {400: object(), 401: object()}
    _launch(env, vc, owner=400, msg_id=5201)

    _click(env, vc, 5201, uid=400, iid=1, xp_path=xp_path)
    _click(env, vc, 5201, uid=401, iid=2, xp_path=xp_path)
    assert _xp_of(xp_path, 88, 400) == 25 and _xp_of(xp_path, 88, 401) == 25

    # نقرة ثالثة بعد الاكتمال: رفض ودود بلا أي منح إضافي (H15-c)
    _click(env, vc, 5201, uid=400, iid=3, xp_path=xp_path)
    assert _xp_of(xp_path, 88, 400) == 25 and _xp_of(xp_path, 88, 401) == 25

    # محاكاة إعادة تشغيل: الذاكرة تفرغ، والحالة تعود من SQLite حيث rewarded=1 (I8)
    env.social._WILDCARD_VOTES.clear()
    env.social._WILDCARD_DONE.clear()
    _click(env, vc, 5201, uid=401, iid=4, xp_path=xp_path)
    assert _xp_of(xp_path, 88, 400) == 25 and _xp_of(xp_path, 88, 401) == 25
    assert env.db.execute(
        'SELECT rewarded FROM wildcard_challenges WHERE message_id=5201').fetchone() == (1,)


def test_wildcard_resumes_from_sqlite_and_expires_after_ten_minutes(social_env):
    env = social_env
    xp_path = _xp_database(env.tmp_path)
    vc = _voice_channel()
    vc.voice_states = {420: object(), 421: object()}
    _launch(env, vc, owner=420, msg_id=5301)

    # إعادة تشغيل: الحالة من SQLite فقط، ثم تأكيدان يكملان التحدي مرة واحدة
    env.social._WILDCARD_VOTES.clear()
    _click(env, vc, 5301, uid=420, iid=1, xp_path=xp_path)
    assert env.social._WILDCARD_VOTES[5301]['voters'] == {420}
    _click(env, vc, 5301, uid=421, iid=2, xp_path=xp_path)
    assert _xp_of(xp_path, 88, 420) == 25 and _xp_of(xp_path, 88, 421) == 25

    # تحدي آخر انتهت مدته (10 دقائق): رفض «انتهى التحدي» وحذف الصفوف (I8)
    _launch(env, vc, owner=420, msg_id=5302)
    env.db.execute('UPDATE wildcard_challenges SET expires_at=? WHERE message_id=5302',
                   (time.time() - 5,))
    env.db.commit()
    env.social._WILDCARD_VOTES.clear()
    _click(env, vc, 5302, uid=421, iid=3, xp_path=xp_path)
    assert env.db.execute(
        'SELECT COUNT(*) FROM wildcard_challenges WHERE message_id=5302').fetchone() == (0,)
    assert 5302 not in env.social._WILDCARD_VOTES
    assert _xp_of(xp_path, 88, 421) == 25  # لا منح بعد الانتهاء


def test_rsvp_sequential_clicks_do_not_lose_votes(social_env):
    env = social_env
    env.db.execute(
        "INSERT INTO scheduled_sessions (guild_id, channel_id, message_id, host_id, game, "
        "start_ts, reminded, opened, going_json, maybe_json) VALUES (5, 6, 6001, 99, 'FIFA', ?, 0, 0, '[]', '[]')",
        (time.time() + 600,))
    env.db.commit()
    view = env.social.SessionRSVPView()
    going_btn = next(b for b in view.children if b.custom_id == 'when_going')

    def _rsvp_click(uid):
        return SimpleNamespace(
            message=SimpleNamespace(id=6001), guild_id=5,
            user=SimpleNamespace(id=uid, bot=False, display_name=f'u{uid}'),
            response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock()),
        )

    # نقران متتاليان بنفس العدّادات — لا صوت يفوق الآخر (M20-1)
    asyncio.run(going_btn.callback(_rsvp_click(11)))
    asyncio.run(going_btn.callback(_rsvp_click(12)))
    going, _maybe = env.db.execute(
        'SELECT going_json, maybe_json FROM scheduled_sessions WHERE message_id=6001').fetchone()
    assert json.loads(going) == [11, 12]
    assert 6001 in env.social._RSVP_LOCKS


def test_spy_game_end_needs_initiator_or_staff_and_restart_clarifies(social_env):
    env = social_env
    env.social._SPY_ROUNDS[6002] = {
        'word': 'ملعب', 'cat': 'مكان', 'spy_id': 1, 'owner_id': 100,
        'players': {1, 100, 200, 300},
    }
    view = env.social.SpyGameView()
    end_btn = next(b for b in view.children if b.custom_id == 'spy_end')

    def _spy_click(uid, lvl=1):
        return SimpleNamespace(
            message=SimpleNamespace(id=6002),
            user=SimpleNamespace(id=uid, bot=False, lvl=lvl, display_name=f'u{uid}'),
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
        )

    # عضو عادي لا ينهي الجولة ولا يكشف الجاسوس (M20-2)
    stranger = _spy_click(200, lvl=1)
    asyncio.run(end_btn.callback(stranger))
    text = stranger.response.send_message.await_args.args[0]
    assert 'لصاحب الجولة أو الإدارة فقط' in text
    assert stranger.response.send_message.await_args.kwargs['ephemeral'] is True
    assert 6002 in env.social._SPY_ROUNDS
    stranger.response.edit_message.assert_not_awaited()

    # الإدارة (level >= 2) تنهي الجولة وتكشفها
    staff = _spy_click(300, lvl=2)
    asyncio.run(end_btn.callback(staff))
    staff.response.edit_message.assert_awaited_once()
    assert 6002 not in env.social._SPY_ROUNDS

    # صاحب الجولة ينهي جولة جديدة عاديًا
    env.social._SPY_ROUNDS[6003] = {
        'word': 'كلمة', 'cat': 'ألعاب', 'spy_id': 2, 'owner_id': 100, 'players': {2, 100},
    }
    owner_click = SimpleNamespace(
        message=SimpleNamespace(id=6003),
        user=SimpleNamespace(id=100, bot=False, lvl=1, display_name='owner'),
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
    )
    asyncio.run(end_btn.callback(owner_click))
    owner_click.response.edit_message.assert_awaited_once()
    assert 6003 not in env.social._SPY_ROUNDS

    # بعد إعادة التشغيل: الحالة مفقودة → رسالة عربية واضحة بلا أي كشف (I8)
    missing_reveal = SimpleNamespace(
        message=SimpleNamespace(id=6999),
        user=SimpleNamespace(id=1, bot=False, lvl=1, display_name='u1'),
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
    )
    reveal_btn = next(b for b in view.children if b.custom_id == 'spy_reveal')
    asyncio.run(reveal_btn.callback(missing_reveal))
    assert 'الجلسة انتهت بعد إعادة التشغيل' in missing_reveal.response.send_message.await_args.args[0]


def test_after_action_gg_points_have_a_daily_cap(social_env):
    env = social_env
    env.db.execute(
        "INSERT INTO after_action_reports (guild_id, message_id, participant_ids, created_at) "
        "VALUES (7, 6004, '[42, 43]', ?)", (time.time(),))
    env.db.commit()
    view = env.social.AfterActionGGView()
    gg_btn = view.children[0]

    def _gg_click(uid):
        return SimpleNamespace(
            guild_id=7, message=SimpleNamespace(id=6004),
            user=SimpleNamespace(id=uid, bot=False, display_name=f'u{uid}'),
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
        )

    # أربعة ناخبين مختلفين في نفس اليوم: المكافأة تتوقف عند 3 لكل عضو (M20-3)
    for offset, uid in enumerate((71, 72, 73, 74), start=1):
        asyncio.run(gg_btn.callback(_gg_click(uid)))
    points = env.db.execute(
        'SELECT user_id, gg_points FROM user_cosmetics WHERE guild_id=7 ORDER BY user_id'
    ).fetchall()
    assert points == [(42, 3), (43, 3)]
    votes = env.db.execute(
        'SELECT COUNT(*) FROM after_action_gg_votes WHERE guild_id=7 AND message_id=6004'
    ).fetchone()[0]
    assert votes == 4  # التصويت يُسجل، فقط النقاط محدودة
    day_key = env.social._today_key()
    assert env.social._GG_DAILY[(day_key, 42)] == 3
    assert env.social._GG_DAILY[(day_key, 43)] == 3


def test_voice_pairs_follow_actual_voice_order_without_smallest_id_bias(social_env):
    env = social_env
    # 50 عضوًا بمعرّفات كبيرة + 5 بمعرّفات صغيرة في النهاية: السقف 50 يتبع ترتيب
    # voice_states الفعلي ولا يُدخل أصغر المعرّفات تحيّزًا (M21)
    member_ids = [900 + i for i in range(50)] + [1, 2, 3, 4, 5]
    env.social.record_voice_pairs(1, member_ids)
    assert env.social.shared_voice_minutes(1, 900, 901) == 1
    assert env.social.shared_voice_minutes(1, 948, 949) == 1
    assert env.social.shared_voice_minutes(1, 1, 2) == 0
    assert env.social.shared_voice_minutes(1, 4, 5) == 0
    pairs = env.db.execute(
        'SELECT COUNT(*) FROM voice_pairs WHERE guild_id=1').fetchone()[0]
    assert pairs == 50 * 49 // 2


def test_mvp_legacy_reward_goes_through_period_ledger(social_env):
    env = social_env
    env.db.executescript(MVP_RUNS_DDL)
    env.db.commit()
    fixed_now = datetime(2026, 12, 4, 22, 0, tzinfo=C.BOT_TZ)
    with patch.object(C, 'now_cairo', return_value=fixed_now):
        # H16: استدعاء /mvp اليدوي بدون period_key يشتق مفتاح الأسبوع ويفتح صف دفتر
        first = env.social.grant_mvp_reward(77, 21, 'weekly')
        assert '+1 درع ستريك' in first and '+35 GG' in first
        again = env.social.grant_mvp_reward(77, 21, 'weekly')
        assert again == 'تم منح المكافأة لهذه الفترة مسبقًا'

        run_row = env.db.execute(
            "SELECT winner_id, status, reward_applied, legacy_reward_unknown FROM mvp_period_runs "
            "WHERE guild_id=77 AND period_kind='weekly' AND period_key='2026-W49'").fetchone()
        assert run_row == (21, 'sent', 1, 0)
        cosmetics = env.db.execute(
            'SELECT streak_shield, gg_points FROM user_cosmetics WHERE guild_id=77 AND user_id=21'
        ).fetchone()
        assert cosmetics == (1, 35)  # مرة واحدة بالضبط

        # فائز آخر لنفس الفترة يُرفض — لا تكرار مكافأة لنفس الفترة
        with pytest.raises(RuntimeError):
            env.social.grant_mvp_reward(77, 22, 'weekly')
        assert env.db.execute(
            'SELECT COUNT(*) FROM user_cosmetics WHERE guild_id=77 AND user_id=22').fetchone() == (0,)

        # المسار الشهري يشتق مفتاح الشهر ويميّز بين الفترات
        monthly = env.social.grant_mvp_reward(77, 30, 'monthly')
        assert '+2 درع ستريك' in monthly and '+100 GG' in monthly
        assert env.db.execute(
            "SELECT status, reward_applied FROM mvp_period_runs "
            "WHERE guild_id=77 AND period_kind='monthly' AND period_key='2026-12'").fetchone() == ('sent', 1)
        owned = json.loads(env.db.execute(
            'SELECT owned_frames FROM user_cosmetics WHERE guild_id=77 AND user_id=30').fetchone()[0])
        assert len(owned) > 1


def test_scheduler_deletes_unknown_guild_rows_and_old_marks(social_env):
    env = social_env
    now = time.time()
    old_day = (C.now_cairo().timestamp() - 20 * 86400)
    env.db.execute(
        "INSERT INTO scheduled_sessions (guild_id, channel_id, message_id, host_id, game, start_ts) "
        "VALUES (5555, 1, 2, 3, 'old-game', ?)", (now - 100,))
    env.db.execute(
        "INSERT INTO scheduled_sessions (guild_id, channel_id, message_id, host_id, game, start_ts) "
        "VALUES (5556, 1, 3, 3, 'old-game-2', ?)", (now - 100,))
    env.db.execute(
        "INSERT INTO clip_marks (guild_id, streamer_id, channel_id, user_id, offset_sec, created_at) "
        "VALUES (1, 2, 3, 4, 0, ?)", (now - 20 * 86400,))
    env.db.execute(
        "INSERT INTO clip_marks (guild_id, streamer_id, channel_id, user_id, offset_sec, created_at) "
        "VALUES (1, 2, 3, 4, 0, ?)", (now,))
    env.db.execute(
        "INSERT INTO wildcard_challenges (guild_id, message_id, owner_id, game, participants, "
        "rewarded, created_at, expires_at) VALUES (1, 9, 1, 't', '[]', 1, ?, ?)",
        (now - 20 * 86400, now))
    env.db.execute(
        'INSERT INTO daily_quests (guild_id, user_id, day_key) VALUES (1, 5, ?)',
        (datetime.fromtimestamp(old_day).strftime('%Y-%m-%d'),))
    env.db.commit()

    # M19-3: البوت لم يعد في السيرفرات 5555/5556 → صفوف ميعادها تُحذف فورًا
    # M20-4: نفس النبضة تنظّف السجلات الأقدم من 14 يومًا
    with patch.object(env.social, 'bot', SimpleNamespace(get_user=None, get_guild=lambda gid: None)):
        asyncio.run(env.social.session_scheduler_task.coro())

    assert env.db.execute('SELECT COUNT(*) FROM scheduled_sessions').fetchone() == (0,)
    marks = env.db.execute(
        'SELECT COUNT(*) FROM clip_marks WHERE created_at >= ?',
        (now - 60,)).fetchone()[0]
    assert marks == 1
    assert env.db.execute('SELECT COUNT(*) FROM wildcard_challenges').fetchone() == (0,)
    assert env.db.execute('SELECT COUNT(*) FROM daily_quests').fetchone() == (0,)
    assert env.social._LAST_MARKS_CLEANUP > 0


class _FakeStickyChannel:
    def __init__(self, channel_id, guild_id, messages, next_id=8000):
        self.id = channel_id
        self.guild = SimpleNamespace(id=guild_id)
        self.messages = list(messages)
        self.sends = []
        self.history_limits = []
        self._next_id = next_id

    async def fetch_message(self, message_id):
        for message in self.messages:
            if message.id == message_id:
                return message
        raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'Unknown Message')

    async def history(self, limit=100):
        self.history_limits.append(limit)
        for message in self.messages:
            yield message

    async def send(self, **kwargs):
        self.sends.append(kwargs)
        view = kwargs.get('view')
        sent = SimpleNamespace(
            id=self._next_id,
            content=kwargs.get('content', '') or '',
            embeds=list(kwargs.get('embeds', ())) or ([kwargs['embed']] if kwargs.get('embed') else []),
            components=[SimpleNamespace(children=list(getattr(view, 'children', ())))] if view else [],
            author=SimpleNamespace(id=42),
        )
        self._next_id += 1
        self.messages.append(sent)
        return sent


def test_sticky_missing_registered_message_is_reposted_and_state_updated(social_env):
    env = social_env
    env.db.execute(
        'INSERT INTO sticky_state (channel_id, guild_id, kind, message_id) VALUES (6006, 777, ?, 6007)',
        ('chat',))
    env.db.commit()
    channel = _FakeStickyChannel(6006, 777, messages=[])  # الرسالة المسجّلة حُذفت والتاريخ نظيف
    with patch.object(env.social, 'bot', SimpleNamespace(user=SimpleNamespace(id=42))):
        reposted = asyncio.run(env.social._post_or_refresh_sticky(channel, 'chat'))
    assert reposted is True
    assert len(channel.sends) == 1
    stored = env.db.execute(
        'SELECT message_id FROM sticky_state WHERE channel_id=6006').fetchone()[0]
    assert isinstance(channel.sends[0]['view'], discord.ui.View)
    assert channel.sends[0]['content'] == env.social._build_sticky_content('chat')
    assert 'embed' not in channel.sends[0]
    assert stored == channel.messages[-1].id
    assert env.social._STICKY_MSG_IDS[6006] == stored
    # M19-2: فحص التاريخ المقيد ولا يقرأ القناة كاملة أبدًا
    assert channel.history_limits == [200]


def test_sticky_untracked_copy_still_blocks_the_repost(social_env):
    env = social_env
    env.db.execute(
        'INSERT INTO sticky_state (channel_id, guild_id, kind, message_id) VALUES (6007, 778, ?, 6999)',
        ('chat',))
    env.db.commit()
    untracked = SimpleNamespace(
        id=6008,
        author=SimpleNamespace(id=42),
        embeds=[discord.Embed(description='Old sticky copy')],
        components=[SimpleNamespace(children=[SimpleNamespace(custom_id='sg_quests')])],
    )
    channel = _FakeStickyChannel(6007, 778, messages=[untracked])
    with patch.object(env.social, 'bot', SimpleNamespace(user=SimpleNamespace(id=42))):
        reposted = asyncio.run(env.social._post_or_refresh_sticky(channel, 'chat'))
    assert reposted is False  # نسخة قديمة غير مسجّلة → مراجعة بلا نشر مكرر أو حذف
    assert channel.sends == []
    assert channel.history_limits == [200]
    assert env.db.execute(
        'SELECT message_id FROM sticky_state WHERE channel_id=6007').fetchone()[0] == 6999
