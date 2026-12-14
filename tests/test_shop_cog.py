"""Offline shop/deal regression tests using disposable SQLite and Discord doubles."""
import asyncio
import sqlite3
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

import bot
from cogs.shop import Shop
from db.connection import open_shared


class Member:
    def __init__(self, uid=2):
        self.id = uid
        self.display_name = f'member-{uid}'
        self.name = self.display_name
        self.mention = f'<@{uid}>'
        self.bot = False
        self.send = AsyncMock()


class Channel:
    def __init__(self, uid=50):
        self.id = uid
        self.name = 'synthetic-deal'
        self.mention = f'<#{uid}>'
        self.send = AsyncMock()
        self.delete = AsyncMock()

    async def history(self, **kwargs):
        if False:
            yield None


@pytest.fixture
def db(tmp_path):
    path = tmp_path / 'synthetic.sqlite'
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


def lock_asserting_runner():
    real_run_serialized = bot.connection.run_serialized

    def run_serialized(db, operation, *args, **kwargs):
        def checked(connection, *callback_args, **callback_kwargs):
            assert connection._operation_lock._is_owned()
            return operation(connection, *callback_args, **callback_kwargs)
        return real_run_serialized(db, checked, *args, **kwargs)

    return run_serialized


def guild_and_category():
    channel = Channel()
    category = SimpleNamespace(name=bot.C.CAT_SHOP, create_text_channel=AsyncMock(return_value=channel))
    visible = {}
    guild = SimpleNamespace(id=1, categories=[category], default_role=object(), me=object(),
                            get_channel=lambda uid: visible.get(uid), get_member=lambda _: None,
                            text_channels=[], members=[])
    return guild, category, visible, channel


def interaction(guild, user=None, channel=None, message=None):
    return SimpleNamespace(guild=guild, guild_id=guild.id, user=user or Member(), channel=channel,
                           channel_id=getattr(channel, 'id', None), message=message,
                           response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(),
                                                    send_modal=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


def insert_deal(conn, channel_id, service_id=7, status='open', buyer_id=2, seller_id=3):
    conn.execute('INSERT INTO shop_deals (guild_id,channel_id,service_id,buyer_id,seller_id,status) '
                 'VALUES (1,?,?,?,?,?)', (channel_id, service_id, buyer_id, seller_id, status))
    conn.commit()


def create(i, service_id=7):
    if service_id:
        bot._db.execute("INSERT OR IGNORE INTO services (id,guild_id,seller_id,title,description,price,contact,created_at) "
                        "VALUES (?,1,3,'test','description','10','contact',0)", (service_id,))
        bot._db.commit()
    from db import shop_control
    snapshot = shop_control.read(bot.C.DB_FILE, i.guild.id, service_id) if service_id else None
    return bot._create_deal_ticket(i, seller=None, seller_label='unknown', service_id=service_id,
                                   service_title='test', details='details', price='10',
                                   expected_service=snapshot)


def button(view, uid):
    return next(item for item in view.children if item.custom_id == uid)


def test_shop_cog_registration_ids_and_safe_bases():
    async def run():
        instance = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        cog = bot._shop_subsystem
        try:
            await instance.add_cog(cog)
            assert instance.get_cog('Shop') is cog
            cog.register_persistent_views(instance)
            views = instance.persistent_views
            assert {frozenset(x.custom_id for x in v.children) for v in views} == {
                frozenset({'shop_create', 'shop_deal', 'shop_service_lookup', 'shop_mine'}),
                frozenset({'svc_deal', 'svc_contact', 'svc_vouch', 'svc_delete'}),
                frozenset({'deal_confirm', 'deal_dispute', 'deal_close'}),
            }
            assert all(v.is_persistent() and isinstance(v, bot._SafeView) for v in views)
            assert all(cls.__module__ == 'cogs.shop' for cls in
                       (bot.ShopPanelView, bot.ServiceActionsView, bot.DealTicketView, bot.VouchStarsView))
            assert isinstance(bot.TicketDealModal(), bot._SafeModal)
            assert isinstance(bot.ServiceDealModal(1, 2, 'a', 'b'), bot._SafeModal)
            assert isinstance(bot.ShopCreateModal(), bot._SafeModal)
            assert isinstance(bot.VouchStarsView(1, 2), bot._SafeView)
        finally:
            await instance.close()
    asyncio.run(run())


@pytest.mark.parametrize('status', ['open', 'disputed'])
def test_existing_live_service_deal_is_not_duplicated(db, status):
    async def run():
        guild, category, visible, _ = guild_and_category()
        insert_deal(db, 40, status=status)
        visible[40] = Channel(40)
        i = interaction(guild)
        with patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member):
            await create(i)
        category.create_text_channel.assert_not_awaited()
        assert 'مفتوحة بالفعل' in i.followup.send.await_args.args[0]
        assert db.execute('SELECT status FROM shop_deals').fetchall() == [(status,)]
        assert ('deal', 1, 2) not in bot._USER_CREATE_INFLIGHT
    asyncio.run(run())


def test_max_open_deals_limit_includes_disputed(db):
    async def run():
        guild, category, visible, _ = guild_and_category()
        with patch.object(bot.C, 'SHOP_MAX_OPEN_DEALS', 2):
            insert_deal(db, 40, service_id=8)
            insert_deal(db, 41, service_id=9, status='disputed')
            visible.update({40: Channel(40), 41: Channel(41)})
            i = interaction(guild)
            with patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member):
                await create(i)
            category.create_text_channel.assert_not_awaited()
            assert 'تذاكر صفقات مفتوحة' in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_confirmed_missing_channels_are_closed_before_new_deal(db):
    """[H6] الغياب بيتأكد بـfetch_channel (NotFound مؤكد) قبل إغلاق الصفقة المفتوحة."""
    async def run():
        guild, category, visible, channel = guild_and_category()
        insert_deal(db, 40, status='disputed')
        guild.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(), None))
        i = interaction(guild)
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'ov', return_value=object()), patch.object(bot, 'staff_ows', return_value={}),
              patch.object(bot, 'log_action', new=AsyncMock())):
            await create(i)
        assert db.execute('SELECT channel_id,status FROM shop_deals ORDER BY id').fetchall() == [(40, 'closed'), (50, 'open')]
        category.create_text_channel.assert_awaited_once()
        assert category.create_text_channel.await_args.kwargs['topic'] == 'deal|2|0|7'
        assert isinstance(channel.send.await_args.kwargs['view'], bot.DealTicketView)
        assert not visible
    asyncio.run(run())


def test_uncertain_fetch_keeps_deals_open_and_blocks_new_deal(db):
    """نتيجة الغياب المجهولة (خطأ شبكة) تُبقي الصفقة مفتوحة وتُحسب ضمن الحد."""
    async def run():
        guild, category, _, _ = guild_and_category()
        insert_deal(db, 40, service_id=9, status='disputed')
        insert_deal(db, 41, service_id=9, status='disputed')
        guild.fetch_channel = AsyncMock(side_effect=discord.HTTPException(MagicMock(), 'boom'))
        i = interaction(guild)
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'ov', return_value=object()), patch.object(bot, 'staff_ows', return_value={}),
              patch.object(bot, 'log_action', new=AsyncMock())):
            await create(i)
        assert db.execute('SELECT channel_id,status FROM shop_deals ORDER BY id').fetchall() == [
            (40, 'disputed'), (41, 'disputed')]
        category.create_text_channel.assert_not_awaited()
        assert 'تذاكر صفقات مفتوحة' in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_concurrent_deal_creation_rejected_in_process(db):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        guild, category, _, channel = guild_and_category()
        async def create_channel(*args, **kwargs):
            entered.set()
            await release.wait()
            return channel
        category.create_text_channel = AsyncMock(side_effect=create_channel)
        a, b = interaction(guild), interaction(guild)
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'ov', return_value=object()), patch.object(bot, 'staff_ows', return_value={}),
              patch.object(bot, 'log_action', new=AsyncMock())):
            first = asyncio.create_task(create(a))
            try:
                await entered.wait()
                await create(b)
                assert 'بالفعل' in b.response.send_message.await_args.args[0]
                category.create_text_channel.assert_awaited_once()
            finally:
                release.set()
                await first
        assert ('deal', 1, 2) not in bot._USER_CREATE_INFLIGHT
        assert db.execute('SELECT COUNT(*) FROM shop_deals').fetchone() == (1,)
    asyncio.run(run())


def test_dispute_only_staff_can_close_then_records_and_deletes(db):
    async def run():
        guild, _, _, channel = guild_and_category()
        insert_deal(db, channel.id)
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'staff_level',
                           side_effect=lambda m: 4 if m.id == 8 else (2 if m.id == 6 else 1)),
              patch.object(bot, 'log_action', new=AsyncMock()),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=SimpleNamespace(send=AsyncMock()))),
              patch.object(bot.asyncio, 'sleep', new=AsyncMock())):
            buyer = interaction(guild, Member(2), channel)
            await button(bot.DealTicketView(), 'deal_dispute').callback(buyer)
            assert db.execute('SELECT status FROM shop_deals').fetchone() == ('disputed',)
            blocked = interaction(guild, Member(2), channel)
            await button(bot.DealTicketView(), 'deal_close').callback(blocked)
            channel.delete.assert_not_awaited()
            assert db.execute('SELECT status FROM shop_deals').fetchone() == ('disputed',)
            # [H12] الإغلاق أثناء النزاع يتطلب المستوى 4: مستوى 2 يُرفض، والمستوى 4 يسجل تجاوزًا.
            mid_staff = interaction(guild, Member(6), channel)
            await button(bot.DealTicketView(), 'deal_close').callback(mid_staff)
            channel.delete.assert_not_awaited()
            assert db.execute('SELECT status FROM shop_deals').fetchone() == ('disputed',)
            assert 'المستوى 4' in mid_staff.response.send_message.await_args.args[0]
            admin = interaction(guild, Member(8), channel)
            await button(bot.DealTicketView(), 'deal_close').callback(admin)
            channel.delete.assert_awaited_once()
            assert db.execute('SELECT status FROM shop_deals').fetchone() == ('closed',)
            assert channel.id not in bot._CLOSING_CHANNELS
            titles = ' '.join(str(call.args[1]) for call in bot.log_action.await_args_list)
            assert 'نزاع' in titles and 'المستوى 4' in titles
    asyncio.run(run())


def test_confirmed_deal_close_records_lifecycle_then_sends_one_private_rating(db):
    async def run():
        guild, _, _, channel = guild_and_category()
        guild.name = 'Synthetic'
        buyer = Member(2)
        buyer.send.return_value = SimpleNamespace(id=955)
        guild.get_member = lambda user_id: buyer if user_id == buyer.id else None
        insert_deal(db, channel.id)
        close = button(bot.DealTicketView(), 'deal_close')
        admin = Member(8)
        i = interaction(guild, admin, channel)
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'staff_level', return_value=2), patch.object(bot, 'log_action', new=AsyncMock()),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=SimpleNamespace(send=AsyncMock()))),
              patch.object(bot.asyncio, 'sleep', new=AsyncMock()),
              patch.object(bot.C, 'TICKET_FEEDBACK_ENABLED', True)):
            await close.callback(i)
        channel.delete.assert_awaited_once()
        buyer.send.assert_awaited_once()
        from db import ticket_lifecycle
        assert ticket_lifecycle.schema_installed(bot.C.DB_FILE)
        assert db.execute('SELECT state FROM ticket_lifecycle WHERE channel_id=?', (channel.id,)).fetchone() == ('closed',)
        request = db.execute(
            'SELECT service_id,seller_id,user_id,message_id,state FROM ticket_rating_requests '
            'WHERE channel_id=?', (channel.id,)).fetchone()
        assert request == (7, 3, 2, buyer.send.return_value.id, 'sent')
    asyncio.run(run())


def test_both_parties_confirm_and_outsider_denied(db):
    async def run():
        guild, _, _, channel = guild_and_category()
        insert_deal(db, channel.id)
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'staff_level', return_value=1), patch.object(bot, 'log_action', new=AsyncMock())):
            outsider = interaction(guild, Member(6), channel)
            await button(bot.DealTicketView(), 'deal_confirm').callback(outsider)
            assert outsider.response.send_message.await_args.kwargs['ephemeral']
            buyer = interaction(guild, Member(2), channel)
            await button(bot.DealTicketView(), 'deal_confirm').callback(buyer)
            assert db.execute('SELECT status,buyer_ok,seller_ok FROM shop_deals').fetchone() == ('open', 1, 0)
            seller = interaction(guild, Member(3), channel)
            await button(bot.DealTicketView(), 'deal_confirm').callback(seller)
            assert db.execute('SELECT status,buyer_ok,seller_ok FROM shop_deals').fetchone() == ('completed', 1, 1)
    asyncio.run(run())


def test_shop_cog_construction_does_not_open_database():
    class SafeView(discord.ui.View):
        pass
    class SafeModal(discord.ui.Modal):
        pass
    assert Shop({}, SafeView, SafeModal).components.ShopPanelView.__module__ == 'cogs.shop'


def test_vouch_insert_update_and_footer(db):
    async def run():
        guild, _, visible, _ = guild_and_category()
        db.execute("INSERT INTO services (id,guild_id,seller_id,title,message_id,channel_id) "
                   "VALUES (7,1,3,'test',20,30)")
        # [H13] التقييم يتطلب صفقة مكتملة للمُقيّم على الخدمة نفسها.
        db.execute("INSERT INTO shop_deals (guild_id,channel_id,service_id,buyer_id,seller_id,status) "
                   "VALUES (1,44,7,2,3,'completed')")
        db.commit()
        embed = discord.Embed(title='test')
        message = SimpleNamespace(embeds=[embed], edit=AsyncMock())
        visible[30] = SimpleNamespace(fetch_message=AsyncMock(return_value=message))
        with (patch.object(bot, '_db', db),
              patch.object(bot.connection, 'run_serialized', side_effect=lock_asserting_runner()) as serialized):
            for stars in ('5', '3'):
                i = interaction(guild, Member(2))
                view = bot.VouchStarsView(7, 3)
                select = SimpleNamespace(values=[stars])
                await type(view).pick(view, i, select)
            # لكل تقييم 4 عمليات متسلسلة: قراءة صفقة مكتملة + كتابة التقييم + قراءة صف الخدمة + قراءة متوسط التقييمات
            assert serialized.call_count == 8
            assert db.execute('SELECT buyer_id,stars FROM vouches').fetchall() == [(2, 3)]
            assert '3.0/5' in embed.footer.text
            assert message.edit.await_count == 2
    asyncio.run(run())


def test_vouch_requires_a_completed_deal_by_the_rater(db):
    async def run():
        guild, _, _, _ = guild_and_category()
        db.execute("INSERT INTO services (id,guild_id,seller_id,title,message_id,channel_id) "
                   "VALUES (7,1,3,'test',20,30)")
        # صفقة مكتملة لمشترٍ آخر — لا تصلاح لتقييم عضو مختلف.
        db.execute("INSERT INTO shop_deals (guild_id,channel_id,service_id,buyer_id,seller_id,status) "
                   "VALUES (1,44,7,9,3,'completed')")
        db.commit()
        with patch.object(bot, '_db', db):
            i = interaction(guild, Member(2))
            view = bot.VouchStarsView(7, 3)
            await type(view).pick(view, i, SimpleNamespace(values=['5']))
            assert i.response.send_message.await_args.kwargs['ephemeral']
            assert 'صفقة فعلية' in i.response.send_message.await_args.args[0]
            assert db.execute('SELECT COUNT(*) FROM vouches').fetchone() == (0,)
        # صفقة غير مكتملة (مفتوحة) لنفس المشتري — ترفض أيضًا.
        db.execute("INSERT INTO shop_deals (guild_id,channel_id,service_id,buyer_id,seller_id,status) "
                   "VALUES (1,45,7,2,3,'open')")
        db.commit()
        with patch.object(bot, '_db', db):
            i = interaction(guild, Member(2))
            await type(view).pick(view, i, SimpleNamespace(values=['5']))
            assert db.execute('SELECT COUNT(*) FROM vouches').fetchone() == (0,)
        # بعد إتمام الصفقة نفسها يُحفظ التقييم.
        db.execute("UPDATE shop_deals SET status='completed' WHERE channel_id=45")
        db.commit()
        with (patch.object(bot, '_db', db),
              patch.object(bot, '_update_vouch_footer', new=AsyncMock())):
            i = interaction(guild, Member(2))
            await type(view).pick(view, i, SimpleNamespace(values=['5']))
            assert db.execute('SELECT stars FROM vouches').fetchall() == [(5,)]
    asyncio.run(run())


def test_listing_vouch_and_deal_buttons_reject_seller(db):
    async def run():
        guild, _, _, _ = guild_and_category()
        db.execute("INSERT INTO services (id,guild_id,seller_id,title,price,message_id) VALUES (7,1,3,'test','10',20)")
        db.commit()
        with patch.object(bot, '_db', db):
            for uid in ('svc_vouch', 'svc_deal'):
                i = interaction(guild, Member(3), message=SimpleNamespace(id=20))
                await button(bot.ServiceActionsView(), uid).callback(i)
                assert i.response.send_message.await_args.kwargs['ephemeral']
                i.response.send_modal.assert_not_awaited()
            customer = interaction(guild, Member(2), message=SimpleNamespace(id=20))
            await button(bot.ServiceActionsView(), 'svc_deal').callback(customer)
            quote = customer.response.send_message.await_args.kwargs['view']
            await quote.request.callback(customer)
            assert isinstance(customer.response.send_modal.await_args.args[0], bot.ServiceDealModal)
            customer = interaction(guild, Member(2), message=SimpleNamespace(id=20))
            await button(bot.ServiceActionsView(), 'svc_vouch').callback(customer)
            assert isinstance(customer.response.send_message.await_args.kwargs['view'], bot.VouchStarsView)
    asyncio.run(run())


def test_shop_deal_panel_rejects_dm_before_opening_modal():
    async def run():
        i = SimpleNamespace(
            guild=None, user=Member(),
            response=SimpleNamespace(send_message=AsyncMock(), send_modal=AsyncMock()),
        )
        await button(bot.ShopPanelView(), 'shop_deal').callback(i)
        i.response.send_message.assert_awaited_once()
        assert i.response.send_message.await_args.kwargs['ephemeral'] is True
        i.response.send_modal.assert_not_awaited()
    asyncio.run(run())


def test_shop_level_and_service_limit_enforced(db):
    async def run():
        guild, _, _, _ = guild_and_category()
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'member_level', return_value=(0, 0)), patch.object(bot, 'staff_level', return_value=1)):
            i = interaction(guild)
            await button(bot.ShopPanelView(), 'shop_create').callback(i)
            assert i.response.send_message.await_args.kwargs['ephemeral']
            i.response.send_modal.assert_not_awaited()
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'member_level', return_value=(bot.C.SHOP_MIN_LEVEL, 5000)),
              patch.object(bot, 'staff_level', return_value=1), patch.object(bot, 'profanity_hit', return_value=None),
              patch.object(bot, '_has_blocked_link', return_value=False)):
            for n in range(bot.C.MAX_SERVICES_PER_SELLER):
                db.execute('INSERT INTO services (guild_id,seller_id,message_id) VALUES (1,2,?)', (n,))
            db.commit()
            modal = bot.ShopCreateModal()
            for label in (modal.title_f, modal.desc_f, modal.price_f, modal.contact_f):
                label.component._value = 'test'
            i = interaction(guild)
            await modal.on_submit(i)
            assert 'خدمات بالفعل' in i.response.send_message.await_args.args[0]
            i.response.defer.assert_not_awaited()
    asyncio.run(run())


def test_listing_publication_and_authorized_delete(db):
    async def run():
        guild, _, _, _ = guild_and_category()
        listing = SimpleNamespace(id=20, delete=AsyncMock())

        async def publish_listing(**_kwargs):
            assert not db._operation_lock._is_owned()
            return listing

        channel = SimpleNamespace(id=30, name=bot.C.CH_SHOP, mention='<#30>',
                                  send=AsyncMock(side_effect=publish_listing))
        guild.text_channels = [channel]
        modal = bot.ShopCreateModal()
        for label in (modal.title_f, modal.desc_f, modal.price_f, modal.contact_f):
            label.component._value = 'test'
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'member_level', return_value=(bot.C.SHOP_MIN_LEVEL, 5000)),
              patch.object(bot, 'staff_level', return_value=1), patch.object(bot, 'profanity_hit', return_value=None),
              patch.object(bot, '_has_blocked_link', return_value=False), patch.object(bot, 'push_presence_alert'),
              patch.object(bot.connection, 'run_serialized', side_effect=lock_asserting_runner()) as serialized):
            i = interaction(guild)
            await modal.on_submit(i)
            assert serialized.call_count == 2
            assert db.execute('SELECT seller_id,message_id,channel_id FROM services').fetchone() == (2, 20, 30)
            assert isinstance(channel.send.await_args.kwargs['view'], bot.ServiceActionsView)
            other = interaction(guild, Member(7), message=listing)
            await button(bot.ServiceActionsView(), 'svc_delete').callback(other)
            listing.delete.assert_not_awaited()
            assert db.execute('SELECT count(*) FROM services').fetchone() == (1,)
            seller = interaction(guild, Member(2), message=listing)
            await button(bot.ServiceActionsView(), 'svc_delete').callback(seller)
            listing.delete.assert_awaited_once()
            # 2 للنشر + قراءة الخدمة عند كل ضغطة حذف (2) + كتابة الحذف (1)
            assert serialized.call_count == 5
            assert db.execute('SELECT count(*) FROM services').fetchone() == (0,)
    asyncio.run(run())


def test_creation_failure_releases_inflight_guard(db):
    async def run():
        guild, category, _, _ = guild_and_category()
        category.create_text_channel.side_effect = OSError('synthetic failure')
        i = interaction(guild)
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'ov', return_value=object()), patch.object(bot, 'staff_ows', return_value={})):
            await create(i)
        assert ('deal', 1, 2) not in bot._USER_CREATE_INFLIGHT
        assert db.execute('SELECT COUNT(*) FROM shop_deals').fetchone() == (0,)
        i.followup.send.assert_awaited_once()
    asyncio.run(run())


def test_deal_modal_submits_to_shared_creation_service():
    async def run():
        guild, _, _, _ = guild_and_category()
        seller = Member(123456789012345678)
        guild.get_member = lambda uid: seller if uid == seller.id else None
        modal = bot.TicketDealModal()
        # [M22] حل البائع بالمعرّف الرقمي فقط.
        modal.seller_ref.component._value = str(seller.id)
        modal.details.component._value = 'details'
        modal.price_pay.component._value = '10'
        i = interaction(guild)
        with (patch.object(bot.discord, 'Member', Member),
              patch.object(bot, '_create_deal_ticket', new=AsyncMock()) as create_deal):
            await modal.on_submit(i)
            create_deal.assert_awaited_once()
            assert create_deal.await_args.kwargs['service_id'] == 0
            assert create_deal.await_args.kwargs['seller'] is seller
            # مطابقة الأسماء المعروضة مرفوضة — بدون معرّف رقمي لا تُفتح صفقة.
            modal = bot.TicketDealModal()
            modal.seller_ref.component._value = 'someone'
            modal.details.component._value = 'details'
            modal.price_pay.component._value = '10'
            i = interaction(guild)
            await modal.on_submit(i)
            create_deal.assert_awaited_once()
            assert i.response.send_message.await_args.kwargs['ephemeral']
            assert 'معرّف' in i.response.send_message.await_args.args[0]
    asyncio.run(run())


def test_disabled_service_denied_at_deal_path_and_race_with_disable(db):
    from db import shop_control

    async def run():
        guild, category, _, channel = guild_and_category()
        entered, release = asyncio.Event(), asyncio.Event()
        async def create_channel(*args, **kwargs):
            entered.set()
            await release.wait()
            return channel
        category.create_text_channel = AsyncMock(side_effect=create_channel)
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'ov', return_value=object()), patch.object(bot, 'staff_ows', return_value={}),
              patch.object(bot, 'log_action', new=AsyncMock())):
            first = asyncio.create_task(create(interaction(guild)))
            await asyncio.wait_for(entered.wait(), timeout=2)
            snapshot = shop_control.read(bot.C.DB_FILE, 1, 7)
            values = dict(zip(('seller_id', 'title', 'description', 'price', 'contact'), snapshot[:5], strict=True))
            with pytest.raises(shop_control.Conflict):
                await asyncio.to_thread(shop_control.update, bot.C.DB_FILE, 1, 7, snapshot, **values, enabled=False)
            release.set()
            await first
            shop_control.update(bot.C.DB_FILE, 1, 7, snapshot, **values, enabled=False)
            denied = interaction(guild, Member(4))
            await create(denied)
            assert 'معطلة' in denied.followup.send.await_args.args[0]
            category.create_text_channel.assert_awaited_once()
    asyncio.run(run())


def test_ambiguous_deal_create_reservation_blocks_disable_and_retry(db):
    from db import shop_control

    async def run():
        guild, category, _, _ = guild_and_category()
        category.create_text_channel.side_effect = TimeoutError('ambiguous')
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot, 'ov', return_value=object()), patch.object(bot, 'staff_ows', return_value={})):
            await create(interaction(guild))
            snapshot = shop_control.read(bot.C.DB_FILE, 1, 7)
            values = dict(zip(('seller_id', 'title', 'description', 'price', 'contact'), snapshot[:5], strict=True))
            with pytest.raises(shop_control.Conflict):
                shop_control.update(bot.C.DB_FILE, 1, 7, snapshot, **values, enabled=False)
            assert db.execute('SELECT count(*) FROM shop_service_attempts').fetchone() == (1,)
            await create(interaction(guild, Member(4)))
            category.create_text_channel.assert_awaited_once()
    asyncio.run(run())


def test_actual_listing_quote_then_disable_blocks_modal_submission(db):
    from db import shop_control

    async def run():
        guild, category, _, _ = guild_and_category()
        seller = Member(3)
        guild.get_member = lambda uid: seller if uid == 3 else None
        db.execute("INSERT INTO services (id,guild_id,seller_id,title,description,price,contact,message_id,created_at) "
                   "VALUES (7,1,3,'test','description','10','contact',20,0)")
        db.commit()
        customer = interaction(guild, Member(2), message=SimpleNamespace(id=20))
        with (patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member)):
            await button(bot.ServiceActionsView(), 'svc_deal').callback(customer)
            quote = customer.response.send_message.await_args.kwargs['view']
            await quote.request.callback(customer)
            modal = customer.response.send_modal.await_args.args[0]
            snapshot = shop_control.read(bot.C.DB_FILE, 1, 7)
            values = dict(zip(('seller_id', 'title', 'description', 'price', 'contact'), snapshot[:5], strict=True))
            shop_control.update(bot.C.DB_FILE, 1, 7, snapshot, **values, enabled=False)
            modal.details_f.component._value = 'details'
            modal.pay_f.component._value = 'cash'
            await modal.on_submit(customer)
            category.create_text_channel.assert_not_awaited()
            assert 'معطلة' in customer.followup.send.await_args.args[0]
    asyncio.run(run())


def test_missing_shop_control_schema_fails_closed_for_service_deals(db):
    async def run():
        guild, category, _, _ = guild_and_category()
        db.execute('DROP TABLE shop_service_attempts')
        db.commit()
        with patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member):
            i = interaction(guild)
            # The normal UI cannot offer a usable control without both phase12 objects.
            db.execute("INSERT INTO services (id,guild_id,seller_id,title,description,price,contact,created_at) "
                       "VALUES (7,1,3,'test','description','10','contact',0)")
            db.commit()
            await bot._create_deal_ticket(i, seller=None, seller_label='unknown', service_id=7,
                                          service_title='test', details='details', price='10', expected_service=None)
            category.create_text_channel.assert_not_awaited()
            assert 'غير متاحة' in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_shop_lookup_quotes_enabled_unpublished_service_and_blocks_disabled(db):
    from db import shop_control

    async def run():
        guild, _, _, _ = guild_and_category()
        sid = shop_control.create(bot.C.DB_FILE, 1, seller_id=3, title='unpublished',
                                  description='description', price='10', contact='contact')
        snapshot = shop_control.read(bot.C.DB_FILE, 1, sid)
        with patch.object(bot, '_db', db), patch.object(bot.discord, 'Member', Member):
            i = interaction(guild, Member(2))
            await button(bot.ShopPanelView(), 'shop_service_lookup').callback(i)
            modal = i.response.send_modal.await_args.args[0]
            modal.service.component._value = str(sid)
            await modal.on_submit(i)
            assert 'غير متاحة' in i.followup.send.await_args.args[0]
            values = dict(zip(('seller_id', 'title', 'description', 'price', 'contact'), snapshot[:5], strict=True))
            shop_control.update(bot.C.DB_FILE, 1, sid, snapshot, **values, enabled=True)
            await modal.on_submit(i)
            quote = i.followup.send.await_args.kwargs['view']
            assert 'unpublished' in i.followup.send.await_args.args[0]
            await quote.request.callback(i)
            assert isinstance(i.response.send_modal.await_args.args[0], bot.ServiceDealModal)
    asyncio.run(run())
