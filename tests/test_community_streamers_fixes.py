"""Focused tests for the audited community/streamers fixes (H17, H18, H19, H20,
L12, L14, L15, L16, I9, I13, M14, M15). Discord doubles + synthetic SQLite only."""
import asyncio
import io
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

import bot
from cogs import community as community_cog
from cogs import streamers as streamers_cog
from cogs.welcome_preview import WelcomePreview


GID, UID = 1, 2

SUGGESTIONS_DDL = """CREATE TABLE suggestions (
    guild_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL, thread_id INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    up_votes TEXT NOT NULL DEFAULT '[]', down_votes TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (guild_id, message_id))"""

PERSONAL_INVITES_DDL = """CREATE TABLE personal_invites (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    code TEXT NOT NULL, message_id INTEGER NOT NULL DEFAULT 0,
    channel_id INTEGER NOT NULL DEFAULT 0, tier TEXT NOT NULL DEFAULT 'member',
    total_joins INTEGER NOT NULL DEFAULT 0, real_joins INTEGER NOT NULL DEFAULT 0,
    left_joins INTEGER NOT NULL DEFAULT 0, fake_joins INTEGER NOT NULL DEFAULT 0,
    milestone_awarded INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id))"""


def suggestion_db():
    db = sqlite3.connect(":memory:")
    db.execute(SUGGESTIONS_DDL)
    db.commit()
    return db


def invite_db(with_row=False, code="old"):
    db = sqlite3.connect(":memory:")
    db.execute(PERSONAL_INVITES_DDL)
    db.execute("CREATE TABLE invite_cache (guild_id INTEGER, code TEXT, uses INTEGER, "
               "inviter_id INTEGER, PRIMARY KEY (guild_id, code))")
    if with_row:
        db.execute("INSERT INTO personal_invites(guild_id,user_id,code,tier) VALUES(?,?,?,'member')",
                   (GID, UID, code))
    db.commit()
    return db


def stream_db(*, platforms='{"twitch":"ch"}', live_until=0.0, is_live=1, auto_live=1):
    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE streamers(guild_id INTEGER, user_id INTEGER, platforms TEXT,
        followers_role_id INTEGER, is_live INTEGER DEFAULT 0, auto_live INTEGER DEFAULT 0,
        live_platform TEXT, live_until REAL DEFAULT 0, last_video_id TEXT)""")
    db.execute("""CREATE TABLE streamer_platform_state(guild_id INTEGER, user_id INTEGER,
        platform TEXT, is_live INTEGER DEFAULT 0, auto_live INTEGER DEFAULT 0,
        live_until REAL DEFAULT 0, last_video_id TEXT, PRIMARY KEY(guild_id,user_id,platform))""")
    db.execute("INSERT INTO streamers(guild_id,user_id,platforms,followers_role_id) VALUES(?,?,?,5)",
               (GID, UID, platforms))
    db.execute("INSERT INTO streamer_platform_state VALUES(?,?,?,?,?,?,NULL)",
               (GID, UID, "twitch", is_live, auto_live, live_until))
    db.execute("""CREATE TABLE streamer_channels(guild_id INTEGER, user_id INTEGER,
        platform TEXT, kind TEXT, channel_id INTEGER, active INTEGER DEFAULT 1)""")
    db.execute("INSERT INTO streamer_channels VALUES(?,?,?,'live',100,1)", (GID, UID, "twitch"))
    db.commit()
    return db


@pytest.fixture(autouse=True)
def clean_stale_live():
    streamers_cog._STALE_LIVE.clear()
    yield
    streamers_cog._STALE_LIVE.clear()


# ── H17: تهريب وقص النصوص الخارجية في كارت الاقتراح ──

def test_suggestion_card_markdown_escaped_and_truncated():
    content = "**bold** __under__\n> quote " + "x" * 500
    message = SimpleNamespace(content=content, author=SimpleNamespace(id=5, mention="<@5>"))
    embed = bot.suggest_card_embed(message)
    assert len(embed.description) <= community_cog.SUGGESTION_DESC_MAX
    assert "\\*" in embed.description and "\\_" in embed.description and "\\>" in embed.description
    assert "**bold**" not in embed.description and "__under__" not in embed.description


def test_stream_alert_escaped_and_truncated_stream_title():
    title = "### **win** __free__\n> injected line " + "y" * 400
    channel = SimpleNamespace(send=AsyncMock())
    member = SimpleNamespace(id=9, display_name="**Creator**",
                             display_avatar=SimpleNamespace(url="https://example.test/a.png"))
    guild = SimpleNamespace(id=GID)
    async def run():
        with (patch.object(bot, "make_live_card", new=AsyncMock(return_value=None)),
              patch.object(bot, "push_presence_alert")):
            ok, _ = await bot._publish_live_alert(
                guild, member, channel, None, "youtube",
                safe_url="https://www.youtube.com/watch?v=abc", stream_title=title)
        assert ok is True
        kwargs = channel.send.await_args.kwargs
        desc = kwargs["embed"].description
        first_line = desc.split("\n")[0]
        assert len(first_line) <= len("### 🎬 **") + 200 + 2
        assert "\\*" in desc and "\\_" in desc
        assert "\n> injected line" not in desc
        assert kwargs["embed"].author.name.startswith("\\*\\*Creator")
    asyncio.run(run())


# ── H18: الكارت أولًا ثم مسح رسالة العضو ──

def _suggestion_message(channel, content="فكرة جميلة", author_id=UID):
    return SimpleNamespace(channel=channel, content=content, guild=SimpleNamespace(id=GID),
                           author=SimpleNamespace(id=author_id, bot=False, mention=f"<@{author_id}>"),
                           delete=AsyncMock())


def test_suggestion_card_sent_before_original_deleted():
    async def run():
        db = suggestion_db()
        sent = SimpleNamespace(id=7, create_thread=AsyncMock(side_effect=OSError("synthetic")))
        channel = SimpleNamespace(name=bot.C.SUGGESTIONS_CHANNEL, send=AsyncMock(return_value=sent))
        message = _suggestion_message(channel)
        manager = MagicMock()
        manager.attach_mock(channel.send, "send")
        manager.attach_mock(message.delete, "delete")
        with patch.object(bot, "_db", db):
            assert await bot.handle_suggestions(message)
        names = [call[0] for call in manager.mock_calls]
        assert names.index("send") < names.index("delete")
        message.delete.assert_awaited_once()
        assert db.execute("SELECT author_id FROM suggestions").fetchone() == (UID,)
    asyncio.run(run())


def test_suggestion_original_kept_when_card_send_fails():
    async def run():
        db = suggestion_db()
        channel = SimpleNamespace(name=bot.C.SUGGESTIONS_CHANNEL,
                                  send=AsyncMock(side_effect=RuntimeError("discord down")))
        message = _suggestion_message(channel)
        with patch.object(bot, "_db", db):
            assert await bot.handle_suggestions(message)
        message.delete.assert_not_awaited()
        assert db.execute("SELECT COUNT(*) FROM suggestions").fetchone() == (0,)
    asyncio.run(run())


# ── L12(2): إعادة معالجة الاقتراح ما تمسحش الأصوات ──

def test_suggestion_reprocess_preserves_existing_votes():
    async def run():
        db = suggestion_db()
        sent = SimpleNamespace(id=7, create_thread=AsyncMock(side_effect=OSError("synthetic")))
        channel = SimpleNamespace(name=bot.C.SUGGESTIONS_CHANNEL, send=AsyncMock(return_value=sent))
        with patch.object(bot, "_db", db):
            assert await bot.handle_suggestions(_suggestion_message(channel))
            db.execute("UPDATE suggestions SET up_votes='[11]', down_votes='[22]', status='done', "
                       "thread_id=55 WHERE message_id=7")
            db.commit()
            assert await bot.handle_suggestions(_suggestion_message(channel, author_id=UID + 1))
        assert db.execute("SELECT up_votes, down_votes, status, thread_id, author_id "
                          "FROM suggestions WHERE message_id=7").fetchone() == \
            ("[11]", "[22]", "done", 55, UID + 1)
    asyncio.run(run())


# ── L12(3)+I9+L12(4): اسم الثريد منظّف، thread_id بيتسجل، والنشر بدون منشن ──

def test_suggestion_thread_name_sanitized_saved_and_mention_restricted():
    async def run():
        db = suggestion_db()
        thread = SimpleNamespace(id=555, send=AsyncMock())
        sent = SimpleNamespace(id=9, create_thread=AsyncMock(return_value=thread))
        channel = SimpleNamespace(name=bot.C.SUGGESTIONS_CHANNEL, send=AsyncMock(return_value=sent))
        content = "شرح\n> سطر **محقون** " + "z" * 200
        with patch.object(bot, "_db", db):
            assert await bot.handle_suggestions(_suggestion_message(channel, content=content))
        name = sent.create_thread.await_args.kwargs["name"]
        assert "\n" not in name and "\r" not in name
        assert len(name) <= len("نقاش: ") + community_cog.SUGGESTION_THREAD_MAX
        assert "\\*" in name  # تهريب الماركداون وصل لاسم الثريد
        assert db.execute("SELECT thread_id FROM suggestions WHERE message_id=9").fetchone() == (555,)
        thread.send.assert_awaited_once()
        mentions = thread.send.await_args.kwargs["allowed_mentions"]
        assert mentions.users is False and mentions.roles is False and mentions.everyone is False
    asyncio.run(run())


# ── L12(1): أزرار التصويت تعمل defer قبل أي تعديل على الرسالة ──

def test_suggestion_vote_button_defers_before_message_edit():
    async def run():
        db = suggestion_db()
        db.execute("INSERT INTO suggestions(guild_id,message_id,author_id) VALUES(?,?,?)", (GID, 9, UID))
        db.commit()
        embed = discord.Embed(title="💡 اقتراح")
        embed.add_field(name="🗳️ التصويت | Votes", value="👍 0  •  👎 0", inline=True)
        sent = SimpleNamespace(id=9, embeds=[embed], edit=AsyncMock())
        interaction = SimpleNamespace(user=SimpleNamespace(id=42), guild_id=GID, message=sent,
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        manager = MagicMock()
        manager.attach_mock(interaction.response.defer, "defer")
        manager.attach_mock(sent.edit, "edit")
        with patch.object(bot, "_db", db):
            await bot.SuggestionView().up.callback(interaction)
        names = [call[0] for call in manager.mock_calls]
        assert names.index("defer") < names.index("edit")
        interaction.response.send_message.assert_not_awaited()
        interaction.followup.send.assert_awaited_once_with("✅ اتسجل صوتك!", ephemeral=True)
    asyncio.run(run())


# ── H19(1): فشل قراءة الدعوات يلغي مسار الإنشاء بدون أي رابط جديد ──

def test_invites_read_failure_aborts_personal_invite_creation():
    async def run():
        db = invite_db(with_row=True, code="old")
        guild = SimpleNamespace(id=GID,
                                invites=AsyncMock(side_effect=RuntimeError("discord down")),
                                create_invite=AsyncMock())
        member = SimpleNamespace(id=UID, bot=False)
        with (patch.object(bot, "_db", db),
              patch.object(bot, "_invite_tier_for_member", return_value="member")):
            row, err = await bot._ensure_personal_invite(guild, member)
        assert row is None
        assert "تعذر قراءة الدعوات الحالية" in (err or "")
        guild.create_invite.assert_not_awaited()
        assert db.execute("SELECT code FROM personal_invites").fetchone() == ("old",)
    asyncio.run(run())


# ── H19(2): ترقية الرابط المؤقت لشخصي دائم تسحب القديم، وفشل السحب ما يوقفش الترقية ──

def _upgrade_guild(old_invite, new_invite):
    target_channel = SimpleNamespace(create_invite=AsyncMock(return_value=new_invite))
    return SimpleNamespace(id=GID, invites=AsyncMock(return_value=[old_invite])), target_channel


def _run_upgrade(old_invite, new_invite):
    db = invite_db(with_row=True, code=old_invite.code)
    guild, target_channel = _upgrade_guild(old_invite, new_invite)
    member = SimpleNamespace(id=UID, bot=False)
    with (patch.object(bot, "_db", db),
          patch.object(bot, "_invite_tier_for_member", return_value="member"),
          patch.object(bot, "_invite_target_channel", return_value=target_channel)):
        row, err = asyncio.run(bot._ensure_personal_invite(guild, member))
    return db, row, err, old_invite, target_channel


def test_personal_invite_upgrade_revokes_old_temporary_invite():
    old_invite = SimpleNamespace(code="old", max_age=3600, max_uses=5, delete=AsyncMock())
    new_invite = SimpleNamespace(code="new", uses=0)
    db, row, err, old_invite, target_channel = _run_upgrade(old_invite, new_invite)
    assert err is None and row["code"] == "new"
    old_invite.delete.assert_awaited_once()
    target_channel.create_invite.assert_awaited_once()
    assert db.execute("SELECT code FROM personal_invites WHERE guild_id=? AND user_id=?",
                      (GID, UID)).fetchone() == ("new",)


def test_personal_invite_upgrade_survives_revoke_failure():
    old_invite = SimpleNamespace(code="old", max_age=3600, max_uses=5,
                                 delete=AsyncMock(side_effect=RuntimeError("revoke failed")))
    new_invite = SimpleNamespace(code="new", uses=0)
    db, row, err, old_invite, _ = _run_upgrade(old_invite, new_invite)
    assert err is None and row["code"] == "new"
    old_invite.delete.assert_awaited_once()


def test_switching_duration_revokes_previous_share_invite():
    async def create_timed(_guild, _member, duration_key):
        return "timed456", None

    old_invite = SimpleNamespace(code="invite123", delete=AsyncMock())
    view = bot.InviteShareToolsView(UID, "invite123", "member",
                                    invite_stats={"real_joins": 1, "total_joins": 2,
                                                  "left_joins": 0, "fake_joins": 0})
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=GID, invites=AsyncMock(return_value=[old_invite])),
        user=SimpleNamespace(id=UID, display_name="Dev"),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock())
    with (patch.object(bot, "_create_timed_personal_invite", new=create_timed),
          patch.object(bot, "_invite_card_embed", return_value=discord.Embed(title="t")),
          patch.object(bot, "make_invite_card", new=AsyncMock(return_value=None))):
        asyncio.run(view.switch_duration(interaction, "24h"))
    old_invite.delete.assert_awaited_once()
    assert view.code == "timed456" and view.duration_key == "24h"


def test_switching_duration_keeps_old_invite_when_revoke_fails():
    async def create_timed(_guild, _member, duration_key):
        return "timed456", None

    old_invite = SimpleNamespace(code="invite123",
                                 delete=AsyncMock(side_effect=RuntimeError("discord down")))
    view = bot.InviteShareToolsView(UID, "invite123", "member",
                                    invite_stats={"real_joins": 0, "total_joins": 0,
                                                  "left_joins": 0, "fake_joins": 0})
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=GID, invites=AsyncMock(return_value=[old_invite])),
        user=SimpleNamespace(id=UID, display_name="Dev"),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock())
    with (patch.object(bot, "_create_timed_personal_invite", new=create_timed),
          patch.object(bot, "_invite_card_embed", return_value=discord.Embed(title="t")),
          patch.object(bot, "make_invite_card", new=AsyncMock(return_value=None))):
        asyncio.run(view.switch_duration(interaction, "24h"))
    old_invite.delete.assert_awaited_once()
    assert view.code == "timed456"


# ── L14: معرّف البطاقة وقناتها بيتكتبوا في personal_invites بعد الإرسال ──

def test_invite_card_pointer_recorded_after_card_send():
    db = invite_db(with_row=True, code="invite123")
    sent_message = SimpleNamespace(id=999)
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=GID), guild_id=GID, channel_id=42,
        user=SimpleNamespace(id=UID, display_name="Dev",
                             display_avatar=SimpleNamespace(url="https://example.test/a.png")),
        followup=SimpleNamespace(send=AsyncMock(return_value=sent_message)))
    row = db.execute("SELECT guild_id,user_id,code,message_id,channel_id,tier,total_joins,"
                     "real_joins,left_joins,fake_joins,milestone_awarded,created_at,updated_at "
                     "FROM personal_invites WHERE guild_id=? AND user_id=?",
                     (GID, UID)).fetchone()
    keys = ("guild_id", "user_id", "code", "message_id", "channel_id", "tier",
            "total_joins", "real_joins", "left_joins", "fake_joins",
            "milestone_awarded", "created_at", "updated_at")
    row = dict(zip(keys, row, strict=False))
    with (patch.object(bot, "_db", db),
          patch.object(bot, "_invite_tier_for_member", return_value="member"),
          patch.object(bot, "_invite_card_embed", return_value=discord.Embed(title="t")),
          patch.object(bot, "make_invite_card", new=AsyncMock(return_value=None))):
        asyncio.run(bot._send_private_invite_card(interaction, row, header_note="خاص"))
    interaction.followup.send.assert_awaited_once()
    assert db.execute("SELECT message_id, channel_id FROM personal_invites "
                      "WHERE guild_id=? AND user_id=?", (GID, UID)).fetchone() == (999, 42)


def test_invite_card_pointer_skipped_when_send_returns_no_message():
    db = invite_db(with_row=True, code="invite123")
    db.execute("UPDATE personal_invites SET message_id=777, channel_id=42 WHERE guild_id=? AND user_id=?",
               (GID, UID))
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=GID),
        user=SimpleNamespace(id=UID, display_name="Dev",
                             display_avatar=SimpleNamespace(url="https://example.test/a.png")),
        followup=SimpleNamespace(send=AsyncMock(return_value=None)))
    row = {"guild_id": GID, "user_id": UID, "code": "invite123", "message_id": 777,
           "channel_id": 42, "tier": "member", "total_joins": 0, "real_joins": 0,
           "left_joins": 0, "fake_joins": 0, "milestone_awarded": 0,
           "created_at": 0.0, "updated_at": 0.0}
    with (patch.object(bot, "_db", db),
          patch.object(bot, "_invite_tier_for_member", return_value="member"),
          patch.object(bot, "_invite_card_embed", return_value=discord.Embed(title="t")),
          patch.object(bot, "make_invite_card", new=AsyncMock(return_value=None))):
        asyncio.run(bot._send_private_invite_card(interaction, row, header_note="خاص"))
    assert db.execute("SELECT message_id, channel_id FROM personal_invites").fetchone() == (777, 42)


# ── I13: تهريب اسم العضو داخل رسائل وبطاقات الدعوة ──

def test_invite_share_text_escapes_display_name():
    member = SimpleNamespace(id=UID, display_name="**__Evil__**")
    text = bot._invite_share_text(member, "code123", "member")
    assert "\\*" in text and "\\_" in text
    assert len("__Evil__") <= community_cog.INVITE_NAME_MAX
    assert "**__Evil__**" not in text


def test_invite_card_embed_escapes_and_truncates_display_name():
    member = SimpleNamespace(id=UID, display_name="_" * 40)
    row = {"code": "abc", "real_joins": 0, "total_joins": 0,
           "left_joins": 0, "fake_joins": 0}
    embed = bot._invite_card_embed(member, row, "member")
    assert "\\_" in embed.title
    name_part = embed.title.split("—")[-1]
    assert len(name_part.strip()) <= community_cog.INVITE_NAME_MAX + len("\\_") * 40


# ── M15: رتبة المتابعين الكبيرة/المجهولة من غير منشن ──

class _FakeRole:
    def __init__(self, *, members, name="Huge Role", role_id=77):
        self.id = role_id
        self.name = name
        self.members = members
        self.mention = f"<@&{role_id}>"


def _publish_with_role(role):
    channel = SimpleNamespace(send=AsyncMock())
    member = SimpleNamespace(id=9, display_name="Creator",
                             display_avatar=SimpleNamespace(url="https://example.test/a.png"))
    guild = SimpleNamespace(id=GID, get_role=lambda role_id: role if role and role.id == role_id else None)
    async def run():
        with (patch.object(bot, "make_live_card", new=AsyncMock(return_value=None)),
              patch.object(bot, "push_presence_alert")):
            await bot._publish_live_alert(
                guild, member, channel, role, "youtube",
                safe_url="https://www.youtube.com/watch?v=abc", stream_title="live!")
        return channel.send.await_args.kwargs
    return asyncio.run(run())


def test_oversized_unknown_follow_role_skips_mention():
    role = _FakeRole(members=[object()] * 40)
    kwargs = _publish_with_role(role)
    assert kwargs["content"] is None
    assert "<@&77>" not in kwargs["embed"].description
    assert kwargs["allowed_mentions"].roles is False


def test_convention_named_follow_role_still_mentioned_when_oversized():
    role = _FakeRole(members=[object()] * 40, name="💖・محبي-Test-1234｜Fans")
    kwargs = _publish_with_role(role)
    assert kwargs["content"] == "<@&77>"
    assert kwargs["allowed_mentions"].roles == [role]


def test_small_or_missing_follow_role_behaviour():
    small = _FakeRole(members=[object()] * 3)
    guild = SimpleNamespace(id=GID, get_role=lambda rid: small if rid == small.id else None)
    assert streamers_cog._follow_role_mention_ok(guild, small) is True
    assert streamers_cog._follow_role_mention_ok(guild, None) is False
    missing = _FakeRole(members=[], role_id=88)
    guild_no_role = SimpleNamespace(id=GID, get_role=lambda _rid: None)
    assert streamers_cog._follow_role_mention_ok(guild_no_role, missing) is False


# ── H20: انتهاء مهلة البث يستنى تأكيد الأوفلاين قبل تصفير الحالة ──

def _run_stream_cycle(db, probe_return):
    guild = SimpleNamespace(id=GID)
    fake_bot = SimpleNamespace(get_guild=lambda gid: guild if gid == GID else None)
    due, fails, flight = {}, {}, set()
    with (patch.object(bot, "_db", db),
          patch.object(bot, "bot", fake_bot),
          patch.object(bot, "STREAM_DUE", due),
          patch.object(bot, "STREAM_FAILS", fails),
          patch.object(bot, "_STREAM_PLATFORM_IN_FLIGHT", flight),
          patch.object(bot, "_probe_platform", new=AsyncMock(return_value=probe_return)),
          patch.object(bot, "_post_live", new=AsyncMock(return_value=True)) as post_live,
          patch.object(bot, "_post_off", new=AsyncMock(return_value=True)) as post_off):
        asyncio.run(bot.stream_watch_task.coro())
        return post_live, post_off, due, fails


def _state_row(db):
    return db.execute("SELECT is_live,auto_live,live_until FROM streamer_platform_state "
                      "WHERE guild_id=? AND user_id=? AND platform='twitch'", (GID, UID)).fetchone()


def test_expired_lease_keeps_live_state_and_waits_for_platform_confirmation():
    db = stream_db(live_until=time.time() - 60)
    post_live, post_off, _due, _fails = _run_stream_cycle(
        db, {"live": True, "title": "نفس البث", "url": "https://www.twitch.tv/ch"})
    # مازال لايف فعليًا: الحالة ما اتصرّفتش وما فيش إعادة إعلان
    post_live.assert_not_awaited()
    post_off.assert_not_awaited()
    assert _state_row(db) == (1, 1, db.execute(
        "SELECT live_until FROM streamer_platform_state").fetchone()[0])
    assert streamers_cog._STALE_LIVE.get((GID, UID, "twitch")) is True


def test_offline_confirmation_posts_stream_ended_and_clears_state():
    db = stream_db(live_until=time.time() - 60)
    streamers_cog._mark_stale_live((GID, UID, "twitch"))
    post_live, post_off, _due, _fails = _run_stream_cycle(db, {"live": False})
    post_live.assert_not_awaited()
    post_off.assert_awaited_once()  # إعلان «انتهى البث» بنفس مسار الإعلان
    assert _state_row(db) == (0, 0, 0)
    assert (GID, UID, "twitch") not in streamers_cog._STALE_LIVE


def test_genuine_live_on_flow_still_announces_and_resets_lease():
    db = stream_db(live_until=0.0, is_live=0, auto_live=0)
    post_live, post_off, _due, _fails = _run_stream_cycle(
        db, {"live": True, "title": "بث جديد", "url": "https://www.twitch.tv/ch"})
    post_live.assert_awaited_once()
    post_off.assert_not_awaited()
    assert _state_row(db)[0] == 1 and _state_row(db)[1] == 1


# ── M14: دورة واحدة بتفحص منصات متعددة + السقوف الاعتمادية ──

def test_single_cycle_checks_all_due_platforms_concurrently():
    db = stream_db(platforms='{"twitch":"a","kick":"b"}', live_until=0.0, is_live=0, auto_live=0)
    db.execute("INSERT INTO streamer_platform_state VALUES(?,?,?,0,0,0,NULL)", (GID, UID, "kick"))
    db.execute("INSERT INTO streamer_channels VALUES(?,?,?,'live',101,1)", (GID, UID, "kick"))
    guild = SimpleNamespace(id=GID)
    fake_bot = SimpleNamespace(get_guild=lambda gid: guild if gid == GID else None)
    probes = []

    async def fake_probe(plat, handle):
        probes.append(plat)
        await asyncio.sleep(0.05)
        return {"live": True, "title": f"لايف على {plat}",
                "url": f"https://www.{plat}.tv/x" if plat == "twitch" else f"https://{plat}.com/x"}

    with (patch.object(bot, "_db", db),
          patch.object(bot, "bot", fake_bot),
          patch.object(bot, "STREAM_DUE", {}),
          patch.object(bot, "STREAM_FAILS", {}),
          patch.object(bot, "_STREAM_PLATFORM_IN_FLIGHT", set()),
          patch.object(bot, "_probe_platform", fake_probe),
          patch.object(bot, "_post_live", new=AsyncMock(return_value=True)) as post_live):
        asyncio.run(bot.stream_watch_task.coro())
    assert sorted(probes) == ["kick", "twitch"]
    assert post_live.await_count == 2
    assert db.execute("SELECT COUNT(*) FROM streamer_platform_state WHERE is_live=1").fetchone() == (2,)


def test_stream_cycle_failure_backoff_per_creator():
    db = stream_db(live_until=0.0, is_live=0, auto_live=0)
    before = time.time()
    post_live, _post_off, due, fails = _run_stream_cycle(db, None)  # None = الجدار الحماية مانع
    post_live.assert_not_awaited()
    assert fails.get((GID, UID, "twitch")) == 1
    assert due.get((GID, UID, "twitch"), 0) >= before + 60  # هدوء مضاعف للفحص الجاي


def test_stream_poll_constants_raised():
    assert streamers_cog.STREAM_POLL_CONCURRENCY == 8
    assert streamers_cog.STREAM_CACHE_MAX == 8192


# ── L16: معرّف عميل تويتش من متغير البيئة/ثابت الملف ──

def test_twitch_probe_uses_configurable_client_id():
    captured = {}

    async def fake_fetch(url, headers=None, data=None, req_timeout=12):
        captured["headers"] = headers
        return '[{"data": {"user": {"stream": null}}}]'

    with (patch.object(bot, "_fetch_text", fake_fetch),
          patch.object(streamers_cog, "TWITCH_GQL_CLIENT_ID", "operator-own-id")):
        asyncio.run(bot._twitch_probe("login"))
    assert captured["headers"]["Client-ID"] == "operator-own-id"
    assert streamers_cog.TWITCH_GQL_CLIENT_ID  # الافتراضي أو بيئي دايمًا موجود


# ── L15: /testwelcome ما يعلّقش أبدًا — كل مسار بيرد ──

def _wp_interaction():
    member = MagicMock(spec=discord.Member)
    member.display_name = "Synthetic"
    member.mention = "<@1>"
    return SimpleNamespace(user=member, guild=SimpleNamespace(),
                           response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


def test_welcome_preview_responds_when_card_render_fails():
    interaction = _wp_interaction()
    cog = WelcomePreview(staff_level=lambda _: 4, make_card=AsyncMock(side_effect=RuntimeError("boom")),
                         view_factory=MagicMock(), server_name="X")
    asyncio.run(cog.testwelcome.callback(cog, interaction))
    interaction.response.defer.assert_awaited_once()
    assert interaction.followup.send.await_count == 1
    assert "تعذّر رسم بطاقة الترحيب" in interaction.followup.send.await_args.args[0]
    assert interaction.followup.send.await_args.kwargs["ephemeral"]


def test_welcome_preview_responds_when_send_fails():
    interaction = _wp_interaction()
    card = AsyncMock(return_value=io.BytesIO(b"png"))
    cog = WelcomePreview(staff_level=lambda _: 4, make_card=card,
                         view_factory=MagicMock(), server_name="X")
    interaction.followup.send = AsyncMock(side_effect=[RuntimeError("send failed"), None])
    asyncio.run(cog.testwelcome.callback(cog, interaction))
    assert interaction.followup.send.await_count == 2
    assert "تعذّر إرسال معاينة" in interaction.followup.send.await_args.args[0]
    assert interaction.followup.send.await_args.kwargs["ephemeral"]


# ── H17: حارس معرّف فيديو يوتيوب + أسماء الثريد ──

def test_youtube_video_id_guard():
    assert streamers_cog._yt_video_id_ok("dQw4w9WgXcQ") is True
    assert streamers_cog._yt_video_id_ok('x"><script>') is False
    assert streamers_cog._yt_video_id_ok(None) is False


def test_cog_registration_unaffected():
    async def run():
        instance = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        try:
            await instance.add_cog(bot._community_subsystem)
            await instance.add_cog(bot._streamers_subsystem)
            assert instance.get_cog("Community") is bot._community_subsystem
            assert instance.get_cog("Streamers") is bot._streamers_subsystem
        finally:
            await instance.close()
    asyncio.run(run())


def test_stream_poll_resumes_after_cooldown_and_resets_failures():
    db = stream_db(live_until=0.0, is_live=0, auto_live=0)
    guild = SimpleNamespace(id=GID)
    key = (GID, UID, 'twitch')
    due, fails = {key: 1.0}, {key: bot.C.STREAM_FAIL_LIMIT}
    with (patch.object(bot, '_db', db),
          patch.object(bot, 'bot', SimpleNamespace(get_guild=lambda _gid: guild)),
          patch.object(bot, 'STREAM_DUE', due),
          patch.object(bot, 'STREAM_FAILS', fails),
          patch.object(bot, '_STREAM_PLATFORM_IN_FLIGHT', set()),
          patch.object(bot, '_probe_platform', new=AsyncMock(return_value={'live': False})) as probe):
        asyncio.run(bot.stream_watch_task.coro())
    probe.assert_awaited_once()
    assert key not in fails


def test_stream_poll_threshold_sets_cooldown():
    db = stream_db(live_until=0.0, is_live=0, auto_live=0)
    guild = SimpleNamespace(id=GID)
    key = (GID, UID, 'twitch')
    due, fails = {}, {key: bot.C.STREAM_FAIL_LIMIT - 1}
    now = time.time()
    with (patch.object(bot, '_db', db),
          patch.object(bot, 'bot', SimpleNamespace(get_guild=lambda _gid: guild)),
          patch.object(bot, 'STREAM_DUE', due),
          patch.object(bot, 'STREAM_FAILS', fails),
          patch.object(bot, '_STREAM_PLATFORM_IN_FLIGHT', set()),
          patch.object(bot, '_probe_platform', new=AsyncMock(return_value=None))):
        asyncio.run(bot.stream_watch_task.coro())
    assert fails[key] == bot.C.STREAM_FAIL_LIMIT
    assert due[key] >= now + bot.C.STREAM_FAIL_COOLDOWN


def test_personal_invite_upgrade_never_revokes_old_before_database_commit():
    async def run():
        db = invite_db(with_row=True, code='old')
        db.execute("CREATE TRIGGER reject_cache BEFORE INSERT ON invite_cache "
                   "BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
        db.commit()
        old = SimpleNamespace(code='old', max_age=3600, max_uses=5, delete=AsyncMock())
        new = SimpleNamespace(code='new', uses=0)
        guild, target = _upgrade_guild(old, new)
        member = SimpleNamespace(id=UID, bot=False)
        with (patch.object(bot, '_db', db),
              patch.object(bot, '_invite_tier_for_member', return_value='member'),
              patch.object(bot, '_invite_target_channel', return_value=target)):
            with pytest.raises(sqlite3.IntegrityError):
                await bot._ensure_personal_invite(guild, member)
        old.delete.assert_not_awaited()
        assert not db.in_transaction
        assert db.execute('SELECT code FROM personal_invites').fetchone() == ('old',)
        db.close()
    asyncio.run(run())


def test_personal_invite_upgrade_commits_replacement_before_revoking_old():
    async def run():
        db = invite_db(with_row=True, code='old')
        async def verify_committed(**_kwargs):
            assert not db.in_transaction
            assert db.execute('SELECT code FROM personal_invites').fetchone() == ('new',)
        old = SimpleNamespace(code='old', max_age=3600, max_uses=5,
                              delete=AsyncMock(side_effect=verify_committed))
        guild, target = _upgrade_guild(old, SimpleNamespace(code='new', uses=0))
        with (patch.object(bot, '_db', db),
              patch.object(bot, '_invite_tier_for_member', return_value='member'),
              patch.object(bot, '_invite_target_channel', return_value=target)):
            row, err = await bot._ensure_personal_invite(guild, SimpleNamespace(id=UID, bot=False))
        assert err is None and row['code'] == 'new'
        old.delete.assert_awaited_once()
        db.close()
    asyncio.run(run())


def test_personal_invite_upgrade_does_not_overwrite_concurrent_new_invite():
    async def run():
        db = invite_db(with_row=True, code='old')
        old = SimpleNamespace(code='old', max_age=3600, max_uses=5, delete=AsyncMock())
        guild, target = _upgrade_guild(old, SimpleNamespace(code='our-new', uses=0))
        async def change_during_create(**_kwargs):
            db.execute("UPDATE personal_invites SET code='other-new', total_joins=8")
            db.commit()
            return SimpleNamespace(code='our-new', uses=0)
        target.create_invite.side_effect = change_during_create
        with (patch.object(bot, '_db', db),
              patch.object(bot, '_invite_tier_for_member', return_value='member'),
              patch.object(bot, '_invite_target_channel', return_value=target)):
            with pytest.raises(sqlite3.IntegrityError, match='changed while creating'):
                await bot._ensure_personal_invite(guild, SimpleNamespace(id=UID, bot=False))
        old.delete.assert_not_awaited()
        assert db.execute('SELECT code,total_joins FROM personal_invites').fetchone() == ('other-new', 8)
        assert db.execute('SELECT COUNT(*) FROM invite_cache').fetchone() == (0,)
        db.close()
    asyncio.run(run())


def test_personal_invite_upgrade_preserves_concurrent_counters():
    async def run():
        db = invite_db(with_row=True, code='old')
        old = SimpleNamespace(code='old', max_age=3600, max_uses=5, delete=AsyncMock())
        guild, target = _upgrade_guild(old, SimpleNamespace(code='new', uses=0))
        async def count_during_create(**_kwargs):
            db.execute('UPDATE personal_invites SET total_joins=7, real_joins=6')
            db.commit()
            return SimpleNamespace(code='new', uses=0)
        target.create_invite.side_effect = count_during_create
        with (patch.object(bot, '_db', db),
              patch.object(bot, '_invite_tier_for_member', return_value='member'),
              patch.object(bot, '_invite_target_channel', return_value=target)):
            row, err = await bot._ensure_personal_invite(guild, SimpleNamespace(id=UID, bot=False))
        assert err is None and row['code'] == 'new'
        assert (row['total_joins'], row['real_joins']) == (7, 6)
        db.close()
    asyncio.run(run())


def test_personal_invite_creation_does_not_replace_concurrent_insert():
    async def run():
        db = invite_db()
        db.execute('CREATE TABLE invite_stats (guild_id INTEGER, user_id INTEGER, uses INTEGER)')
        db.commit()
        guild = SimpleNamespace(id=GID, invites=AsyncMock(return_value=[]))
        async def insert_during_create(**_kwargs):
            db.execute("INSERT INTO personal_invites(guild_id,user_id,code) VALUES(?,?,'other')", (GID, UID))
            db.commit()
            return SimpleNamespace(code='ours', uses=0)
        target = SimpleNamespace(create_invite=AsyncMock(side_effect=insert_during_create))
        with (patch.object(bot, '_db', db),
              patch.object(bot, '_invite_tier_for_member', return_value='member'),
              patch.object(bot, '_invite_target_channel', return_value=target)):
            with pytest.raises(sqlite3.IntegrityError, match='changed while creating'):
                await bot._ensure_personal_invite(guild, SimpleNamespace(id=UID, bot=False))
        assert db.execute('SELECT code FROM personal_invites').fetchone() == ('other',)
        db.close()
    asyncio.run(run())


def test_staff_guide_matches_reviewed_command_levels():
    async def run():
        i = SimpleNamespace(user=SimpleNamespace(id=1), response=SimpleNamespace(send_message=AsyncMock()))
        view = bot.StaffOpsGuideView()
        with patch.object(bot, 'staff_level', return_value=2):
            await view.btn_ops_ranks.callback(i)
        text = i.response.send_message.await_args.kwargs['embed'].description
        support = text.split('الدعم الفني (L2):', 1)[1].split('المشرف (L3):', 1)[0]
        moderator = text.split('المشرف (L3):', 1)[1].split('رئيس الإدارة والنائب (L4):', 1)[0]
        senior = text.split('رئيس الإدارة والنائب (L4):', 1)[1].split('المؤسس / المالك (L5):', 1)[0]
        assert '`/clear`' not in support and '`/clear`' in moderator
        assert '`/fixperms`' not in senior
        assert '`/fixperms`' in text.split('المؤسس / المالك (L5):', 1)[1]
        assert 'معطّل' in text
    asyncio.run(run())


def test_invite_copy_does_not_claim_complete_protection():
    member = SimpleNamespace(display_name='Example')
    ar = bot._invite_share_text(member, 'code', 'member', lang='ar')
    en = bot._invite_share_text(member, 'code', 'member', lang='en')
    assert 'محمي بالكامل' not in ar
    assert '24/7 protected' not in en
    assert 'moderation and safety tools' in en
