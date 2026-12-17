"""اختبارات إصلاحات دفعة G — admin/panels/rooms (H26 H27 H28 M33 M34 L23 L24).

كل الاختبارات أرقام تركيبية بدون Discord حقيقي أو قاعدة إنتاج.
"""
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot
from db import schema


# ══════════════════════ أدوات تركيبية مشتركة ══════════════════════

@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text(encoding='utf-8'))
        schema.initialize_schema(conn, bot.C.PLATFORM_META)
        conn.execute('INSERT INTO trusted_staff_roles(guild_id,role_name,role_id) VALUES(?,?,?)',
                     (1, bot.C.FOUNDER_ROLE, 42))
    return path


def member(uid, roles=(), guild_id=1):
    item = MagicMock(spec=discord.Member)
    item.id = uid
    item.bot = False
    item.guild = SimpleNamespace(id=guild_id)
    item.roles = [SimpleNamespace(id=role) for role in roles]
    return item


def interaction(user, guild=None):
    return SimpleNamespace(guild=guild or SimpleNamespace(id=1, owner_id=100), user=user,
                           response=SimpleNamespace(send_message=AsyncMock(), send_modal=AsyncMock(),
                                                    defer=AsyncMock(), edit_message=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


class FakeChannel:
    def __init__(self, name, channel_id, messages=(), fail=False):
        self.name, self.id, self.messages, self.fail = name, channel_id, list(messages), fail

    async def archived_threads(self, *, private=False, limit=100):
        if False:
            yield None

    async def history(self, *, limit):
        if self.fail:
            raise OSError("no access")
        for item in self.messages[:limit]:
            yield item


def audit_message(author_id, custom_id="gate:verify", title="Gate"):
    child = SimpleNamespace(custom_id=custom_id)
    return SimpleNamespace(id=author_id, author=SimpleNamespace(id=42),
                           components=[SimpleNamespace(children=[child])] if custom_id else [],
                           embeds=[SimpleNamespace(title=title)] if title else [],
                           edit=AsyncMock(), delete=AsyncMock())


# ══════════════════════ H26: تقسيم صفحة الفئة بحدود ديسكورد ══════════════════════

@pytest.mark.asyncio
async def test_control_operations_page_is_paginated_within_discord_limits(database):
    components = bot._admin_subsystem.components
    admin_module = __import__('cogs.admin', fromlist=['_CONTROL_SERVICES'])
    user = member(102, [42])
    guild = SimpleNamespace(id=1, text_channels=[], categories=[], get_channel=lambda _cid: None,
                            get_member=lambda _mid: None)
    i = interaction(user, guild)
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        owner = components.OwnerControlView(user.id)
        await owner.content_status.callback(i)
        categories_view = i.response.send_message.await_args.kwargs['view']
        assert isinstance(categories_view, components.ControlServiceCategoriesView)
        selector = next(item for item in categories_view.children if isinstance(item, discord.ui.Select))
        selector._values = ['operations']
        await selector.callback(i)

        first = i.response.send_message.await_args.kwargs['embed']
        extra_pages = [call.kwargs['embed'] for call in i.followup.send.await_args_list
                       if 'embed' in call.kwargs]
        pages = [first, *extra_pages]
        operations = [spec for spec in admin_module._CONTROL_SERVICES if spec['category'] == 'operations']
        # كل صفحة تحت حدود ديسكورد الصارمة.
        for page in pages:
            assert len(page.fields) <= 25
            aggregate = (len(page.title or '') + len(page.description or '')
                         + sum(len(field.name) + len(field.value) for field in page.fields))
            assert aggregate <= 6000, aggregate
            assert all(len(field.value) <= 1024 for field in page.fields)
            assert 'صفحة' in (page.footer.text or '')
        # كل الخدمات معروضة بالتوزيع على الصفحات (ولا شيء ضاع).
        total_fields = sum(len(page.fields) for page in pages)
        assert total_fields == len(operations)
        # الصفحة الأولى فقط تحمل الأزرار؛ الباقي followup بدون view.
        assert 'view' in i.response.send_message.await_args.kwargs
        assert all('view' not in call.kwargs for call in i.followup.send.await_args_list
                   if 'embed' in call.kwargs)


# ══════════════════════ H27: ميزانية الفحص العامة + إعادة استخدام المسح ══════════════════════

@pytest.mark.asyncio
async def test_panel_audit_budget_stops_early_and_counts_skipped_honestly():

    channels = [FakeChannel(f"ch-{index}", index) for index in range(1, 6)]
    guild = SimpleNamespace(text_channels=channels, threads=[],
                            active_threads=AsyncMock(return_value=[]))
    signatures = {"gate": ({"gate:verify"}, "gate")}
    components = bot._panels_subsystem.components
    budget = components._PanelScanBudget(max_channels=2, deadline_seconds=60)
    with (patch.object(bot, 'bot', SimpleNamespace(user=SimpleNamespace(id=42))),
          patch.object(bot, '_panel_audit_signatures', return_value=signatures),
          patch.object(bot, 'save_cfg', side_effect=AssertionError('write'))):
        results, failed, truncated = await bot._audit_managed_messages(guild, budget=budget)
    assert budget.scanned == 2
    assert budget.skipped == 3
    assert budget.stopped is True
    assert failed == 0 and truncated == 0 and results == []
    summary = budget.summary_line()
    assert 'فحصنا 2' in summary and 'تخطينا 3' in summary


@pytest.mark.asyncio
async def test_scan_candidates_reuses_known_results_without_second_scan():

    guild = SimpleNamespace(id=11)
    known = ([(10, 50, 'marker')], 0, 0)
    scan_spy = AsyncMock(side_effect=AssertionError('must not rescan'))
    with patch.object(bot, '_panel_scan_channels', scan_spy):
        candidates, failed, truncated = await bot._scan_panel_candidates(
            guild, 'gate', known=known)
    scan_spy.assert_not_awaited()
    assert (candidates, failed, truncated) == known


@pytest.mark.asyncio
async def test_recover_approval_reuses_preview_scan_and_revalidates_target_only():

    item = SimpleNamespace(id=50, author=SimpleNamespace(id=1),
                           components=[SimpleNamespace(children=[SimpleNamespace(custom_id='gate:verify')])],
                           embeds=[SimpleNamespace(title='Gate')], edit=AsyncMock(), delete=AsyncMock())
    channel = FakeChannel('panels', 10, [item])
    channel.fetch_message = AsyncMock(return_value=item)
    guild = SimpleNamespace(id=11, text_channels=[channel], threads=[],
                            get_channel_or_thread=lambda cid: channel if cid == 10 else None)
    guild.active_threads = AsyncMock(return_value=[])
    cfg_store = {'panels': {}}
    saves = []

    def fake_adopt_legacy(_path, _guild_id, key, channel_id, message_id, expected_ref):
        panels = cfg_store.setdefault('panels', {})
        assert panels.get(key) == {} or key not in panels
        if expected_ref and expected_ref[1]:
            raise RuntimeError('reference retained')
        panels[key] = {'ch': channel_id, 'msg': message_id, 'hash': '', 'img_sha': ''}
        saves.append((key, channel_id, message_id))

    scan_spy = AsyncMock(side_effect=AssertionError('must not rescan on approval'))
    with (patch.object(bot, 'bot', SimpleNamespace(user=SimpleNamespace(id=1))),
          patch.object(bot, '_panel_audit_signatures',
                       return_value={'gate': ({'gate:verify'}, 'gate')}),
          patch.object(bot, '_panel_recovery_target', return_value=channel),
          patch.object(panel_publish := __import__('panel_publish_store'),
                       'adopt', side_effect=sqlite3.OperationalError('no such table: panel_publish_attempts')),
          patch.object(panel_publish, 'adopt_without_ledger', side_effect=fake_adopt_legacy),
          patch.object(bot, '_scan_panel_candidates', scan_spy),
          patch.object(bot, '_PANEL_NEW_PUBLICATION_ENABLED', False)):
        await bot._approve_panel_candidate(guild, 'gate', 10, 50, None,
                                           scan_results=([(10, 50, 'legacy')], 0, 0))
    # إصلاح H27: لا مسح REST ثانٍ — والمرجع سُجّل بعد إعادة التحقق الموجّه فقط.
    scan_spy.assert_not_awaited()
    assert saves == [('gate', 10, 50)]
    item.edit.assert_not_awaited()
    item.delete.assert_not_awaited()


# ══════════════════════ M33: مقياس صادق + الحفاظ على المرفق القديم ══════════════════════

def test_dedup_metric_is_structurally_truthful():
    components = bot._panels_subsystem.components

    # إصلاح M33: لا يوجد dedup في الموديول — المقياس ثابت صفر ومُوثّق، وليس عدّادًا ميتًا.
    assert components._PANELS_DEDUP_ACTIONS == 0
    assert bot.upsert_panel is components.upsert_panel


@pytest.mark.asyncio
async def test_roles_sync_edit_without_new_file_preserves_old_attachment():
    guild = SimpleNamespace(id=431)
    tracked = SimpleNamespace(id=10, author=SimpleNamespace(id=77), attachments=[],
                              embeds=[], components=[], edit=AsyncMock(), delete=AsyncMock(),
                              pinned=False)
    channel = SimpleNamespace(id=20, fetch_message=AsyncMock(return_value=tracked), send=AsyncMock())
    dummy_view = SimpleNamespace(children=[])
    embed = discord.Embed(title='Roles 0')
    cfg = {'panels': {'roles_multi': [10], 'roles_multi_channels': [20]}}
    with (patch.object(bot, 'bot', SimpleNamespace(user=SimpleNamespace(id=77))),
          patch.object(bot, 'find_text_channel', return_value=channel),
          patch.object(bot, 'get_cfg', return_value=cfg),
          patch.object(bot, 'roles_panel_embeds', return_value=[embed, object(), object()]),
          patch.object(bot, 'NationPanelView', return_value=dummy_view),
          patch.object(bot, 'GamesPanelView', return_value=dummy_view),
          patch.object(bot, 'StreamerPanelView', return_value=dummy_view),
          patch.object(bot, '_format_outgoing_view'), patch.object(bot.C, 'bidi_fix_embed'),
          patch.object(bot, '_apply_panel_marker'), patch.object(bot, 'asset_path', return_value=None),
          patch.object(bot, '_asset_file_sha256', return_value=''),
          patch.object(bot, '_panel_fingerprint', return_value='new'),
          patch.object(bot, '_message_matches_panel', return_value=False)):
        changed, cleaned, errors = await bot._sync_roles_panels(guild, tracked_only=True)
    assert (changed, cleaned) == (1, 0)
    # إصلاح M33: بدون ملف جديد → MISSING (وليس مصفوفة فاضية تمسح الصورة القديمة).
    assert tracked.edit.await_args.kwargs['attachments'] is discord.utils.MISSING
    tracked.delete.assert_not_awaited()
    channel.send.assert_not_awaited()


# ══════════════════════ M34: صلاحيات أزرار إدارة القنوات في rooms ══════════════════════

@pytest.mark.asyncio
async def test_admin_room_lock_requires_staff3_or_room_owner():
    components = bot._rooms_subsystem.components
    guild = SimpleNamespace(id=1, get_channel=lambda _cid: None)
    outsider = member(99, guild_id=1)
    i = interaction(outsider, guild)
    with (patch.object(bot, 'staff_level', return_value=0),
          patch.object(bot, '_gr_row', return_value={'owner_id': 77})):
        view = components.AdminEditRoomActionsView(500)
        await view.toggle_lock.callback(i)
        assert 'القفل/الفتح للمشرف (مستوى 3+) أو مالك الروم نفسها فقط' in i.response.send_message.await_args.args[0]

    owner = member(77, guild_id=1)
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = 500
    ch.overwrites_for.return_value = SimpleNamespace(send_messages=None)
    ch.set_permissions = AsyncMock()
    guild = SimpleNamespace(id=1, get_channel=lambda _cid: ch, default_role=object())
    i2 = interaction(owner, guild)
    with (patch.object(bot, 'staff_level', return_value=0),
          patch.object(bot, '_gr_row', return_value={'owner_id': 77}),
          patch.object(bot, 'get_role', return_value=None)):
        await view.toggle_lock.callback(i2)
        ch.set_permissions.assert_awaited_once()
        i2.followup.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_room_media_tag_requires_staff2():
    components = bot._rooms_subsystem.components
    guild = SimpleNamespace(id=1, get_channel=lambda _cid: None)
    low = member(99, guild_id=1)
    i = interaction(low, guild)
    view = components.AdminEditRoomActionsView(500)
    with patch.object(bot, 'staff_level', return_value=1):
        await view.toggle_media.callback(i)
        assert 'وسم وضع الميديا لمستوى إدارة 2+' in i.response.send_message.await_args.args[0]

    ch = MagicMock(spec=discord.TextChannel)
    ch.id = 500
    guild = SimpleNamespace(id=1, get_channel=lambda _cid: ch)
    i2 = interaction(member(99, guild_id=1), guild)
    with (patch.object(bot, 'staff_level', return_value=2),
          patch.object(bot, 'get_cfg', return_value={'media_channels': []}),
          patch.object(bot, 'cfg_update'),
          patch.object(bot, 'get_role', return_value=None)):
        await view.toggle_media.callback(i2)
        assert 'وضع الصور والفيديوهات فقط' in i2.response.send_message.await_args.args[0]


def test_critical_channel_protection_uses_canonical_normalization():
    components = bot._rooms_subsystem.components
    # المقارنة القياسية: نفس الاسم بأحرف كبيرة مختلفة يظل محميًا (المقارنة الخام كانت تتفوّته).
    for name in (bot.C.CH_SERVER_LOG, bot.C.CH_SERVER_LOG.upper(), bot.C.CH_PUNISH_LOG):
        assert bot.C.normalize_discord_name(name) in components._arm_critical_channel_names()
    assert bot.C.normalize_discord_name('general-chat') not in components._arm_critical_channel_names()


@pytest.mark.asyncio
async def test_delete_pick_blocks_critical_channels_and_binds_requester():
    components = bot._rooms_subsystem.components
    guild = SimpleNamespace(id=1)
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = 900
    ch.name = bot.C.CH_SERVER_LOG.upper()   # متغيّر الشكل لكنه نفس القناة الحرجة
    ch.mention = '<#900>'
    guild.get_channel = lambda cid: ch if cid == 900 else None
    i = interaction(member(7, guild_id=1), guild)
    i.data = {'values': ['900']}
    view = components.AdminDeleteChannelPickView()
    with patch.object(bot, 'staff_level', return_value=5):
        await view._pick(i)
        assert 'محمية من الحذف' in i.response.send_message.await_args.args[0]

    ch.name = 'random-room'
    i2 = interaction(member(7, guild_id=1), guild)
    i2.data = {'values': ['900']}
    with patch.object(bot, 'staff_level', return_value=5):
        await view._pick(i2)
        confirm = i2.response.send_message.await_args.kwargs['view']
        assert isinstance(confirm, components.AdminDeleteConfirmView)
        assert confirm.requester_id == 7


@pytest.mark.asyncio
async def test_delete_confirm_rechecks_requester_and_critical_name():
    components = bot._rooms_subsystem.components
    guild = SimpleNamespace(id=1)
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = 900
    ch.name = 'random-room'
    ch.delete = AsyncMock()
    guild.get_channel = lambda cid: ch if cid == 900 else None

    view = components.AdminDeleteConfirmView(900, 'random-room', requester_id=7)
    other = interaction(member(9, guild_id=1), guild)
    with patch.object(bot, 'staff_level', return_value=5):
        await view.confirm.callback(other)
        assert 'مرتبط بالعضو اللي فتحه بس' in other.response.send_message.await_args.args[0]
        ch.delete.assert_not_awaited()

    # القناة اتبّت قناة حرجة بعد فتح التأكيد — الفحص وقت التأكيد يمنع الحذف.
    ch.name = bot.C.CH_PUNISH_LOG
    owner = interaction(member(7, guild_id=1), guild)
    with patch.object(bot, 'staff_level', return_value=5):
        await view.confirm.callback(owner)
        assert 'محمية من الحذف' in owner.response.send_message.await_args.args[0]
        ch.delete.assert_not_awaited()

    ch.name = 'random-room'
    with (patch.object(bot, 'staff_level', return_value=5),
          patch.object(bot, '_send_server_log', new=AsyncMock())):
        await view.confirm.callback(owner)
        ch.delete.assert_awaited_once_with(reason=f'AdminRoomManager delete by {owner.user}')


# ══════════════════════ إصلاح جوهري: أولاد القسم يُحذفون صراحةً (سلوك API الحقيقي) ══════════════════════

def _wipe_guild(channels, *, threads=()):
    return SimpleNamespace(
        id=7,
        channels=list(channels),
        text_channels=[ch for ch in channels if isinstance(ch, MagicMock)],
        threads=list(threads),
        roles=[],
        owner_id=9,
        default_role=object(),
        me=SimpleNamespace(roles=[], top_role=object()),
        get_member=lambda _member_id: None,
        fetch_scheduled_events=AsyncMock(return_value=[]),
        fetch_automod_rules=AsyncMock(return_value=[]),
    )


def _wipe_interaction(guild, kept):
    admin = MagicMock(spec=discord.Member)
    admin.id, admin.mention, admin.bot, admin.roles = 5, '<@5>', False, []
    admin.guild = guild
    return SimpleNamespace(id=(10 << 22), guild=guild, channel=kept, user=admin,
                           followup=SimpleNamespace(send=AsyncMock()))


@pytest.mark.asyncio
async def test_wipe_deletes_category_children_explicitly_without_cascade_assumption():
    import importlib
    wipe_store = importlib.import_module('db.wipe')
    kept = MagicMock(spec=discord.TextChannel)
    kept.id, kept.mention = 101, '#setup'
    kept.edit = AsyncMock()
    kept.send = AsyncMock()
    category = MagicMock(spec=discord.CategoryChannel)
    category.id = 300
    category.category_id = None
    category.delete = AsyncMock()
    child1 = MagicMock(spec=discord.TextChannel)
    child1.id, child1.category_id, child1.mention = 301, 300, '#c1'
    child1.delete = AsyncMock()
    child1.webhooks = AsyncMock(return_value=[])
    child2 = MagicMock(spec=discord.TextChannel)
    child2.id, child2.category_id, child2.mention = 302, 300, '#c2'
    child2.delete = AsyncMock()
    child2.webhooks = AsyncMock(return_value=[])
    standalone = MagicMock(spec=discord.TextChannel)
    standalone.id, standalone.category_id, standalone.mention = 400, None, '#free'
    standalone.delete = AsyncMock()
    standalone.webhooks = AsyncMock(return_value=[])
    guild = _wipe_guild([kept, category, child1, child2, standalone])
    interaction = _wipe_interaction(guild, kept)
    with (patch.object(bot, '_db', MagicMock()),
          patch.object(wipe_store, 'preflight'), patch.object(wipe_store, 'clear'),
          patch.object(bot, 'staff_level', return_value=5)):
        view = bot.WipeConfirmView(5, guild.id)
        view._started = True
        view.parent = SimpleNamespace(id=(9 << 22), edit_original_response=AsyncMock())
        await view._execute_wipe(interaction)
    category.delete.assert_awaited_once_with(reason='wipe')
    standalone.delete.assert_awaited_once_with(reason='wipe')
    # ديسكورد لا يحذف أولاد القسم عند حذف القسم (توثيق API الرسمي) —
    # المسح يجب أن يحذفهم صراحةً واحدًا واحدًا ولا يتركهم يتامى على السيرفر.
    child1.delete.assert_awaited_once_with(reason='wipe')
    child2.delete.assert_awaited_once_with(reason='wipe')
    summary = interaction.followup.send.await_args.args[0]
    assert 'اتمسح **4** عنصر' in summary
    assert 'اتحافظ على **0**' in summary


@pytest.mark.asyncio
async def test_wipe_aborts_database_clear_when_zero_discord_resources_deleted():
    import importlib
    wipe_store = importlib.import_module('db.wipe')
    kept = MagicMock(spec=discord.TextChannel)
    kept.id, kept.mention = 101, '#setup'
    kept.edit = AsyncMock()
    kept.send = AsyncMock()
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason='missing'), 'no perms')
    blocked = MagicMock(spec=discord.TextChannel)
    blocked.id, blocked.mention = 102, '#x'
    blocked.delete = AsyncMock(side_effect=forbidden)
    guild = _wipe_guild([kept, blocked])
    interaction = _wipe_interaction(guild, kept)
    clear_spy = AsyncMock()
    with (patch.object(bot, '_db', MagicMock()),
          patch.object(wipe_store, 'preflight'), patch.object(wipe_store, 'clear', clear_spy),
          patch.object(bot, 'staff_level', return_value=5)):
        view = bot.WipeConfirmView(5, guild.id)
        view._started = True
        view.parent = SimpleNamespace(id=(9 << 22), edit_original_response=AsyncMock())
        await view._execute_wipe(interaction)
    clear_spy.assert_not_awaited()
    message = interaction.followup.send.await_args.args[0]
    assert 'ممسحتش حاجة من Discord فعلًا' in message
    assert 'ممسحناش قاعدة البيانات' in message


# ══════════════════════ L23: انتهاء التأكيد بوضوح + حارس الضغط المزدوج ══════════════════════

@pytest.mark.asyncio
async def test_wipe_confirm_timeout_disables_children_and_ends_clearly():
    view = bot.WipeConfirmView(5, 7)
    view.parent = SimpleNamespace(edit_original_response=AsyncMock())
    await view.on_timeout()
    assert all(child.disabled for child in view.children)
    args, kwargs = view.parent.edit_original_response.await_args
    assert 'انتهت صلاحية التأكيد' in kwargs['content']
    # إصلاح L23: لا إعادة ربط نفس الـ view المنتهي — النهاية واضحة بـ view=None.
    assert kwargs['view'] is None
    assert view._cancelled is True


@pytest.mark.asyncio
async def test_room_pin_settings_button_has_reentrancy_token_guard(database):
    components = bot._admin_subsystem.components
    user = member(102, [42])
    guild = SimpleNamespace(id=1, owner_id=100, get_channel=lambda _cid: None)
    i = interaction(user, guild)
    i.token = 'synthetic-token'
    view = components.ControlRoomPinConfirm(102, 1, 500, (400, 1))
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await view.settings.callback(i)
        i.response.send_modal.assert_awaited_once()
        first_modal = i.response.send_modal.await_args.args[0]
        assert isinstance(first_modal, components.ControlRoomSettingsModal)
        # الضغطة الثانية أثناء الجلسة تُرفض بالحارس — لا نوافذ متزامنة.
        i2 = interaction(user, guild)
        i2.token = 'other-token'
        await view.settings.callback(i2)
        assert 'في نافذة إعداد مفتوحة بالفعل' in i2.response.send_message.await_args.args[0]
        i2.response.send_modal.assert_not_awaited()


# ══════════════════════ L24: ربط أزرار التحكم بالسيرفر + الطالب ══════════════════════

@pytest.mark.asyncio
async def test_control_game_actions_reject_cross_guild_and_foreign_requester(database):
    from content_game_preferences import read
    components = bot._admin_subsystem.components
    owner = member(102, [42])
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        view = components.ControlGameActions(102, 1, 'cs2')
        i = interaction(owner)
        await view.apply(i, True)
        assert read(database, 1, 'cs2') is True

        # ضغطة من سيرفر آخر بنفس الهوية (control_authorized وحده ما كانش يمنعها).
        foreign_member = member(102, [42], guild_id=2)
        foreign_i = interaction(foreign_member, SimpleNamespace(id=2, owner_id=100))
        await view.apply(foreign_i, False)
        assert 'للمالك فقط' in foreign_i.response.send_message.await_args.args[0]
        assert read(database, 1, 'cs2') is True

        # طالب مختلف في نفس السيرفر يُرفض أيضًا.
        other = interaction(member(103, [42]))
        await view.apply(other, False)
        assert 'للمالك فقط' in other.response.send_message.await_args.args[0]
        assert read(database, 1, 'cs2') is True


@pytest.mark.asyncio
async def test_control_source_actions_reject_cross_guild(database):
    import guild_content_settings as settings
    components = bot._admin_subsystem.components
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO guild_content_settings(guild_id,source,channel_id,enabled,updated_at) "
                     "VALUES(1,'steamnews-cs2',500,0,1)")
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 500
    guild = SimpleNamespace(id=1, owner_id=100, get_channel=lambda _id: channel, me=object())
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True,
                                                           embed_links=True)
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        view = components.ControlSourceActions(102, 1, 'steamnews-cs2')
        await view.apply(interaction(member(102, [42]), guild), True)
        assert settings.read(database, 1, 'steamnews-cs2') == (500, 0)

        # ضغطة من سيرفر آخر (نفس الطالب، وصلاحية المؤسس سارية هناك) تُرفض بالربط بالسيرفر.
        foreign_guild = SimpleNamespace(id=2, owner_id=100, get_channel=lambda _id: channel, me=object())
        foreign_member = member(102, [42], guild_id=2)
        foreign_i = interaction(foreign_member, foreign_guild)
        await view.apply(foreign_i, True)
        assert 'للمالك فقط' in foreign_i.response.send_message.await_args.args[0]
        assert settings.read(database, 1, 'steamnews-cs2') == (500, 0)
