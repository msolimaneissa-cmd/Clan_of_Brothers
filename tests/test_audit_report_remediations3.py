"""Regression tests for the third remediation batch — BOT_AUDIT_REPORT.md items.

يغطي بنود تقرير التدقيق المُنفّذة في هذه الجولة:
- [1] كتابات الإعدادات كلها عبر cfg_update الذرية — سجل قفل يدوي متزامن لا يفقد.
- [2] /fixperms لم يعد يعيد تسمية أقسام أو قنوات أو أقسام صانعين.
- [3] Anti-Nuke يقول الحقيقة عند فشل التايم آوت.
- [5] رسالة القفل الصادقة عن حدود التغطية.
- [6] فشل تايم آوت الدعوات المتكررة يُسجّل كفشل لا كنجاح.
- [10] استرجاع القفل العالق من مرحلة applying القديمة عبر /unlock، مع بقاء
  حالة releasing الطازجة محجوبة كما هي.
- [12] تجميد كتابة التذكرة قبل اللقطة واستعادته عند الفشل.
- [13] تقسيم سجل التذكرة لأجزاء تحترم كل حدود الأرشفة.
- [18] حصار الكابتشا المحفوظ يبقى ساريًا بعد محو حالة الذاكرة.
- [9] قفل النسخة الواحدة يرفض حاملًا ثانيًا لنفس الملف.
"""
import asyncio
import importlib
import os
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_tmp = tempfile.TemporaryDirectory(prefix="cb-remediations3-")
os.environ.setdefault("DB_FILE", os.path.join(_tmp.name, "bot.sqlite"))

import pytest  # noqa: E402

bot = importlib.import_module("bot")

import transcript_archive  # noqa: E402
from cogs import tickets as tickets_module  # noqa: E402


# ══════════════════════ [1] كتابات الإعدادات الذرية ══════════════════════

def test_panel_upsert_persists_through_cfg_update_without_losing_concurrent_writes():
    """كتابة اللوحة الآن cfg_update ذرية: سجل قفل يدوي متزامن يبقى في المستند."""
    async def run():
        cfg_store = {1: {"channel_locks": {"99": {"phase": "locked", "touched": []}},
                 "panels": {"gate": {"ch": 21, "msg": 900, "hash": "", "img_sha": ""}}}}

        def fake_cfg_update(gid, fn):
            fn(cfg_store[gid])
            return cfg_store[gid]

        entry_msg = SimpleNamespace(
            id=900, author=SimpleNamespace(id=77),
            attachments=[], embeds=[], content="", pinned=False,
            edit=AsyncMock(return_value=SimpleNamespace(id=900)),
        )
        channel = SimpleNamespace(id=21, name="verify",
                                  fetch_message=AsyncMock(return_value=entry_msg))

        async def sender(message):
            return message

        sender._last_changed = False
        sender._cleanup_errors = []
        sender._upsert_errors = []
        sender._meta = {"fingerprint": "fp1", "img_sha": "", "content": None,
                        "embed": None, "view": None, "image_name": None}

        guild = SimpleNamespace(id=1)
        with (patch.object(bot, "get_cfg", side_effect=lambda gid: cfg_store[gid]),
              patch.object(bot, "cfg_update", side_effect=fake_cfg_update),
              patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=77))),
              patch.object(bot, "_message_matches_panel", side_effect=lambda *_: False)):
            await bot.upsert_panel(guild, channel, "gate", sender, allow_create=False)

        # اللوحة اتسجلت والقفل المتزامن ما اتمسحش من المستند.
        assert cfg_store[1]["panels"]["gate"]["msg"] == 900
        assert cfg_store[1]["channel_locks"]["99"]["phase"] == "locked"
    asyncio.run(run())


def test_panel_cfg_update_merges_instead_of_replacing_whole_document():
    """fn الـ cfg_update يعدّل مفتاح اللوحة فقط على نسخة طازجة — لا استبدال للمستند."""
    doc = {"panels": {}, "lockdown": {"active": True}, "captcha_lockouts": {"7": 123.0}}
    bot.cfg_update if False else None  # noqa: B018 — الدالة موثّقة في db/config_store
    from db import config_store
    conn = bot._db
    # نكتب مستندًا ثم نطبّق cfg_update ونتأكد أن المفاتيح الأخرى باقية.
    config_store.save(conn, 424242, dict(doc))
    config_store.cfg_update(conn, 424242, lambda d: d.setdefault("panels", {}).update({"k": {"msg": 1}}))
    merged = config_store.get(conn, 424242)
    assert merged["panels"]["k"]["msg"] == 1
    assert merged["lockdown"]["active"] is True
    assert merged["captcha_lockouts"] == {"7": 123.0}


# ══════════════════════ [2] /fixperms بلا إعادة تسمية ══════════════════════

def test_fixperms_never_renames_categories():
    """run_fixperms يعدّل الصلاحيات فقط — اسم القسم يبقى كما هو تمامًا."""
    async def run():
        category = SimpleNamespace(
            id=10, name="OLD-CAT-NAME", channels=[],
            edit=AsyncMock())
        from unittest.mock import MagicMock
        guild = SimpleNamespace(id=1, name="G", default_role=MagicMock(id=1))
        with (patch.object(bot, "_setup_category_overwrites", return_value={"NEW-CAT": {}}),
              patch.object(bot, "find_category", return_value=category),
              patch.object(bot, "staff_ows", return_value={}),
              patch.object(bot, "panel_staff_ows", return_value={}),
              patch.object(bot, "harden_guild", new=AsyncMock())):
            fixed, errors = await bot.run_fixperms(guild)
        kwargs = category.edit.await_args.kwargs
        assert "name" not in kwargs
        assert category.name == "OLD-CAT-NAME"      # الاسم ما اتنسمّاش
        assert "overwrites" in kwargs
        assert errors == []
    asyncio.run(run())


# ══════════════════════ [3] Anti-Nuke نص صادق ══════════════════════

def test_antinuke_reports_failed_timeout_honestly():
    """فشل التايم آوت يظهر في السجل كفشل — لا ادعاء أن العقوبة اتطبقت."""
    async def run():
        import discord
        actor = SimpleNamespace(id=2, bot=False, mention="<@2>",
                                edit=AsyncMock(side_effect=OSError("api down")), roles=[])
        guild = SimpleNamespace(id=10, owner_id=1, owner=None, name="synthetic",
                                get_member=lambda uid: actor if uid == 2 else None)
        entry = SimpleNamespace(guild=guild, user=actor, action=discord.AuditLogAction.kick)
        from cogs import moderation as moderation_module
        with (patch.object(bot, "NUKE_AUDIT", {}),
              patch.object(bot.C, "OWNER_IDS", set()),
              patch.object(bot.time, "time", return_value=1000.0),
              # record_anti_nuke هو دالة متزامنة تُستدعى داخل to_thread — mock متزامن لا AsyncMock
              patch.object(moderation_module.operations, "record_anti_nuke", new=MagicMock()),
              patch.object(bot, "log_action", new=AsyncMock()) as log_action,
              patch.object(bot, "log_channel", new=AsyncMock(return_value=None)),
              patch.object(bot.C, "ANTINUKE_MOD_OPS", 1),
              patch.object(bot.C, "ANTINUKE_MOD_WINDOW", 60)):
            await bot.handle_audit_entry(entry)
        desc = log_action.await_args.args[2]
        assert "تعذّر تطبيق التايم آوت" in desc
        assert "واتتايم-آوت" not in desc
    asyncio.run(run())


# ══════════════════════ [5] رسالة القفل الصادقة ══════════════════════

def test_lock_message_discloses_coverage_limits():
    async def run():
        import discord
        from unittest.mock import MagicMock
        everyone = MagicMock(id=1, name="@everyone", position=0)
        everyone.is_default.return_value = True
        r1, r2 = MagicMock(id=10, name="L1", position=1), MagicMock(id=11, name="L2", position=2)
        for role in (r1, r2):
            role.is_default.return_value = False
        ch = SimpleNamespace(
            id=77, name="room", mention="<#77>", overwrites={},
            overwrites_for=lambda target: discord.PermissionOverwrite(),
            edit=AsyncMock())
        ch = _spec_text_channel(ch)
        guild = SimpleNamespace(
            id=1, roles=[everyone, r1, r2],
            default_role=everyone, get_role=lambda rid: everyone)
        i = SimpleNamespace(
            guild=guild, user=SimpleNamespace(id=3, mention="<@3>"), channel=ch,
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))
        cfg_store = {1: {}}
        with (patch.object(bot, "get_cfg", side_effect=lambda gid: cfg_store[gid]),
              patch.object(bot, "cfg_update", side_effect=lambda gid, fn: fn(cfg_store[gid])),
              patch.object(bot, "log_action", new=AsyncMock())):
            await bot.lock_cmd.callback(i)
        text = i.followup.send.await_args.args[0]
        assert "أعلى 25 رتبة" in text
        assert "Administrator" in text
        # القفل أضاف طابعًا زمنيًا يميّز العملية الجارية من المتعطلة.
        assert "at" in cfg_store[1]["channel_locks"][str(ch.id)]
    asyncio.run(run())


def fn(doc):
    return doc


def _spec_text_channel(ns):
    """MagicMock(spec=TextChannel) يمرّ فحص isinstance مع الاحتفاظ بالقيم."""
    from unittest.mock import MagicMock
    import discord
    mock = MagicMock(spec=discord.TextChannel)
    for attr in ("id", "name", "mention", "overwrites", "overwrites_for", "edit"):
        setattr(mock, attr, getattr(ns, attr))
    return mock


# ══════════════════════ [6] تايم آوت الدعوات الصادق ══════════════════════

def test_invite_repeat_timeout_failure_is_logged_as_failure():
    async def run():
        member = SimpleNamespace(id=9, mention="<@9>",
                                 edit=AsyncMock(side_effect=OSError("down")))
        message = SimpleNamespace(
            guild=SimpleNamespace(id=5, owner_id=0), content="join my server",
            delete=AsyncMock(), channel=SimpleNamespace(send=AsyncMock()))
        cfg_store = {5: {"invite_marks": {"9": 999.0}}}   # آخر علامة حديثة → repeat
        rx = type("R", (), {"search": staticmethod(lambda s: True)})()
        with (patch.object(bot, "_is_exempt", return_value=False),
              patch.object(bot, "staff_level", return_value=0),
              patch.object(bot, "INVITE_RX", [rx]),
              patch.object(bot, "get_cfg", side_effect=lambda gid: cfg_store[gid]),
              patch.object(bot, "cfg_update", side_effect=lambda gid, fn: fn(cfg_store[gid])),
              patch.object(bot.time, "time", return_value=1000.0),
              patch.object(bot, "log_action", new=AsyncMock()) as log_action):
            handled = await bot.handle_links(message, member)
        assert handled is True
        desc = log_action.await_args.args[2]
        assert "فشل تطبيق التايم آوت" in desc
        assert "تايم آوت 24" not in desc
    asyncio.run(run())


# ══════════════════════ [10] استرجاع القفل العالق ══════════════════════

def _unlock_interaction(ch, guild):
    return SimpleNamespace(
        guild=guild, user=SimpleNamespace(id=3, mention="<@3>"), channel=ch,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()))


def _unlock_guild():
    return SimpleNamespace(id=1, roles=[], default_role=SimpleNamespace(id=1),
                           get_role=lambda rid: None)


def test_unlock_recovers_stale_applying_lock():
    """قفل عالق من مرحلة applying بسنابل قديم يُسترجع من السنابشوت بدل الحجب للأبد."""
    async def run():
        import discord
        ch = SimpleNamespace(
            id=5, mention="<#5>", name="locked-room",
            overwrites={}, overwrites_for=lambda target: discord.PermissionOverwrite(),
            edit=AsyncMock())
        ch = _spec_text_channel(ch)
        guild = _unlock_guild()
        stale = time.time() - 3600.0
        cfg_store = {1: {"channel_locks": {"5": {
            "touched": [], "overwrites": {}, "phase": "applying", "at": stale}}}}
        i = _unlock_interaction(ch, guild)
        with (patch.object(bot, "get_cfg", side_effect=lambda gid: cfg_store[gid]),
              patch.object(bot, "cfg_update", side_effect=lambda gid, fn: fn(cfg_store[gid])),
              patch.object(bot, "log_action", new=AsyncMock())):
            await bot.unlock_cmd.callback(i)
        ch.edit.assert_awaited_once()
        assert "5" not in cfg_store[1]["channel_locks"]          # السجل اتنضف
        assert "انقطع" in i.followup.send.await_args.args[0]     # رسالة الاسترجاع الصادقة
    asyncio.run(run())


def test_unlock_still_blocks_fresh_releasing_state():
    """حالة releasing (نتيجة غير محسومة) تظل محجوبة برسالة التعارض المعتادة."""
    async def run():
        import discord
        ch = SimpleNamespace(
            id=5, mention="<#5>", name="locked-room",
            overwrites={}, overwrites_for=lambda target: discord.PermissionOverwrite(),
            edit=AsyncMock(side_effect=AssertionError("must not edit")))
        ch = _spec_text_channel(ch)
        guild = _unlock_guild()
        cfg_store = {1: {"channel_locks": {"5": {
            "touched": [], "overwrites": {}, "phase": "releasing",
            "at": time.time() - 5.0}}}}
        i = _unlock_interaction(ch, guild)
        with (patch.object(bot, "get_cfg", side_effect=lambda gid: cfg_store[gid]),
              patch.object(bot, "cfg_update", side_effect=lambda gid, fn: fn(cfg_store[gid])),
              patch.object(bot, "log_action", new=AsyncMock())):
            await bot.unlock_cmd.callback(i)
        ch.edit.assert_not_awaited()
        assert "مراجعة" in i.followup.send.await_args.args[0]
        assert cfg_store[1]["channel_locks"]["5"]["phase"] == "releasing"
    asyncio.run(run())


# ══════════════════════ [12] تجميد كتابة التذكرة ══════════════════════

class _OverwriteChannel:
    """قناة اصطناعية تحاكي overwrites_for/set_permissions للتجميد والاستعادة."""

    def __init__(self):
        self._ows = {}
        self.set_calls = []

    def overwrites_for(self, target):
        return self._ows.get(target.id, bot.discord.PermissionOverwrite())

    async def set_permissions(self, target, overwrite=None, reason=None):
        self._ows[target.id] = overwrite
        self.set_calls.append((target.id, reason))


def test_ticket_freeze_and_restore_roundtrip():
    async def run():
        ch = _OverwriteChannel()
        default_role = SimpleNamespace(id=1)
        opener = SimpleNamespace(id=2)
        saved = await tickets_module.freeze_ticket_writes(ch, default_role, opener)
        # التجميد رفض الكتابة للهدفين.
        assert ch._ows[1].send_messages is False
        assert ch._ows[2].send_messages is False
        # الاستعادة تعيد الزوج الأصلي (send_messages كان غير مضبوط).
        await tickets_module.restore_ticket_writes(
            ch, saved, lambda tid: {1: default_role, 2: opener}[tid])
        assert ch._ows[1].send_messages is None
        assert ch._ows[2].send_messages is None
    asyncio.run(run())


def test_ticket_freeze_skips_targets_already_denied():
    async def run():
        ch = _OverwriteChannel()
        default_role = SimpleNamespace(id=1)
        ch._ows[1] = bot.discord.PermissionOverwrite(send_messages=False)
        saved = await tickets_module.freeze_ticket_writes(ch, default_role, None)
        assert ch.set_calls == []                     # لا تعديل مكرر
        assert saved[1] == (0, 1 << 11)               # deny = send_messages فقط
    asyncio.run(run())


# ══════════════════════ [13] تقسيم الأرشيف ══════════════════════

class _FakeAttachment:
    def __init__(self, size):
        self.size = size
        self.filename = "proof.png"


class _FakeMessage:
    def __init__(self, content="x", atts=()):
        self.content = content
        self.attachments = list(atts)


def test_transcript_parts_split_on_message_count_and_attachment_limits():
    messages = [_FakeMessage(f"m{i}") for i in range(1200)]
    groups = [[f"line-{i}"] for i in range(1200)]
    parts = transcript_archive.split_transcript_parts(messages, groups)
    assert len(parts) == 3                                   # 500+500+200
    assert [len(pm) for pm, _ in parts] == [500, 500, 200]
    assert parts[0][1][0] == "line-0" and parts[2][1][-1] == "line-1199"

    # مرفق واحد ضخم يرفض القسمة كلها (فشل مغلق يُبقي القناة للمراجعة).
    big = [_FakeMessage("big", [_FakeAttachment(transcript_archive.MAX_ATTACHMENT_BYTES + 1)])]
    with pytest.raises(ValueError, match="Single attachment"):
        transcript_archive.split_transcript_parts(big, [["l"]])

    # عدد الأجزاء محدود: 4×500 = 2000 رسالة كحد أعلى.
    over = [_FakeMessage(str(i)) for i in range(2001)]
    over_groups = [[str(i)] for i in range(2001)]
    with pytest.raises(ValueError, match="part limit"):
        transcript_archive.split_transcript_parts(over, over_groups)


def test_transcript_archives_build_multiple_bounded_parts():
    async def run():
        messages = [_FakeMessage(f"m{i}") for i in range(1001)]
        groups = [[f"line-{i}"] for i in range(1001)]
        bufs = await transcript_archive.build_transcript_archives(messages, groups)
        assert len(bufs) == 3
        for buf in bufs:
            assert len(buf.getvalue()) > 0            # ZIP فعلًا مش فاضي
            buf.close()
    asyncio.run(run())


# ══════════════════════ [18] حصار الكابتشا المحفوظ ══════════════════════

def test_persisted_captcha_lockout_survives_memory_reset():
    """الحصار المسجّل في guild_cfg يمنع إصدار كود حتى بعد محو حالة الذاكرة بالكامل."""
    store = {7: {"captcha_lockouts": {"42": time.time() + 300.0}}}
    bot._CAPTCHA_STATES.clear()
    try:
        with (patch.object(bot, "get_cfg", side_effect=lambda gid: store.setdefault(gid, {})),
              patch.object(bot, "cfg_update", side_effect=lambda gid, fn: fn(store[gid]))):
            assert bot._captcha_issue(42, 7, 100) == ("locked", None)
            # حصار منتهي — إصدار عادي:
            store[7]["captcha_lockouts"] = {"42": time.time() - 1.0}
            status, _ = bot._captcha_issue(42, 7, 100)
            assert status == "ok"
    finally:
        bot._CAPTCHA_STATES.clear()


# ══════════════════════ [9] قفل النسخة الواحدة ══════════════════════

def test_single_instance_lock_blocks_second_holder(tmp_path):
    """حامل القفل الأول يمنع حاملًا ثانيًا لنفس الملف (flock بين الوصفين)."""
    main = importlib.import_module("main")
    with patch.object(main, "_BASE_DIR", str(tmp_path)):
        first = main._acquire_instance_lock()
        assert first is not None
        try:
            second = main._acquire_instance_lock()
            assert second is None            # الحامل الثاني مرفوض فورًا
        finally:
            os.close(first)
