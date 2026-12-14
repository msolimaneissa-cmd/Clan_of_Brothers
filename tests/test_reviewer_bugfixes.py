"""اختبارات انحدار لأخطاء مراجعة النسخة الجديدة (أربع حالات مؤكدة).

1. بصمة ترحيل SQL: تعديل التعليقات وحده لا يكسر سجل قاعدة مطبّقة، والانحراف
   الفعلي في DDL يمنع الإقلاع كما هو.
2. تجميد التذكرة: نجاح تعديل وفشل التالي يستعيد الأول ويرفع خطأً يحمل saved،
   وفشل التجميد يمنع الأرشفة والإغلاق.
3. تقسيم الأرشيف: النص المتراكم يُحسب في ميزانية الجزء فتتقسّم السجلات الضخمة.
4. مرجع اللوحة: كتابة المرجع تتحقق داخليًا ألا تغيّر أثناء انتظار ديسكورد.
"""
import asyncio
import sqlite3
import types
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
import pytest

import db.migration_runner as migration_runner
import db.config_store as config_store
import transcript_archive as ta
from db.connection import open_shared, open_runtime

import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile

_test_dir = tempfile.TemporaryDirectory(prefix="cb-reviewer-fixes-")
atexit.register(_test_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_test_dir.name, "test.db")

bot = importlib.import_module('bot')

# ════════════════════ 1) بصمة الترحيل ════════════════════


def test_comment_only_edit_does_not_change_migration_checksum(tmp_path):
    """تعديل تعليق ملف SQL لا يغيّر البصمة الدلالية (سيناريو تعارض الترحيلات)."""
    base = migration_runner.load_migrations()
    source_dir = tmp_path / 'migrations'
    source_dir.mkdir()
    for m in base:
        (source_dir / m.name).write_text(m.sql, encoding='utf-8')
    # عدّل تعليقًا فقط في ملف مرحلة حقيقية
    target = source_dir / 'phase1_panel_publish_attempts.sql'
    text = target.read_text(encoding='utf-8')
    if '--' in text:
        text = text.replace('--', '-- [edited comment] --', 1)
    else:
        text = '-- note added\n' + text
    target.write_text(text, encoding='utf-8')
    edited = migration_runner.load_migrations(source_dir)
    by_name = {m.name: m for m in edited}
    for m in base:
        assert m.checksum == by_name[m.name].checksum


def test_raw_checksum_ledger_with_matching_schema_self_heals():
    """قاعدة أُنشئت بالنسخة السابقة: بصمات خام قديمة + مخطط سليم = تسوية لا فشل."""
    db = open_runtime(":memory:", {}, auto_migrate=True)
    try:
        db.execute("UPDATE schema_migrations SET checksum=?", ('b' * 64,))
        db.commit()
        assert migration_runner.apply_pending(db) == ()      # لا MigrationError
        rows = db.execute("SELECT COUNT(*) FROM schema_migrations "
                          "WHERE checksum=?", ('b' * 64,)).fetchone()[0]
        assert rows == 0   # كل البصمات استُبدلت بالحالية
    finally:
        db.close()


def test_edited_sql_with_intact_checksum_still_stops_startup():
    """تعديل SQL فعلي مع بصمة مطابقة لا يمر: التحقق الحيّ يكشف انحراف الكائنات."""
    db = open_runtime(":memory:", {}, auto_migrate=True)
    try:
        db.execute("ALTER TABLE panel_publish_attempts "
                   "ADD COLUMN synthetic_drift INTEGER")
        db.commit()
        with pytest.raises(migration_runner.MigrationError,
                           match='differs from its migration proposal'):
            migration_runner.apply_pending(db)
    finally:
        db.close()


# ════════════════════ 2) تجميد التذكرة ════════════════════


class _Overwrites:
    """قناة مزدوجة تتبع أزواج الصلاحيات ويمكن برمجة فشل تعديل الهدف الثالث."""

    def __init__(self, failing_target_id=None):
        self.state = {}
        self.calls = []
        self.failing_target_id = failing_target_id

    def overwrites_for(self, target):
        from discord import PermissionOverwrite
        return self.state.get(target.id, PermissionOverwrite())

    async def set_permissions(self, target, overwrite=None, reason=None):
        self.calls.append(target.id)
        if target.id == self.failing_target_id:
            raise RuntimeError('simulated discord failure')
        self.state[target.id] = overwrite


def test_freeze_partial_failure_rolls_back_and_raises_with_saved():
    """نجاح تعديل وفشل التالي: يُستعاد الأول ولا يضيع قاموس saved (إصلاح التجميد)."""
    from cogs import tickets as tk
    from discord import PermissionOverwrite, Permissions

    everyone = SimpleNamespace(id=1001)
    opener = SimpleNamespace(id=1002)
    ch = _Overwrites(failing_target_id=opener.id)
    ch.state[everyone.id] = PermissionOverwrite.from_pair(
        Permissions(0x0), Permissions(0x800))

    with pytest.raises(tk.TicketFreezeError) as excinfo:
        asyncio.run(tk.freeze_ticket_writes(ch, everyone, opener))

    saved = excinfo.value.saved
    assert saved[everyone.id] == (0x0, 0x800)
    # التراجع الداخلي: زوج @everyone عاد إلى (deny send_messages) كما كان
    allow, deny = ch.state[everyone.id].pair()
    assert (allow.value, deny.value) == (0x0, 0x800)
    # الهدف الفاشل لم يُمسّ إطلاقًا
    assert opener.id not in ch.state
    # الاستعادة الخارجية عبر saved تعمل بأمان بعد التراجع الداخلي (idempotent)
    asyncio.run(tk.restore_ticket_writes(ch, saved, lambda _tid: None))


def test_freeze_full_failure_carries_saved_for_caller():
    """فشل أول تعديل من الأساس: الاستثناء يحمل saved ولا شيء يُطبق."""
    from cogs import tickets as tk
    everyone = SimpleNamespace(id=2001)
    opener = SimpleNamespace(id=2002)
    ch = _Overwrites(failing_target_id=everyone.id)
    with pytest.raises(tk.TicketFreezeError) as excinfo:
        asyncio.run(tk.freeze_ticket_writes(ch, everyone, opener))
    assert set(excinfo.value.saved) == {everyone.id, opener.id}
    assert ch.state == {}


def test_confirmed_close_aborts_without_delete_when_freeze_fails():
    """فشل التجميد في التدفق الحقيقي: لا أرشفة ولا حذف، والقناة تبقى."""
    from unittest.mock import patch as _patch
    from cogs import tickets as tk

    async def run():
        member = SimpleNamespace(id=2, bot=False, mention='<@2>')
        guild = SimpleNamespace(
            id=1, default_role=SimpleNamespace(id=901),
            get_member=lambda _uid: None)
        ch = _Overwrites(failing_target_id=901)   # تعديل @everyone يفشل دائمًا
        ch.id, ch.name, ch.topic = 44, 'ticket', 'ticket|2|support'
        ch.delete = AsyncMock()
        ch.history = Mock(side_effect=lambda **_: iter(()))
        i = SimpleNamespace(
            guild=guild, user=member, channel=ch,
            response=SimpleNamespace(send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))
        close_button = next(item for item in bot.TicketCloseView().children
                            if item.custom_id == 'ticket_close')
        bot._CLOSING_CHANNELS.discard(44)
        with (patch.object(bot, 'log_channel', new=AsyncMock(return_value=None)),
              patch.object(bot.asyncio, 'sleep', new=AsyncMock())):
            await close_button.callback(i)
        ch.delete.assert_not_awaited()           # لا حذف
        assert 'أُلغي الإغلاق' in i.followup.send.await_args.args[0]
        bot._CLOSING_CHANNELS.discard(44)

    asyncio.run(run())


# ════════════════════ 3) تقسيم الأرشيف ════════════════════


def _heavy_message(i, lines):
    body = [f"[2026-12-14 EMBED {i:04d}-{k:04d}] " + "x" * 200 for k in range(lines)]
    return types.SimpleNamespace(id=i, attachments=()), body


def test_oversize_text_transcript_splits_into_bounded_parts():
    """النص المتراكم يُحسب: 500 رسالة ثقيلة تُقسّم بدل رفض بناء الجزء الواحد."""
    pairs = [_heavy_message(i, 80) for i in range(500)]
    messages = [m for m, _ in pairs]
    groups = [g for _, g in pairs]
    parts = ta.split_transcript_parts(messages, groups)
    assert 1 < len(parts) <= ta.MAX_ARCHIVE_PARTS
    bufs = asyncio.run(ta.build_transcript_archives(messages, groups))
    assert len(bufs) == len(parts)
    for buf in bufs:
        assert buf.tell() <= ta.MAX_ARCHIVE_BYTES
        buf.close()


def test_single_oversize_message_fails_closed():
    """رسالة وحدها أكبر من ميزانية الجزء: فشل مغلق صريح يُبقي القناة."""
    with pytest.raises(ValueError, match='Single message'):
        ta.split_transcript_parts(
            [types.SimpleNamespace(id=1, attachments=())],
            [['y' * (ta._PART_BUDGET_BYTES + 1)]])


# ════════════════════ 4) مرجع اللوحة ════════════════════


def _panel_sender(message_id=900, fingerprint='fp-race'):
    async def send(existing=None):
        send.calls.append(existing)
        if existing is not None:
            return existing
        return SimpleNamespace(id=message_id)

    send.calls = []
    send._meta = {"fingerprint": fingerprint, "img_sha": "", "content": None,
                  "embed": None, "view": None, "image_name": None,
                  "titles": [], "component_ids": []}
    send._last_changed = False
    send._cleanup_errors = []
    send._upsert_errors = []
    return send


class FakeChannel:
    def __init__(self, channel_id, messages=()):
        self.id = channel_id
        self.messages = {m.id: m for m in messages}
        self.archived = False

    async def fetch_message(self, message_id):
        if message_id not in self.messages:
            raise discord.NotFound(SimpleNamespace(status=404), SimpleNamespace())
        return self.messages[message_id]

    async def history(self, *, limit):
        for m in list(self.messages.values())[:limit]:
            yield m


def _message(message_id, author_id, matches=False):
    return SimpleNamespace(id=message_id, author=SimpleNamespace(id=author_id),
                           attachments=[], embeds=[], components=[], matches=matches)


def test_upsert_does_not_stomp_reference_changed_during_discord_await():
    """مرجع اعتمده مسار آخر أثناء انتظار ديسكورد لا يُسحق بكتابة متأخرة."""
    cfg = {"panels": {"gate": {"ch": 21, "msg": 31, "hash": "old", "img_sha": ""}}}
    old_msg = _message(31, 77, matches=False)   # لا يطابق المحتوى → مسار التعديل الفعلي
    channel = FakeChannel(21, [old_msg])
    sender = _panel_sender()

    stack = ExitStack()
    stack.enter_context(patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=77))))
    stack.enter_context(patch.object(bot, "get_cfg", return_value=cfg))
    # cfg_update حقيقية الشكل: تُطبّق fn على نسخة جديدة من قاعدة تخزين "أخرى"
    # تحتوي مرجعًا أحدث اعتمده مسار متزامن أثناء انتظار ديسكورد.
    other_store = {"panels": {"gate": {"ch": 21, "msg": 777, "hash": "new", "img_sha": ""}}}

    def real_cfg_update(gid, fn):
        data = dict(other_store)
        fn(data)
        other_store.clear()
        other_store.update(data)

    stack.enter_context(patch.object(bot, "cfg_update", side_effect=real_cfg_update))
    stack.enter_context(patch.object(bot, "save_cfg"))
    stack.enter_context(patch.object(bot, "_message_matches_panel",
                                     side_effect=lambda msg, *_: msg.matches))
    stack.enter_context(patch.object(bot, "_panel_audit_signatures",
                                     return_value={"gate": (set(), "")}))
    with stack, pytest.raises(RuntimeError, match='تعارض'):
        asyncio.run(bot.upsert_panel(SimpleNamespace(id=12), channel, "gate", sender))

    # مرجع الكاتب المتزامن بقى سليمًا دون سحق
    assert other_store["panels"]["gate"]["msg"] == 777
    # والرسالة عُدّلت فعلاً على ديسكورد (فشل مغلق يُعرض للمراجعة)
    assert sender.calls and sender.calls[0] is old_msg


def test_upsert_fingerprint_refresh_skips_when_reference_changed():
    """تحديث البصمة فقط يُتخطى بهدوء إذا تغيّر المرجع أثناء الانتظار."""
    cfg = {"panels": {"gate": {"ch": 21, "msg": 31, "hash": "old", "img_sha": ""}}}
    old_msg = _message(31, 77, matches=True)
    channel = FakeChannel(21, [old_msg])
    sender = _panel_sender()
    other_store = {"panels": {"gate": {"ch": 21, "msg": 777, "hash": "new", "img_sha": ""}}}

    def real_cfg_update(gid, fn):
        data = dict(other_store)
        fn(data)
        other_store.clear()
        other_store.update(data)

    with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=77))),
          patch.object(bot, "get_cfg", return_value=cfg),
          patch.object(bot, "cfg_update", side_effect=real_cfg_update),
          patch.object(bot, "save_cfg"),
          patch.object(bot, "_message_matches_panel",
                       side_effect=lambda msg, *_: msg.matches),
          patch.object(bot, "_panel_audit_signatures",
                       return_value={"gate": (set(), "")})):
        cleaned = asyncio.run(bot.upsert_panel(
            SimpleNamespace(id=12), channel, "gate", sender, skip_if_unchanged=True))

    # مسار fingerprint-only: فرق البصمة وحده → cfg_update تُستدعى → الحارس يمنع
    # الكتابة بهدوء، والمرجع الأحدث يبقى سليمًا ولا يُرفع خطأ.
    assert cleaned == bot._panels_subsystem.components._PANELS_DEDUP_ACTIONS
    assert other_store["panels"]["gate"]["msg"] == 777


def test_roles_publish_keeps_newer_reference_when_slot_changed_concurrently():
    """نشر خانة رتب لا يسحق مرجعًا سُجّل أثناء انتظار ديسكورد؛ يُبلّغ صادقًا."""
    cfg = {"panels": {"roles_multi": [0, 0, 0],
                      "roles_multi_channels": [0, 0, 0],
                      "roles_multi_hashes": ["", "", ""]}}
    channel = FakeChannel(55)
    other_store = {"roles_multi": [0, 0, 0],
                   "roles_multi_channels": [0, 0, 0],
                   "roles_multi_hashes": ["", "", ""]}

    def concurrent_adoption(panel_key):
        """محاكاة اعتماد مسار آخر للخانة أثناء انتظار ديسكورد."""
        if panel_key == "roles_countries":
            other_store["roles_multi"][0] = 777
            other_store["roles_multi_channels"][0] = 55
            other_store["roles_multi_hashes"][0] = "concurrent"

    _SLOT_IDS = {"roles_countries": 900, "roles_ranks": 901, "roles_alerts": 902}

    async def fake_panel_sender(ch, embed, view, *args, **kwargs):
        key = kwargs.get("panel_key")
        base = _panel_sender(900, fingerprint="fp-slot")

        async def send(existing=None):
            concurrent_adoption(key)
            return SimpleNamespace(id=_SLOT_IDS[key])

        send._meta = dict(base._meta)
        send._meta["panel_key"] = key
        send._last_changed = False
        send._cleanup_errors = []
        send._upsert_errors = []
        return send

    def real_cfg_update(gid, fn):
        data = {"panels": {k: list(v) if isinstance(v, list) else v
                           for k, v in other_store.items()}}
        fn(data)
        other_store.clear()
        other_store.update(data["panels"])

    errors = []
    with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=77))),
          patch.object(bot, "get_cfg", return_value=cfg),
          patch.object(bot, "cfg_update", side_effect=real_cfg_update),
          patch.object(bot, "_panel_sender", new=fake_panel_sender),
          patch.object(bot, "_find_panel_history_matches",
                       new=AsyncMock(return_value=([], []))),
          patch.object(bot, "_asset_file_sha1", return_value="")):
        published = asyncio.run(bot._publish_roles_panels_if_missing(
            SimpleNamespace(id=1), channel, errors))

    assert published == 3          # الخانات الثلاث نُشرت فعلاً
    # الخانة 0: مرجع الكاتب المتزامن (777) بقي سليمًا دون سحق
    assert other_store["roles_multi"][0] == 777
    assert other_store["roles_multi"][1:] == [901, 902]
    assert errors and 'panel_recover' in errors[0]    # بلاغ صادق للمراجعة
