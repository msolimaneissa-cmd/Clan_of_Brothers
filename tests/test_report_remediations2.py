"""Regression tests for the second internal-review remediation batch (R2–R5).

يغطي إصلاحات الجولة الثانية من جرد المراجعة:
- [R2] مسار الشتائم: السجل والتحذير والخاص يقولون الحقيقة عند فشل المسح/الكتم،
  ومسار السبام المتكرر يوثّق فشل الحظر والكتم البديل بدل افتراض النجاح.
- [R3] إغلاق صفقة المتجر: إعادة محاولة واحدة لسجل الصفقة، الحفاظ على حالة
  completed النهائية، وتحذير ظاهر للإدارة عند فشل حذف القناة.
- [R4] حذف الخدمة يفحص الحجز قيد الإنشاء (shop_service_attempts) في نفس المعاملة.
- [R5] فشل حذف رسالة بطاقة الخدمة يجرّد أزرارها بدل ترك بطاقة ميتة.
"""
import asyncio
import importlib
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_tmp = tempfile.TemporaryDirectory(prefix="cb-remediations2-")
os.environ.setdefault("DB_FILE", os.path.join(_tmp.name, "bot.sqlite"))

import pytest  # noqa: E402

bot = importlib.import_module("bot")

from db.connection import open_shared  # noqa: E402


# ══════════════════════ أدوات الاختبار ══════════════════════

class Member:
    def __init__(self, uid=2):
        self.id = uid
        self.display_name = f"member-{uid}"
        self.name = self.display_name
        self.mention = f"<@{uid}>"
        self.bot = False
        self.voice = None
        self.roles = []
        self.send = AsyncMock()
        self.timeout = AsyncMock()
        self.edit = AsyncMock()


class Channel:
    def __init__(self, uid=50):
        self.id = uid
        self.name = "synthetic-deal"
        self.mention = f"<#{uid}>"
        self.send = AsyncMock()
        self.delete = AsyncMock()

    async def history(self, **kwargs):
        if False:
            yield None


def interaction(guild, user=None, channel=None, message=None):
    return SimpleNamespace(guild=guild, guild_id=guild.id, user=user or Member(),
                           channel=channel, channel_id=getattr(channel, "id", None),
                           message=message,
                           response=SimpleNamespace(
                               defer=AsyncMock(), send_message=AsyncMock(),
                               send_modal=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


def insert_deal(conn, channel_id, service_id=7, status="open", buyer_id=2, seller_id=3):
    conn.execute("INSERT INTO shop_deals (guild_id,channel_id,service_id,buyer_id,seller_id,status) "
                  "VALUES (1,?,?,?,?,?)", (channel_id, service_id, buyer_id, seller_id, status))
    conn.commit()


def button(view, uid):
    return next(item for item in view.children if item.custom_id == uid)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "synthetic.sqlite"
    with sqlite3.connect(path) as setup_db:
        setup_db.executescript('''
            CREATE TABLE services (id INTEGER PRIMARY KEY, guild_id INTEGER, seller_id INTEGER,
              title TEXT, description TEXT, price TEXT, contact TEXT, message_id INTEGER,
              channel_id INTEGER, created_at REAL);
            CREATE TABLE vouches (guild_id INTEGER, service_id INTEGER, seller_id INTEGER,
              buyer_id INTEGER, stars INTEGER, created_at REAL, PRIMARY KEY (guild_id, service_id, buyer_id));
            CREATE TABLE shop_deals (id INTEGER PRIMARY KEY, guild_id INTEGER, channel_id INTEGER,
              service_id INTEGER, buyer_id INTEGER, seller_id INTEGER, details TEXT, price TEXT,
              status TEXT, created_at REAL, buyer_ok INTEGER DEFAULT 0, seller_ok INTEGER DEFAULT 0);
        ''')
        setup_db.executescript(Path("migrations/phase12_shop_control.sql").read_text())
        setup_db.executescript(Path("migrations/phase16_operations_and_ticket_feedback.sql").read_text())
    conn = open_shared(str(path))
    with patch.object(bot.C, "DB_FILE", str(path)):
        yield conn
    conn.close()


def guild_and_category():
    channel = Channel()
    category = SimpleNamespace(name=bot.C.CAT_SHOP, create_text_channel=AsyncMock(return_value=channel))
    visible = {}
    guild = SimpleNamespace(id=1, categories=[category], default_role=object(), me=object(),
                            get_channel=lambda uid: visible.get(uid), get_member=lambda _: None,
                            text_channels=[], members=[])
    return guild, category, visible, channel


# ══════════════════════ [R2] مسار الشتائم ══════════════════════

def test_profanity_record_lists_only_actions_that_succeeded():
    """النجاح الكامل: السجل يذكر المسح والكتم — كما كان."""
    async def run():
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE warnings (guild_id INTEGER, user_id INTEGER, reason TEXT, "
                   "by_id INTEGER, created_at REAL)")
        db.execute("CREATE TABLE profanity_strikes (guild_id INTEGER, user_id INTEGER, "
                   "strikes INTEGER, last_offense REAL, PRIMARY KEY(guild_id, user_id))")
        guild = SimpleNamespace(id=5)
        member = Member(9)
        channel = SimpleNamespace(name="chat", mention="<#5>", send=AsyncMock())
        message = SimpleNamespace(guild=guild, channel=channel, content="كلام بذيء",
                                  delete=AsyncMock())
        with (patch.object(bot, "_db", db),
              patch.object(bot, "_is_exempt", return_value=False),
              patch.object(bot, "staff_level", return_value=0),
              patch.object(bot, "profanity_hit", return_value="شتيمة"),
              patch.object(bot, "_record_profanity_strike", return_value=1),
              patch.object(bot, "profanity_penalty", return_value=(10, False, "عشر دقائق", "10 minutes")),
              patch.object(bot, "get_role", return_value=None),
              patch.object(bot, "log_action", new=AsyncMock())):
            assert await bot.handle_profanity(message, member) is True
        reason = db.execute("SELECT reason FROM warnings").fetchone()[0]
        assert "مسح الرسالة" in reason
        assert "كتم عشر دقائق" in reason
        db.close()
    asyncio.run(run())


def test_profanity_record_admits_delete_and_mute_failures():
    """[R2] فشل المسح والكتم: التحذير والسجل والخاص يقولون فشل الإجراءات — لا نجاحًا زائفًا."""
    async def run():
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE warnings (guild_id INTEGER, user_id INTEGER, reason TEXT, "
                   "by_id INTEGER, created_at REAL)")
        db.execute("CREATE TABLE profanity_strikes (guild_id INTEGER, user_id INTEGER, "
                   "strikes INTEGER, last_offense REAL, PRIMARY KEY(guild_id, user_id))")
        guild = SimpleNamespace(id=5)
        member = Member(9)
        member.timeout = AsyncMock(side_effect=Exception("mute denied"))
        channel = SimpleNamespace(name="chat", mention="<#5>", send=AsyncMock())
        message = SimpleNamespace(guild=guild, channel=channel, content="كلام بذيء",
                                  delete=AsyncMock(side_effect=Exception("delete denied")))
        with (patch.object(bot, "_db", db),
              patch.object(bot, "_is_exempt", return_value=False),
              patch.object(bot, "staff_level", return_value=0),
              patch.object(bot, "profanity_hit", return_value="شتيمة"),
              patch.object(bot, "_record_profanity_strike", return_value=1),
              patch.object(bot, "profanity_penalty", return_value=(10, False, "عشر دقائق", "10 minutes")),
              patch.object(bot, "get_role", return_value=None),
              patch.object(bot, "log_action", new=AsyncMock()) as log_action):
            assert await bot.handle_profanity(message, member) is True
        reason = db.execute("SELECT reason FROM warnings").fetchone()[0]
        assert "فشلت كل الإجراءات التلقائية" in reason
        assert "مسح الرسالة" not in reason
        assert "كتم" not in reason.replace("كتم عشر دقائق", "")
        log_text = log_action.await_args.args[2]
        assert "تعذّر تطبيق الكتم تلقائيًا" in log_text
        dm_text = "\n".join(str(call.args[0]) for call in member.send.await_args_list)
        assert "تعذّر تطبيق الكتم تلقائيًا" in dm_text
        chat_text = "\n".join(str(call.args[0]) for call in channel.send.await_args_list)
        assert "تعذّر الكتم تلقائيًا" in chat_text
        db.close()
    asyncio.run(run())


# ══════════════════════ [R2] مسار السبام ══════════════════════

def _spam_message(member, *, ban_fails=False):
    guild = SimpleNamespace(id=6, ban=AsyncMock(side_effect=Exception("ban denied") if ban_fails else None))
    channel = SimpleNamespace(id=7, purge=AsyncMock(return_value=[]), send=AsyncMock())
    message = SimpleNamespace(guild=guild, channel=channel, content="<@1> <@2> <@3> <@4>",
                              mentions=[], role_mentions=[], mention_everyone=False,
                              id=8, delete=AsyncMock())
    message.author = member
    return message


def test_repeat_spam_logs_ban_when_it_succeeds():
    """الحظر الناجح يظل يوثَّق كحظر — السلوك السليم لا يتغير."""
    async def run():
        member = Member(10)
        message = _spam_message(member, ban_fails=False)
        now = time.time()
        with (patch.object(bot, "SPAM_BUF", {}), patch.object(bot, "_CROSS_CH_SPAM", {}),
              patch.object(bot, "_record_profanity_strike", new=AsyncMock(return_value=3)),
              patch.object(bot, "LOCKDOWN_ATTACKERS", {}),
              patch.object(bot, "_is_exempt", return_value=False),
              patch.object(bot, "staff_level", return_value=0),
              patch.object(bot, "_touch_lockdown", new=AsyncMock()),
              patch.object(bot, "log_action", new=AsyncMock()) as log_action,
              patch.object(bot, "start_lockdown", new=AsyncMock())):
            assert await bot.handle_spam(message, member) is True
        assert "اتحظر" in log_action.await_args.args[2]
    asyncio.run(run())


def test_repeat_spam_logs_fallback_timeout_when_ban_fails():
    """[R2] فشل الحظر: السجل يوثّق الكتم البديل، والعضو يتصله تصحيح بدل وعيد زائف."""
    async def run():
        member = Member(10)
        member.edit = AsyncMock()
        message = _spam_message(member, ban_fails=True)
        now = time.time()
        with (patch.object(bot, "SPAM_BUF", {}), patch.object(bot, "_CROSS_CH_SPAM", {}),
              patch.object(bot, "_record_profanity_strike", new=AsyncMock(return_value=3)),
              patch.object(bot, "LOCKDOWN_ATTACKERS", {}),
              patch.object(bot, "_is_exempt", return_value=False),
              patch.object(bot, "staff_level", return_value=0),
              patch.object(bot, "_touch_lockdown", new=AsyncMock()),
              patch.object(bot, "log_action", new=AsyncMock()) as log_action,
              patch.object(bot, "start_lockdown", new=AsyncMock())):
            assert await bot.handle_spam(message, member) is True
        member.edit.assert_awaited_once()
        assert member.edit.await_args.kwargs["timed_out_until"] is not None
        log_text = log_action.await_args.args[2]
        assert "فشل الحظر" in log_text
        assert "طُبّق كتم" in log_text
        dm_text = "\n".join(str(call.args[0]) for call in member.send.await_args_list)
        assert "طُبّق بدله كتم" in dm_text
    asyncio.run(run())


def test_first_spam_offense_logs_mute_failure():
    """[R2] أول مخالفة بفشل الكتم: الشات والسجل يطلبان مراجعة يدوية بدل إعلان كتم."""
    async def run():
        member = Member(11)
        member.edit = AsyncMock(side_effect=Exception("mute denied"))
        message = _spam_message(member, ban_fails=False)
        with (patch.object(bot, "SPAM_BUF", {}), patch.object(bot, "_CROSS_CH_SPAM", {}),
              patch.object(bot, "_record_profanity_strike", new=AsyncMock(return_value=1)),
              patch.object(bot, "LOCKDOWN_ATTACKERS", {}),
              patch.object(bot, "_is_exempt", return_value=False),
              patch.object(bot, "staff_level", return_value=0),
              patch.object(bot, "_touch_lockdown", new=AsyncMock()),
              patch.object(bot, "log_action", new=AsyncMock()) as log_action,
              patch.object(bot, "start_lockdown", new=AsyncMock())):
            assert await bot.handle_spam(message, member) is True
        log_text = log_action.await_args.args[2]
        assert "تعذّر تطبيق الكتم تلقائيًا" in log_text
        chat_text = "\n".join(str(call.args[0]) for call in message.channel.send.await_args_list)
        assert "تعذّر الكتم تلقائيًا" in chat_text
    asyncio.run(run())


# ══════════════════════ [R3] إغلاق صفقة المتجر ══════════════════════

def test_completed_deal_close_keeps_completed_status(db):
    """[R3] الإغلاق التشغيلي لا يمحو الحالة النهائية completed (أهلية التقييم [H13])."""
    async def run():
        guild, _, _, channel = guild_and_category()
        insert_deal(db, channel.id, status="completed")
        close = button(bot.DealTicketView(), "deal_close")
        admin = Member(8)
        i = interaction(guild, admin, channel)
        with (patch.object(bot, "_db", db), patch.object(bot.discord, "Member", Member),
              patch.object(bot, "staff_level", return_value=2),
              patch.object(bot, "log_action", new=AsyncMock()),
              patch.object(bot, "log_channel", new=AsyncMock(return_value=SimpleNamespace(send=AsyncMock()))),
              patch.object(bot.asyncio, "sleep", new=AsyncMock())):
            await close.callback(i)
        assert db.execute("SELECT status FROM shop_deals").fetchone() == ("completed",)
    asyncio.run(run())


def test_open_deal_close_sets_closed_and_deletes(db):
    """الصفقة المفتوحة تُغلق كما كانت — completed فقط هو المحفوظ."""
    async def run():
        guild, _, _, channel = guild_and_category()
        insert_deal(db, channel.id, status="open")
        close = button(bot.DealTicketView(), "deal_close")
        i = interaction(guild, Member(8), channel)
        with (patch.object(bot, "_db", db), patch.object(bot.discord, "Member", Member),
              patch.object(bot, "staff_level", return_value=2),
              patch.object(bot, "log_action", new=AsyncMock()),
              patch.object(bot, "log_channel", new=AsyncMock(return_value=SimpleNamespace(send=AsyncMock()))),
              patch.object(bot.asyncio, "sleep", new=AsyncMock())):
            await close.callback(i)
        channel.delete.assert_awaited_once()
        assert db.execute("SELECT status FROM shop_deals").fetchone() == ("closed",)
    asyncio.run(run())


def test_failed_channel_delete_warns_staff_and_stays_visible(db):
    """[R3] فشل حذف القناة: تحذير للإدارة في الخاص وسجل السيرفر — مش سطر كونسول بس."""
    async def run():
        guild, _, _, channel = guild_and_category()
        channel.delete = AsyncMock(side_effect=Exception("delete denied"))
        insert_deal(db, channel.id, status="open")
        close = button(bot.DealTicketView(), "deal_close")
        i = interaction(guild, Member(8), channel)
        with (patch.object(bot, "_db", db), patch.object(bot.discord, "Member", Member),
              patch.object(bot, "staff_level", return_value=2),
              patch.object(bot, "log_action", new=AsyncMock()) as log_action,
              patch.object(bot, "log_channel", new=AsyncMock(return_value=SimpleNamespace(send=AsyncMock()))),
              patch.object(bot.asyncio, "sleep", new=AsyncMock())):
            await close.callback(i)
        followup_text = "\n".join(str(call.args[0]) for call in i.followup.send.await_args_list)
        assert "تعذّر تأكيد حذف قناة" in followup_text
        log_texts = " ".join(str(call.args[2]) for call in log_action.await_args_list)
        assert "غير مؤكد" in log_texts
        assert db.execute("SELECT status FROM shop_deals").fetchone() == ("open",)
    asyncio.run(run())


def test_deal_transcript_ambiguous_send_is_not_retried(db):
    """An ambiguous send must not trigger a duplicate or channel deletion."""
    async def run():
        guild, _, _, channel = guild_and_category()
        log_ch = SimpleNamespace(send=AsyncMock(side_effect=[Exception("log denied"), None]))
        insert_deal(db, channel.id, status="open")
        close = button(bot.DealTicketView(), "deal_close")
        i = interaction(guild, Member(8), channel)
        with (patch.object(bot, "_db", db), patch.object(bot.discord, "Member", Member),
              patch.object(bot, "staff_level", return_value=2),
              patch.object(bot, "log_action", new=AsyncMock()),
              patch.object(bot, "log_channel", new=AsyncMock(return_value=log_ch)),
              patch.object(bot.asyncio, "sleep", new=AsyncMock())):
            await close.callback(i)
        assert log_ch.send.await_count == 1
        channel.delete.assert_not_awaited()
        assert db.execute("SELECT status FROM shop_deals").fetchone() == ("open",)
        assert db.execute("SELECT state FROM ticket_lifecycle").fetchone() == ("unknown",)
    asyncio.run(run())


# ══════════════════════ [R4] حذف الخدمة والحجز الجاري ══════════════════════

def _service_row(db, message_id=20):
    db.execute("INSERT INTO services (id,guild_id,seller_id,title,description,price,contact,message_id) "
               "VALUES (7,1,3,'test','description','10','contact',?)", (message_id,))
    db.commit()


def test_service_delete_blocked_while_deal_in_flight(db):
    """[R4] حجز صفقة قيد الإنشاء يمنع حذف الخدمة — الخدمة تبقى موجودة."""
    async def run():
        guild, _, _, _ = guild_and_category()
        _service_row(db)
        db.execute("INSERT INTO shop_service_attempts VALUES (1,7,?,0)",
                   ("a" * 32,))
        db.commit()
        message = SimpleNamespace(id=20, delete=AsyncMock(), edit=AsyncMock())
        i = interaction(guild, Member(3), message=message)
        with (patch.object(bot, "_db", db), patch.object(bot.discord, "Member", Member),
              patch.object(bot, "staff_level", return_value=0)):
            await button(bot.ServiceActionsView(), "svc_delete").callback(i)
        reply = i.response.send_message.await_args.args[0]
        assert "قيد الإنشاء" in reply
        assert db.execute("SELECT COUNT(*) FROM services").fetchone() == (1,)
        message.delete.assert_not_awaited()
    asyncio.run(run())


def test_service_delete_proceeds_without_in_flight_attempt(db):
    """لا حجز جاري: الحذف يعمل — والسلوك الموجود لا يتغير."""
    async def run():
        guild, _, _, _ = guild_and_category()
        _service_row(db)
        message = SimpleNamespace(id=20, delete=AsyncMock(), edit=AsyncMock())
        i = interaction(guild, Member(3), message=message)
        with (patch.object(bot, "_db", db), patch.object(bot.discord, "Member", Member),
              patch.object(bot, "staff_level", return_value=0)):
            await button(bot.ServiceActionsView(), "svc_delete").callback(i)
        assert i.response.send_message.await_args.args[0] == "🗑️ اتحذفت."
        assert db.execute("SELECT COUNT(*) FROM services").fetchone() == (0,)
        message.delete.assert_awaited_once()
    asyncio.run(run())


# ══════════════════════ [R5] بطاقة الخدمة الميتة ══════════════════════

def test_failed_card_delete_strips_buttons(db):
    """[R5] فشل حذف رسالة البطاقة: تُجرَّد أزرارها بدل ترك بطاقة بأزرار ميتة."""
    async def run():
        guild, _, _, _ = guild_and_category()
        _service_row(db)
        message = SimpleNamespace(id=20,
                                   delete=AsyncMock(side_effect=Exception("msg denied")),
                                   edit=AsyncMock())
        i = interaction(guild, Member(3), message=message)
        with (patch.object(bot, "_db", db), patch.object(bot.discord, "Member", Member),
              patch.object(bot, "staff_level", return_value=0)):
            await button(bot.ServiceActionsView(), "svc_delete").callback(i)
        assert db.execute("SELECT COUNT(*) FROM services").fetchone() == (0,)
        message.edit.assert_awaited_once()
        assert message.edit.await_args.kwargs.get("view", "missing") is None
    asyncio.run(run())
