"""عقود هوية الألواح الموحّدة + إصلاح throttle + سياسة /db_backup المؤقتة.

Tests pin the unified panel identity (panel_style.py), the fresh-clock
MOD-LOG-FALLBACK throttle fix (real CI failure 4 != 3), and the temporary
Discord-only DB backup policy (nothing ever persisted in bot files).
"""
import asyncio
import atexit
import gzip
import importlib  # Deferred until the synthetic DB path is set.
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

_DIR = tempfile.TemporaryDirectory(prefix="cb-panel-style-")
atexit.register(_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_DIR.name, "test.db")

bot = importlib.import_module('bot')
C = bot.C


# ─────────────── throttle على ساعة جديدة (فشل CI الحقيقي 4 != 3) ───────────────

class ModLogFreshClockTests:
    def test_first_call_warns_even_when_monotonic_is_below_interval(self):
        """على أجهزة CI الجديدة monotonic قد يكون أقل من الفاصل؛ أول نداء يجب أن يُحذّر."""
        async def run():
            guild = SimpleNamespace(text_channels=[], id=1)
            clock = {"t": 42.0}  # أقل من الفاصل 300 تمامًا مثل خادم CI جديد

            def fake_monotonic():
                clock["t"] += 0.01
                return clock["t"]

            with (patch.object(bot, "_MOD_LOG_FALLBACK_STATE", {}),
                  patch.object(bot, "_MOD_LOG_FALLBACK_INTERVAL", 300.0),
                  patch.object(bot, "time", SimpleNamespace(monotonic=fake_monotonic))):
                await bot.log_action(guild, "t1", "d1")
                for _ in range(3):
                    await bot.log_action(guild, "t2", "d2")
                state = bot._MOD_LOG_FALLBACK_STATE[C.CH_PUNISH_LOG]
                assert state[1] == 3, f"expected 3 suppressed, got {state[1]}"
        asyncio.run(run())

    def test_after_interval_a_new_warning_resets_suppressed_count(self):
        async def run():
            guild = SimpleNamespace(text_channels=[], id=1)
            clock = {"t": 1000.0}

            def fake_monotonic():
                clock["t"] += 0.01
                return clock["t"]

            with (patch.object(bot, "_MOD_LOG_FALLBACK_STATE", {}),
                  patch.object(bot, "_MOD_LOG_FALLBACK_INTERVAL", 300.0),
                  patch.object(bot, "time", SimpleNamespace(monotonic=fake_monotonic))):
                await bot.log_action(guild, "a", "a")
                for _ in range(2):
                    await bot.log_action(guild, "b", "b")
                clock["t"] = 1400.0  # تجاوز الفاصل
                await bot.log_action(guild, "c", "c")
                state = bot._MOD_LOG_FALLBACK_STATE[C.CH_PUNISH_LOG]
                assert state[1] == 0  # التحذير الجديد صفّر العدّاد
        asyncio.run(run())


# ─────────────────────── عناصر هوية الألواح (panel_style) ───────────────────────

def test_panel_helpers_format_and_validate():
    assert C.panel_rule(8) == "━" * 8
    assert len(C.panel_rule()) == 24
    for bad in (3, 65, "x"):
        try:
            C.panel_rule(bad)
            raise AssertionError(f"panel_rule({bad!r}) accepted")
        except ValueError:
            pass
    assert C.panel_section("العنوان") == "▌ **العنوان**"
    assert C.panel_bullets(["أ", "", "  ", "ب"]) == "◆ أ\n◆ ب"
    assert C.panel_sub_bullets(["x"]) == "  • x"
    steps = C.panel_steps([f"خطوة {i}" for i in range(1, 13)])
    lines = steps.splitlines()
    assert lines[0].startswith("1️⃣") and lines[9].startswith("🔟") and lines[10].startswith("11.")
    assert C.panel_badge("ok", "متاح") == "🟢 **متاح**"
    assert C.panel_badge("off", "متوقف") == "🔴 **متوقف**"
    assert C.panel_badge("wait", "قيد المراجعة") == "🟡 **قيد المراجعة**"
    assert C.panel_badge("private", "خاص") == "⚪ **خاص**"
    assert C.panel_badge("unknown", "أخرى") == "⚪ **أخرى**"
    assert C.panel_cta("اضغط تحت") == "✦ **اضغط تحت**"
    assert C.panel_kv("👑", "المالك", "أحمد") == "👑 **المالك:** أحمد"


def test_panel_footer_signature_is_idempotent_and_limited():
    first = C.panel_footer("إرشاد قصير")
    plain = C._BIDI_CLEAN_RX.sub("", first)
    assert plain.endswith(C.CREATOR_SIGNATURE)
    assert plain.startswith("إرشاد قصير")
    second = C.panel_footer(first)
    assert second == first  # بلا تكرار التوقيع
    long = C.panel_footer("ع" * 2500)
    assert len(long) <= 2048
    assert C._BIDI_CLEAN_RX.sub("", long).endswith(C.CREATOR_SIGNATURE)


def test_style_panel_embed_adds_identity_and_is_idempotent():
    e = discord.Embed(title="لوحة", description="وصف")
    styled = C.style_panel_embed(e, guild=None)
    assert styled.author and C._BIDI_CLEAN_RX.sub("", styled.author.name) == C.SERVER_NAME_PLAIN
    assert styled.timestamp is not None
    assert C.CREATOR_SIGNATURE in C._BIDI_CLEAN_RX.sub("", styled.footer.text)
    before = (styled.title, styled.description, styled.footer.text,
              styled.author.name, str(styled.timestamp))
    again = C.style_panel_embed(styled, guild=None)
    after = (again.title, again.description, again.footer.text,
             again.author.name, str(again.timestamp))
    assert before == after  # idempotent — بلا طبقة توقيع ثانية أو تاريخ جديد


def test_style_panel_embed_preserves_existing_author_footer_and_icon():
    e = discord.Embed(title="Panel", description="Body")
    e.set_author(name="Custom Author")
    e.set_footer(text="Existing footer", icon_url="https://example.org/icon.png")
    styled = C.style_panel_embed(e, guild=None)
    assert C._BIDI_CLEAN_RX.sub("", styled.author.name) == "Custom Author"
    assert C._BIDI_CLEAN_RX.sub("", styled.footer.text).startswith("Existing footer")
    assert styled.footer.icon_url == "https://example.org/icon.png"
    assert C.CREATOR_SIGNATURE in C._BIDI_CLEAN_RX.sub("", styled.footer.text)


def test_styled_embeds_have_stable_fingerprints():
    """التلميع حتمي — اللوحة نفسها تعطي البصمة نفسها (التوقيت خارج البصمة)."""
    a = C.style_panel_embed(discord.Embed(title="لوحة", description="وصف"), guild=None)
    b = C.style_panel_embed(discord.Embed(title="لوحة", description="وصف"), guild=None)
    assert bot._panel_fingerprint(None, a, None, "") == bot._panel_fingerprint(None, b, None, "")


# ─────────────────────── بُنية كل اللوحات المنشورة ───────────────────────

def _all_panel_factories():
    specs = []
    for _ch, key, factory, _view, _img in bot._get_static_panel_specs():
        specs.append((key, factory))
    specs.append(("trap_warn", C.trap_warning_embed))
    specs.append(("sr_factory", bot.sr_panel_embed))
    for index, embed in enumerate(bot.roles_panel_embeds(), start=1):
        specs.append((f"roles_{index}", lambda e=embed: e))
    return specs


def test_published_panels_stay_within_discord_limits():
    for key, factory in _all_panel_factories():
        e = factory()
        if key == "rules":
            assert isinstance(e, str)
            assert len(e) <= 2000
            assert e.startswith("# ")
            continue
        assert isinstance(e, discord.Embed), key
        assert not e.title or len(e.title) <= 256, key
        assert not e.description or len(e.description) <= 4096, key
        assert len(e.fields) <= 25, key
        for field in e.fields:
            assert len(field.name) <= 256, f"{key}:{field.name}"
            assert len(field.value) <= 1024, f"{key}:{field.name}"
        assert not e.footer.text or len(e.footer.text) <= 2048, key


def test_rules_publish_as_plain_text_with_existing_acknowledgement_button():
    specs = {key: (factory, view, image) for _channel, key, factory, view, image
             in bot._get_static_panel_specs()}
    factory, view, image = specs["rules"]
    content = factory()
    assert isinstance(content, str)
    assert C._BIDI_CLEAN_RX.sub("", content).startswith("# 📜 قوانين السيرفر")
    assert "## 7️⃣ الاستئناف والتواصل مع الإدارة" in C._BIDI_CLEAN_RX.sub("", content)
    assert len(content) <= 2000
    assert view is bot.RulesAckView
    assert image is None


class PlainTextPanelSenderTests(unittest.IsolatedAsyncioTestCase):
    async def test_text_payload_edits_the_tracked_message_without_embed_or_image(self):
        content = C.rules_text()
        view = bot.RulesAckView()
        channel = SimpleNamespace(guild=None, send=AsyncMock())
        created = SimpleNamespace(id=501)
        channel.send.return_value = created
        tracked = SimpleNamespace(edit=AsyncMock())
        tracked.edit.return_value = tracked

        with (patch.object(bot, "_format_outgoing_view"),
              patch.object(bot, "_asset_file_sha256", return_value="")):
            sender = await bot._panel_sender(channel, content, view, panel_key="rules")
            await sender(None)
            await sender(tracked)

        channel.send.assert_awaited_once()
        sent = channel.send.await_args.kwargs
        self.assertEqual(sent["content"], content)
        self.assertIsNone(sent["embed"])
        self.assertIsNone(sent["file"])
        self.assertEqual(sender._meta["content"], content)
        self.assertIsNone(sender._meta["embed"])
        edited = tracked.edit.await_args.kwargs
        self.assertEqual(edited["content"], content)
        self.assertIsNone(edited["embed"])
        self.assertEqual(edited["attachments"], [])
        self.assertEqual(edited["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())


def test_button_guides_keep_the_public_cta_and_honest_disabled_copy():


    guides = [
        bot._commands_guide_embed(), bot._levelup_guide_embed(),
        bot._staff_ops_guide_embed(), bot.hangout_hub_panel_embed(),
        bot.shop_panel_embed(), bot.ticket_panel_embed(),
    ]
    for e in guides:
        assert "اضغط الأزرار تحت" in e.description
        assert "🇪🇬 العربية" not in e.description and "🇬🇧 ENGLISH" not in e.description
    for e in (bot.game_hub_panel_embed(), bot.sr_panel_embed()):
        assert "متوقف" in e.description  # نسخة التنظيف التلقائي الصادقة
        assert "auto-delete" not in e.description


def test_panel_colors_palette_is_complete():
    for key in ("primary", "success", "warning", "danger", "info",
                "social", "invite", "hangout", "orange", "roles", "neutral"):
        value = C.PANEL_COLORS[key]
        assert isinstance(value, int) and 0x000000 <= value <= 0xFFFFFF


# ─────────────── /db_backup — لقطة مؤقتة بلا أي أثر دائم ───────────────

def _make_source_db(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany("INSERT INTO demo (name) VALUES (?)", [(f"row{i}",) for i in range(50)])
    conn.commit()
    conn.close()


def test_db_backup_registration_and_authorization():
    async def run():
        instance = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        try:
            await instance.add_cog(bot._admin_subsystem)
            assert bot.bot.tree.get_command('db_backup') is bot.db_backup_cmd
            assert bot.db_backup_cmd.default_permissions.administrator
            assert bot.db_backup_cmd.guild_only
            assert len(bot.db_backup_cmd.checks) == 1
            member = MagicMock(spec=discord.Member)
            interaction = SimpleNamespace(guild=object(), user=member,
                                          response=SimpleNamespace(send_message=AsyncMock()))
            with patch.object(bot, 'staff_level', return_value=4):
                assert not await bot.db_backup_cmd.checks[0](interaction)
            with patch.object(bot, 'staff_level', return_value=5):
                assert await bot.db_backup_cmd.checks[0](interaction)
        finally:
            await instance.close()
    asyncio.run(run())


def test_create_db_snapshot_is_consistent_gzip_in_tmp_only(tmp_path):
    import cogs.admin as admin
    src = tmp_path / "source.sqlite"
    _make_source_db(str(src))
    tmp_dir = tmp_path / "tmpsnap"
    tmp_dir.mkdir()
    snapshot_path, gz_path = admin._create_db_snapshot(str(src), str(tmp_dir))
    # الملفات داخل المجلد المؤقت الممرَّر فقط — لا شيء بجانب قاعدة البيانات
    assert str(snapshot_path).startswith(str(tmp_dir))
    assert gz_path.name.endswith(".sqlite.gz")
    with gzip.open(gz_path, "rb") as f:
        data = f.read()
    # فك الضغط يعطي SQLite صالحًا بنفس البيانات
    plain_path = tmp_path / "restored.sqlite"
    plain_path.write_bytes(data)
    restored = sqlite3.connect(str(plain_path))
    try:
        count = restored.execute("SELECT COUNT(*) FROM demo").fetchone()[0]
        assert count == 50
    finally:
        restored.close()
    # قاعدة بيانات مفقودة → خطأ واضح
    try:
        admin._create_db_snapshot(str(tmp_path / "missing.sqlite"), str(tmp_dir))
        raise AssertionError("missing DB accepted")
    except FileNotFoundError:
        pass


def test_db_backup_command_sends_ephemeral_file_and_cleans_tmp(tmp_path):
    async def run():
        import cogs.admin as admin
        src = tmp_path / "live.sqlite"
        _make_source_db(str(src))
        known_tmp = tmp_path / "cb-backup-known"
        known_tmp.mkdir(exist_ok=True)
        followup = AsyncMock()
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=followup,
            user=SimpleNamespace(id=42),
        )
        with (patch.object(admin.C, "DB_FILE", str(src)),
              patch.object(admin.tempfile, "mkdtemp", return_value=str(known_tmp)),
              patch.object(bot, "staff_level", return_value=5)):
            await bot.db_backup_cmd.callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        assert followup.send.await_count == 1
        sent_kwargs = followup.send.await_args.kwargs
        sent_text = followup.send.await_args.args[0] if followup.send.await_args.args else ""
        assert sent_kwargs.get("ephemeral") is True
        sent_file = sent_kwargs.get("file")
        assert sent_file is not None and sent_file.filename.endswith(".sqlite.gz")
        assert "لا يُخزّن أي شيء في ملفات البوت" in sent_text
        # سياسة صفر أثر: المجلد المؤقت حُذف بالكامل بعد الإرسال
        assert not known_tmp.exists()
    asyncio.run(run())


def test_db_backup_oversize_sends_nothing_and_cleans_tmp(tmp_path):
    async def run():
        import cogs.admin as admin
        src = tmp_path / "big.sqlite"
        _make_source_db(str(src))
        known_tmp = tmp_path / "cb-backup-known-big"
        known_tmp.mkdir(exist_ok=True)
        followup = AsyncMock()
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=followup,
            user=SimpleNamespace(id=42),
        )
        with (patch.object(admin.C, "DB_FILE", str(src)),
              patch.object(admin, "_BACKUP_MAX_BYTES", 10),  # حد مصغّر لإجبار المسار
              patch.object(admin.tempfile, "mkdtemp", return_value=str(known_tmp)),
              patch.object(bot, "staff_level", return_value=5)):
            await bot.db_backup_cmd.callback(interaction)
        assert followup.send.await_count == 1
        sent_kwargs = followup.send.await_args.kwargs
        sent_text = followup.send.await_args.args[0] if followup.send.await_args.args else ""
        assert "file" not in sent_kwargs  # لم يُرفق ملف عند تجاوز الحد
        assert "لم تُرسل ولا حُفظ أي ملف" in sent_text
        assert not known_tmp.exists()  # نظافة القرص حتى في مسار الفشل
    asyncio.run(run())


def test_panel_card_renders_full_embed_and_button_copy_as_animation():
    import io
    from PIL import Image

    embed = discord.Embed(title="🎮 لوحة الألعاب", description="اختر اللعبة ثم أنشئ فريقك.")
    embed.add_field(name="كيفية الاستخدام", value="اضغط زر إنشاء فريق وادعُ أصدقاءك.")
    view = SimpleNamespace(children=[SimpleNamespace(label="إنشاء فريق")])
    data, digest = bot.panel_image.render_panel_gif(embed, view)
    assert len(digest) == 64
    with Image.open(io.BytesIO(data)) as image:
        assert image.width == 960
        assert image.height > 420
        assert image.n_frames == 3


def test_every_static_panel_requests_a_full_copy_branded_card():
    specs = [
        *bot._get_static_panel_specs(),
        *bot._get_guide_panel_specs(),
        (C.CH_TRAP, "trap_warn", C.trap_warning_embed, None, "warning"),
    ]
    assert specs
    assert bot.panel_image._LOGO.is_file()
    assert bot.panel_image._NORMAL_FONT.is_file()
    for _channel, key, _factory, _view, image_key in specs:
        if key == "rules":
            assert image_key is None
            continue
        assert image_key, f"missing branded-card configuration for {key}"


def test_panel_renderer_includes_description_fields_and_button_labels():
    embed = discord.Embed(title="لوحة المجتمع", description="المقدمة هنا.")
    embed.add_field(name="القسم الأول", value="كل النص يظهر داخل الصورة.")
    data, _digest = bot.panel_image.render_panel_gif(
        embed, SimpleNamespace(children=[SimpleNamespace(label="ابدأ الآن")]))
    title, _eyebrow, blocks, buttons, _footer, _accent = bot.panel_image._extract(
        embed, SimpleNamespace(children=[SimpleNamespace(label="ابدأ الآن")]))
    assert title == "لوحة المجتمع"
    assert blocks == [("", "المقدمة هنا."), ("القسم الأول", "كل النص يظهر داخل الصورة.")]
    assert buttons == ["ابدأ الآن"]
    assert data.startswith((b"GIF87a", b"GIF89a"))
