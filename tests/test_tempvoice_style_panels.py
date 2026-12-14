"""واجهات نمط TempVoice: كل panel واجهة أزرار تنفيذية بنتائج ephemeral.

يغطي:
- واجهة الأعضاء (بطاقتي/المكافأة/دعوتي/الأنشطة) عبر إعادة استخدام دوال الأوامر.
- واجهة الإدارة (الصحة/الإعلان/MVP/الطوارئ/أدوات المؤسس) مع بوابة المستويات.
- واجهة الروومات الترفيهية (لوحة غرفتي/غرفي النشطة/الإنشاء) + تقرير الإدارة.
- أزرار القوانين/السوق/التذاكر الجديدة + الـ embeds الموحّدة (footer + ephemeral).
"""
import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot


def _member(uid=2, level=2):
    m = MagicMock(spec=discord.Member)
    m.id = uid
    m.bot = False
    m.guild = MagicMock()
    m.roles = []
    m.mention = f"<@{uid}>"
    return m


def _interaction(member=None, guild_id=1, channel_id=100):
    member = member or _member()
    guild = SimpleNamespace(id=guild_id, get_channel=lambda cid: None,
                            get_member=lambda uid: member, text_channels=[],
                            categories=[], me=None)
    return SimpleNamespace(
        guild=guild, user=member, guild_id=guild_id, channel_id=channel_id, id=900,
        channel=None,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(),
                                 send_modal=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        message=SimpleNamespace(id=555, edit=AsyncMock()),
        data={},
    )


# ───────────────────────── واجهة الأعضاء ─────────────────────────

def test_member_profile_and_daily_buttons_delegate_to_commands():
    async def run():
        inter = _interaction()
        view = bot.MemberQuickGuideView()
        profile_btn = next(x for x in view.children if x.custom_id == "mqg_profile")
        daily_btn = next(x for x in view.children if x.custom_id == "mqg_daily")
        stub_profile = SimpleNamespace(callback=AsyncMock())
        stub_daily = SimpleNamespace(callback=AsyncMock())
        with (patch.object(bot, "profile_cmd", stub_profile),
              patch.object(bot, "daily_cmd", stub_daily)):
            await profile_btn.callback(inter)
            await daily_btn.callback(inter)
        stub_profile.callback.assert_awaited_once_with(inter)
        stub_daily.callback.assert_awaited_once_with(inter)
    asyncio.run(run())


def test_member_activities_card_is_ephemeral_with_command_mentions():
    async def run():
        inter = _interaction()
        view = bot.MemberQuickGuideView()
        btn = next(x for x in view.children if x.custom_id == "mqg_activities")
        await btn.callback(inter)
        kwargs = inter.response.send_message.await_args.kwargs
        assert kwargs.get("ephemeral") is True
        embed = kwargs.get("embed")
        assert embed is not None
        # المينشنات غير المتزامنة ترجع كود نصي — لا يظهر ما يُعرَف بـ None
        assert "None" not in embed.description
    asyncio.run(run())


def test_member_invite_button_reuses_shared_helper():
    async def run():
        inter = _interaction()
        view = bot.MemberQuickGuideView()
        btn = next(x for x in view.children if x.custom_id == "mqg_invites")
        bot._community_subsystem.components  # تهيئة الكوج قبل الوصول للوحة
        row = {"code": "abc123", "real_joins": 3, "total_joins": 5, "left_joins": 1}
        async def fake_ensure(guild, member):
            return row, None
        async def fake_card(interaction, r, header_note=None):
            await interaction.followup.send("card", ephemeral=True)
        with (patch.object(bot, "_ensure_personal_invite", fake_ensure),
              patch.object(bot, "_send_private_invite_card", fake_card),
              patch.object(bot, "_invite_tier_for_member", return_value="member")):
            await btn.callback(inter)
        inter.followup.send.assert_awaited_once()
        assert inter.followup.send.await_args.kwargs.get("ephemeral") is True
    asyncio.run(run())


# ───────────────────────── واجهة الإدارة ─────────────────────────

def test_staff_buttons_denied_for_regular_members():
    async def run():
        view = bot.StaffOpsGuideView()
        for custom_id, min_level in (("ops_health", 4), ("ops_announce", 4),
                                     ("ops_mvp", 4), ("ops_raidmode", 4), ("ops_owner", 5)):
            inter = _interaction()
            with patch.object(bot, "staff_level", return_value=0):
                btn = next(x for x in view.children if x.custom_id == custom_id)
                await btn.callback(inter)
            msg = inter.response.send_message.await_args.args[0]
            assert "❌" in msg
    asyncio.run(run())


def test_owner_tools_button_shows_l5_guide_ephemeral():
    async def run():
        inter = _interaction()
        view = bot.StaffOpsGuideView()
        btn = next(x for x in view.children if x.custom_id == "ops_owner")
        with patch.object(bot, "staff_level", return_value=5):
            await btn.callback(inter)
        kwargs = inter.response.send_message.await_args.kwargs
        assert kwargs.get("ephemeral") is True
        am = kwargs.get("allowed_mentions")
        assert am is not None and am.everyone is False and am.users is False and am.roles is False
    asyncio.run(run())


def test_health_button_invokes_health_command_callback():
    async def run():
        inter = _interaction()
        view = bot.StaffOpsGuideView()
        btn = next(x for x in view.children if x.custom_id == "ops_health")
        stub_health = SimpleNamespace(callback=AsyncMock())
        with (patch.object(bot, "staff_level", return_value=4),
              patch.object(bot, "health_cmd", stub_health)):
            await btn.callback(inter)
        stub_health.callback.assert_awaited_once_with(inter)
    asyncio.run(run())


def test_announce_modal_submits_through_announce_command():
    async def run():
        inter = _interaction()
        modal_type = bot._community_subsystem.components._AnnounceQuickModal
        modal = modal_type()
        modal.announce_text.component._value = "إعلان تجريبي"
        modal.event_time.component._value = ""
        stub_announce = SimpleNamespace(callback=AsyncMock())
        with patch.object(bot, "announce_cmd", stub_announce):
            await modal.on_submit(inter)
        stub_announce.callback.assert_awaited_once_with(inter, "إعلان تجريبي", None)
    asyncio.run(run())


def test_raidmode_quick_view_calls_lockdown_runtime():
    async def run():
        inter = _interaction()
        view_type = bot._community_subsystem.components._RaidModeQuickView
        view = view_type()
        start_btn = next(x for x in view.children if getattr(x, "label", "").startswith("🚨"))
        with patch.object(bot, "start_lockdown", new=AsyncMock(return_value="ok")) as sl:
            await start_btn.callback(inter)
        sl.assert_awaited_once()
        inter.followup.send.assert_awaited_once()
        assert inter.followup.send.await_args.kwargs.get("ephemeral") is True
    asyncio.run(run())


# ───────────────────────── واجهة الروومات ─────────────────────────

@pytest.fixture
def rooms_db(tmp_path):
    path = str(tmp_path / "rooms.sqlite")
    with sqlite3.connect(path) as conn:
        conn.executescript("""
          CREATE TABLE smart_rooms (
            guild_id INTEGER NOT NULL, category_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL, voice_ids TEXT NOT NULL DEFAULT '[]',
            owner_id INTEGER NOT NULL, kind TEXT NOT NULL DEFAULT 'game',
            game TEXT NOT NULL DEFAULT '', limit_n INTEGER NOT NULL DEFAULT 0,
            locked INTEGER NOT NULL DEFAULT 0, peak INTEGER NOT NULL DEFAULT 0,
            card_id INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
            PRIMARY KEY (guild_id, category_id));
          CREATE TABLE game_rooms (
            channel_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
            owner_id INTEGER NOT NULL, game TEXT NOT NULL DEFAULT 'General',
            emoji TEXT NOT NULL DEFAULT '🌐', mode TEXT NOT NULL DEFAULT 'general',
            limit_n INTEGER NOT NULL DEFAULT 0, locked INTEGER NOT NULL DEFAULT 0,
            permitted_ids TEXT NOT NULL DEFAULT '[]', blocked_ids TEXT NOT NULL DEFAULT '[]',
            peak INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
        """)
        conn.execute("INSERT INTO smart_rooms VALUES (1,777,888,'[999]',2,'game','',0,0,3,0,10.0)")
    return path


def test_hangout_hub_my_panel_opens_owner_controls(rooms_db):
    async def run():
        inter = _interaction()
        view = bot.HangoutHubView()
        btn = next(x for x in view.children if x.custom_id == "hh_my_panel")
        with (patch.object(bot.C, "DB_FILE", rooms_db),
              patch.object(bot, "_db", sqlite3.connect(rooms_db)),
              patch.object(bot._rooms_subsystem.components, "_sr_row",
                           return_value={"guild_id": 1, "category_id": 777, "chat_id": 888,
                                         "voice_ids": [999], "owner_id": 2, "kind": "game",
                                         "game": "", "limit_n": 0, "locked": False,
                                         "peak": 3, "card_id": 0, "created_at": 10.0}),
              patch.object(bot._rooms_subsystem.components, "_sr_panel_embed",
                           return_value=discord.Embed(title="room"))):
            await btn.callback(inter)
        kwargs = inter.response.send_message.await_args.kwargs
        assert kwargs.get("ephemeral") is True
        assert isinstance(kwargs.get("view"), bot.SmartOwnerPanelView)
    asyncio.run(run())


def test_hangout_hub_my_panel_no_room_falls_back(rooms_db):
    async def run():
        inter = _interaction(member=_member(uid=42))
        view = bot.HangoutHubView()
        btn = next(x for x in view.children if x.custom_id == "hh_my_panel")
        with (patch.object(bot.C, "DB_FILE", rooms_db),
              patch.object(bot, "_db", sqlite3.connect(rooms_db))):
            await btn.callback(inter)
        msg = inter.response.send_message.await_args.args[0]
        assert "معندكش روم" in msg
    asyncio.run(run())


def test_member_rooms_report_ephemeral_empty(rooms_db):
    async def run():
        inter = _interaction(member=_member(uid=42))
        helper = bot._rooms_subsystem.components.send_member_rooms_report
        with (patch.object(bot.C, "DB_FILE", rooms_db),
              patch.object(bot, "_db", sqlite3.connect(rooms_db))):
            await helper(inter)
        msg = inter.response.send_message.await_args.args[0]
        assert "معندكش روم" in msg
        assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True
    asyncio.run(run())


def test_admin_rooms_report_gated_to_l3(rooms_db):
    async def run():
        inter = _interaction()
        helper = bot._rooms_subsystem.components.send_admin_rooms_report
        with patch.object(bot, "staff_level", return_value=2):
            await helper(inter)
        msg = inter.response.send_message.await_args.args[0]
        assert "❌" in msg and "L3" in msg
    asyncio.run(run())


def test_game_hub_howto_ephemeral():
    async def run():
        inter = _interaction()
        view = bot.GameHubPanelView()
        btn = next(x for x in view.children if x.custom_id == "ghub_howto")
        await btn.callback(inter)
        kwargs = inter.response.send_message.await_args.kwargs
        assert kwargs.get("ephemeral") is True
    asyncio.run(run())


# ───────────────── القوانين / السوق / التذاكر ─────────────────

def test_rules_ack_points_to_verify_channel():
    async def run():
        inter = _interaction()
        verify_ch = SimpleNamespace(mention="<#55>")
        cmds_ch = SimpleNamespace(mention="<#66>")
        with (patch.object(bot, "find_text_channel",
                           side_effect=lambda g, name: verify_ch if name == bot.C.CH_VERIFY else cmds_ch)):
            view = bot.RulesAckView()
            btn = next(x for x in view.children if x.custom_id == "rules_ack")
            await btn.callback(inter)
        msg = inter.response.send_message.await_args.args[0]
        assert "<#55>" in msg and "<#66>" in msg
        assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True
    asyncio.run(run())


def test_shop_my_services_lists_rows(tmp_path):
    async def run():
        path = str(tmp_path / "shop.sqlite")
        with sqlite3.connect(path) as conn:
            conn.executescript("""
              CREATE TABLE services (id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL, seller_id INTEGER NOT NULL,
                title TEXT NOT NULL, description TEXT NOT NULL, price TEXT NOT NULL,
                contact TEXT NOT NULL, message_id INTEGER, channel_id INTEGER,
                created_at REAL NOT NULL);
            """)
            conn.execute("INSERT INTO services (guild_id, seller_id, title, description, price, contact, created_at) "
                         "VALUES (1, 2, 'خدمة تصميم', 'وصف', '50 جنيه', 'discord', 1.0)")
        inter = _interaction()
        helper = bot._shop_subsystem.components.send_my_services_ephemeral
        with (patch.object(bot.C, "DB_FILE", path),
              patch.object(bot, "_db", sqlite3.connect(path))):
            await helper(inter)
        kwargs = inter.response.send_message.await_args.kwargs
        assert kwargs.get("ephemeral") is True
        assert "خدمة تصميم" in kwargs["embed"].description
    asyncio.run(run())


def test_shop_my_services_empty(tmp_path):
    async def run():
        path = str(tmp_path / "shop2.sqlite")
        with sqlite3.connect(path) as conn:
            conn.executescript("""
              CREATE TABLE services (id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL, seller_id INTEGER NOT NULL,
                title TEXT NOT NULL, description TEXT NOT NULL, price TEXT NOT NULL,
                contact TEXT NOT NULL, message_id INTEGER, channel_id INTEGER,
                created_at REAL NOT NULL);
            """)
        inter = _interaction()
        helper = bot._shop_subsystem.components.send_my_services_ephemeral
        with (patch.object(bot.C, "DB_FILE", path),
              patch.object(bot, "_db", sqlite3.connect(path))):
            await helper(inter)
        msg = inter.response.send_message.await_args.args[0]
        assert "معندكش خدمات" in msg
    asyncio.run(run())


def test_tickets_mine_lists_ticket_and_deal_channels(tmp_path):
    async def run():
        path = str(tmp_path / "tickets.sqlite")
        with sqlite3.connect(path) as conn:
            conn.executescript("""
              CREATE TABLE shop_deals (id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
                service_id INTEGER NOT NULL DEFAULT 0, buyer_id INTEGER NOT NULL,
                seller_id INTEGER NOT NULL DEFAULT 0, details TEXT NOT NULL DEFAULT '',
                price TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
                buyer_ok INTEGER NOT NULL DEFAULT 0, seller_ok INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL);
            """)
            conn.execute("INSERT INTO shop_deals (guild_id, channel_id, buyer_id, status, created_at) "
                         "VALUES (1, 777, 2, 'open', 1.0)")
        inter = _interaction()
        ticket_ch = SimpleNamespace(mention="<#888>", topic="ticket|2|support")
        plain_ch = SimpleNamespace(mention="<#999>", topic=None)
        deal_ch = SimpleNamespace(mention="<#777>")
        category = SimpleNamespace(name=bot.C.CAT_SHOP, text_channels=[plain_ch, ticket_ch])
        inter.guild.categories = [category]
        inter.guild.get_channel = lambda cid: {777: deal_ch}.get(cid)
        helper = bot._tickets_subsystem.components.send_my_tickets_ephemeral
        with (patch.object(bot.C, "DB_FILE", path),
              patch.object(bot, "_db", sqlite3.connect(path))):
            await helper(inter)
        kwargs = inter.response.send_message.await_args.kwargs
        assert kwargs.get("ephemeral") is True
        desc = kwargs["embed"].description
        assert "<#888>" in desc and "<#777>" in desc
    asyncio.run(run())


# ───────────────────── الـ embeds الموحّدة ─────────────────────

def test_panel_embeds_follow_tempvoice_style():
    emb = bot._commands_guide_embed()
    assert "واجهة الأعضاء" in emb.title
    assert "اضغط الأزرار تحت" in emb.description
    assert emb.footer.text is not None and "Press the buttons below" in emb.footer.text
    lvl = bot._levelup_guide_embed()
    assert "واجهة المستويات" in lvl.title and lvl.footer.text
    staff = bot._staff_ops_guide_embed()
    assert "واجهة الإدارة" in staff.title and "L5" in staff.description
    hangout = bot.hangout_hub_panel_embed()
    assert "واجهة الروومات الترفيهية" in hangout.title and hangout.footer.text
    shop = bot.shop_panel_embed()
    assert "واجهة السوق" in shop.title and "خدماتي" in shop.description
    tickets = bot.ticket_panel_embed()
    assert "واجهة التذاكر" in tickets.title and "تذاكري" in tickets.description


def test_static_specs_wire_hub_views():
    specs = {key: view for _ch, key, _e, view, _img in bot._get_static_panel_specs()}
    assert specs["smart_hub"] is bot.HangoutHubView
    assert specs["rules"] is bot.RulesAckView
