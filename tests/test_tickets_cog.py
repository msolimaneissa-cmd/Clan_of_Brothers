"""Tickets extraction: offline Discord doubles and disposable SQLite only."""
import asyncio
import logging
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest
from discord.ext import commands

import bot
from cogs.tickets import Tickets
from cogs import tickets as tickets_module
from db.connection import open_shared


@pytest.fixture
def application_db(tmp_path):
    path = tmp_path / 'synthetic.sqlite'
    with sqlite3.connect(path) as setup_db:
        setup_db.executescript('''
            CREATE TABLE streamer_applications (
              id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER, ticket_channel_id INTEGER,
              channel_url TEXT, followers TEXT, platforms_json TEXT, status TEXT,
              created_at REAL, reviewed_by INTEGER, reviewed_at REAL);
            CREATE TABLE streamers (guild_id INTEGER, user_id INTEGER, platforms TEXT,
                                    PRIMARY KEY (guild_id, user_id));
        ''')
    db = open_shared(str(path))
    yield db
    db.close()


def test_streamer_application_storage_uses_serialized_db_lock(application_db):
    real_run_serialized = bot.connection.run_serialized

    def assert_lock_held(db, operation, *args, **kwargs):
        def checked(connection, *callback_args, **callback_kwargs):
            assert connection._operation_lock._is_owned()
            return operation(connection, *callback_args, **callback_kwargs)
        return real_run_serialized(db, checked, *args, **kwargs)

    with (patch.object(bot, '_db', application_db),
          patch.object(bot.connection, 'run_serialized', side_effect=assert_lock_held) as serialized):
        bot._save_streamer_application(1, 2, 4, {'platforms': {}})
        assert bot._cancel_pending_streamer_application(1, 2, 4, reviewer_id=8)
    assert serialized.call_count == 2
    assert not application_db._operation_lock._is_owned()
    assert application_db.execute('SELECT status FROM streamer_applications').fetchone() == ('cancelled',)


def interaction():
    return SimpleNamespace(
        guild=SimpleNamespace(id=1, get_member=lambda _: object()),
        user=SimpleNamespace(id=3),
        channel=SimpleNamespace(id=4, topic='ticket|2|streamer'),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def test_cog_registration_persistent_views_and_safe_bases():
    async def run():
        discord_bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        cog = bot._tickets_subsystem
        try:
            await discord_bot.add_cog(cog)
            assert discord_bot.get_cog('Tickets') is cog
            with patch.object(discord_bot, 'add_view', wraps=discord_bot.add_view) as register:
                cog.register_persistent_views(discord_bot)
            views = [call.args[0] for call in register.call_args_list]
            assert len(views) == 3
            assert len(discord_bot.persistent_views) == 3
            ids = [{item.custom_id for item in view.children} for view in views]
            assert ids == [
                {'ticket_support', 'ticket_streamer', 'ticket_princess', 'ticket_deal', 'ticket_appeal',
                 'ticket_mine'},
                {'ticket_close', 'ticket_staff_summary', 'ticket_st_accept', 'ticket_st_reject'},
                {f'ticket_rating:{stars}' for stars in range(1, 6)},
            ]
            flattened = [custom_id for group in ids for custom_id in group]
            assert len(flattened) == len(set(flattened))
            assert all(isinstance(view, bot._SafeView) and view.is_persistent() for view in views)
            assert isinstance(cog.components.TicketStreamerModal(), bot._SafeModal)
            assert isinstance(cog.components.TicketPrincessModal(), bot._SafeModal)
            assert isinstance(cog.components.TicketAppealModal(), bot._SafeModal)
            assert bot.TicketPanelView.__module__ == 'cogs.tickets'
        finally:
            await discord_bot.close()
    asyncio.run(run())


def test_review_buttons_check_staff_at_execution(application_db):
    async def run():
        i = interaction()
        with (patch.object(bot, '_db', application_db), patch.object(bot, 'staff_level', return_value=2),
              patch.object(bot, 'create_streamer_hub', new_callable=AsyncMock) as create):
            for view_type, button_id in [(bot.StreamerTicketCloseView, 'ticket_st_accept'),
                                         (bot.StreamerTicketCloseView, 'ticket_st_reject')]:
                click = interaction()
                button = next(x for x in view_type().children if x.custom_id == button_id)
                await button.callback(click)
                click.response.send_message.assert_awaited_once()
                assert click.response.send_message.await_args.kwargs['ephemeral']
            create.assert_not_awaited()
            assert application_db.execute('SELECT count(*) FROM streamer_applications').fetchone() == (0,)
        assert not i.response.defer.await_count
    asyncio.run(run())


def test_parallel_approvals_share_guard_and_only_one_calls_hub(application_db):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def hub(*args, **kwargs):
            entered.set()
            await release.wait()
            return '✅ approved'
        a, b = interaction(), interaction()
        with (patch.object(bot, '_db', application_db),
              patch.object(bot.discord, 'TextChannel', SimpleNamespace),
              patch.object(bot, 'staff_level', return_value=3),
              patch.object(bot, 'create_streamer_hub', new=AsyncMock(side_effect=hub)) as create,
              patch.object(bot, 'refresh_streamer_select', new=AsyncMock())):
            bot._save_streamer_application(1, 2, 4, {'channel_url': 'example', 'platforms': {}})
            first = asyncio.create_task(bot._do_streamer_accept(a))
            try:
                await entered.wait()
                assert (1, 4) in bot._STREAMER_REVIEW_INFLIGHT
                await bot._do_streamer_accept(b)
                assert 'بالفعل' in b.response.send_message.await_args.args[0]
                create.assert_awaited_once()
            finally:
                release.set()
                await first
            assert (1, 4) not in bot._STREAMER_REVIEW_INFLIGHT
            assert application_db.execute('SELECT status FROM streamer_applications').fetchone() == ('approved',)
    asyncio.run(run())


def test_failed_hub_releases_guard_and_restores_pending(application_db):
    async def run():
        i = interaction()
        with (patch.object(bot, '_db', application_db), patch.object(bot.discord, 'TextChannel', SimpleNamespace),
              patch.object(bot, 'staff_level', return_value=3),
              patch.object(bot, 'create_streamer_hub', new=AsyncMock(side_effect=RuntimeError('synthetic')))):
            bot._save_streamer_application(1, 2, 4, {'platforms': {}})
            await bot._do_streamer_accept(i)
            assert (1, 4) not in bot._STREAMER_REVIEW_INFLIGHT
            assert application_db.execute('SELECT status FROM streamer_applications').fetchone() == ('pending',)
            i.followup.send.assert_awaited_once()
    asyncio.run(run())


def test_streamer_accept_error_is_sanitized_and_traceback_is_logged(application_db, caplog):
    async def run():
        i = interaction()
        with (patch.object(bot, '_db', application_db), patch.object(bot, 'staff_level', return_value=3),
              patch.object(bot, 'create_streamer_hub', new=AsyncMock(
                  side_effect=RuntimeError('synthetic-secret-path')))):
            bot._save_streamer_application(1, 2, 4, {'platforms': {}})
            with caplog.at_level(logging.ERROR, logger='cogs.tickets'):
                await bot._do_streamer_accept(i)
            assert 'synthetic-secret-path' not in repr(i.response.send_message.await_args)
            assert 'synthetic-secret-path' not in repr(i.followup.send.await_args)
            assert any(record.exc_info for record in caplog.records if record.name == 'cogs.tickets')
            assert application_db.execute('SELECT status FROM streamer_applications').fetchone() == ('pending',)
    asyncio.run(run())


def test_cog_requires_no_database_during_component_construction():
    class SafeView(discord.ui.View):
        pass
    class SafeModal(discord.ui.Modal):
        pass
    cog = Tickets({}, SafeView, SafeModal)
    assert cog.components.TicketPanelView.__module__ == 'cogs.tickets'


def test_bot_startup_registers_cog_and_old_component_handlers():
    from contextlib import ExitStack

    async def run():
        instance = bot.SamBot()
        social_db = sqlite3.connect(':memory:')
        social = bot.Social(instance, social_db, bot.F.services, bot._SafeView, bot._SafeModal)
        with ExitStack() as stack:
            stack.enter_context(patch.object(bot, 'F', social))
            stack.enter_context(patch.object(bot.C, 'GUILD_ID', 0))
            stack.enter_context(patch.object(instance.tree, 'sync', new=AsyncMock()))
            stack.enter_context(patch.object(social.session_scheduler_task, 'start'))
            for name in ('lockdown_watchdog', 'voice_xp_task', 'stats_task', 'auto_slow_task',
                         'stream_watch_task', 'mvp_spotlight_task', 'memory_janitor_task', 'presence_rotator_task'):
                stack.enter_context(patch.object(getattr(bot, name), 'start'))
            try:
                class Capture:
                    def __init__(self):
                        self.views = []

                    def add_view(self, view):
                        self.views.append(view)

                expected = Capture()
                for registrar in instance._persistent_view_registrars():
                    registrar(expected)
                with patch.object(instance, 'add_view', wraps=instance.add_view) as register:
                    await instance.setup_hook()
                actual_views = [call.args[0] for call in register.call_args_list]
                def signature(view):
                    return type(view), tuple(item.custom_id for item in view.children if item.custom_id)
                assert [signature(view) for view in actual_views] == [
                    signature(view) for view in expected.views]
                all_ids = [item.custom_id for view in actual_views for item in view.children if item.custom_id]
                assert len(all_ids) == len(set(all_ids))
                assert all(view.is_persistent() for view in actual_views)
                assert instance.get_cog('Tickets') is bot._tickets_subsystem
                assert instance.get_cog('Shop') is bot._shop_subsystem
                ids = set(all_ids)
                assert {'ticket_support', 'ticket_st_accept', 'ticket_st_reject',
                        'ticket_close', 'deal_confirm', 'deal_close'} <= ids
                instance.tree.sync.assert_awaited_once()
            finally:
                # Avoid SamBot.close(), which closes the shared synthetic connection.
                await commands.Bot.close(instance)
                social_db.close()
    asyncio.run(run())


def test_confirmed_ticket_close_sends_private_star_prompt_only_after_lifecycle_commit(tmp_path):
    from db import ticket_lifecycle
    from pathlib import Path

    async def run():
        path = str(tmp_path / 'ticket-feedback.sqlite')
        with sqlite3.connect(path) as conn:
            conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
        ticket_lifecycle.record_open(path, 1, 44, 2, 'support', opened_at=100)

        class Member:
            id = 2
            bot = False
            mention = '<@2>'

            def __init__(self, message_id):
                self.send = AsyncMock(return_value=SimpleNamespace(id=message_id))

        class Channel:
            id = 44
            name = 'synthetic-ticket'
            topic = 'ticket|2|support'

            def __init__(self, fail_delete=False):
                self.delete = AsyncMock(side_effect=RuntimeError('synthetic delete failure') if fail_delete else None)

            async def history(self, **_kwargs):
                if False:
                    yield None

        close_button = next(item for item in bot.TicketCloseView().children
                            if item.custom_id == 'ticket_close')

        async def close_one(db_path, *, fail_delete, message_id):
            member = Member(message_id)
            channel = Channel(fail_delete=fail_delete)
            guild = SimpleNamespace(id=1, name='Synthetic', default_role=SimpleNamespace(id=901),
                             get_member=lambda uid: member if uid == 2 else None)
            interaction = SimpleNamespace(
                guild=guild, user=member, channel=channel,
                response=SimpleNamespace(send_message=AsyncMock()),
            )
            bot._CLOSING_CHANNELS.discard(channel.id)
            with (patch.object(bot.C, 'DB_FILE', db_path),
                  patch.object(bot.C, 'TICKET_FEEDBACK_ENABLED', True),
                  patch.object(bot, 'log_channel', new=AsyncMock(return_value=SimpleNamespace(send=AsyncMock()))),
                  patch.object(bot.asyncio, 'sleep', new=AsyncMock())):
                await close_button.callback(interaction)
            return member, channel

        member, channel = await close_one(path, fail_delete=False, message_id=944)
        channel.delete.assert_awaited_once()
        member.send.assert_awaited_once()
        with sqlite3.connect(path) as conn:
            assert conn.execute('SELECT state,closed_at FROM ticket_lifecycle WHERE channel_id=44').fetchone()[0] == 'closed'
            assert conn.execute('SELECT user_id,service_id,seller_id,message_id,state FROM ticket_rating_requests').fetchone() == (
                2, -44, 0, 944, 'sent')

        failed_path = str(tmp_path / 'ticket-delete-unknown.sqlite')
        with sqlite3.connect(failed_path) as conn:
            conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
        ticket_lifecycle.record_open(failed_path, 1, 44, 2, 'support', opened_at=100)
        member, channel = await close_one(failed_path, fail_delete=True, message_id=945)
        channel.delete.assert_awaited_once()
        member.send.assert_not_awaited()
        with sqlite3.connect(failed_path) as conn:
            assert conn.execute('SELECT state FROM ticket_lifecycle WHERE channel_id=44').fetchone() == ('unknown',)
            assert conn.execute('SELECT COUNT(*) FROM ticket_rating_requests').fetchone() == (0,)
        bot._CLOSING_CHANNELS.discard(44)
    asyncio.run(run())


@pytest.fixture(autouse=True)
def _ticket_freeze_succeeds(monkeypatch):
    """كل اختبارات هذا الملف تفترض نجاح التجميد؛ سلوك التجميد نفسه له اختبارات مخصصة.

    [إصلاح تجميد التذكرة] الإغلاق الآن يتوقف عند فشل التجميد — بدل تعديل كل
    fixture يدويًا، نجاح التجميد يُحاكى هنا كي تصل التدفقات إلى ما تختبره فعلًا.
    """
    monkeypatch.setattr(tickets_module, "freeze_ticket_writes",
                        AsyncMock(return_value={}))


@pytest.mark.parametrize('topic', [None, 'ticket|999|appeal'])
def test_ticket_close_uses_durable_identity_when_topic_is_missing_or_changed(tmp_path, topic):
    from db import ticket_lifecycle
    from pathlib import Path

    async def run():
        path = str(tmp_path / 'ticket-topic-fallback.sqlite')
        with sqlite3.connect(path) as setup_db:
            setup_db.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
        ticket_lifecycle.record_open(path, 1, 44, 2, 'support', opened_at=100)

        class Member:
            id = 2
            bot = False
            mention = '<@2>'

        class Channel:
            id = 44
            name = 'synthetic-ticket'
            def __init__(self):
                self.topic = topic
                self.delete = AsyncMock()

            async def history(self, **_kwargs):
                if False:
                    yield None

        member, channel = Member(), Channel()
        guild = SimpleNamespace(id=1, name='Synthetic', default_role=SimpleNamespace(id=901),
                              get_member=lambda _uid: None)
        i = SimpleNamespace(guild=guild, user=member, channel=channel,
                            response=SimpleNamespace(send_message=AsyncMock()))
        close_button = next(item for item in bot.TicketCloseView().children
                            if item.custom_id == 'ticket_close')
        with (patch.object(bot.C, 'DB_FILE', path),
              patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot.C, 'TICKET_FEEDBACK_ENABLED', False),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=SimpleNamespace(send=AsyncMock()))),
              patch.object(bot.asyncio, 'sleep', new=AsyncMock())):
            await close_button.callback(i)
        channel.delete.assert_awaited_once()
        assert i.response.send_message.await_args.args[0].startswith('🔒')
        assert ticket_lifecycle.read_ticket(path, 1, 44)[:2] == (2, 'support')
        assert ticket_lifecycle.read_ticket(path, 1, 44)[4] == 'closed'
    asyncio.run(run())


@pytest.mark.parametrize('topic,owner_id', [(None, 2), ('ticket|999|support', 999)])
def test_legacy_ticket_close_recorded_owner_beats_overwrite_inference(application_db, tmp_path, topic, owner_id):
    """[L30] المالك المسجّل في topic هو المرجع، واستدلال الـ overwrites آخر الحلول."""
    async def run():
        path = tmp_path / 'legacy-ticket.sqlite'
        sqlite3.connect(path).close()

        class Member:
            id = 2
            bot = False
            mention = '<@2>'

        class Channel:
            id = 45
            name = 'legacy-ticket'

            def __init__(self):
                self.topic = topic
                self.overwrites = {Member(): SimpleNamespace(view_channel=True, send_messages=True)}
                self.delete = AsyncMock()

            async def history(self, **_kwargs):
                if False:
                    yield None

        member, channel = Member(), Channel()
        guild = SimpleNamespace(id=1, name='Synthetic', default_role=SimpleNamespace(id=901),
                                me=SimpleNamespace(id=99, bot=True),
                                get_member=lambda _uid: None)
        i = SimpleNamespace(guild=guild, user=member, channel=channel,
                            response=SimpleNamespace(send_message=AsyncMock()))
        close_button = next(item for item in bot.TicketCloseView().children
                            if item.custom_id == 'ticket_close')
        with (patch.object(bot, '_db', application_db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot.C, 'DB_FILE', str(path)), patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot.C, 'TICKET_FEEDBACK_ENABLED', True),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=SimpleNamespace(send=AsyncMock()))),
              patch.object(bot.asyncio, 'sleep', new=AsyncMock())):
            await close_button.callback(i)
        if owner_id == 2:
            # بلا topic مسجّل: استدلال الـ overwrites (آخر الحلول) يحدد المالك.
            channel.delete.assert_awaited_once()
            assert i.response.send_message.await_args.args[0].startswith('🔒')
        else:
            # topic مسجّل لعضو آخر: المالك المسجّل يسبق الاستدلال من الصلاحيات.
            channel.delete.assert_not_awaited()
            assert 'مش تذكرة ليك' in i.response.send_message.await_args.args[0]
    asyncio.run(run())


def test_legacy_ticket_topic_fallback_when_channel_has_no_overwrites(application_db, tmp_path):
    async def run():
        path = tmp_path / 'legacy-topic-only.sqlite'
        with sqlite3.connect(path):
            pass

        class Member:
            id = 2
            bot = False
            mention = '<@2>'

        class Channel:
            id = 46
            name = 'legacy-topic-ticket'
            topic = 'ticket|2|support'
            overwrites = {}

            def __init__(self):
                self.delete = AsyncMock()

            async def history(self, **_kwargs):
                if False:
                    yield None

        member, channel = Member(), Channel()
        guild = SimpleNamespace(id=1, name='Synthetic', default_role=SimpleNamespace(id=901),
                                me=SimpleNamespace(id=99, bot=True),
                                get_member=lambda _uid: None)
        i = SimpleNamespace(guild=guild, user=member, channel=channel,
                            response=SimpleNamespace(send_message=AsyncMock()))
        close_button = next(item for item in bot.TicketCloseView().children
                            if item.custom_id == 'ticket_close')
        with (patch.object(bot, '_db', application_db), patch.object(bot.discord, 'Member', Member),
              patch.object(bot.C, 'DB_FILE', str(path)), patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot.C, 'TICKET_FEEDBACK_ENABLED', False),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=SimpleNamespace(send=AsyncMock()))),
              patch.object(bot.asyncio, 'sleep', new=AsyncMock())):
            await close_button.callback(i)
        channel.delete.assert_awaited_once()
        assert i.response.send_message.await_args.args[0].startswith('🔒')
    asyncio.run(run())


def test_support_ticket_creation_and_duplicate_inflight_block():
    class Member:
        id = 2
        display_name = 'Tester'
        mention = '<@2>'

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        created_channel = SimpleNamespace(id=4, mention='<#4>', send=AsyncMock())
        category = SimpleNamespace(name=bot.C.CAT_SHOP, text_channels=[])
        async def create_channel(*args, **kwargs):
            entered.set()
            await release.wait()
            return created_channel
        category.create_text_channel = AsyncMock(side_effect=create_channel)
        guild = SimpleNamespace(id=1, categories=[category], default_role=object(), me=object())
        def new_interaction():
            return SimpleNamespace(guild=guild, user=Member(),
                                   response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                   followup=SimpleNamespace(send=AsyncMock()))
        first, second = new_interaction(), new_interaction()
        with (patch.object(bot.discord, 'Member', Member), patch.object(bot, 'ov', return_value=object()),
              patch.object(bot, 'staff_ows', return_value={})):
            task = asyncio.create_task(bot._create_ticket(first, 'support', 'Support'))
            try:
                await entered.wait()
                await bot._create_ticket(second, 'support', 'Support')
                assert 'بالفعل' in second.response.send_message.await_args.args[0]
                category.create_text_channel.assert_awaited_once()
            finally:
                release.set()
                await task
            assert ('ticket', 1, 2) not in bot._USER_CREATE_INFLIGHT
            assert category.create_text_channel.await_args.kwargs['topic'] == 'ticket|2|support'
            view = created_channel.send.await_args.kwargs['view']
            assert isinstance(view, bot.TicketCloseView)
            first.followup.send.assert_awaited_once()
    asyncio.run(run())


def test_panel_routes_to_existing_ticket_and_deal_modals():
    async def run():
        i = SimpleNamespace(response=SimpleNamespace(send_modal=AsyncMock()))
        panel = bot.TicketPanelView()
        for custom_id, modal_type in [('ticket_streamer', bot.TicketStreamerModal),
                                      ('ticket_princess', bot.TicketPrincessModal),
                                      ('ticket_appeal', bot.TicketAppealModal),
                                      ('ticket_deal', bot.TicketDealModal)]:
            await next(item for item in panel.children if item.custom_id == custom_id).callback(i)
            assert isinstance(i.response.send_modal.await_args.args[0], modal_type)
        with patch.object(bot, '_create_ticket', new=AsyncMock()) as create:
            await next(item for item in panel.children if item.custom_id == 'ticket_support').callback(i)
            create.assert_awaited_once_with(i, 'support', '🛠️ دعم فني')
    asyncio.run(run())


def test_deal_creation_and_buyer_confirmation(tmp_path):
    class Member:
        id = 2
        display_name = 'Buyer'
        mention = '<@2>'

    class Staff(Member):
        id = 8

    async def run():
        path = tmp_path / 'deal.sqlite'
        with sqlite3.connect(path) as setup_db:
            setup_db.executescript('''
                CREATE TABLE shop_deals (id INTEGER PRIMARY KEY, guild_id INTEGER, channel_id INTEGER,
                   service_id INTEGER, buyer_id INTEGER, seller_id INTEGER, details TEXT, price TEXT,
                   status TEXT, created_at REAL, buyer_ok INTEGER DEFAULT 0, seller_ok INTEGER DEFAULT 0);
            ''')
        conn = open_shared(str(path))
        channel = SimpleNamespace(id=4, mention='<#4>', send=AsyncMock())
        category = SimpleNamespace(name=bot.C.CAT_SHOP, create_text_channel=AsyncMock(return_value=channel))
        guild = SimpleNamespace(id=1, categories=[category], default_role=object(), me=object(),
                                get_channel=lambda _: None)
        i = SimpleNamespace(guild=guild, user=Member(), response=SimpleNamespace(defer=AsyncMock()),
                            followup=SimpleNamespace(send=AsyncMock()))
        try:
            with (patch.object(bot, '_db', conn), patch.object(bot.discord, 'Member', Member),
                  patch.object(bot, 'ov', return_value=object()), patch.object(bot, 'staff_ows', return_value={}),
                  patch.object(bot, 'log_action', new=AsyncMock())):
                await bot._create_deal_ticket(i, seller=None, seller_label='Unknown', service_id=0,
                                              service_title='Test', details='details', price='10')
                assert category.create_text_channel.await_args.kwargs['topic'] == 'deal|2|0|0'
                view = channel.send.await_args.kwargs['view']
                assert isinstance(view, bot.DealTicketView)
                assert conn.execute('SELECT status FROM shop_deals').fetchone() == ('open',)
                confirm = SimpleNamespace(channel_id=4, user=Member(), guild=guild,
                                          response=SimpleNamespace(send_message=AsyncMock()))
                # [M22] صفقة بدون بائع: تأكيد المشتري المنفرد لا يُتمّ الصفقة.
                await next(x for x in view.children if x.custom_id == 'deal_confirm').callback(confirm)
                assert conn.execute('SELECT status,buyer_ok,seller_ok FROM shop_deals').fetchone() == ('open', 1, 0)
                # مشرف بمستوى 2 لا يُتمّ الصفقات بدون بائع محدد.
                staff_view = bot.DealTicketView()
                with patch.object(bot, 'staff_level', return_value=2):
                    await next(x for x in staff_view.children if x.custom_id == 'deal_confirm').callback(
                        SimpleNamespace(channel_id=4, user=Staff(), guild=guild,
                                        response=SimpleNamespace(send_message=AsyncMock())))
                assert conn.execute('SELECT status,buyer_ok,seller_ok FROM shop_deals').fetchone() == ('open', 1, 0)
                # إدارة مستوى 3+ تُتمّ الصفقة.
                with patch.object(bot, 'staff_level', return_value=3):
                    await next(x for x in staff_view.children if x.custom_id == 'deal_confirm').callback(
                        SimpleNamespace(channel_id=4, user=Staff(), guild=guild,
                                        response=SimpleNamespace(send_message=AsyncMock())))
                assert conn.execute('SELECT status,buyer_ok,seller_ok FROM shop_deals').fetchone() == ('completed', 1, 1)
        finally:
            conn.close()
    asyncio.run(run())
