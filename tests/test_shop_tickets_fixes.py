"""Focused regression tests for the audited shop/tickets fixes (H12, H13, H14,
M22, M23+I14, L30, I10) using disposable SQLite and Discord doubles only."""
import asyncio
import sqlite3
import zipfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest

import bot
from cogs import shop as shop_module
from cogs import tickets as tickets_module
from db import admin_reconciliation as reconcile
from db import ticket_lifecycle, ticket_ratings
from db.connection import open_shared


@pytest.fixture(autouse=True)
def _ticket_freeze_succeeds(monkeypatch):
    """[إصلاح تجميد التذكرة] نجاح التجميد يُحاكى لاختبارات سجل الإغلاق؛
    سلوك التجميد نفسه (التراجع عند الفشل) له اختبارات مخصصة."""
    monkeypatch.setattr(tickets_module, "freeze_ticket_writes",
                        AsyncMock(return_value={}))


@pytest.fixture
def db(tmp_path):
    path = tmp_path / 'synthetic-shop.sqlite'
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
        setup_db.executescript(Path('migrations/phase12_shop_control.sql').read_text())
        setup_db.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
    conn = open_shared(str(path))
    with patch.object(bot.C, 'DB_FILE', str(path)):
        yield conn
    conn.close()


class Member:
    def __init__(self, uid=2):
        self.id = uid
        self.display_name = f'member-{uid}'
        self.name = self.display_name
        self.mention = f'<@{uid}>'
        self.bot = False
        self.send = AsyncMock()


def interaction(guild, user=None, channel=None, message=None):
    return SimpleNamespace(guild=guild, guild_id=getattr(guild, 'id', None), user=user or Member(),
                           channel=channel, channel_id=getattr(channel, 'id', None), message=message,
                           response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(),
                                                    send_modal=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


def shop_guild():
    return SimpleNamespace(id=1, categories=[], default_role=object(), me=object(),
                           get_channel=lambda uid: None, get_member=lambda _: None,
                           text_channels=[], members=[])


def button(view, uid):
    return next(item for item in view.children if item.custom_id == uid)


def insert_deal(conn, channel_id, service_id=7, status='open', buyer_id=2, seller_id=3):
    conn.execute('INSERT INTO shop_deals (guild_id,channel_id,service_id,buyer_id,seller_id,status) '
                 'VALUES (1,?,?,?,?,?)', (channel_id, service_id, buyer_id, seller_id, status))
    conn.commit()


async def _async_iter(items):
    for item in items:
        yield item


# ─────────────────────── [H12] الصفقات المتنازع عليها ───────────────────────

def test_disputed_deal_completion_blocked_below_level_4(db):
    async def run():
        guild = shop_guild()
        insert_deal(db, 40, status='disputed')
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'log_action', new=AsyncMock()) as log_action):
            confirm = button(bot.DealTicketView(), 'deal_confirm')
            # المشتري وحده لا يُتمّ صفقة في نزاع.
            buyer = interaction(guild, Member(2), SimpleNamespace(id=40))
            await confirm.callback(buyer)
            assert buyer.response.send_message.await_args.kwargs['ephemeral']
            assert 'المستوى 4' in buyer.response.send_message.await_args.args[0]
            assert db.execute('SELECT status,buyer_ok,seller_ok FROM shop_deals').fetchone() == ('disputed', 0, 0)
            log_action.assert_not_awaited()
            # مشرف مستوى 3 مرفوض أيضًا.
            moderator = interaction(guild, Member(8), SimpleNamespace(id=40))
            with patch.object(bot, 'staff_level', return_value=3):
                await confirm.callback(moderator)
            assert db.execute('SELECT status FROM shop_deals').fetchone() == ('disputed',)
            log_action.assert_not_awaited()
            # إدارة مستوى 4+ تُتمّ الصفقة وتُسجّل التجاوز.
            chief = interaction(guild, Member(8), SimpleNamespace(id=40))
            with patch.object(bot, 'staff_level', return_value=4):
                await confirm.callback(chief)
            assert db.execute('SELECT status,buyer_ok,seller_ok FROM shop_deals').fetchone() == ('completed', 1, 1)
            assert not chief.response.send_message.await_args.kwargs.get('ephemeral', False)
            # [سياسة الرسائل] رد الإتمام ظاهر للطرفين لكنه ملزم بالتنظيف التلقائي (F-17).
            assert chief.response.send_message.await_args.kwargs.get('delete_after') == 120
            titles = ' '.join(str(call.args[1]) for call in log_action.await_args_list)
            assert 'نزاع' in titles
    asyncio.run(run())


def test_disputed_deal_close_blocked_below_level_4_and_logged(db):
    async def run():
        guild = shop_guild()
        insert_deal(db, 40, status='disputed')
        channel = SimpleNamespace(id=40, name='deal', delete=AsyncMock(),
                                  history=lambda **_: _async_iter([]))
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'log_action', new=AsyncMock()) as log_action,
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=SimpleNamespace(send=AsyncMock()))),
              patch.object(bot.asyncio, 'sleep', new=AsyncMock())):
            close = button(bot.DealTicketView(), 'deal_close')
            # المشتري لا يغلق صفقة في نزاع.
            buyer = interaction(guild, Member(2), channel)
            await close.callback(buyer)
            channel.delete.assert_not_awaited()
            assert db.execute('SELECT status FROM shop_deals').fetchone() == ('disputed',)
            # مشرف مستوى 2 مرفوض (كان يكفي المستوى 2 قبل الإصلاح).
            moderator = interaction(guild, Member(9), channel)
            with patch.object(bot, 'staff_level', return_value=2):
                await close.callback(moderator)
            assert 'المستوى 4' in moderator.response.send_message.await_args.args[0]
            assert db.execute('SELECT status FROM shop_deals').fetchone() == ('disputed',)
            log_action.assert_not_awaited()
            # إدارة مستوى 4+ تغلق وتُسجّل تجاوز الحماية في سجل العقوبات.
            chief = interaction(guild, Member(8), channel)
            with patch.object(bot, 'staff_level', return_value=4):
                await close.callback(chief)
            channel.delete.assert_awaited_once()
            assert db.execute('SELECT status FROM shop_deals').fetchone() == ('closed',)
            assert channel.id not in bot._CLOSING_CHANNELS
            titles = ' '.join(str(call.args[1]) for call in log_action.await_args_list)
            assert 'نزاع' in titles and 'المستوى 4' in titles
    asyncio.run(run())


# ─────────────── [M22.5] الصفقات بدون بائع محدد ───────────────

def test_sellerless_deal_completion_requires_staff_level_3(db):
    async def run():
        guild = shop_guild()
        insert_deal(db, 41, service_id=0, seller_id=0)
        confirm = button(bot.DealTicketView(), 'deal_confirm')
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'log_action', new=AsyncMock())):
            # تأكيد المشتري يُسجَّل لكن الإتمام يحتاج إدارة مستوى 3+.
            buyer = interaction(guild, Member(2), SimpleNamespace(id=41))
            await confirm.callback(buyer)
            assert db.execute('SELECT status,buyer_ok,seller_ok FROM shop_deals').fetchone() == ('open', 1, 0)
            assert 'المستوى 3' in buyer.response.send_message.await_args.args[0]
            # مشرف مستوى 2 يُرفض دون أي تغيير.
            staff_view = bot.DealTicketView()
            moderator = interaction(guild, Member(9), SimpleNamespace(id=41))
            with patch.object(bot, 'staff_level', return_value=2):
                await button(staff_view, 'deal_confirm').callback(moderator)
            assert moderator.response.send_message.await_args.kwargs['ephemeral']
            assert db.execute('SELECT status,buyer_ok,seller_ok FROM shop_deals').fetchone() == ('open', 1, 0)
            # إدارة مستوى 3 تُتمّ الصفقة.
            supervisor = interaction(guild, Member(10), SimpleNamespace(id=41))
            with patch.object(bot, 'staff_level', return_value=3):
                await button(staff_view, 'deal_confirm').callback(supervisor)
            assert db.execute('SELECT status,buyer_ok,seller_ok FROM shop_deals').fetchone() == ('completed', 1, 1)
    asyncio.run(run())


# ─────────────────────── [H13] التقييم بعد صفقة فعلية ───────────────────────

def test_vouch_stars_require_completed_deal_for_the_rater(db):
    async def run():
        guild = shop_guild()
        db.execute("INSERT INTO services (id,guild_id,seller_id,title,message_id,channel_id) "
                   "VALUES (7,1,3,'test',20,30)")
        insert_deal(db, 44, service_id=7, status='open', buyer_id=9, seller_id=3)
        view = bot.VouchStarsView(7, 3)
        with (patch.object(bot, '_db', db),
              patch.object(bot, '_update_vouch_footer', new=AsyncMock())):
            # لا صفقة للمُقيّم إطلاقًا.
            outsider = interaction(guild, Member(2))
            await type(view).pick(view, outsider, SimpleNamespace(values=['5']))
            assert outsider.response.send_message.await_args.kwargs['ephemeral']
            assert 'صفقة فعلية' in outsider.response.send_message.await_args.args[0]
            assert db.execute('SELECT COUNT(*) FROM vouches').fetchone() == (0,)
            # صفقة مفتوحة (غير مكتملة) لا تصلاح للتقييم.
            insert_deal(db, 45, service_id=7, status='open', buyer_id=2, seller_id=3)
            buyer = interaction(guild, Member(2))
            await type(view).pick(view, buyer, SimpleNamespace(values=['5']))
            assert db.execute('SELECT COUNT(*) FROM vouches').fetchone() == (0,)
            # بعد الإتمام يُحفظ التقييم ويعمل مفتاح vouches (guild, service, buyer).
            db.execute("UPDATE shop_deals SET status='completed' WHERE channel_id=45")
            db.commit()
            await type(view).pick(view, buyer, SimpleNamespace(values=['5']))
            assert db.execute('SELECT buyer_id,service_id,seller_id,stars FROM vouches').fetchall() \
                == [(2, 7, 3, 5)]
    asyncio.run(run())


# ─────────────────────── [M22] إنشاء وحذف الخدمات ───────────────────────

def publish_setup():
    channel = SimpleNamespace(id=30, name=bot.C.CH_SHOP, mention='<#30>',
                              send=AsyncMock(return_value=SimpleNamespace(id=20)))
    guild = shop_guild()
    guild.text_channels = [channel]
    return guild, channel


def filled_modal():
    modal = bot.ShopCreateModal()
    for label in (modal.title_f, modal.desc_f, modal.price_f, modal.contact_f):
        label.component._value = 'test'
    return modal


def test_service_creation_is_atomic_with_central_control_row(db):
    async def run():
        guild, channel = publish_setup()
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'member_level', return_value=(bot.C.SHOP_MIN_LEVEL, 5000)),
              patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot, 'profanity_hit', return_value=None),
              patch.object(bot, '_has_blocked_link', return_value=False),
              patch.object(bot, 'push_presence_alert')):
            modal = filled_modal()
            i = interaction(guild)
            await modal.on_submit(i)
            row = db.execute('SELECT seller_id,message_id,channel_id FROM services').fetchone()
            assert row == (2, 20, 30)
            # [M22.2] مسار التحكم المركزي: صف تحكم مفعّل مثل db/shop_control.create.
            assert db.execute('SELECT enabled,revision FROM shop_service_controls').fetchone() == (1, 1)
            assert channel.send.await_count == 1
            i.followup.send.assert_awaited_once()
            # A failed response may hide a successful send: retain the record
            # and control so an operator can reconcile it without an orphan.
            channel.send = AsyncMock(side_effect=OSError('synthetic publish failure'))
            modal = filled_modal()
            i = interaction(guild)
            await modal.on_submit(i)
            assert db.execute('SELECT COUNT(*) FROM services').fetchone() == (2,)
            assert db.execute('SELECT COUNT(*) FROM shop_service_controls').fetchone() == (2,)
            assert 'تعذّر تأكيد نشر الخدمة' in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_service_delete_refuses_open_deals_with_count(db):
    async def run():
        guild = shop_guild()
        db.execute("INSERT INTO services (id,guild_id,seller_id,title,message_id) VALUES (7,1,3,'test',20)")
        insert_deal(db, 44, service_id=7, status='open')
        insert_deal(db, 45, service_id=7, status='disputed')
        insert_deal(db, 46, service_id=7, status='completed')
        listing = SimpleNamespace(id=20, delete=AsyncMock())
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'staff_level', return_value=1)):
            seller = interaction(guild, Member(3), message=listing)
            await button(bot.ServiceActionsView(), 'svc_delete').callback(seller)
            assert seller.response.send_message.await_args.kwargs['ephemeral']
            assert '2 صفقة' in seller.response.send_message.await_args.args[0]
            assert db.execute('SELECT COUNT(*) FROM services').fetchone() == (1,)
            listing.delete.assert_not_awaited()
            # بعد إغلاق الصفقات المفتوحة والحذف يُسمح (المكتملة لا تمنع).
            db.execute("UPDATE shop_deals SET status='closed' "
                       "WHERE service_id=7 AND status IN ('open','disputed')")
            db.commit()
            await button(bot.ServiceActionsView(), 'svc_delete').callback(seller)
            assert db.execute('SELECT COUNT(*) FROM services').fetchone() == (0,)
            listing.delete.assert_awaited_once()
    asyncio.run(run())


# ─────────────── [M23 + I14] سجلات newest-500 مع المرفقات ───────────────

class FakeMessage:
    def __init__(self, minutes, content, urls=()):
        self.created_at = discord.utils.utcnow() + timedelta(minutes=minutes)
        self.author = f'user-{minutes}'
        self.content = content
        self.attachments = [SimpleNamespace(url=url, size=3, filename='proof.png',
                                            read=AsyncMock(return_value=b'img')) for url in urls]


class NewestFirstChannel:
    """يحاكي سلوك ديسكورد: history(oldest_first=False) يعيد الأحدث أولًا."""

    def __init__(self, messages):
        self.messages = messages
        self.calls = []

    async def history(self, *, limit, oldest_first):
        assert oldest_first is False
        self.calls.append(limit)
        for m in list(reversed(self.messages))[:limit]:
            yield m


@pytest.mark.parametrize('module', [shop_module, tickets_module])
def test_transcript_fetch_keeps_newest_messages_then_resorts(module):
    messages = [FakeMessage(i, f'msg-{i}') for i in range(8)]

    async def run():
        channel = NewestFirstChannel(messages)
        kept = await module._latest_transcript_messages(channel, limit=5)
        assert channel.calls == [5]
        assert [m.content for m in kept] == [f'msg-{i}' for i in range(3, 8)]
        # الحد الافتراضي يُقرأ من ثابت الوحدة عند الاستدعاء (قابل للاستبدال).
        with patch.object(module, 'TRANSCRIPT_MESSAGE_LIMIT', 3):
            channel = NewestFirstChannel(messages)
            kept = await module._latest_transcript_messages(channel)
            assert [m.content for m in kept] == ['msg-5', 'msg-6', 'msg-7']
    asyncio.run(run())


@pytest.mark.parametrize('module', [shop_module, tickets_module])
def test_transcript_lines_include_and_cap_attachment_urls(module):
    msg = FakeMessage(0, 'دليل الدفع', urls=[f'https://cdn.example/{i}.png' for i in range(12)])
    plain = FakeMessage(1, '', urls=[])
    lines = module._format_transcript_lines([msg, plain])
    assert lines[0].count('https://cdn.example/') == 10
    assert 'https://cdn.example/11.png' not in lines[0]
    assert lines[0].startswith('[') and 'دليل الدفع' in lines[0]
    assert '<embed>' in lines[1]


def test_ticket_close_transcript_saves_newest_messages_and_attachments(tmp_path):
    async def run():
        path = str(tmp_path / 'ticket-transcript.sqlite')
        with sqlite3.connect(path) as conn:
            conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
            conn.execute('CREATE TABLE vouches (guild_id INTEGER, service_id INTEGER, seller_id INTEGER, '
                         'buyer_id INTEGER, stars INTEGER, created_at REAL, '
                         'PRIMARY KEY (guild_id, service_id, buyer_id))')
        ticket_lifecycle.record_open(path, 1, 44, 2, 'support', opened_at=100)
        captured = {}

        async def capture_send(**kwargs):
            with zipfile.ZipFile(kwargs['file'].fp) as archive:
                captured['text'] = archive.read('transcript.txt').decode('utf-8')
                captured['attachments'] = [archive.read(name) for name in archive.namelist()
                                           if name.startswith('attachments/')]

        log_channel = SimpleNamespace(send=AsyncMock(side_effect=capture_send))
        messages = [FakeMessage(i, f'رسالة-{i}', urls=[f'https://cdn.example/proof-{i}.png'])
                    for i in range(3)]

        class Channel:
            id = 44
            name = 'synthetic-ticket'
            topic = 'ticket|2|support'

            def __init__(self):
                self.delete = AsyncMock()

            async def history(self, *, limit, oldest_first):
                assert oldest_first is False
                for m in list(reversed(messages))[:limit]:
                    yield m

        member, channel = Member(), Channel()
        guild = SimpleNamespace(id=1, name='Synthetic', default_role=SimpleNamespace(id=901),
                            get_member=lambda uid: member if uid == 2 else None)
        i = SimpleNamespace(guild=guild, user=member, channel=channel,
                            response=SimpleNamespace(send_message=AsyncMock()))
        close_button = next(item for item in bot.TicketCloseView().children
                            if item.custom_id == 'ticket_close')
        with (patch.object(bot.C, 'DB_FILE', path),
              patch.object(bot.C, 'TICKET_FEEDBACK_ENABLED', False),
              patch.object(tickets_module, 'TRANSCRIPT_MESSAGE_LIMIT', 3),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=log_channel)),
              patch.object(bot.asyncio, 'sleep', new=AsyncMock())):
            await close_button.callback(i)
        channel.delete.assert_awaited_once()
        content = captured['text']
        # Exactly-at-limit histories must be saved in full.
        assert all(f'رسالة-{i}' in content for i in range(3))
        # [I14] روابط المرفقات محفوظة نصيًا قبل حذف القناة.
        assert 'https://cdn.example/proof-2.png' in content
        assert captured['attachments'] == [b'img', b'img', b'img']
        assert ticket_lifecycle.read_ticket(path, 1, 44)[4] == 'closed'
    asyncio.run(run())


def test_deal_close_saves_transcript_before_marking_deal_closed(db):
    async def run():
        guild = shop_guild()
        insert_deal(db, 44)
        captured = {}

        async def capture_send(**kwargs):
            # [M22] الحفظ يجب أن يحدث قبل تسجيل إغلاق الصفقة في قاعدة البيانات.
            assert db.execute('SELECT status FROM shop_deals WHERE channel_id=44').fetchone() == ('open',)
            with zipfile.ZipFile(kwargs['file'].fp) as archive:
                captured['text'] = archive.read('transcript.txt').decode('utf-8')

        log_channel = SimpleNamespace(send=AsyncMock(side_effect=capture_send))
        messages = [FakeMessage(0, 'msg-0'), FakeMessage(1, 'msg-1'), FakeMessage(2, 'msg-2')]
        channel = SimpleNamespace(id=44, name='deal-44', delete=AsyncMock(),
                                  history=lambda **_: _async_iter(list(reversed(messages))))
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=log_channel)),
              patch.object(bot, 'log_action', new=AsyncMock()),
              patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot.C, 'TICKET_FEEDBACK_ENABLED', False),
              patch.object(bot.asyncio, 'sleep', new=AsyncMock())):
            buyer = interaction(guild, Member(2), channel)
            await button(bot.DealTicketView(), 'deal_close').callback(buyer)
        channel.delete.assert_awaited_once()
        content = captured['text']
        assert 'msg-0' in content and 'msg-2' in content
        assert db.execute('SELECT status FROM shop_deals WHERE channel_id=44').fetchone() == ('closed',)
        assert ticket_lifecycle.read_ticket(bot.C.DB_FILE, 1, 44)[4] == 'closed'
    asyncio.run(run())


# ─────────────────────── [H14] تسوية الحالات العالقة ───────────────────────

def test_settle_stuck_resolves_interrupted_close_after_min_age(tmp_path):
    path = str(tmp_path / 'stuck.sqlite')
    with sqlite3.connect(path) as conn:
        conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
    # مسار 'unknown': إغلاق انقطع بعد فشل الحذف → تسوية إلى 'closed' بعد الحد الأدنى.
    ticket_lifecycle.record_open(path, 1, 44, 2, 'support', opened_at=100)
    assert ticket_lifecycle.begin_close(path, 1, 44, 2, 'support', attempted_at=1000)
    ticket_lifecycle.finish_close(path, 1, 44, deleted=False, closed_at=1100)
    with pytest.raises(ticket_lifecycle.TicketLifecycleConflict):
        ticket_lifecycle.settle_stuck(path, 1, 44, 8, 'closed', now=1100)
    assert ticket_lifecycle.settle_stuck(path, 1, 44, 8, 'closed', now=1000 + ticket_lifecycle.STUCK_MIN_AGE)
    assert ticket_lifecycle.read_ticket(path, 1, 44)[4] == 'closed'
    # Idempotency: السجل لم يعد عالقًا، فالتسوية الثانية ترفض.
    with pytest.raises(ticket_lifecycle.TicketLifecycleConflict):
        ticket_lifecycle.settle_stuck(path, 1, 44, 8, 'closed', now=1000 + ticket_lifecycle.STUCK_MIN_AGE + 60)
    # مسار 'closing': عملية إغلاق انقطعت → رجوع إلى 'open' ثم إغلاق طبيعي من جديد.
    ticket_lifecycle.record_open(path, 1, 45, 3, 'deal', opened_at=100)
    assert ticket_lifecycle.begin_close(path, 1, 45, 3, 'deal', attempted_at=2000)
    with pytest.raises(ticket_lifecycle.TicketLifecycleConflict):
        ticket_lifecycle.settle_stuck(path, 1, 45, 8, 'open', now=2001)
    assert ticket_lifecycle.settle_stuck(path, 1, 45, 8, 'open', now=2000 + ticket_lifecycle.STUCK_MIN_AGE)
    record = ticket_lifecycle.read_ticket(path, 1, 45)
    assert record[4] == 'open'
    assert ticket_lifecycle.begin_close(path, 1, 45, 3, 'deal', attempted_at=4000)
    # سجل مغلق (غير عالق) يُرفض، وaction غير معروف يُرفض أيضًا.
    with pytest.raises(ticket_lifecycle.TicketLifecycleConflict):
        ticket_lifecycle.settle_stuck(path, 1, 44, 8, 'closed', now=5000)
    with pytest.raises(ValueError):
        ticket_lifecycle.settle_stuck(path, 1, 45, 8, 'deleted', now=5000)


def test_admin_reconciliation_settles_stuck_ticket_lifecycle(tmp_path):
    path = str(tmp_path / 'reconcile.sqlite')
    with sqlite3.connect(path) as conn:
        # مخطط تدقيق موسّع (يعترف بـ ticket_lifecycle) — تعديل المخطط يتطلب proposal خارج النطاق.
        conn.executescript('''
            CREATE TABLE admin_reconciliation_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
                actor_id INTEGER NOT NULL, record_type TEXT NOT NULL CHECK (
                    record_type IN ('mvp', 'outbox', 'shop', 'ticket_lifecycle')),
                record_key TEXT NOT NULL, attempt_id TEXT NOT NULL,
                action TEXT NOT NULL CHECK (action IN ('confirm', 'fail', 'release')),
                message_id INTEGER, reason TEXT NOT NULL, evidence TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (guild_id, record_type, record_key, attempt_id));
        ''')
        conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
    ticket_lifecycle.record_open(path, 1, 44, 2, 'support', opened_at=100)
    assert ticket_lifecycle.begin_close(path, 1, 44, 2, 'support', attempted_at=1000)
    key = (44, 'support')
    snapshot = reconcile.read(path, 1, 'ticket_lifecycle', key)
    assert snapshot[:3] == (2, 'support', 'closing')
    reconcile.settle(path, 1, 123, 'ticket_lifecycle', key, snapshot, 'confirm',
                     'verified channel deleted', 'CASE-44', message_id=99, now=1100)
    assert ticket_lifecycle.read_ticket(path, 1, 44)[4] == 'closed'
    with sqlite3.connect(path) as conn:
        row = conn.execute('SELECT actor_id,record_type,action,message_id FROM '
                           'admin_reconciliation_audit').fetchone()
        assert row == (123, 'ticket_lifecycle', 'confirm', 99)
    # fail يعيد السجل إلى 'open' لقناة ما زالت موجودة.
    ticket_lifecycle.record_open(path, 1, 45, 3, 'deal', opened_at=100)
    assert ticket_lifecycle.begin_close(path, 1, 45, 3, 'deal', attempted_at=1000)
    key = (45, 'deal')
    snapshot = reconcile.read(path, 1, 'ticket_lifecycle', key)
    reconcile.settle(path, 1, 123, 'ticket_lifecycle', key, snapshot, 'fail',
                     'channel still exists', 'CASE-45', now=1100)
    record = ticket_lifecycle.read_ticket(path, 1, 45)
    assert record[4] == 'open'
    # السجلات العالقة تظهر في قائمة المعاينة الجديدة (فارغة بعد التسوية).
    assert reconcile.pending_tickets(path, 1) == ([], False)


def test_admin_reconciliation_fails_closed_on_unmodified_audit_schema(tmp_path):
    path = str(tmp_path / 'strict.sqlite')
    with sqlite3.connect(path) as conn:
        conn.executescript(Path('migrations/phase13_admin_reconciliation.sql').read_text())
        conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
    ticket_lifecycle.record_open(path, 1, 44, 2, 'support', opened_at=100)
    assert ticket_lifecycle.begin_close(path, 1, 44, 2, 'support', attempted_at=1000)
    key = (44, 'support')
    snapshot = reconcile.read(path, 1, 'ticket_lifecycle', key)
    with pytest.raises(reconcile.Conflict, match='Audit schema does not admit'):
        reconcile.settle(path, 1, 123, 'ticket_lifecycle', key, snapshot, 'confirm',
                         'verified channel deleted', 'CASE-44', message_id=99, now=1100)
    assert reconcile.read(path, 1, 'ticket_lifecycle', key) == snapshot


# ─────────────────────── [I10] تقييم الصفقات المخصصة ───────────────────────

def test_custom_deal_rating_request_keys_by_ticket_channel(tmp_path):
    path = str(tmp_path / 'custom-deal-rating.sqlite')
    with sqlite3.connect(path) as conn:
        conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
        conn.execute('CREATE TABLE vouches (guild_id INTEGER, service_id INTEGER, seller_id INTEGER, '
                     'buyer_id INTEGER, stars INTEGER, created_at REAL, '
                     'PRIMARY KEY (guild_id, service_id, buyer_id))')
    ticket_lifecycle.record_open(path, 1, 50, 2, 'deal', opened_at=100)
    assert ticket_lifecycle.begin_close(path, 1, 50, 2, 'deal', attempted_at=120)
    ticket_lifecycle.finish_close(path, 1, 50, deleted=True, closed_at=150)
    # صفقة مخصصة (service_id=0) حتى مع بائع معروف: تُخزَّن على نطاق التذكرة السالب.
    token = ticket_ratings.create_request(path, 1, 50, 2, 0, 5, created_at=200, expires_at=300)
    assert token
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT service_id,seller_id,state FROM ticket_rating_requests').fetchone() \
            == (-50, 0, 'reserved')
    # دعوة واحدة لكل تذكرة (UNIQUE guild, channel, user).
    assert ticket_ratings.create_request(path, 1, 50, 2, 0, 5, created_at=200, expires_at=300) is None
    ticket_ratings.mark_sent(path, token, 777)
    assert ticket_ratings.submit(path, 777, 2, 4, submitted_at=250) == 'submitted'
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT guild_id,service_id,seller_id,buyer_id,stars FROM vouches').fetchone() \
            == (1, -50, 0, 2, 4)
    # تقييم خدمة حقيقية ما زال يُخزَّن على معرّف الخدمة الموجب كما هو.
    ticket_lifecycle.record_open(path, 1, 51, 3, 'deal', opened_at=100)
    assert ticket_lifecycle.begin_close(path, 1, 51, 3, 'deal', attempted_at=120)
    ticket_lifecycle.finish_close(path, 1, 51, deleted=True, closed_at=150)
    token = ticket_ratings.create_request(path, 1, 51, 3, 7, 9, created_at=200, expires_at=300)
    assert token
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT service_id,seller_id FROM ticket_rating_requests '
                            'WHERE channel_id=51').fetchone() == (7, 9)


@pytest.mark.parametrize('mode', ['missing', 'send-fails'])
def test_deal_close_preserves_channel_and_unknown_lifecycle_if_transcript_not_confirmed(db, mode):
    async def run():
        guild = shop_guild()
        insert_deal(db, 44)
        ch = SimpleNamespace(id=44, name='deal', delete=AsyncMock(),
                             history=lambda **_: _async_iter([]))
        log_ch = None if mode == 'missing' else SimpleNamespace(
            send=AsyncMock(side_effect=OSError('simulated network error')))
        i = interaction(guild, Member(8), ch)
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'staff_level', return_value=2),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=log_ch)),
              patch.object(bot.asyncio, 'sleep', new=AsyncMock())):
            await button(bot.DealTicketView(), 'deal_close').callback(i)
        ch.delete.assert_not_awaited()
        assert db.execute('SELECT status FROM shop_deals').fetchone() == ('open',)
        assert ticket_lifecycle.read_ticket(bot.C.DB_FILE, 1, 44)[4] == 'unknown'
        assert 'لم تُحذف القناة' in i.followup.send.await_args.args[0]
    asyncio.run(run())


@pytest.mark.parametrize('mode', ['missing', 'send-fails'])
def test_ticket_close_preserves_channel_and_unknown_lifecycle_if_transcript_not_confirmed(tmp_path, mode):
    async def run():
        path = str(tmp_path / 'ticket.sqlite')
        with sqlite3.connect(path) as conn:
            conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
        ticket_lifecycle.record_open(path, 1, 44, 2, 'support', opened_at=100)
        ch = SimpleNamespace(id=44, name='ticket', topic='ticket|2|support',
                             delete=AsyncMock(), history=lambda **_: _async_iter([]))
        member = Member(2)
        guild = SimpleNamespace(id=1, default_role=SimpleNamespace(id=901),
                            get_member=lambda uid: member if uid == 2 else None)
        i = interaction(guild, member, ch)
        log_ch = None if mode == 'missing' else SimpleNamespace(
            send=AsyncMock(side_effect=OSError('simulated network error')))
        with (patch.object(bot.C, 'DB_FILE', path),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=log_ch)),
              patch.object(bot.asyncio, 'sleep', new=AsyncMock())):
            await button(bot.TicketCloseView(), 'ticket_close').callback(i)
        ch.delete.assert_not_awaited()
        assert ticket_lifecycle.read_ticket(path, 1, 44)[4] == 'unknown'
        assert 'لم تُحذف القناة' in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_deal_confirmation_does_not_overwrite_newer_confirmation_or_dispute(db):
    async def run():
        guild = shop_guild()
        insert_deal(db, 44)
        channel = SimpleNamespace(id=44)
        view = bot.DealTicketView()
        stale = (1, 7, 2, 3, 'open', 0, 0)
        db.execute("UPDATE shop_deals SET status='disputed',seller_ok=1 WHERE id=1")
        db.commit()
        i = interaction(guild, Member(2), channel)
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'staff_level', return_value=0),
              patch.object(view, '_deal', return_value=stale)):
            await button(view, 'deal_confirm').callback(i)
        assert db.execute('SELECT status,buyer_ok,seller_ok FROM shop_deals').fetchone() == ('disputed', 0, 1)
        assert 'تغيّرت حالة الصفقة' in i.response.send_message.await_args.args[0]
    asyncio.run(run())


def test_deal_lifecycle_error_aborts_before_transcript_and_delete(db):
    async def run():
        guild = shop_guild()
        insert_deal(db, 44)
        ch = SimpleNamespace(id=44, name='deal', delete=AsyncMock(),
                             history=lambda **_: _async_iter([]))
        i = interaction(guild, Member(2), ch)
        log_channel = AsyncMock()
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot, 'log_channel', log_channel),
              patch.object(ticket_lifecycle, 'begin_close', side_effect=sqlite3.OperationalError('busy'))):
            await button(bot.DealTicketView(), 'deal_close').callback(i)
        ch.delete.assert_not_awaited()
        log_channel.assert_not_awaited()
        assert db.execute('SELECT status FROM shop_deals').fetchone() == ('open',)
        assert 'لم تُحذف القناة' in i.response.send_message.await_args.args[0]
    asyncio.run(run())


def test_ticket_lifecycle_error_aborts_before_transcript_and_delete(tmp_path):
    async def run():
        path = str(tmp_path / 'ticket.sqlite')
        with sqlite3.connect(path) as conn:
            conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
        ticket_lifecycle.record_open(path, 1, 44, 2, 'support', opened_at=100)
        ch = SimpleNamespace(id=44, name='ticket', topic='ticket|2|support',
                             delete=AsyncMock(), history=lambda **_: _async_iter([]))
        member = Member(2)
        guild = SimpleNamespace(id=1, default_role=SimpleNamespace(id=901),
                            get_member=lambda uid: member if uid == 2 else None)
        i = interaction(guild, member, ch)
        log_channel = AsyncMock()
        with (patch.object(bot.C, 'DB_FILE', path), patch.object(bot, 'log_channel', log_channel),
              patch.object(ticket_lifecycle, 'begin_close', side_effect=sqlite3.OperationalError('busy'))):
            await button(bot.TicketCloseView(), 'ticket_close').callback(i)
        ch.delete.assert_not_awaited()
        log_channel.assert_not_awaited()
        assert ticket_lifecycle.read_ticket(path, 1, 44)[4] == 'open'
        assert 'لم تُحذف القناة' in i.response.send_message.await_args.args[0]
    asyncio.run(run())


@pytest.mark.parametrize('module', [shop_module, tickets_module])
def test_complete_transcript_rejects_histories_over_limit(module):
    async def run():
        # [إصلاح البند 13] السقف المرفوض هو الإجمالي (رسائل الجزء × الأجزاء).
        with patch.object(module, 'TRANSCRIPT_TOTAL_MESSAGES', 2):
            exact = NewestFirstChannel([FakeMessage(i, str(i)) for i in range(2)])
            assert [m.content for m in await module._complete_transcript_messages(exact)] == ['0', '1']
            over = NewestFirstChannel([FakeMessage(i, str(i)) for i in range(3)])
            with pytest.raises(ValueError, match='manual archival'):
                await module._complete_transcript_messages(over)
            assert over.calls == [3]
    asyncio.run(run())


def test_ticket_close_retains_channel_when_history_exceeds_limit(tmp_path):
    async def run():
        path = str(tmp_path / 'ticket.sqlite')
        with sqlite3.connect(path) as conn:
            conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
        ticket_lifecycle.record_open(path, 1, 44, 2, 'support', opened_at=100)
        ch = NewestFirstChannel([FakeMessage(i, str(i)) for i in range(3)])
        ch.id, ch.name, ch.topic, ch.delete = 44, 'ticket', 'ticket|2|support', AsyncMock()
        member = Member(2)
        guild = SimpleNamespace(id=1, default_role=SimpleNamespace(id=901),
                            get_member=lambda uid: member if uid == 2 else None)
        i = interaction(guild, member, ch)
        log_channel = AsyncMock()
        with (patch.object(bot.C, 'DB_FILE', path), patch.object(bot, 'log_channel', log_channel),
              patch.object(tickets_module, 'TRANSCRIPT_TOTAL_MESSAGES', 2)):
            await button(bot.TicketCloseView(), 'ticket_close').callback(i)
        ch.delete.assert_not_awaited()
        log_channel.assert_not_awaited()
        assert ticket_lifecycle.read_ticket(path, 1, 44)[4] == 'unknown'
    asyncio.run(run())


def test_deal_close_retains_channel_when_history_exceeds_limit(db):
    async def run():
        guild = shop_guild()
        insert_deal(db, 44)
        ch = NewestFirstChannel([FakeMessage(i, str(i)) for i in range(3)])
        ch.id, ch.name, ch.delete = 44, 'deal', AsyncMock()
        i = interaction(guild, Member(2), ch)
        log_channel = AsyncMock()
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'staff_level', return_value=1), patch.object(bot, 'log_channel', log_channel),
              patch.object(shop_module, 'TRANSCRIPT_TOTAL_MESSAGES', 2)):
            await button(bot.DealTicketView(), 'deal_close').callback(i)
        ch.delete.assert_not_awaited()
        log_channel.assert_not_awaited()
        assert db.execute('SELECT status FROM shop_deals').fetchone() == ('open',)
        assert ticket_lifecycle.read_ticket(bot.C.DB_FILE, 1, 44)[4] == 'unknown'
    asyncio.run(run())


@pytest.mark.parametrize('kind', ['ticket', 'deal'])
def test_close_retains_channel_when_attachment_cannot_be_archived(tmp_path, db, kind):
    async def run():
        guild = shop_guild()
        member = Member(2)
        msg = FakeMessage(0, 'proof', urls=['https://cdn.example/proof.png'])
        msg.attachments[0].read.side_effect = OSError('unavailable')
        ch = NewestFirstChannel([msg])
        ch.id, ch.name, ch.topic, ch.delete = 44, 'evidence', 'ticket|2|support', AsyncMock()
        i = interaction(guild, member, ch)
        log_channel = SimpleNamespace(send=AsyncMock())
        if kind == 'ticket':
            ticket_lifecycle.record_open(bot.C.DB_FILE, 1, 44, 2, 'support', opened_at=100)
            view, button_id = bot.TicketCloseView(), 'ticket_close'
        else:
            insert_deal(db, 44)
            view, button_id = bot.DealTicketView(), 'deal_close'
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=log_channel))):
            await button(view, button_id).callback(i)
        ch.delete.assert_not_awaited()
        log_channel.send.assert_not_awaited()
        assert ticket_lifecycle.read_ticket(bot.C.DB_FILE, 1, 44)[4] == 'unknown'
        if kind == 'deal':
            assert db.execute('SELECT status FROM shop_deals').fetchone() == ('open',)
    asyncio.run(run())
