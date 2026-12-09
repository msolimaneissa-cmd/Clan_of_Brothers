"""اختبارات مركزة لإصلاحات تدقيق الروومات (H6-H11, L7, L8, M27) على قواعد اصطناعية كاملة المخطط."""
import asyncio
from contextlib import ExitStack
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot
import game_room_reservations as reservations
from db import connection, room_cleanup, room_instances


class FakeMember:
    def __init__(self, uid, admin=True):
        self.id = uid
        self.guild_permissions = SimpleNamespace(administrator=admin)


class FakeVoice:
    def __init__(self, guild, name):
        self.guild, self.name = guild, name


def interaction(*, user, guild, channel=None, data=None, message=None):
    return SimpleNamespace(user=user, guild=guild, channel=channel, data=data, message=message,
                           response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


def room_record(channel_id=101, guild_id=1, owner_id=2, game="Valorant"):
    return {"channel_id": channel_id, "guild_id": guild_id, "owner_id": owner_id,
            "game": game, "emoji": "🎮", "mode": "trio", "limit_n": 3,
            "locked": False, "name_pinned": False, "status_text": "Team room",
            "panel_msg_id": 0, "lfg_msg_id": 0, "lfg_channel_id": 0,
            "permitted_ids": [], "blocked_ids": [], "peak": 0,
            "joined_ever": False, "empty_since": 0.0, "created_at": 1_800_000_000.0}


def not_found():
    return discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "missing")


def absent_guild(guild_id=1):
    """سيرفر مضاعف: الكاش فاضي وfetch_channel يجيب 404 مؤكد لكل معرّف."""
    guild = SimpleNamespace(id=guild_id, owner_id=10, unavailable=False,
                            get_channel=lambda _cid: None,
                            me=SimpleNamespace(guild_permissions=SimpleNamespace(administrator=True)))
    guild.fetch_channels = AsyncMock(return_value=[])

    async def fetch_channel(_channel_id):
        raise not_found()

    guild.fetch_channel = fetch_channel
    return guild


def existing_guild(channel_id, channel, guild_id=1):
    guild = SimpleNamespace(id=guild_id, unavailable=False,
                            me=SimpleNamespace(guild_permissions=SimpleNamespace(administrator=True)))
    guild.get_channel = lambda cid: channel if cid == channel_id else None
    guild.fetch_channels = AsyncMock(return_value=[])
    return guild


def seed_tracked_room(db_path, guild_id=1, owner_id=2, channel_id=101):
    attempt = room_instances.reserve(
        db_path, guild_id, owner_id, "Valorant",
        channel_count=10, max_channels=475, max_active=400)
    room_instances.begin_create(db_path, guild_id, owner_id, attempt)
    room_instances.record_created(
        db_path, guild_id, owner_id, attempt,
        room_record(channel_id=channel_id, guild_id=guild_id, owner_id=owner_id))
    return attempt


def seed_stuck_intent(db_path, *, state="dispatching", channel_id=None, age_seconds=700,
                      guild_id=1, owner_id=2):
    attempt = room_instances.reserve(
        db_path, guild_id, owner_id, "Valorant",
        channel_count=10, max_channels=475, max_active=400)
    room_instances.begin_create(db_path, guild_id, owner_id, attempt)
    if state == "unknown":
        room_instances.mark_create_unknown(db_path, guild_id, owner_id, attempt,
                                           channel_id=channel_id)
    stale = time.time() - age_seconds
    # المخطط يشترط updated_at >= created_at — نتراجع بالاثنين معًا لصنع نية عالقة قديمة
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE room_instance_intents SET created_at=?, updated_at=? "
                     "WHERE attempt_nonce=?", (stale, stale, attempt))
    return attempt


# ─────────────────────────── H6: delete_game_room بعد تأكيد 404 ───────────────────────────

def test_h6_confirmed_not_found_deletes_room_records(tmp_path):
    db_path = str(tmp_path / "h6.sqlite")
    db = connection.open_runtime(db_path, {})
    seed_tracked_room(db_path)
    guild = absent_guild()
    room = room_record()
    async def run():
        with (patch.object(bot.C, "DB_FILE", db_path), patch.object(bot, "_db", db),
              patch.object(bot.bot, "get_guild", return_value=guild),
              patch.object(bot, "_send_server_log", new=AsyncMock()),
              patch.object(bot.F, "send_after_action_card", new=AsyncMock())):
            assert await bot.delete_game_room(room) is True
    asyncio.run(run())
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM game_rooms").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM room_instance_intents").fetchone() == (0,)


def test_h6_uncertain_fetch_error_preserves_records(tmp_path):
    db_path = str(tmp_path / "h6-uncertain.sqlite")
    db = connection.open_runtime(db_path, {})
    seed_tracked_room(db_path)
    guild = absent_guild()

    async def uncertain_fetch(_channel_id):
        raise discord.HTTPException(SimpleNamespace(status=500), "synthetic outage")

    guild.fetch_channel = uncertain_fetch
    async def run():
        with (patch.object(bot.C, "DB_FILE", db_path), patch.object(bot, "_db", db),
              patch.object(bot.bot, "get_guild", return_value=guild)):
            assert await bot.delete_game_room(room_record()) is False
    asyncio.run(run())
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM game_rooms").fetchone() == (1,)
        assert conn.execute(
            "SELECT state FROM room_instance_intents").fetchone() == ("recorded",)


# ─────────────────────────── H7: الاستعادة من الوضع الفعلي ───────────────────────────

def test_h7_recover_releases_unknown_intent_after_live_check(tmp_path):
    db_path = str(tmp_path / "h7.sqlite")
    connection.open_runtime(db_path, {})
    seed_stuck_intent(db_path, state="unknown", channel_id=55)
    guild = absent_guild()
    i = interaction(user=FakeMember(10), guild=guild)
    async def run():
        with (patch.object(bot.C, "DB_FILE", db_path),
              patch.object(bot, "_GAME_ROOM_RESERVATIONS_ENABLED", True),
              patch.object(bot.discord, "Member", FakeMember),
              patch.object(bot.discord, "VoiceChannel", FakeVoice)):
            await bot._rooms_subsystem.components.game_room_recover_cmd.callback(i, "valorant", "verified live absence")
            view = i.followup.send.await_args.kwargs.get("view")
            assert view is not None and view.candidates
            confirm = interaction(user=FakeMember(10), guild=guild)
            await view.confirm.callback(confirm)
            return confirm
    confirm = asyncio.run(run())
    assert "released and audited" in confirm.followup.send.await_args.args[0]
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM room_instance_intents").fetchone() == (0,)


# ─────────────────────────── H8: /room_release ───────────────────────────

def test_h8_release_refuses_when_channel_still_exists(tmp_path):
    db_path = str(tmp_path / "h8-refuse.sqlite")
    db = connection.open_runtime(db_path, {})
    seed_stuck_intent(db_path, state="unknown", channel_id=55)
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = 55
    channel.members = []
    guild = existing_guild(55, channel)
    row = {"owner_id": 2, "attempt_nonce": None, "game": "Valorant",
           "state": "unknown", "channel_id": 55}
    with sqlite3.connect(db_path) as conn:
        row["attempt_nonce"] = conn.execute(
            "SELECT attempt_nonce FROM room_instance_intents").fetchone()[0]
    view = bot._rooms_subsystem.components.RoomReleaseConfirmView(1, 5, [row], [])
    i = interaction(user=FakeMember(5), guild=guild)
    async def run():
        with (patch.object(bot.C, "DB_FILE", db_path), patch.object(bot, "_db", db),
              patch.object(bot, "staff_level", return_value=5)):
            await view.confirm.callback(i)
    asyncio.run(run())
    assert "القناة ما زالت موجودة" in i.followup.send.await_args.args[0]
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM room_instance_intents").fetchone() == (1,)


def test_h8_release_deletes_intent_on_confirmed_not_found(tmp_path):
    db_path = str(tmp_path / "h8-release.sqlite")
    db = connection.open_runtime(db_path, {})
    seed_stuck_intent(db_path, state="unknown", channel_id=55)
    guild = absent_guild()
    row = {"owner_id": 2, "attempt_nonce": None, "game": "Valorant",
           "state": "unknown", "channel_id": 55}
    with sqlite3.connect(db_path) as conn:
        row["attempt_nonce"] = conn.execute(
            "SELECT attempt_nonce FROM room_instance_intents").fetchone()[0]
    view = bot._rooms_subsystem.components.RoomReleaseConfirmView(1, 5, [row], [])
    i = interaction(user=FakeMember(5), guild=guild)
    async def run():
        with (patch.object(bot.C, "DB_FILE", db_path), patch.object(bot, "_db", db),
              patch.object(bot, "staff_level", return_value=5)):
            await view.confirm.callback(i)
    asyncio.run(run())
    assert "تم تحرير 1" in i.followup.send.await_args.args[0]
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM room_instance_intents").fetchone() == (0,)


def test_h8_room_release_command_lists_stuck_intents(tmp_path):
    db_path = str(tmp_path / "h8-command.sqlite")
    connection.open_runtime(db_path, {})
    seed_stuck_intent(db_path, state="dispatching")
    guild = absent_guild()
    i = interaction(user=FakeMember(10), guild=guild)
    async def run():
        with (patch.object(bot.C, "DB_FILE", db_path),
              patch.object(bot.discord, "Member", FakeMember)):
            await bot._rooms_subsystem.components.room_release_cmd.callback(i)
    asyncio.run(run())
    text = i.followup.send.await_args.args[0]
    assert "dispatching" in text and i.followup.send.await_args.kwargs.get("view") is not None


# ─────────────────────────── H9: reclaim_stale ───────────────────────────

def _seed_cleanup_claim(db_path, *, created_at, state="dispatching", game_id="valorant",
                        channel_id=10):
    nonce, attempt = "a" * 32, "b" * 32
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO game_room_cleanup_attempts VALUES "
                     "(1,?,?,2,?,?,?,?)", (game_id, channel_id, nonce, attempt, state, created_at))
    return nonce, attempt


def test_h9_stale_dispatching_claim_is_reclaimed_after_age(tmp_path):
    db_path = str(tmp_path / "h9.sqlite")
    connection.open_runtime(db_path, {})
    stale_nonce, stale_attempt = _seed_cleanup_claim(db_path, created_at=time.time() - 700)
    fresh_nonce, fresh_attempt = _seed_cleanup_claim(
        db_path, created_at=time.time(), state="prepared", game_id="minecraft",
        channel_id=11)
    released = room_cleanup.reclaim_stale(db_path, 1)
    assert released == 1
    with sqlite3.connect(db_path) as conn:
        remaining = conn.execute(
            "SELECT attempt_nonce,state FROM game_room_cleanup_attempts").fetchall()
    assert remaining == [(fresh_attempt, "prepared")]
    assert not room_cleanup.has_pending(db_path, 1, 10)
    # مطالبة حديثة أو غير dispatching لا تُمس، والمعاملات غير الصالحة ترفض
    with pytest.raises(ValueError):
        room_cleanup.reclaim_stale(db_path, 0)


def test_h9_guarded_cycle_reclaims_before_claims(tmp_path):
    db_path = str(tmp_path / "h9-cycle.sqlite")
    connection.open_runtime(db_path, {})
    # صف 'dispatching' عالق كان سيمنع prepare للأبد؛ reclaim يفتح الطريق
    _seed_cleanup_claim(db_path, created_at=time.time() - 700)
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO game_rooms (channel_id,guild_id,owner_id,game,created_at) "
                     "VALUES (10,1,2,'Valorant',1)")
        conn.execute("INSERT INTO game_room_reservations (guild_id,game_id,state,attempt_nonce,"
                     "channel_id,updated_at) VALUES (1,'valorant','recorded',?,10,1)", ("c" * 32,))
    released = room_cleanup.reclaim_stale(db_path, 1)
    assert released == 1
    nonce, attempt = room_cleanup.prepare(db_path, 1, "valorant", 10, 2)
    assert nonce == "c" * 32
    room_cleanup.dispatch(db_path, 1, "valorant", 10, 2, nonce, attempt)
    assert room_cleanup.has_pending(db_path, 1, 10)


# ─────────────────────────── H10: _sr_save guard ───────────────────────────

def _smart_room(category_id=3):
    return {"guild_id": 1, "category_id": category_id, "chat_id": 4,
            "voice_ids": [5, 6], "owner_id": 1, "kind": "game", "game": "Valorant",
            "limit_n": 5, "locked": False, "peak": 2, "card_id": 0,
            "created_at": 1_800_000_000.0}


def test_h10_sr_save_skips_write_for_deleted_room():
    db = connection.open_runtime(":memory:", {})
    db.execute(
        "INSERT INTO smart_rooms (guild_id,category_id,chat_id,voice_ids,owner_id,kind,"
        "game,created_at) VALUES (1,3,4,'[5,6]',1,'game','Valorant',1)")
    db.commit()
    with patch.object(bot, "_db", db):
        bot._sr_save({**_smart_room(), "peak": 2})
        assert db.execute("SELECT peak FROM smart_rooms WHERE category_id=3").fetchone() == (2,)
        db.execute("DELETE FROM smart_rooms WHERE category_id=3")
        db.commit()
        # إصلاح H10: الكتابة بعد الحذف لا تُعيد إحياء الصف
        bot._sr_save(_smart_room())
        assert db.execute("SELECT COUNT(*) FROM smart_rooms").fetchone() == (0,)
        # سجل حذف غير محسوم (delete_unknown) يمنع الكتابة أيضًا
        db.execute(
            "INSERT INTO smart_rooms (guild_id,category_id,chat_id,voice_ids,owner_id,kind,"
            "game,created_at) VALUES (1,3,4,'[5,6]',1,'game','Valorant',1)")
        db.execute(
            "INSERT INTO room_instance_intents (guild_id,owner_id,attempt_nonce,game,state,"
            "channel_id,created_at,updated_at) VALUES (1,1,?, 'legacy-smart-room',"
            "'delete_unknown',3,1,1)", ("d" * 32,))
        db.commit()
        bot._sr_save({**_smart_room(), "peak": 9})
        assert db.execute("SELECT peak FROM smart_rooms WHERE category_id=3").fetchone() == (0,)
        db.execute("DELETE FROM room_instance_intents")
        db.commit()
        bot._sr_save({**_smart_room(), "peak": 9})
        assert db.execute("SELECT peak FROM smart_rooms WHERE category_id=3").fetchone() == (9,)


# ─────────────────────────── H11: سقف توسيع السعة ───────────────────────────

def test_h11_knock_expansion_respects_mode_cap():
    async def run():
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id = 1
        channel.edit = AsyncMock()
        guild = SimpleNamespace(get_member=lambda _id: SimpleNamespace(voice=None))
        message = SimpleNamespace(embeds=[discord.Embed().set_footer(text="knock:10")],
                                  edit=AsyncMock())
        user = SimpleNamespace(id=2, mention="owner")
        # سكواد Valorant: الحد 5 — من 4 الممتلئة يتوسع إلى 5 بالضبط ثم يتوقف عندها
        room = {"owner_id": 2, "permitted_ids": [], "blocked_ids": [],
                "limit_n": 4, "mode": "squad", "locked": False, "game": "Valorant"}
        i = interaction(user=user, guild=guild, channel=channel, message=message)
        view = bot.GameKnockApproveView()
        with (patch.object(bot, "_gr_row", return_value=room),
              patch.object(bot, "_gr_save") as save,
              patch.object(bot, "_gr_humans", return_value=[object()] * 4),
              patch.object(bot, "_gr_build_overwrites", return_value={}),
              patch.object(bot, "_gr_refresh_panel", new=AsyncMock()),
              patch.object(bot, "_gr_refresh_lfg", new=AsyncMock())):
            await view._handle(i, True)
            assert room["limit_n"] == 5
            save.assert_called_once_with(room)
            assert "(تم توسيع السعة تلقائيًا إلى `5`)" in i.followup.send.await_args.args[0]
        # عند السقف نفسه: لا توسيع إضافي ورسالة الحد الأقصى
        room_cap = {"owner_id": 2, "permitted_ids": [], "blocked_ids": [],
                    "limit_n": 5, "mode": "squad", "locked": False, "game": "Valorant"}
        i2 = interaction(user=user, guild=guild, channel=channel, message=message)
        with (patch.object(bot, "_gr_row", return_value=room_cap),
              patch.object(bot, "_gr_save"),
              patch.object(bot, "_gr_humans", return_value=[object()] * 5),
              patch.object(bot, "_gr_build_overwrites", return_value={}),
              patch.object(bot, "_gr_refresh_panel", new=AsyncMock()),
              patch.object(bot, "_gr_refresh_lfg", new=AsyncMock())):
            await view._handle(i2, True)
            assert room_cap["limit_n"] == 5
            assert "الحد الأقصى للوضع ده وصل" in i2.followup.send.await_args.args[0]
    asyncio.run(run())


# ─────────────────────────── L8: إعادة فحص ملكية الفويس المؤقت ───────────────────────────

def _temp_voice_db():
    db = connection.open_runtime(":memory:", {})
    db.execute("INSERT INTO temp_voices VALUES (1,20,11,1)")
    db.commit()
    return db


def test_l8_limit_view_refuses_non_owner_at_execution():
    db = _temp_voice_db()
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = 20
    guild = SimpleNamespace(id=1, get_channel=lambda cid: channel if cid == 20 else None)
    member = SimpleNamespace(id=99)
    i = interaction(user=member, guild=guild)
    view = bot.TempVoiceLimitView(20)
    with (patch.object(bot, "_db", db), patch.object(bot, "staff_level", return_value=0),
          patch.object(bot, "_tv_sync_overwrites", new=AsyncMock()) as sync):
        asyncio.run(view._set(i, 4))
        channel.edit.assert_not_awaited()
        sync.assert_not_awaited()
        assert "لصاحب الروم أو الإدارة فقط" in i.response.send_message.await_args.args[0]
        member.id = 11
        i2 = interaction(user=member, guild=guild)
        asyncio.run(view._set(i2, 4))
        channel.edit.assert_awaited_once()
        sync.assert_awaited_once()


def test_l8_move_view_go_refuses_non_owner_at_execution():
    db = _temp_voice_db()
    ch = MagicMock(spec=discord.VoiceChannel)
    ch.id = 20
    ch.members = []
    ch.guild = SimpleNamespace(id=1, voice_channels=[])
    guild = SimpleNamespace(id=1, get_member=lambda _uid: None, get_channel=lambda _cid: None)
    member = SimpleNamespace(id=99)
    view = bot.TempVoiceMoveView(ch)
    i = interaction(user=member, guild=guild)
    with patch.object(bot, "_db", db), patch.object(bot, "staff_level", return_value=0):
        asyncio.run(view.go.callback(i))
        assert "النقل لصاحب الروم أو الإدارة فقط" in i.response.send_message.await_args.args[0]
        member.id = 11
        i2 = interaction(user=member, guild=guild)
        asyncio.run(view.go.callback(i2))
        assert "اختار العضو الأول" in i2.response.send_message.await_args.args[0]


def test_l8_move_selects_recheck_ownership():
    db = _temp_voice_db()
    ch = MagicMock(spec=discord.VoiceChannel)
    ch.id = 20
    ch.members = []
    ch.guild = SimpleNamespace(id=1, voice_channels=[])
    guild = SimpleNamespace(id=1, get_member=lambda _uid: None)
    member = SimpleNamespace(id=99)
    view = bot.TempVoiceMoveView(ch)
    i = interaction(user=member, guild=guild)
    with patch.object(bot, "_db", db), patch.object(bot, "staff_level", return_value=0):
        asyncio.run(view._pick_member(i))
        assert "النقل لصاحب الروم أو الإدارة فقط" in i.response.send_message.await_args.args[0]
        asyncio.run(view._pick_target(i))
        assert "النقل لصاحب الروم أو الإدارة فقط" in i.response.send_message.await_args.args[0]


# ─────────────────────────── L7: الكود الذكي الميت ───────────────────────────

def test_l7_create_smart_room_returns_unified_refusal():
    comp = bot._rooms_subsystem.components
    owner = SimpleNamespace(id=7, display_name="Owner")
    guild = SimpleNamespace(id=1)
    async def run():
        return await comp.create_smart_room(guild, owner, "game", ("🎮", "Valorant"))
    room, err = asyncio.run(run())
    assert room is None
    assert "موحّد" in err and "لم ينشئ غرفة" not in err


def test_l7_sr_new_button_replies_redirect_and_creates_nothing():
    member = MagicMock(spec=discord.Member)
    member.id = 7
    guild = SimpleNamespace(id=1, text_channels=[])
    i = interaction(user=member, guild=guild)
    view = bot._rooms_subsystem.components.SmartRoomCreateView()
    button = next(item for item in view.children if item.custom_id == "sr_new")
    async def run():
        await button.callback(i)
    asyncio.run(run())
    text = i.response.send_message.await_args.args[0]
    assert "مدخل واحد" in text and "لم ينشئ غرفة" in text
    assert i.response.send_message.await_args.kwargs.get("ephemeral") is True
    assert i.response.send_message.await_args.kwargs.get("view") is None


def test_l7_preset_status_is_reused_for_same_game_only():
    db = connection.open_runtime(":memory:", {})
    role = SimpleNamespace(name="verified")
    member = MagicMock(spec=discord.Member)
    member.id = 7
    member.bot = False
    member.display_name = "Owner"
    member.roles = [role]
    guild = SimpleNamespace(id=1, get_member=lambda _uid: member,
                            get_channel=lambda _cid: None)
    created = {}

    async def fake_create_game_room(_guild, _member, game, _emoji, mode, *,
                                    custom_status="", auto_move=True, name_style="game"):
        created["game"], created["mode"], created["status"] = game, mode, custom_status
        return {"channel_id": 9, "game": game, "emoji": "🎮", "mode": mode,
                "limit_n": 3}, ""

    def patches():
        return (patch.object(bot, "_db", db),
                patch.object(bot, "get_role", return_value=role),
                patch.object(bot, "_gr_detect_member_game", return_value=("🎮", "Valorant")),
                patch.object(bot, "create_game_room", new=fake_create_game_room))

    def spawn(game_choice):
        i = interaction(user=member, guild=guild)
        wizard = bot.GameCreateWizardView()
        wizard.game_choice = game_choice
        return i, wizard._spawn(i, "trio")

    async def run():
        with ExitStack() as stack:
            for cm in patches():
                stack.enter_context(cm)
            i1, coro1 = spawn(("🎮", "Valorant"))
            await coro1
            # بلا بريسِت محفوظ: تُستخدم الحالة الافتراضية (فاضية هنا)
            assert created == {"game": "Valorant", "mode": "trio", "status": ""}
            bot._gr_save_preset(1, 7, "Valorant", "🎮", "trio", "🔥 سكواد التقييم")
            i2, coro2 = spawn(("🎮", "Valorant"))
            await coro2
            # الكاتب (_gr_save_preset) بقى بيُقرأ فعليًا: نفس اللعبة تعيد استخدام الحالة
            assert created["status"] == "🔥 سكواد التقييم"
            i3, coro3 = spawn(("🚀", "Minecraft"))
            await coro3
            # لعبة مختلفة: لا تسرّب حالة اللعبة الأخرى — الحالة الافتراضية
            assert created["game"] == "Minecraft" and created["status"] == ""
            return (i1, i2, i3)

    i1, i2, i3 = asyncio.run(run())
    for i in (i1, i2, i3):
        i.followup.send.assert_awaited_once()


def test_l7_active_room_finder_fails_closed_on_ambiguity():
    db = connection.open_runtime(":memory:", {})
    guild = SimpleNamespace(id=1, get_channel=lambda _cid: None)
    finder = bot._rooms_subsystem.components._gr_find_active_game_room
    with patch.object(bot, "_db", db):
        assert finder(guild, "Valorant") == (None, None)
        db.execute("INSERT INTO game_rooms (channel_id,guild_id,owner_id,game,created_at) "
                   "VALUES (11,1,2,'Valorant',1)")
        db.execute("INSERT INTO game_rooms (channel_id,guild_id,owner_id,game,created_at) "
                   "VALUES (12,1,3,'valorant',2)")
        db.commit()
        # سجلان لنفس اللعبة: العقد يفشل مغلقًا للمراجعة ولا يختار رومًا اعتباطًا
        with pytest.raises(RuntimeError):
            finder(guild, "Valorant")


# ─────────────────────────── M27: السعة والإحصاء والتصفح ───────────────────────────

def test_m27_capacity_counts_smart_rooms_and_temp_voices(tmp_path):
    db_path = str(tmp_path / "m27-capacity.sqlite")
    connection.open_runtime(db_path, {})
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO smart_rooms (guild_id,category_id,chat_id,voice_ids,owner_id,"
                     "kind,game,created_at) VALUES (1,201,202,'[203]',13,'game','Valorant',1)")
        conn.execute("INSERT INTO temp_voices VALUES (1,205,14,1)")
    with pytest.raises(room_instances.RoomInstanceConflict, match="capacity reached"):
        room_instances.reserve(db_path, 1, 11, "Valorant",
                               channel_count=10, max_channels=475, max_active=1)


def test_m27_audit_counts_are_aggregate_not_sample(tmp_path):
    db_path = str(tmp_path / "m27-audit.sqlite")
    connection.open_runtime(db_path, {})
    seed_stuck_intent(db_path, state="dispatching", age_seconds=0, owner_id=2)
    seed_stuck_intent(db_path, state="dispatching", age_seconds=0, owner_id=3)
    counts, unresolved, truncated = room_instances.audit(db_path, 1, limit=1)
    assert counts["dispatching"] == 2  # العد الكامل لا عينة الحد
    assert len(unresolved) == 1 and truncated


def test_m27_candidates_support_offset_paging(tmp_path):
    db_path = str(tmp_path / "m27-paging.sqlite")
    connection.open_runtime(db_path, {})
    seed_tracked_room(db_path, owner_id=2, channel_id=101)
    seed_tracked_room(db_path, owner_id=3, channel_id=102)
    with pytest.raises(reservations.RoomReservationConflict):
        room_cleanup.candidates(db_path, 1)  # السلوك الافتراضي المحافظ يبقى كما هو
    page1 = room_cleanup.candidates(db_path, 1, 0, strict=False)
    page2 = room_cleanup.candidates(db_path, 1, 1, strict=False)
    page3 = room_cleanup.candidates(db_path, 1, 2, strict=False)
    assert len(page1) == 1 and len(page2) == 1 and page3 == []
    assert {row[1] for row in page1 + page2} == {101, 102}
