"""Smart rooms, temporary voice and game-room controls.

Shared services are resolved lazily from the host; import does not open a DB
or contact Discord. Reservation and cleanup feature flags remain with the host.
"""
import asyncio
import logging
import math
import re
import sqlite3
import unicodedata
from types import SimpleNamespace

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

import config as C
import runtime_cache
import content_game_preferences
import game_room_identity
import game_room_reservations
from db import room_cleanup, room_instances, temp_voice_deletion

log = logging.getLogger(__name__)

# إصلاح L9: المراجع الحية للمهام الخلفية — بدونها قد يُلغي جامع المهام coroutine قبل اكتماله
_BACKGROUND_TASKS: set[asyncio.Task] = set()

# إصلاح H8: عمر اعتبار نية إنشاء/حذف غرفة عالقة (10 دقائق) قبل السماح بتحريرها يدويًا
ROOM_STUCK_INTENT_AGE_SECONDS = 600

# إصلاح L11: الحد الأقصى للروومات المعروضة في قائمة الاستئذان (حد ديسكورد للقوائم)
ROOM_KNOCK_LIST_LIMIT = 25

# إصلاح M31: هل جدول temp_voices يملك صفوفًا؟ نبدأ متشائمًا (نستعلم) ونكشف الواقع
# كل 60 ثانية — لا يوجد مسار إنتاجي يملأ الجدول، فالقيمة ستستقر على False ويُتخطى
# الاستعلام لكل حدث صوتي.
_TEMP_VOICE_ROWS_CHECKED_AT = 0.0
_TEMP_VOICE_HAS_ROWS = True


def _spawn_background(coroutine):
    """تشغيل مهمة خلفية مع الاحتفاظ بمرجع حي لها حتى انتهائها (إصلاح L9)."""
    task = asyncio.create_task(coroutine)
    _BACKGROUND_TASKS.add(task)

    def _retrieve(t):
        # M-fix: استرجاع استثناء المهام الخلفية بدل ما يضيع صامت في الـ GC
        if not t.cancelled() and t.exception() is not None:
            log.exception("مهمة خلفية للروومات فشلت",
                          exc_info=t.exception())
        _BACKGROUND_TASKS.discard(t)

    task.add_done_callback(_retrieve)
    return task


# قنوات لها إعادة تسمية مؤجلة مجدولة بالفعل — تمنع تكديس مهام متكررة لنفس الروم.
_RENAME_RETRY_PENDING: set = set()


class _Runtime:
    def __init__(self, bindings):
        self._bindings = bindings

    def __getattr__(self, name):
        try:
            return self._bindings[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _make_components(runtime, _SafeView, _SafeModal):
    """Bind existing Safe UI bases and bot services."""
    cleanup_observations = {}
    smart_deletions = set()
    # إصلاح H10: تسجيل مرة واحدة لكل تصنيف تُتخطى كتابته لأن سجله حُذف أو قيد الحذف
    smart_save_skip_logged = set()

    def _remember_game_room_join(channel_id: int, member_id: int, joined_at: float,
                                *, preserve_existing: bool = False):
        current = runtime._GR_JOIN_ORDER.get(channel_id, {})
        if preserve_existing and member_id in current:
            return current[member_id]
        runtime_cache.bounded_nested_store(
            runtime._GR_JOIN_ORDER, channel_id, member_id, joined_at,
            max_outer=512, max_entries=4096)
        runtime_cache.trim_oldest(runtime._GR_JOIN_ORDER[channel_id], 64)
        return joined_at


    async def handle_temp_voice_join(member: discord.Member, channel: discord.VoiceChannel):
        """Legacy compatibility hook: joining voice no longer creates a room."""
        return None


    class TempVoiceNameModal(_SafeModal, title="✏️ تغيير اسم الروم"):
        new_name = discord.ui.Label(text="الاسم الجديد", component=discord.ui.TextInput(max_length=32))

        def __init__(self, channel_id: int):
            super().__init__()
            self.channel_id = channel_id

        async def on_submit(self, interaction: discord.Interaction):
            try:
                ch = interaction.guild.get_channel(self.channel_id) if interaction.guild else None
                if ch is None:
                    return await interaction.response.send_message("❌ الروم مش موجود.",
                                                                   ephemeral=True)
                val = str(self.new_name.component.value).strip()
                if not val:
                    return await interaction.response.send_message("❌ الاسم فاضي.", ephemeral=True)
                if runtime.staff_level(interaction.user) < 3 and (
                        runtime.profanity_hit(val) is not None or runtime._has_blocked_link(val)):
                    return await interaction.response.send_message(
                        "❌ الاسم ده غير مسموح به.", ephemeral=True)
                safe_name = C.bidi_name(val, 32)
                await ch.edit(name=safe_name, reason="rename by owner")
                await interaction.response.send_message(f"✅ اتسمّي `{val}`",
                                                        ephemeral=True)
            except Exception:
                # إصلاح L8: فشل النموذج لا يترك الرسالة معلقة بدون رد
                log.exception("Temp voice rename modal failed")
                try:
                    await interaction.followup.send(
                        "❌ حصل خطأ غير متوقع أثناء تغيير الاسم؛ جرّب تاني.",
                        ephemeral=True)
                except Exception:
                    log.exception("Room operation failed")


    def _tv_build_overwrites(guild: discord.Guild, ch: discord.VoiceChannel,
                             owner_id: int, *, locked: bool) -> dict:
        """بناء صلاحيات الفويس المؤقت: لو الروم مقفولة أو مكتملة العدد (full)،
        اللي برّه الروم ما يقدروش يكتبوا في شات الفويس بتاعها — الكتابة للي جوه الروم والمالك بس."""
        humans = [m for m in getattr(ch, "members", []) if not m.bot]
        limit_n = getattr(ch, "user_limit", 0) or 0
        is_full = (limit_n > 0 and len(humans) >= limit_n)
        chat_restricted = locked or is_full

        ows = {
            guild.default_role: runtime.ov(view_channel=False, connect=False,
                                   send_messages=False, **runtime._ZERO_NOISE_MEMBER_LOCK),
            guild.me: runtime.ov(view_channel=True, connect=True, speak=True,
                         send_messages=True, manage_channels=True,
                         manage_messages=True, move_members=True),
        }
        vr = runtime.get_role(guild, C.VERIFIED_ROLE)
        if vr:
            ows[vr] = runtime.ov(view_channel=True, read_message_history=True,
                         connect=not locked, speak=True, stream=True,
                         send_messages=not chat_restricted,
                         **runtime._ZERO_NOISE_MEMBER_LOCK)
        # المالك + الأعضاء الموجودين فعليًا جوه الروم يقدروا يكتبوا في شات الفويس حتى لو مقفولة أو ممتلئة
        allowed_members = list(humans) if chat_restricted else []
        owner = guild.get_member(owner_id) if owner_id else None
        if owner and not owner.bot and all(m.id != owner.id for m in allowed_members):
            allowed_members.append(owner)
        for m in allowed_members:
            ows[m] = runtime.ov(view_channel=True, connect=True, speak=True, stream=True,
                        send_messages=True, read_message_history=True,
                        **runtime._ZERO_NOISE_MEMBER_LOCK)
        ows.update(runtime.staff_ows(guild))
        return ows


    async def _tv_sync_overwrites(ch: discord.VoiceChannel, *, locked: bool | None = None,
                                  reason: str = "temp voice sync"):
        """مزامنة صلاحيات شات الفويس المؤقت عند القفل/الفتح/تغيير العدد/الدخول/الخروج."""
        # إصلاح M31: النظام القديم للفويس المؤقت لم يعد يُملأ من أي مسار إنتاجي،
        # وكان الاستعلام يتنفذ مرتين لكل حدث صوتي بلا فائدة. نتحقق من وجود صفوف
        # في temp_voices كل 60 ثانية فقط؛ بلا صفوف → نتخطى الاستعلام تمامًا.
        global _TEMP_VOICE_ROWS_CHECKED_AT, _TEMP_VOICE_HAS_ROWS
        _now = runtime.time.time()
        if _now - _TEMP_VOICE_ROWS_CHECKED_AT > 60.0:
            _TEMP_VOICE_ROWS_CHECKED_AT = _now
            try:
                _TEMP_VOICE_HAS_ROWS = runtime._db.execute(
                    "SELECT 1 FROM temp_voices LIMIT 1").fetchone() is not None
            except sqlite3.Error:
                _TEMP_VOICE_HAS_ROWS = True  # فشل مغلق: نكمل بالسلوك القديم
        if not _TEMP_VOICE_HAS_ROWS:
            return
        row = runtime._db.execute("SELECT owner_id FROM temp_voices WHERE channel_id=?",
                          (ch.id,)).fetchone()
        if not row:
            return
        owner_id = row[0]
        vr = runtime.get_role(ch.guild, C.VERIFIED_ROLE)
        target_role = vr or ch.guild.default_role
        if locked is None:
            locked = (ch.overwrites_for(target_role).connect is False)
        new_ows = runtime._tv_build_overwrites(ch.guild, ch, owner_id, locked=locked)
        try:
            await ch.edit(overwrites=new_ows, reason=reason)
        except Exception:
            log.exception("Room operation failed")


    class TempVoiceControlView(_SafeView):
        """لوحة تحكم الفويس المؤقت — stateless: الروم = interaction.channel
        والمالك يتقرا من جدول temp_voices (تشتغل بعد أي restart)."""
        def __init__(self, channel_id: int = 0, owner_id: int = 0):
            super().__init__(timeout=None)
            self.channel_id = channel_id
            self.owner_id = owner_id

        def _owner_of(self, ch_id: int) -> int:
            row = runtime._db.execute("SELECT owner_id FROM temp_voices WHERE channel_id=?",
                              (ch_id,)).fetchone()
            return row[0] if row else 0

        async def _resolve_channel(self, interaction) -> discord.VoiceChannel | None:
            """بيجيب روم الفويس الصحيح — أو يرد برسالة خطأ ويرجّع None.
            async + awaited send عشان يشتغل صح ومفيش رسايل واقفة."""
            ch = interaction.channel
            if self.channel_id:
                ch = interaction.guild.get_channel(self.channel_id) or ch
            if not isinstance(ch, discord.VoiceChannel):
                try:
                    await interaction.response.send_message("❌ الروم مش موجود.",
                                                            ephemeral=True)
                except Exception:
                    log.exception("Room operation failed")
                return None
            return ch

        def _owner_of_ch(self, ch_id: int) -> int:
            return self._owner_of(ch_id)

        def _is_manager(self, interaction, owner_id: int) -> bool:
            """القفل/الاسم/العدد/النقل: لصاحب الروم أو الإدارة بس —
            الباقيين جوه الروم ما يقدروش يلمسوا إعدادات روم حد تاني."""
            return (interaction.user.id == owner_id or
                    runtime.staff_level(interaction.user) >= 3)

        @discord.ui.button(label="🔒/فتح قفل | Lock", style=discord.ButtonStyle.secondary,
                           custom_id="tv_lock")
        async def lock(self, interaction: discord.Interaction, button: discord.ui.Button):
            ch = await self._resolve_channel(interaction)
            if ch is None:
                return
            owner_id = self.owner_id or self._owner_of(ch.id)
            if not self._is_manager(interaction, owner_id):
                return await interaction.response.send_message(
                    "❌ القفل لصاحب الروم أو الإدارة فقط.", ephemeral=True)
            vr = runtime.get_role(interaction.guild, C.VERIFIED_ROLE)
            target_role = vr or interaction.guild.default_role
            ow = ch.overwrites_for(target_role)
            # لو connect مش False يبقى الروم مفتوح وهنقفله دلوقتي
            will_lock = (ow.connect is not False)
            new_ows = runtime._tv_build_overwrites(interaction.guild, ch, owner_id, locked=will_lock)
            await ch.edit(overwrites=new_ows, reason="temp voice lock")
            await interaction.response.send_message(
                "🔒 اتقفل الروم وشاته — محدش جديد يقدر يدخل أو يكتب من برّه." if will_lock
                else "🔓 اتفتح الروم للجميع.", ephemeral=True)

        @discord.ui.button(label="✏️ تغيير الاسم | Rename", style=discord.ButtonStyle.primary,
                           custom_id="tv_rename")
        async def rename(self, interaction: discord.Interaction, button: discord.ui.Button):
            ch = await self._resolve_channel(interaction)
            if ch is None:
                return
            owner_id = self.owner_id or self._owner_of(ch.id)
            if not self._is_manager(interaction, owner_id):
                return await interaction.response.send_message(
                    "❌ الاسم لصاحب الروم أو الإدارة فقط.", ephemeral=True)
            await interaction.response.send_modal(runtime.TempVoiceNameModal(ch.id))

        @discord.ui.button(label="👥 تحديد العدد | Limit", style=discord.ButtonStyle.secondary,
                           custom_id="tv_limit")
        async def limit(self, interaction: discord.Interaction, button: discord.ui.Button):
            ch = await self._resolve_channel(interaction)
            if ch is None:
                return
            owner_id = self.owner_id or self._owner_of(ch.id)
            if not self._is_manager(interaction, owner_id):
                return await interaction.response.send_message(
                    "❌ تحديد العدد لصاحب الروم أو الإدارة فقط.", ephemeral=True)
            await interaction.response.send_message(
                "اختار أقصى عدد:", ephemeral=True,
                view=runtime.TempVoiceLimitView(ch.id))

        @discord.ui.button(label="👑 استلام الملكية | Claim", style=discord.ButtonStyle.success,
                           custom_id="tv_claim")
        async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
            """متاح لأي حد جوه الروم — بس لو صاحب الروم الأصلي خرج."""
            ch = await self._resolve_channel(interaction)
            if ch is None:
                return
            member = interaction.user
            if not isinstance(member, discord.Member) or not member.voice or \
                    member.voice.channel != ch:
                return await interaction.response.send_message(
                    "❌ لازم تكون داخل الروم الأول.", ephemeral=True)
            # الملكية بتنتقل لو الأصل مش موجود
            row = runtime._db.execute(
                "SELECT owner_id FROM temp_voices WHERE guild_id=? AND channel_id=?",
                (interaction.guild.id, ch.id),
            ).fetchone()
            if row is None:
                return await interaction.response.send_message(
                    "❌ سجل ملكية الروم غير متاح؛ لم ننقل الملكية.", ephemeral=True)
            old_owner_id = row[0]
            current_members = getattr(ch, "members", None)
            if not isinstance(current_members, list):
                return await interaction.response.send_message(
                    "⚠️ مش قادرين نتحقق من وجود صاحب الروم؛ لم ننقل الملكية.", ephemeral=True)
            if any(getattr(current, "id", None) == old_owner_id
                   for current in current_members):
                return await interaction.response.send_message(
                    "❌ صاحب الروم لسه موجود جواه.", ephemeral=True)
            old_owner = interaction.guild.get_member(old_owner_id)
            if old_owner and old_owner.voice and old_owner.voice.channel == ch:
                return await interaction.response.send_message(
                    "❌ صاحب الروم لسه موجود جواه.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            try:
                await asyncio.to_thread(
                    room_instances.transfer_legacy_owner, C.DB_FILE,
                    interaction.guild.id, "temp_voices", ch.id,
                    old_owner_id, member.id)
            except (room_instances.RoomInstanceConflict, sqlite3.Error,
                    OSError, ValueError, TypeError):
                return await interaction.followup.send(
                    "⚠️ لم يتم استلام الملكية؛ لديك غرفة أخرى أو يوجد سجل غير محسوم.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            await runtime._tv_sync_overwrites(ch, reason="claim ownership")
            await interaction.followup.send(
                f"👑 {member.mention} استلم ملكية الروم!", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="↔️ نقل عضو | Move", style=discord.ButtonStyle.secondary,
                           custom_id="tv_move")
        async def move_member(self, interaction: discord.Interaction,
                              button: discord.ui.Button):
            ch = await self._resolve_channel(interaction)
            if ch is None:
                return
            owner_id = self.owner_id or self._owner_of(ch.id)
            if not self._is_manager(interaction, owner_id):
                return await interaction.response.send_message(
                    "❌ النقل لصاحب الروم أو الإدارة فقط.", ephemeral=True)
            await interaction.response.send_message(
                "↔️ اختار **العضو** الأول، وبعدين **الروم الوجهة**، وضغط انقل:",
                ephemeral=True, view=runtime.TempVoiceMoveView(ch))


    class TempVoiceMoveView(_SafeView):
        """↔️ نقل عضو من روم لروم — stateless بيشتغل من الـ selects."""

        def __init__(self, ch: discord.VoiceChannel):
            super().__init__(timeout=90)
            self.ch = ch
            self.member_id = 0
            self.target_id = 0
            members = [m for m in ch.members if not m.bot][:25]
            m_opts = [discord.SelectOption(label=(m.display_name or m.name)[:100],
                                              value=str(m.id), emoji="👤")
                      for m in members] or [discord.SelectOption(label="مفيش حد في الروم",
                                                                   value="0", emoji="💤")]
            ms = discord.ui.Select(placeholder="👤 اختار العضو اللي هينتقل",
                                   options=m_opts, custom_id="tvm_member", row=0)
            ms.callback = self._pick_member
            self._member_sel = ms
            self.add_item(ms)
            v_opts = [discord.SelectOption(label=v.name[:100], value=str(v.id),
                                              emoji="🔊")
                      for v in ch.guild.voice_channels if v.id != ch.id][:25] or \
                     [discord.SelectOption(label="مفيش رومات تانية", value="0",
                                           emoji="🚫")]
            vs = discord.ui.Select(placeholder="🎯 اختار الروم الوجهة",
                                   options=v_opts, custom_id="tvm_target", row=1)
            vs.callback = self._pick_target
            self._target_sel = vs
            self.add_item(vs)

        def _actor_owns_room(self, interaction: discord.Interaction) -> bool:
            """إصلاح L8: إعادة فحص الملكية وقت التنفيذ — المالك من سجل temp_voices."""
            row = runtime._db.execute(
                "SELECT owner_id FROM temp_voices WHERE channel_id=?",
                (getattr(self.ch, "id", 0) or 0,)).fetchone()
            owner_id = row[0] if row else 0
            return (interaction.user.id == owner_id
                    or runtime.staff_level(interaction.user) >= 3)

        def _refuse_not_owner(self, interaction: discord.Interaction):
            return interaction.response.send_message(
                "❌ النقل لصاحب الروم أو الإدارة فقط.", ephemeral=True)

        async def _pick_member(self, interaction: discord.Interaction):
            if not self._actor_owns_room(interaction):
                return await self._refuse_not_owner(interaction)
            val = int((self._member_sel.values[0] if self._member_sel.values else "0") or 0)
            if not val:
                return await interaction.response.send_message("مفيش أعضاء في الروم دلوقتي.",
                                                               ephemeral=True)
            self.member_id = val
            m = interaction.guild.get_member(val)
            await interaction.response.send_message(
                f"👤 اختارت: **{m.display_name if m else val}** — دلوقت اختار الوجهة.",
                ephemeral=True)

        async def _pick_target(self, interaction: discord.Interaction):
            if not self._actor_owns_room(interaction):
                return await self._refuse_not_owner(interaction)
            val = int((self._target_sel.values[0] if self._target_sel.values else "0") or 0)
            if not val:
                return await interaction.response.send_message("اختار روم صوتي صحيح.",
                                                               ephemeral=True)
            self.target_id = val
            ch = interaction.guild.get_channel(val)
            await interaction.response.send_message(
                f"🎯 الوجهة: **{ch.name if ch else val}** — اضغط زر النقل.",
                ephemeral=True)

        @discord.ui.button(label="↔️ انقله دلوقتي", style=discord.ButtonStyle.primary,
                           custom_id="tvm_go", row=2)
        async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
            if not self._actor_owns_room(interaction):
                return await self._refuse_not_owner(interaction)
            if not self.member_id or not self.target_id:
                return await interaction.response.send_message(
                    "اختار العضو الأول والوجهة الأول.", ephemeral=True)
            member = interaction.guild.get_member(self.member_id)
            target = interaction.guild.get_channel(self.target_id)
            if member is None or not isinstance(target, discord.VoiceChannel):
                return await interaction.response.send_message(
                    "❌ العضو أو الروم مش موجودين.", ephemeral=True)
            if member.voice is None or member.voice.channel != self.ch:
                return await interaction.response.send_message(
                    "❌ العضو مش في الروم الأصلي دلوقتي.", ephemeral=True)
            try:
                await member.move_to(target, reason=f"نقل بواسطة {interaction.user}")
            except Exception as e:  # noqa: BLE001 - preserve legacy Discord failure handling
                # إصلاح L21: نص استثناء Discord الخام لا يُعرض للمستخدم؛ التفاصيل في السجل فقط.
                log.warning("Voice move failed (guild=%s, member=%s, target=%s): %s",
                            getattr(self.ch.guild, "id", "?"), getattr(member, "id", "?"),
                            getattr(target, "id", "?"), e)
                return await interaction.response.send_message(
                    "❌ تعذّر النقل — غالبًا صلاحيات البوت أقل من الروم المستهدف | Move failed.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            await interaction.response.send_message(
                f"✅ {member.mention} اتنقل لـ {target.mention} بنجاح!", ephemeral=True)
            self.stop()


    class TempVoiceLimitView(_SafeView):
        def __init__(self, channel_id: int):
            super().__init__(timeout=60)
            self.channel_id = channel_id

        @discord.ui.button(label="2", style=discord.ButtonStyle.secondary)
        async def l2(self, i, b):
            await self._set(i, 2)

        @discord.ui.button(label="4", style=discord.ButtonStyle.secondary)
        async def l4(self, i, b):
            await self._set(i, 4)

        @discord.ui.button(label="5", style=discord.ButtonStyle.secondary)
        async def l5(self, i, b):
            await self._set(i, 5)

        @discord.ui.button(label="10", style=discord.ButtonStyle.secondary)
        async def l10(self, i, b):
            await self._set(i, 10)

        async def _set(self, interaction, n):
            ch = interaction.guild.get_channel(self.channel_id) if interaction.guild else None
            if ch is None:
                return await interaction.response.send_message("❌ مش موجود.", ephemeral=True)
            # إصلاح L8: إعادة فحص الملكية وقت التنفيذ — أزرار العدد لصاحب الروم أو الإدارة
            row = runtime._db.execute(
                "SELECT owner_id FROM temp_voices WHERE channel_id=?",
                (self.channel_id,)).fetchone()
            owner_id = row[0] if row else 0
            if interaction.user.id != owner_id and runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message(
                    "❌ تحديد العدد لصاحب الروم أو الإدارة فقط.", ephemeral=True)
            try:
                await ch.edit(user_limit=n, reason="temp voice limit")
            except Exception:
                log.exception("Room operation failed")
                return await interaction.response.send_message(
                    "❌ مقدرتش أغيّر العدد؛ جرّب تاني.", ephemeral=True)
            await runtime._tv_sync_overwrites(ch, reason="temp voice limit chat sync")
            await interaction.response.send_message(f"👥 العدد: {n}", ephemeral=True)
            self.stop()


    def _sr_row(category_id: int):
        row = runtime._db.execute(
            "SELECT guild_id, category_id, chat_id, voice_ids, owner_id, kind, "
            "game, limit_n, locked, peak, card_id, created_at "
            "FROM smart_rooms WHERE category_id=?", (category_id,)).fetchone()
        if row is None:
            return None
        try:
            voice_ids = runtime.json.loads(row[3])
        except Exception:  # noqa: BLE001 - preserve legacy Discord failure handling
            voice_ids = []
        if not isinstance(voice_ids, list):
            voice_ids = []
        return {"guild_id": row[0], "category_id": row[1], "chat_id": row[2],
                "voice_ids": voice_ids, "owner_id": row[4], "kind": row[5],
                "game": row[6], "limit_n": row[7], "locked": bool(row[8]),
                "peak": row[9], "card_id": row[10], "created_at": row[11]}


    def _sr_by_chat(chat_id: int):
        row = runtime._db.execute("SELECT category_id FROM smart_rooms WHERE chat_id=?",
                          (chat_id,)).fetchone()
        return runtime._sr_row(row[0]) if row else None


    def _sr_by_voice(voice_id: int, guild_id: int | None = None):
        if guild_id is not None:
            rows = runtime._db.execute(
                "SELECT category_id, voice_ids FROM smart_rooms WHERE guild_id=?",
                (guild_id,)).fetchall()
        else:
            rows = runtime._db.execute(
                "SELECT category_id, voice_ids FROM smart_rooms").fetchall()
        for cat_id, vjson in rows:
            try:
                if voice_id in runtime.json.loads(vjson):
                    return runtime._sr_row(cat_id)
            except Exception:
                log.exception("Room operation failed")
                continue
        return None


    def _sr_save(room: dict):
        """حفظ لقطة الروم الذكية مع حارس حالة — نفس روح حارس _gr_save (إصلاح H10).

        إذا كان سجل الروم حُذف فعليًا أو وُجد سجل نية غير 'recorded' لنفس التصنيف
        (قيد الحذف / حذف غير محسوم / مالك آخر) فإن الكتابة تُخطى: INSERT OR REPLACE
        هنا كان سيُحيي صفًا حذفه مسار الحذف الموثّق. يُسجّل التحذير مرة واحدة لكل
        تصنيف داخل بنية محدودة الحجم.
        """
        category_id = room.get("category_id")
        guild_id = room.get("guild_id")
        owner_id = room.get("owner_id")
        if (type(category_id) is not int or category_id <= 0
                or type(guild_id) is not int or guild_id <= 0
                or type(owner_id) is not int or owner_id <= 0):
            return
        has_instances = bool(runtime._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='room_instance_intents'").fetchone())
        if has_instances:
            intent = runtime._db.execute(
                "SELECT owner_id,state FROM room_instance_intents "
                "WHERE guild_id=? AND channel_id=?", (guild_id, category_id)).fetchone()
            if intent is not None and (intent[0] != owner_id or intent[1] != "recorded"):
                if runtime_cache.bounded_add(smart_save_skip_logged, category_id,
                                             max_entries=512):
                    log.warning(
                        "Skipped smart-room snapshot save for a deleting or "
                        "re-owned room (category_id=%s)", category_id)
                return
        if runtime._db.execute(
                "SELECT 1 FROM smart_rooms WHERE category_id=?", (category_id,)).fetchone() is None:
            if runtime_cache.bounded_add(smart_save_skip_logged, category_id,
                                         max_entries=512):
                log.warning(
                    "Skipped smart-room snapshot save for a deleted room "
                    "(category_id=%s)", category_id)
            return
        runtime._db.execute(
            "INSERT OR REPLACE INTO smart_rooms (guild_id, category_id, chat_id, "
            "voice_ids, owner_id, kind, game, limit_n, locked, peak, card_id, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (room["guild_id"], room["category_id"], room["chat_id"],
             runtime.json.dumps(room["voice_ids"]), room["owner_id"], room["kind"],
             room["game"], room["limit_n"], int(room["locked"]), room["peak"],
             room["card_id"], room["created_at"]))
        runtime._db.commit()


    def _sr_names(kind: str, game_tuple=None):
        """(اسم التصنيف، اسم الشات، أساس اسم الفويس، عنوان الروم)."""
        if kind == "game":
            e, gn = game_tuple or ("🎮", "Other")
            return (f"{e}│{gn} ⏳",
                    f"chat-{gn.lower().replace(' ', '-')}",
                    gn, f"{e} {gn}")
        icon, ar, en = C.SMART_HANGOUT if kind == "hangout" else C.SMART_CINEMA
        slug = "hangout" if kind == "hangout" else "cinema"
        return (f"{icon}│{ar}｜{en} ⏳", f"{slug}-chat", ar,
                f"{icon} {ar} | {en}")


    def _sr_title(room: dict) -> str:
        return room["game"] or runtime._sr_names(room["kind"])[3]


    def _sr_voices(room: dict) -> list:
        guild = runtime.bot.get_guild(room["guild_id"])
        if guild is None:
            return []
        out = []
        for vid in room["voice_ids"]:
            ch = guild.get_channel(vid)
            if isinstance(ch, discord.VoiceChannel):
                out.append(ch)
        return out


    def _sr_in_voice(room: dict) -> list:
        """الأعضاء البشر داخل فويسات الروم دلوقتي."""
        seen, out = set(), []
        for vc in runtime._sr_voices(room):
            for m in vc.members:
                if not m.bot and m.id not in seen:
                    seen.add(m.id)
                    out.append(m)
        return out


    def _sr_owner_overwrite() -> discord.PermissionOverwrite:
        # بدون manage_channels / move_members / mute_members الخام (منع إنشاء رومات أو كتم الإدارة)
        return runtime.ov(view_channel=True, send_messages=True, read_message_history=True,
                  connect=True, speak=True, stream=True, manage_messages=True)


    def _sr_color(room: dict) -> int:
        return {"game": 0x3498DB, "hangout": 0x2ECC71}.get(room["kind"], 0xE67E22)


    def _sr_card_embed(room: dict) -> discord.Embed:
        """الكارت الحي — بيتحدث لوحده مع كل دخول وخروج."""
        voices = runtime._sr_voices(room)
        inside = runtime._sr_in_voice(room)
        cap = room["limit_n"] * max(1, len(voices))
        live = f"{len(inside)}/{cap}" if cap else str(len(inside))
        names = "، ".join(m.display_name for m in inside[:12]) or \
            "لا أحد لسه | Nobody yet"
        e = discord.Embed(title=f"⏳ روم «{runtime._sr_title(room)}» | Smart Room",
                          color=runtime._sr_color(room), timestamp=discord.utils.utcnow())
        e.description = (
            "روم مؤقتة — الحذف التلقائي متوقف للمراجعة.\n"
            "*Temporary room — automatic cleanup is disabled for review.*")
        e.add_field(name="👑 المالك | Owner", value=f"<@{room['owner_id']}>")
        e.add_field(name="👥 الحد لكل فويس | Limit",
                    value="بلا حدود | Unlimited" if not room["limit_n"]
                    else f"{room['limit_n']} أعضاء")
        e.add_field(name="🟢 الفويس الآن | Live", value=live)
        e.add_field(name="🔊 اللي جوه | In voice", value=names, inline=False)
        e.add_field(name="🔥 الذروة | Peak", value=str(room["peak"]))
        e.set_footer(text="🎛️ التحكم للمالك — 👑 استلم الملكية لو المالك مشي | "
                          "Owner controls — claim it if the owner left")
        return e


    def _sr_panel_embed(room: dict) -> discord.Embed:
        inside = runtime._sr_in_voice(room)
        state = "🔒 مقفولة" if room["locked"] else "🔓 مفتوحة للجميع"
        return discord.Embed(
            title=f"🎛️ تحكم روم «{runtime._sr_title(room)}» | Room controls",
            description=(
                f"👑 المالك: <@{room['owner_id']}>\n"
                f"🟢 في الفويس دلوقتي: {len(inside)} — 🔥 الذروة: {room['peak']}\n"
                f"👥 الحد لكل فويس: {room['limit_n'] or 'بلا حدود'}\n"
                f"الحالة: {state}\n\n"
                "⏳ الحذف التلقائي متوقف للمراجعة؛ استخدم التحكم اليدوي بحذر."),
            color=runtime._sr_color(room))


    def sr_panel_embed() -> discord.Embed:
        """لوحة مصنع الروومات في روم الإنشاء."""
        return discord.Embed(
            title="🎮 مصنع الروومات الذكية | Smart Room Factory",
            description=(
                "**اضغط الزر واختار نوع الروم:**\n"
                "• 🎮 **روم لعب** — بتتعمل باسم اللعبة وأيقونتها: شات + فويسين "
                "بحد السكواد الصح + إعلان تلقائي في روم البحث عن فريق يجمع اللاعبين\n"
                "• 💬 **دردشة وتجمّع (Hangout)** — روم دردشة وصوت لأي تجمع\n"
                "• 🎬 **سينما** — تتفرجوا على بث أو فيلم مع بعض\n"
                "• 👑 أنت المالك: قفل • اسم • حد • طرد • تسليم • حذف\n"
                "• ⏳ الحذف التلقائي متوقف للمراجعة\n"
                "───────────────\n"
                "**EN:** press the button → 🎮 Game / 💬 Hangout / 🎬 Cinema.\n"
                "Game rooms get a squad-sized setup + auto Find Team shoutout.\n"
                "Automatic room cleanup is disabled for review."),
            color=0x9B59B6, timestamp=discord.utils.utcnow())


    def hangout_hub_panel_embed() -> discord.Embed:
        """الواجهة الثابتة لروم «🏠・hangout-rooms» — واجهة أزرار كاملة بنتائج ephemeral."""
        e = discord.Embed(
            title="🏠 واجهة الروومات الترفيهية | Hangout Interface",
            description=C.bilingual_text(
                "### اضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا\n"
                "1️⃣ **لوحة غرفتي** — افتح لوحة تحكم رومك فورًا: قفل 🔒 • اسم ✏️ • حد 👥 • طرد ⛔ • تسليم 👑 • حذف 🗑️.\n"
                "2️⃣ **إنشاء غرفة فريق** — مدخل الإنشاء الموحّد: لعبة + حجم + اسم.\n"
                "3️⃣ **غرفي النشطة** — قائمة روماتك الحية بالحالة والذروة.\n"
                "4️⃣ **إزاي بتشتغل؟** — دليل سريع للنظام كله.\n\n"
                "**💬 تجمّع (Hangout):** روم دردشة + فويس لأي قعدة مع الأصحاب.\n"
                "**🎬 سينما (Cinema):** مشاهدة جماعية لبث أو فيلم — والكارت الحي بيتحدث بالأعضاء والذروة.\n"
                "**🛠️ الإدارة (L3+):** تنشئ أو تعدل أو تحذف أي روم من `🛠️・manage-rooms`.\n"
                "**⏳ الروم الفاضية:** بتتنبه لمراجعة الحذف يدويًا — التنظيف التلقائي متوقف افتراضيًا للمراجعة الآمنة.",
                "### Press the buttons below — every result is private to you and auto-vanishes\n"
                "1. My room panel (lock/rename/limit/kick/transfer/delete)  2. Create team room\n"
                "3. My active rooms  4. How it works • Hangout chat rooms and Cinema watch-together, with live self-updating cards\n"
                "-# ⚠️ Auto cleanup is **disabled** by default • Empty rooms are flagged for manual review",
            ),
            color=0x9B59B6, timestamp=discord.utils.utcnow())
        e.set_footer(text="اضغط الأزرار تحت لاستخدام الواجهة • Press the buttons below to use the interface")
        return C.bidi_fix_embed(e)


    async def create_smart_room(guild: discord.Guild, owner: discord.Member,
                                kind: str, game_tuple=None):
        """Legacy route disabled; all new rooms use the team-room wizard."""
        return None, (
            f"إنشاء الغرف موحّد الآن في {C.CH_GAME_PLAY}; "
            "أنشئ فريقًا من هناك بدل مسارات الغرف القديمة."
        )


    async def _create_smart_room_inner(guild: discord.Guild, owner: discord.Member,
                                       kind: str, game_tuple=None):
        """Compatibility alias that cannot bypass the single room-creation entry."""
        return await create_smart_room(guild, owner, kind, game_tuple)


    async def _sr_announce_lfg(guild: discord.Guild, room: dict,
                               game_tuple, owner: discord.Member):
        e, gn = game_tuple
        lfg = None
        gcat = discord.utils.get(guild.categories, name=f"{e} {gn}")
        if gcat is not None:
            lfg = discord.utils.get(gcat.text_channels, name=C.GCH_LFG)
        if lfg is None:
            # الوضع الموحد الافتراضي (CAT_GAMING → GAM_LFG)
            lfg = discord.utils.get(guild.text_channels, name=C.GAM_LFG)
        if lfg is None:
            return
        role = runtime.get_role(guild, C.game_role_name(e, gn))
        chat = guild.get_channel(room["chat_id"])
        try:
            await lfg.send(
                content=(f"{role.mention} " if role else "") +
                        f"🎮 سكواد **{gn}** جديد بيتكوّن دلوقتي!",
                embed=discord.Embed(
                    title=f"🎮 روم {gn} فتحت أبوابها | {gn} room is open",
                    description=(
                        f"👑 المالك: {owner.mention}\n"
                        f"👥 الحد لكل فويس: {room['limit_n'] or 'بلا حدود'}\n"
                        f"🕒 فتحت: {C.discord_ts_full(room['created_at'])}\n" +
                        (f"⬅️ ادخل من {chat.mention}" if chat else "")),
                    color=0x3498DB, timestamp=discord.utils.utcnow()))
        except Exception:
            log.exception("Room operation failed")


    async def delete_smart_room(room: dict, reason: str = "الفويس فضى"):
        """Delete a recorded smart room with a durable, resumable intent.

        Retries inspect only the category and channel IDs recorded in SQLite.
        Missing children are treated as deleted only after Discord returns 404;
        unknown cache/network state or any unrecorded child keeps the owner lock.
        """
        if not isinstance(room, dict):
            return False
        try:
            guild_id = room.get("guild_id")
            category_id = room.get("category_id")
            owner_id = room.get("owner_id")
            if (type(guild_id) is not int or guild_id <= 0
                    or type(category_id) is not int or category_id <= 0
                    or type(owner_id) is not int or owner_id <= 0):
                return False
            guild = runtime.bot.get_guild(guild_id)
            if guild is None or getattr(guild, "unavailable", False) is True:
                return False
            saved = runtime._sr_row(category_id)
            if (saved is None or saved.get("guild_id") != guild_id
                    or saved.get("category_id") != category_id
                    or saved.get("owner_id") != owner_id
                    or saved.get("chat_id") != room.get("chat_id")
                    or saved.get("voice_ids") != room.get("voice_ids")):
                return False
            voice_ids = saved.get("voice_ids")
            chat_id = saved.get("chat_id")
            if (not isinstance(voice_ids, list) or not voice_ids
                    or any(type(channel_id) is not int or channel_id <= 0 for channel_id in voice_ids)
                    or type(chat_id) is not int or chat_id <= 0):
                return False
            ids = [*voice_ids, chat_id]
            if category_id in ids or len(ids) != len(set(ids)):
                return False
        except (AttributeError, KeyError, sqlite3.Error, TypeError, ValueError):
            log.warning("Smart room deletion could not validate its durable record")
            return False

        delete_key = (guild_id, category_id)
        if not runtime_cache.bounded_add(smart_deletions, delete_key, max_entries=512):
            return False
        attempt = None

        async def resolve_channel(channel_id, *, force_fetch=False):
            cached = guild.get_channel(channel_id)
            fetch = getattr(guild, "fetch_channel", None)
            if cached is not None and (not force_fetch or not callable(fetch)):
                return cached, True
            if callable(fetch):
                try:
                    return await fetch(channel_id), True
                except discord.NotFound:
                    return None, True
                except (discord.HTTPException, OSError, AttributeError, TypeError):
                    return None, False
            return (cached, True) if cached is not None else (None, False)

        async def retain_review_fence():
            if attempt is None:
                return
            try:
                await asyncio.to_thread(
                    room_instances.mark_delete_unknown, C.DB_FILE,
                    guild_id, owner_id, category_id, attempt)
            except (room_instances.RoomInstanceConflict, sqlite3.Error, OSError,
                    ValueError, TypeError):
                log.warning("Smart room delete intent remains fenced for manual review")

        def valid_resource(channel, channel_id):
            expected_type = discord.TextChannel if channel_id == chat_id else discord.VoiceChannel
            return (isinstance(channel, expected_type)
                    and getattr(channel, "id", None) == channel_id
                    and getattr(channel, "category_id", None) == category_id
                    and getattr(getattr(channel, "guild", None), "id", None) == guild_id)

        def valid_category(category):
            return (isinstance(category, discord.CategoryChannel)
                    and getattr(category, "id", None) == category_id
                    and getattr(getattr(category, "guild", None), "id", None) == guild_id
                    and isinstance(getattr(category, "channels", None), list))

        async def all_recorded_channels_absent():
            for channel_id in ids:
                channel, known = await resolve_channel(channel_id, force_fetch=True)
                if not known or channel is not None:
                    return False
            return True

        try:
            attempt = await asyncio.to_thread(
                room_instances.prepare_smart_delete, C.DB_FILE,
                guild_id, category_id, owner_id)
            category, known = await resolve_channel(category_id)
            if not known:
                await retain_review_fence()
                return False
            if category is None:
                if not await all_recorded_channels_absent():
                    await retain_review_fence()
                    return False
                await asyncio.to_thread(
                    room_instances.record_smart_deleted, C.DB_FILE,
                    guild_id, category_id, owner_id, attempt)
            else:
                if not valid_category(category):
                    await retain_review_fence()
                    return False
                category_children = list(category.channels)
                child_ids = [getattr(channel, "id", None) for channel in category_children]
                if (len(child_ids) != len(set(child_ids))
                        or any(child_id not in ids for child_id in child_ids)
                        or any(not valid_resource(channel, channel.id)
                               for channel in category_children)):
                    await retain_review_fence()
                    return False

                # Verify every recorded resource and allow only recorded IDs to be
                # absent. This is the recovery path after a prior partial deletion.
                for channel_id in ids:
                    channel, channel_known = await resolve_channel(channel_id)
                    if not channel_known:
                        await retain_review_fence()
                        return False
                    if channel is None:
                        continue
                    if not valid_resource(channel, channel_id) or channel_id not in child_ids:
                        await retain_review_fence()
                        return False

                for channel_id in ids:
                    channel, channel_known = await resolve_channel(channel_id, force_fetch=True)
                    if not channel_known:
                        await retain_review_fence()
                        return False
                    if channel is None:
                        continue
                    if not valid_resource(channel, channel_id):
                        await retain_review_fence()
                        return False
                    try:
                        await channel.delete(reason=f"روم ذكية: {reason}")
                    except discord.NotFound:
                        # The recorded resource is already gone; the next check
                        # still verifies all IDs before the category is removed.
                        continue
                    except Exception:
                        await retain_review_fence()
                        log.warning("Smart room channel deletion is uncertain; retry requires revalidation")
                        return False

                latest_category, category_known = await resolve_channel(category_id, force_fetch=True)
                if not category_known:
                    await retain_review_fence()
                    return False
                if latest_category is not None:
                    if not valid_category(latest_category):
                        await retain_review_fence()
                        return False
                    latest_children = list(latest_category.channels)
                    latest_child_ids = [getattr(channel, "id", None) for channel in latest_children]
                    if (len(latest_child_ids) != len(set(latest_child_ids))
                            or any(child_id not in ids for child_id in latest_child_ids)
                            or any(not valid_resource(channel, channel.id)
                                   for channel in latest_children)
                            or not await all_recorded_channels_absent()):
                        await retain_review_fence()
                        return False
                    try:
                        await latest_category.delete(reason=f"روم ذكية: {reason}")
                    except discord.NotFound:
                        pass
                    except Exception:
                        await retain_review_fence()
                        log.warning("Smart room category deletion is uncertain; retry requires revalidation")
                        return False

                # Do not release the owner until Discord confirms the category and
                # every recorded child are absent; a stale cache is not evidence.
                category_after, category_known = await resolve_channel(category_id, force_fetch=True)
                if (not category_known or category_after is not None
                        or not await all_recorded_channels_absent()):
                    await retain_review_fence()
                    return False
                await asyncio.to_thread(
                    room_instances.record_smart_deleted, C.DB_FILE,
                    guild_id, category_id, owner_id, attempt)

            runtime.SR_OWNER_GONE.discard(category_id)
            try:
                duration = max(1, int(runtime.time.time() - saved["created_at"]))
                await runtime._send_server_log(
                    guild, "🗑️ روم ذكية اتقفلت | Smart room closed",
                    f"الروم: **{runtime._sr_title(saved)}**\n"
                    f"👑 المالك: <@{owner_id}>\n"
                    f"⏱️ عاشت: {duration // 60} دقيقة و{duration % 60} ثانية\n"
                    f"🔥 الذروة: {saved['peak']} عضو\n"
                    f"السبب: {reason}", 0x95A5A6)
            except Exception:
                log.exception("Smart room was deleted but its audit log could not be sent")
            return True
        except (room_instances.RoomInstanceConflict, sqlite3.Error, OSError,
                ValueError, TypeError, AttributeError):
            await retain_review_fence()
            log.warning("Smart room deletion remains fenced; record was retained")
            return False
        except Exception:
            await retain_review_fence()
            log.exception("Smart room deletion outcome is uncertain; record was retained")
            return False
        finally:
            smart_deletions.discard(delete_key)


    async def sr_update_card(room: dict, force: bool = False):
        """تحديث الكارت الحي — مع debounce عشان موجة الانضمامات ما تضغطش الرسايل.

        إصلاح L10: الطابع الزمني للـ debounce يُسجَّل بعد نجاح التعديل فقط؛
        عند الفشل يُسجّل الخطأ ولا يتحدث الطابع حتى تعيد الدورة التالية المحاولة.
        """
        key = (room["guild_id"], room["category_id"])
        now = runtime.time.time()
        if not force and now - runtime.SR_CARD_DEBOUNCE.get(key, 0) < 2:
            if not runtime.SR_PENDING.get(key):
                runtime_cache.bounded_store(runtime.SR_PENDING, key, now, max_entries=512)

                async def _later():
                    await asyncio.sleep(3)
                    if runtime.SR_PENDING.pop(key, None) is not None:
                        try:
                            fresh = runtime._sr_row(room["category_id"])
                        except Exception:  # noqa: BLE001 — فشل قراءة مؤجّل ما يوقفش لا شي
                            log.exception("تعذّرت قراءة الصف المؤجل لكارت الروم %s",
                                          room["category_id"])
                            return
                        if fresh:
                            await runtime.sr_update_card(fresh, force=True)

                _spawn_background(_later())
            return
        guild = runtime.bot.get_guild(room["guild_id"])
        if guild is None or not room["card_id"]:
            return
        chat = guild.get_channel(room["chat_id"])
        if not isinstance(chat, discord.TextChannel):
            return
        try:
            msg = await chat.fetch_message(room["card_id"])
        except Exception:  # noqa: BLE001 - preserve legacy Discord failure handling
            return
        try:
            await msg.edit(embed=runtime._sr_card_embed(room))
        except Exception:
            log.exception("Room operation failed")
            return  # لا نسجّل الطابع الزمني — المحاولة القادمة تعيد التحديث
        runtime_cache.bounded_store(runtime.SR_CARD_DEBOUNCE, key, now, max_entries=512)


    async def _sr_transfer(guild: discord.Guild, room: dict,
                           new_owner: discord.Member):
        """Transfer a legacy smart room only if the shared owner cap remains valid."""
        cat = guild.get_channel(room["category_id"])
        old_id = room["owner_id"]
        await asyncio.to_thread(
            room_instances.transfer_legacy_owner, C.DB_FILE, room["guild_id"],
            "smart_rooms", room["category_id"], old_id, new_owner.id)
        room["owner_id"] = new_owner.id
        if isinstance(cat, discord.CategoryChannel):
            try:
                ows = {k: v for k, v in cat.overwrites.items()
                       if not (isinstance(k, discord.Member) and k.id == old_id)}
                ows[new_owner] = runtime._sr_owner_overwrite()
                await cat.edit(overwrites=ows, reason="نقل ملكية الروم")
            except Exception:
                log.exception("Room operation failed")
        runtime._sr_save(room)
        runtime.SR_OWNER_GONE.discard(room["category_id"])
        await runtime.sr_update_card(room, force=True)
        chat = guild.get_channel(room["chat_id"])
        if chat:
            try:
                await chat.send(f"👑 {new_owner.mention} بقى **مالك الروم** | "
                                f"new room owner!")
            except Exception:
                log.exception("Room operation failed")


    def _sr_wizard_embed() -> discord.Embed:
        return discord.Embed(
            title="🧞 مصنع الروومات | Room Wizard",
            description=(
                "اختار **نوع الروم** من القائمة تحت:\n"
                "• 🎮 **روم لعب** — بتتعمل باسم اللعبة وأيقونتها: شات + فويسين "
                "بحد السكواد الصح + إعلان تلقائي يجمع اللاعبين\n"
                "• 💬 **دردشة وتجمّع (Hangout)** — روم دردشة وصوت لأي تجمع\n"
                "• 🎬 **سينما** — مشاهدة جماعية مع بعض\n"
                "⏳ الحذف التلقائي متوقف للمراجعة.\n"
                "───────────────\n"
                "**EN:** pick a type — game rooms get a full squad setup "
                "with squad-sized voice limits. Automatic cleanup is disabled."),
            color=0x9B59B6)


    def _sr_game_embed() -> discord.Embed:
        return discord.Embed(
            title="🎮 هتلعب إيه؟ | Pick your game",
            description=(
                "الروم بتتعمل باسم اللعبة وأيقونتها، وحد السكواد الصح "
                "للعبة بيتحدد تلقائيًا.\n"
                "لعبة مش موجودة؟ اختار **🎲 Other**.\n"
                "*The room takes the game's name & icon with the right "
                "squad size — pick 🎲 Other for anything else.*"),
            color=0x9B59B6)


    class SmartRoomCreateView(_SafeView):
        """اللوحة الثابتة في روم «اعمل رومك» — زر واحد يفتح المعالج."""
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="🎮 إنشاء روم | Create Room",
                           style=discord.ButtonStyle.success, custom_id="sr_new")
        async def open_wizard(self, interaction: discord.Interaction,
                              button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            target = discord.utils.get(interaction.guild.text_channels, name=C.CH_GAME_PLAY)
            destination = target.mention if target is not None else f"`{C.CH_GAME_PLAY}`"
            await interaction.response.send_message(
                f"إنشاء الغرف من مدخل واحد فقط: {destination}. "
                "اختر اللعبة وحجم الفريق واسم الغرفة هناك. هذا الزر القديم لم ينشئ غرفة.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class SmartWizardView(_SafeView):
        """معالج الإنشاء القديم: نوع → (لعبة) → إنشاء فوري + لوحة تحكم.

        إصلاح L7: المعالج لا يُثبَّت في أي لوحة — إنشاء الغرف موحّد في زر
        `ghub_create` فقط. الكلاس محفوظ لأن bot.py يربط اسمه من مكوّنات
        الروومات (ملف خارج نطاق التعديل)؛ لو استُخدم فسينتهي برسالة
        الرفض الموحّدة من create_smart_room بدل إنشاء غرفة.
        """
        def __init__(self):
            super().__init__(timeout=180)
            self._add_type_select()

        def _add_type_select(self):
            sel = discord.ui.Select(
                placeholder="١) نوع الروم؟ | Room type",
                options=[
                    discord.SelectOption(label="🎮 روم لعب | Game Room",
                                         value="game",
                                         description="شات + فويسين باسم لعبتك + إعلان تجميع فريق"),
                    discord.SelectOption(label="💬 دردشة وتجمّع | Hangout",
                                         value="hangout",
                                         description="روم دردشة وصوت عامة"),
                    discord.SelectOption(label="🎬 سينما | Cinema",
                                         value="cinema",
                                         description="مشاهدة جماعية مع بعض"),
                ], custom_id="srw_type")
            sel.callback = self._pick_type
            self.add_item(sel)

        def _add_game_select(self):
            opts = []
            for e, gn in C.GAMES:
                cap = C.SMART_GAME_SQUADS.get(gn, 0)
                opts.append(discord.SelectOption(
                    label=f"{e} {gn}", value=f"{e}|{gn}",
                    description=(f"حد السكواد: {cap}" if cap else "بلا حدود")))
            opts.append(discord.SelectOption(
                label="🎲 لعبة تانية | Other", value="other|Other",
                description="روم عامة لأي لعبة مش في القايمة"))
            sel = discord.ui.Select(placeholder="٢) هتلعب إيه؟ | Pick your game",
                                    options=opts, custom_id="srw_game")
            sel.callback = self._pick_game
            self.add_item(sel)

        def _clear_selects(self):
            for item in list(self.children):
                if isinstance(item, discord.ui.Select):
                    self.remove_item(item)

        async def _pick_type(self, interaction: discord.Interaction):
            kind = (interaction.data or {}).get("values", ["game"])[0]
            if kind == "game":
                self._clear_selects()
                self._add_game_select()
                await interaction.response.edit_message(embed=runtime._sr_game_embed(),
                                                        view=self)
            else:
                await self._finish(interaction, kind, None)

        async def _pick_game(self, interaction: discord.Interaction):
            raw = (interaction.data or {}).get("values", ["other|Other"])[0]
            e, gn = raw.split("|", 1)
            await self._finish(interaction, "game", (e, gn))

        async def _finish(self, interaction: discord.Interaction,
                          kind: str, game_tuple):
            await interaction.response.edit_message(
                embed=discord.Embed(title="⏳ بيجهز الروم… | Building your room…",
                                    color=0x9B59B6),
                view=None)
            room, err = await runtime.create_smart_room(interaction.guild,
                                                interaction.user, kind,
                                                game_tuple)
            if room is None:
                await interaction.followup.send(f"❌ {err}", ephemeral=True)
                self.stop()
                return
            guild = interaction.guild
            parts = []
            chat = guild.get_channel(room["chat_id"])
            if chat:
                parts.append(f"💬 {chat.mention}")
            for vid in room["voice_ids"]:
                vc = guild.get_channel(vid)
                if vc:
                    parts.append(f"🔊 {vc.name}")
            limit_txt = "بلا حدود" if not room["limit_n"] \
                else f"{room['limit_n']} لكل فويس"
            e = discord.Embed(
                title=f"✅ اتعملت روم «{runtime._sr_title(room)}» | Room created",
                description=(
                    "\n".join(parts) +
                    f"\n👥 الحد: {limit_txt}\n\n"
                    "🎛️ **لوحة التحكم تحت** — قفل • اسم • حد • طرد • تسليم • حذف\n"
                    "⏳ الحذف التلقائي متوقف للمراجعة."),
                color=runtime._sr_color(room))
            await interaction.followup.send(
                embed=e, view=runtime.SmartOwnerPanelView(room["category_id"]),
                ephemeral=True)
            self.stop()


    class SmartCardView(_SafeView):
        """كارت الروم الحي — stateless: الروم بتتقرا من قاعدة البيانات
        حسب روم الشات اللي الزر فيها، فبيشتغل بعد أي restart."""
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="🎛️ التحكم | Controls", custom_id="sr_ctl",
                           style=discord.ButtonStyle.primary)
        async def controls(self, interaction: discord.Interaction,
                           button: discord.ui.Button):
            room = runtime._sr_by_chat(interaction.channel_id)
            if room is None:
                return await interaction.response.send_message(
                    "❌ الروم دي اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and \
                    runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message(
                    "❌ لوحة التحكم لصاحب الروم بس | Owner only.", ephemeral=True)
            await interaction.response.send_message(
                embed=runtime._sr_panel_embed(room),
                view=runtime.SmartOwnerPanelView(room["category_id"]), ephemeral=True)

        @discord.ui.button(label="👑 استلام الملكية | Claim", custom_id="sr_claim",
                           style=discord.ButtonStyle.success)
        async def claim(self, interaction: discord.Interaction,
                        button: discord.ui.Button):
            room = runtime._sr_by_chat(interaction.channel_id)
            if room is None:
                return await interaction.response.send_message(
                    "❌ الروم دي اتقفلت.", ephemeral=True)
            member = interaction.user
            if not isinstance(member, discord.Member) or not member.voice or \
                    member.voice.channel.id not in room["voice_ids"]:
                return await interaction.response.send_message(
                    "❌ لازم تكون جوه فويس الروم الأول.", ephemeral=True)
            if member.id == room["owner_id"]:
                return await interaction.response.send_message(
                    "👑 أنت المالك أصلًا!", ephemeral=True)
            voices = runtime._sr_voices(room)
            voice_ids = room.get("voice_ids")
            if (not isinstance(voice_ids, list) or not voice_ids
                    or len(voices) != len(voice_ids)
                    or any(not isinstance(getattr(voice, "members", None), list)
                           for voice in voices)):
                return await interaction.response.send_message(
                    "⚠️ مش قادرين نتحقق من كل فويسات الروم؛ لم ننقل الملكية.", ephemeral=True)
            if any(getattr(current, "id", None) == room["owner_id"]
                   for voice in voices for current in voice.members):
                return await interaction.response.send_message(
                    "❌ المالك لسه موجود في الفويس.", ephemeral=True)
            old = interaction.guild.get_member(room["owner_id"])
            if old and old.voice and old.voice.channel.id in voice_ids:
                return await interaction.response.send_message(
                    "❌ المالك لسه موجود في الفويس.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            try:
                await runtime._sr_transfer(interaction.guild, room, member)
            except (room_instances.RoomInstanceConflict, sqlite3.Error,
                    OSError, ValueError, TypeError):
                return await interaction.followup.send(
                    "⚠️ لا يمكن استلام الملكية: لدى العضو غرفة أخرى أو توجد محاولة غير محسومة.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            await interaction.followup.send(
                f"👑 {member.mention} استلم ملكية الروم — مبروك!",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class SmartRoomDeleteConfirmView(_SafeView):
        """A second, request-bound confirmation before a smart room is deleted."""
        def __init__(self, category_id: int, requester_id: int, guild_id: int):
            super().__init__(timeout=60)
            self.category_id = category_id
            self.requester_id = requester_id
            self.guild_id = guild_id
            self.used = False

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or getattr(interaction.user, "id", None) != self.requester_id):
                await interaction.response.send_message(
                    "❌ هذا التأكيد مرتبط بطلب المالك الأصلي فقط.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="⚠️ تأكيد حذف الغرفة نهائيًا", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
            if self.used:
                return await interaction.response.send_message(
                    "⚠️ استُخدم التأكيد بالفعل؛ لم نكرر الحذف.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or getattr(interaction.user, "id", None) != self.requester_id):
                return await interaction.response.send_message(
                    "❌ هذا التأكيد مرتبط بطلب المالك الأصلي فقط.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            room = runtime._sr_row(self.category_id)
            if room is None or room.get("guild_id") != self.guild_id:
                self.used = True
                self.stop()
                return await interaction.response.send_message(
                    "❌ الغرفة لم تعد موجودة؛ لم نغيّر شيئًا.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            if (interaction.user.id != room.get("owner_id")
                    and runtime.staff_level(interaction.user) < 3):
                return await interaction.response.send_message(
                    "❌ تغيّرت الملكية أو انتهت الصلاحية؛ اطلب تأكيدًا جديدًا.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.used = True
            self.stop()
            await interaction.response.defer(ephemeral=True, thinking=True)
            deleted = await runtime.delete_smart_room(
                room, reason=f"حذف يدوي مؤكد بواسطة {interaction.user.display_name}")
            if not deleted:
                return await interaction.followup.send(
                    "⚠️ الإغلاق غير مكتمل أو غير مؤكد؛ بقي سجل المالك محجوزًا للمراجعة.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            await interaction.followup.send(
                "🗑️ تأكد حذف الغرفة والقنوات المسجّلة؛ رُفع قيد المالك بعد التأكيد.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="إلغاء | Cancel", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or getattr(interaction.user, "id", None) != self.requester_id):
                return await interaction.response.send_message(
                    "❌ هذا التأكيد مرتبط بطلب المالك الأصلي فقط.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            if self.used:
                return await interaction.response.send_message(
                    "⚠️ انتهى التأكيد؛ لم نكرر الإجراء.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.used = True
            self.stop()
            await interaction.response.send_message(
                "تم الإلغاء؛ لم نحذف شيئًا | Cancelled; no deletion.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())


    class SmartOwnerPanelView(_SafeView):
        """لوحة المالك — ephemeral بسياق الروم (cat_id)، بتشتغل من أي مكان."""
        def __init__(self, cat_id: int):
            super().__init__(timeout=600)
            self.cat_id = cat_id

        async def _room(self, interaction: discord.Interaction):
            room = runtime._sr_row(self.cat_id)
            if room is None:
                await interaction.response.send_message(
                    "❌ الروم اتقفلت.", ephemeral=True)
                return None
            if interaction.user.id != room["owner_id"] and \
                    runtime.staff_level(interaction.user) < 3:
                await interaction.response.send_message(
                    "❌ لصاحب الروم فقط.", ephemeral=True)
                return None
            return room

        @discord.ui.button(label="🔒 قفل/فتح | Lock", custom_id="sro_lock", row=0,
                           style=discord.ButtonStyle.secondary)
        async def lock(self, interaction: discord.Interaction,
                       button: discord.ui.Button):
            room = await self._room(interaction)
            if room is None:
                return
            await interaction.response.defer(ephemeral=True)
            guild = interaction.guild
            v_role = runtime.get_role(guild, C.VERIFIED_ROLE)
            new_locked = not room["locked"]
            for vc in runtime._sr_voices(room):
                try:
                    if new_locked and v_role:
                        await vc.set_permissions(v_role, connect=False,
                                                 reason="قفل روم ذكية")
                    elif v_role:
                        await vc.set_permissions(v_role, overwrite=None,
                                                 reason="فتح روم ذكية")
                except Exception:
                    log.exception("Room operation failed")
            room["locked"] = new_locked
            runtime._sr_save(room)
            await interaction.followup.send(
                "🔒 اتقفل الروم — محدش جديد يقدر يدخل." if new_locked
                else "🔓 اتفتحت الروم للجميع.", ephemeral=True)

        @discord.ui.button(label="👥 الحد | Limit", custom_id="sro_limit", row=0,
                           style=discord.ButtonStyle.secondary)
        async def limit(self, interaction: discord.Interaction,
                        button: discord.ui.Button):
            room = await self._room(interaction)
            if room is None:
                return
            await interaction.response.send_message(
                "👥 اختار الحد الجديد لكل فويس:", ephemeral=True,
                view=runtime.SmartLimitSelectView(room["category_id"]))

        @discord.ui.button(label="✏️ اسم | Rename", custom_id="sro_rename", row=0,
                           style=discord.ButtonStyle.primary)
        async def rename(self, interaction: discord.Interaction,
                         button: discord.ui.Button):
            room = await self._room(interaction)
            if room is None:
                return
            await interaction.response.send_modal(
                runtime.SmartRenameModal(room["category_id"]))

        @discord.ui.button(label="🚫 طرد | Kick", custom_id="sro_kick", row=0,
                           style=discord.ButtonStyle.secondary)
        async def kick(self, interaction: discord.Interaction,
                       button: discord.ui.Button):
            room = await self._room(interaction)
            if room is None:
                return
            await interaction.response.send_message(
                "🚫 اختار العضو اللي هيتطرد من الروم:", ephemeral=True,
                view=runtime.SmartKickSelectView(room["category_id"]))

        @discord.ui.button(label="👑 تسليم | Transfer", custom_id="sro_transfer",
                           style=discord.ButtonStyle.success, row=1)
        async def transfer(self, interaction: discord.Interaction,
                           button: discord.ui.Button):
            room = await self._room(interaction)
            if room is None:
                return
            await interaction.response.send_message(
                "👑 اختار العضو اللي هيبقى المالك:", ephemeral=True,
                view=runtime.SmartTransferSelectView(room["category_id"]))

        @discord.ui.button(label="🗑️ حذف | Delete", custom_id="sro_delete",
                           style=discord.ButtonStyle.danger, row=1)
        async def delete(self, interaction: discord.Interaction,
                        button: discord.ui.Button):
            room = await self._room(interaction)
            if room is None:
                return
            if interaction.guild is None:
                return await interaction.response.send_message(
                    "للسيرفرات فقط؛ لم نحذف شيئًا.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            await interaction.response.send_message(
                "⚠️ **تأكيد مستقل مطلوب** لحذف الغرفة. سيُحذف فقط التصنيف والقنوات المسجّلة؛ "
                "لن يُرفع قيد المالك إلا بعد تأكيد اختفاء الموارد في Discord.\n"
                "This is permanent. Press confirm only if you intend to delete this room.",
                view=runtime.SmartRoomDeleteConfirmView(
                    room["category_id"], interaction.user.id, interaction.guild.id),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class SmartLimitSelectView(_SafeView):
        def __init__(self, cat_id: int):
            super().__init__(timeout=60)
            self.cat_id = cat_id
            opts = [discord.SelectOption(label=str(n), value=str(n), emoji="👥")
                    for n in (2, 3, 4, 5, 6, 8, 10)]
            opts.append(discord.SelectOption(label="بلا حدود | Unlimited",
                                             value="0", emoji="♾️"))
            sel = discord.ui.Select(placeholder="الحد الجديد", options=opts,
                                    custom_id="srl_limit")
            sel.callback = self._pick
            self.add_item(sel)

        async def _pick(self, interaction: discord.Interaction):
            room = runtime._sr_row(self.cat_id)
            if room is None:
                return await interaction.response.send_message(
                    "❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and \
                    runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message(
                    "❌ لصاحب الروم أو الإدارة فقط.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            n = int((interaction.data or {}).get("values", ["0"])[0])
            for vc in runtime._sr_voices(room):
                try:
                    await vc.edit(user_limit=n or None, reason="حد روم ذكية")
                except Exception:
                    log.exception("Room operation failed")
            room["limit_n"] = n
            runtime._sr_save(room)
            await interaction.followup.send(
                f"👥 الحد بقى {n or 'بلا حدود'} لكل فويس.", ephemeral=True)
            self.stop()


    class SmartKickSelectView(_SafeView):
        def __init__(self, cat_id: int):
            super().__init__(timeout=60)
            self.cat_id = cat_id
            usel = discord.ui.UserSelect(placeholder="🚫 العضو المطرود",
                                         custom_id="srk_user")
            usel.callback = self._pick
            self.add_item(usel)

        async def _pick(self, interaction: discord.Interaction):
            room = runtime._sr_row(self.cat_id)
            if room is None:
                return await interaction.response.send_message(
                    "❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and \
                    runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message(
                    "❌ لصاحب الروم أو الإدارة فقط.", ephemeral=True)
            uid = int((interaction.data or {}).get("values", ["0"])[0])
            if uid == room["owner_id"]:
                return await interaction.response.send_message(
                    "❌ ده المالك نفسه!", ephemeral=True)
            member = interaction.guild.get_member(uid)
            if member is None:
                return await interaction.response.send_message(
                    "❌ مش موجود في السيرفر.", ephemeral=True)
            if runtime._is_exempt(interaction.guild, member) or runtime.staff_level(member) >= 2:
                return await interaction.response.send_message(
                    "❌ ممنوع طرد أحد أعضاء الإدارة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            cat = interaction.guild.get_channel(room["category_id"])
            try:
                # فصل الصوت فقط لو العضو فعلًا جوه فويس الروم دي (منع فصل أي حد في روم تانية)
                if member.voice and member.voice.channel and \
                        member.voice.channel.id in room["voice_ids"]:
                    await member.move_to(None, reason="طرد من روم ذكية")
            except Exception:
                log.exception("Room operation failed")
            try:
                if isinstance(cat, discord.CategoryChannel):
                    await cat.set_permissions(member, view_channel=False,
                                              reason="طرد من روم ذكية")
            except Exception:
                log.exception("Room operation failed")
            await interaction.followup.send(
                f"🚫 {member.display_name} اتطرد من الروم.", ephemeral=True)
            self.stop()


    class SmartTransferSelectView(_SafeView):
        def __init__(self, cat_id: int):
            super().__init__(timeout=60)
            self.cat_id = cat_id
            usel = discord.ui.UserSelect(placeholder="👑 المالك الجديد",
                                         custom_id="srt_user")
            usel.callback = self._pick
            self.add_item(usel)

        async def _pick(self, interaction: discord.Interaction):
            room = runtime._sr_row(self.cat_id)
            if room is None:
                return await interaction.response.send_message(
                    "❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and \
                    runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message(
                    "❌ لصاحب الروم أو الإدارة فقط.", ephemeral=True)
            uid = int((interaction.data or {}).get("values", ["0"])[0])
            member = interaction.guild.get_member(uid)
            if member is None or member.bot:
                return await interaction.response.send_message(
                    "❌ اختار عضو حقيقي.", ephemeral=True)
            if uid == room["owner_id"]:
                return await interaction.response.send_message(
                    "👑 ده المالك أصلًا.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            try:
                await runtime._sr_transfer(interaction.guild, room, member)
            except (room_instances.RoomInstanceConflict, sqlite3.Error,
                    OSError, ValueError, TypeError):
                return await interaction.followup.send(
                    "⚠️ لم يتم النقل؛ لدى العضو غرفة أخرى أو توجد محاولة غير محسومة.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            await interaction.followup.send(
                f"👑 الملكية اتسلمت لـ {member.display_name}.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
            self.stop()


    class SmartRenameModal(_SafeModal, title="✏️ اسم الروم الجديد"):
        new_name = discord.ui.Label(text="الاسم (للتصنيف والفويسين)", component=discord.ui.TextInput(
                                        max_length=30))

        def __init__(self, cat_id: int):
            super().__init__()
            self.cat_id = cat_id

        async def on_submit(self, interaction: discord.Interaction):
            room = runtime._sr_row(self.cat_id)
            if room is None:
                return await interaction.response.send_message(
                    "❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and \
                    runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message(
                    "❌ لصاحب الروم أو الإدارة فقط.", ephemeral=True)
            value = str(self.new_name.component.value).strip()
            if not value:
                return await interaction.response.send_message(
                    "❌ الاسم فاضي.", ephemeral=True)
            if runtime.staff_level(interaction.user) < 3 and (
                    runtime.profanity_hit(value) is not None or runtime._has_blocked_link(value)):
                return await interaction.response.send_message(
                    "❌ الاسم ده غير مسموح به.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            guild = interaction.guild
            cat = guild.get_channel(room["category_id"])
            if isinstance(cat, discord.CategoryChannel):
                try:
                    prefix = cat.name.split("│", 1)[0] if "│" in cat.name else "⏳"
                    await cat.edit(name=C.bidi_name(f"{prefix}│{value} ⏳", 100),
                                   reason="تسمية روم ذكية")
                except Exception:
                    log.exception("Room operation failed")
            for i, vid in enumerate(room["voice_ids"], start=1):
                vc = guild.get_channel(vid)
                if vc:
                    try:
                        await vc.edit(name=C.bidi_name(f"🔊・{value} {i}", 100),
                                      reason="تسمية روم ذكية")
                    except Exception:
                        log.exception("Room operation failed")
            room["game"] = value
            runtime._sr_save(room)
            await runtime.sr_update_card(room, force=True)
            await interaction.followup.send(
                f"✅ الروم اتسمّت «{value}».", ephemeral=True)


    async def smart_owner_left_guild(member: discord.Member):
        """صاحب روم ساب السيرفر — تحديث الكارت + فتح باب الاستلام."""
        rows = runtime._db.execute(
            "SELECT category_id FROM smart_rooms WHERE guild_id=? AND owner_id=?",
            (member.guild.id, member.id)).fetchall()
        for (cat_id,) in rows:
            room = runtime._sr_row(cat_id)
            if room is None:
                continue
            await runtime.sr_update_card(room, force=True)
            if runtime._sr_in_voice(room):
                cid = room["category_id"]
                if runtime_cache.bounded_add(runtime.SR_OWNER_GONE, cid, max_entries=2048):
                    chat = member.guild.get_channel(room["chat_id"])
                    if chat:
                        try:
                            await chat.send(
                                "👑 **صاحب الروم ساب السيرفر!**\n"
                                "اللي عايز ياخدها يدوس زر **👑 استلام الملكية** "
                                "في كارت الروم فوق.\n"
                                "*Owner left — press **Claim** on the room card.*")
                        except Exception:
                            log.exception("Room operation failed")


    async def smart_voice_track(member: discord.Member, before, after):
        """🧠 التتبع الذكي: كارت حي + ذروة + إشعار استلام + حذف فوري عند الفراغ."""
        guild = member.guild
        if guild is None:
            return
        left_room = runtime._sr_by_voice(before.channel.id, guild.id) if before.channel else None
        right_room = runtime._sr_by_voice(after.channel.id, guild.id) if after.channel else None
        same = (left_room is not None and right_room is not None and
                left_room["category_id"] == right_room["category_id"])
        # انضمام داخل الروم
        if right_room:
            runtime_cache.bounded_add(
                runtime.SR_JOINED, right_room["category_id"], max_entries=2048)
            humans = runtime._sr_in_voice(right_room)
            if len(humans) > right_room["peak"]:
                right_room["peak"] = len(humans)
                runtime._sr_save(right_room)
            if right_room["owner_id"] == member.id:
                runtime.SR_OWNER_GONE.discard(right_room["category_id"])
            await runtime.sr_update_card(right_room)
        # خروج من الروم (مش انتقال بين فويسين ليها)
        if left_room and not same:
            await runtime.sr_update_card(left_room)
            if left_room["owner_id"] == member.id and runtime._sr_in_voice(left_room):
                cid = left_room["category_id"]
                if runtime_cache.bounded_add(runtime.SR_OWNER_GONE, cid, max_entries=2048):
                    chat = guild.get_channel(left_room["chat_id"])
                    if chat:
                        try:
                            await chat.send(
                                "👑 **المالك مشي والروم لسه فيها ناس!**\n"
                                "اللي عايز الملكية يدوس زر **👑 استلام الملكية** "
                                "في كارت الروم فوق.\n"
                                "*Owner left — press **Claim** on the room card.*")
                        except Exception:
                            log.exception("Room operation failed")
            # الحذف الفوري عند الفراغ — بجدولة قصيرة بدل انتظار الدورة
            if runtime._AUTO_ROOM_CLEANUP_ENABLED and not runtime._sr_in_voice(left_room):
                _spawn_background(runtime._sr_sweep_empty(left_room["category_id"]))


    async def _sr_sweep_empty(cat_id: int):
        if not runtime._AUTO_ROOM_CLEANUP_ENABLED:
            return
        await asyncio.sleep(max(1, C.SMART_EMPTY_GRACE))
        try:
            room = runtime._sr_row(cat_id)
        except Exception:  # noqa: BLE001 — دورة المسح الجاية تعيد المحاولة
            log.exception("تعذّرت قراءة الروم الفاضي %s أثناء المسح", cat_id)
            return
        if not runtime._AUTO_ROOM_CLEANUP_ENABLED or room is None or runtime._sr_in_voice(room):
            return
        await runtime.delete_smart_room(room, reason="الفويس فضى — حذف تلقائي")


    async def smart_reconcile(guild: discord.Guild):
        """Reconcile only fully verified rooms; inconsistent records stay for review."""
        rows = runtime._db.execute("SELECT category_id FROM smart_rooms WHERE guild_id=?",
                           (guild.id,)).fetchall()
        for (cat_id,) in rows:
            room = runtime._sr_row(cat_id)
            if room is None:
                continue
            try:
                if type(room.get("guild_id")) is not int or room["guild_id"] != guild.id:
                    raise ValueError("Room guild does not match reconciliation guild")
                category_id = room.get("category_id")
                chat_id = room.get("chat_id")
                voice_ids = room.get("voice_ids")
                if (type(category_id) is not int or category_id <= 0
                        or type(chat_id) is not int or chat_id <= 0
                        or not isinstance(voice_ids, list) or not voice_ids
                        or any(type(channel_id) is not int or channel_id <= 0
                               for channel_id in voice_ids)
                        or len(set(voice_ids + [chat_id])) != len(voice_ids) + 1):
                    raise ValueError("Room channel identifiers are invalid or duplicated")

                cat = guild.get_channel(category_id)
                chat = guild.get_channel(chat_id)
                voices = [guild.get_channel(channel_id) for channel_id in voice_ids]
                if (not isinstance(cat, discord.CategoryChannel)
                        or getattr(cat, "id", None) != category_id
                        or getattr(getattr(cat, "guild", None), "id", None) != guild.id
                        or not isinstance(chat, discord.TextChannel)
                        or getattr(chat, "id", None) != chat_id
                        or not isinstance(getattr(cat, "channels", None), list)
                        or len(cat.channels) != len(voice_ids) + 1
                        or {getattr(channel, "id", None) for channel in cat.channels}
                           != set(voice_ids + [chat_id])
                        or any(not isinstance(voice, discord.VoiceChannel)
                               or getattr(voice, "id", None) != voice_id
                               for voice, voice_id in zip(voices, voice_ids))
                        or any(getattr(getattr(channel, "guild", None), "id", None) != guild.id
                               or getattr(channel, "category_id", None) != category_id
                               for channel in [*voices, chat])):
                    raise ValueError("Recorded channels do not exactly match their Discord category")

                # Cache membership is only used when voice-state intent and the
                # channel member lists are available. Missing data is not empty.
                if (getattr(guild, "unavailable", True) is not False
                        or not runtime.bot.is_ready()
                        or not runtime.bot.intents.voice_states
                        or any(not isinstance(getattr(voice, "members", None), list)
                               for voice in voices)):
                    raise ValueError("Guild or voice membership is unavailable")
                has_humans = any(
                    getattr(member, "bot", None) is not True
                    for voice in voices for member in voice.members)
                created_at = room.get("created_at")
                if (type(created_at) not in (int, float)
                        or not math.isfinite(created_at)):
                    raise ValueError("Room creation time is invalid")
            except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
                log.warning("Smart room reconciliation skipped an inconsistent or unavailable record")
                continue

            if not has_humans:
                if (runtime._AUTO_ROOM_CLEANUP_ENABLED
                        and runtime.time.time() - created_at >= C.SMART_MIN_LIFE):
                    await runtime.delete_smart_room(
                        room, reason="اتلقت فاضية بعد إعادة التشغيل")
            else:
                await runtime.sr_update_card(room, force=True)


    def _gr_row(channel_id: int) -> dict | None:
        r = runtime._db.execute(
            "SELECT channel_id, guild_id, owner_id, game, emoji, mode, limit_n, "
            "locked, name_pinned, status_text, panel_msg_id, lfg_msg_id, "
            "lfg_channel_id, permitted_ids, blocked_ids, peak, joined_ever, "
            "empty_since, created_at FROM game_rooms WHERE channel_id=?",
            (channel_id,)).fetchone()
        if r is None:
            return None
        try:
            perm = runtime.json.loads(r[13]) if r[13] else []
        except Exception:  # noqa: BLE001 - preserve legacy Discord failure handling
            perm = []
        try:
            blk = runtime.json.loads(r[14]) if r[14] else []
        except Exception:  # noqa: BLE001 - preserve legacy Discord failure handling
            blk = []
        return {
            "channel_id": r[0], "guild_id": r[1], "owner_id": r[2],
            "game": r[3], "emoji": r[4], "mode": r[5], "limit_n": r[6],
            "locked": bool(r[7]), "name_pinned": bool(r[8]),
            "status_text": r[9] or "", "panel_msg_id": r[10] or 0,
            "lfg_msg_id": r[11] or 0, "lfg_channel_id": r[12] or 0,
            "permitted_ids": [int(x) for x in perm if str(x).isdigit()],
            "blocked_ids": [int(x) for x in blk if str(x).isdigit()],
            "peak": r[15] or 0, "joined_ever": bool(r[16]),
            "empty_since": float(r[17] or 0), "created_at": float(r[18] or 0),
        }


    def _gr_save(room: dict):
        """Persist a room snapshot only while its durable owner intent is recorded."""
        has_instances = bool(runtime._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='room_instance_intents'").fetchone())
        instance_tracked = False
        if has_instances:
            owner_intent = runtime._db.execute(
                "SELECT owner_id,attempt_nonce,state,channel_id FROM room_instance_intents "
                "WHERE guild_id=? AND owner_id=?",
                (room["guild_id"], room["owner_id"]),
            ).fetchone()
            channel_intent = runtime._db.execute(
                "SELECT owner_id,attempt_nonce,state,channel_id FROM room_instance_intents "
                "WHERE guild_id=? AND channel_id=?",
                (room["guild_id"], room["channel_id"]),
            ).fetchone()
            if owner_intent is not None or channel_intent is not None:
                if (owner_intent is None or channel_intent is None
                        or owner_intent != channel_intent
                        or owner_intent[0] != room["owner_id"]
                        or owner_intent[2] != "recorded"
                        or owner_intent[3] != room["channel_id"]):
                    raise room_instances.RoomInstanceConflict(
                        "Room snapshot does not match a recorded owner intent")
                instance_tracked = True

        legacy_guarded = runtime._GAME_ROOM_RESERVATIONS_ENABLED and bool(runtime._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='game_room_cleanup_attempts'").fetchone())
        if instance_tracked:
            clause = (" SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,? WHERE EXISTS "
                      "(SELECT 1 FROM room_instance_intents WHERE guild_id=? AND owner_id=? "
                      "AND channel_id=? AND state='recorded')")
        elif legacy_guarded:
            clause = (" SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,? "
                      "WHERE EXISTS (SELECT 1 FROM game_room_reservations WHERE guild_id=? "
                      "AND channel_id=? AND state='recorded') "
                      "AND NOT EXISTS (SELECT 1 FROM game_room_cleanup_attempts "
                      "WHERE guild_id=? AND channel_id=?)")
        else:
            clause = " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        args = (room["channel_id"], room["guild_id"], room["owner_id"],
                room["game"], room["emoji"], room["mode"], int(room["limit_n"]),
                int(room["locked"]), int(room["name_pinned"]), room["status_text"],
                int(room["panel_msg_id"]), int(room["lfg_msg_id"]), int(room["lfg_channel_id"]),
                runtime.json.dumps(room["permitted_ids"]), runtime.json.dumps(room["blocked_ids"]),
                int(room["peak"]), int(room["joined_ever"]), float(room["empty_since"]), float(room["created_at"]))
        if instance_tracked:
            args += (room["guild_id"], room["owner_id"], room["channel_id"])
        elif legacy_guarded:
            args += (room["guild_id"], room["channel_id"], room["guild_id"], room["channel_id"])

        cursor = runtime._db.execute(
            "INSERT OR REPLACE INTO game_rooms "
            "(channel_id, guild_id, owner_id, game, emoji, mode, limit_n, "
            "locked, name_pinned, status_text, panel_msg_id, lfg_msg_id, "
            "lfg_channel_id, permitted_ids, blocked_ids, peak, joined_ever, "
            "empty_since, created_at)" + clause, args)
        if (instance_tracked or legacy_guarded) and cursor.rowcount != 1:
            runtime._db.rollback()
            if instance_tracked:
                raise room_instances.RoomInstanceConflict(
                    "Room is deleting or no longer recorded")
            raise game_room_reservations.RoomReservationConflict(
                "Room is deleting or no longer recorded")
        if instance_tracked:
            changed = runtime._db.execute(
                "UPDATE room_instance_intents SET game=?,updated_at=? "
                "WHERE guild_id=? AND owner_id=? AND channel_id=? AND state='recorded'",
                (room["game"], runtime.time.time(), room["guild_id"],
                 room["owner_id"], room["channel_id"]),
            ).rowcount
            if changed != 1:
                runtime._db.rollback()
                raise room_instances.RoomInstanceConflict(
                    "Room identity intent changed during snapshot save")
        runtime._db.commit()

    def _gr_delete_db(channel_id: int):
        room = runtime._db.execute(
            "SELECT guild_id,owner_id FROM game_rooms WHERE channel_id=?", (channel_id,)
        ).fetchone()
        if room is not None and runtime._db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='room_instance_intents'").fetchone():
            if runtime._db.execute(
                    "SELECT 1 FROM room_instance_intents WHERE guild_id=? "
                    "AND (owner_id=? OR channel_id=?) LIMIT 1",
                    (room[0], room[1], channel_id)).fetchone():
                raise room_instances.RoomInstanceConflict(
                    "Tracked room deletion must use the confirmed intent protocol")
        runtime._db.execute("DELETE FROM game_rooms WHERE channel_id=?", (channel_id,))
        runtime._db.commit()

    def _gr_save_preset(guild_id: int, user_id: int, game: str, emoji: str,
                        mode: str, status_text: str = ""):
        runtime._db.execute(
            "INSERT INTO game_room_presets (guild_id, user_id, game, emoji, mode, "
            "status_text, updated_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(guild_id, user_id) DO UPDATE SET "
            "game=excluded.game, emoji=excluded.emoji, mode=excluded.mode, "
            "status_text=excluded.status_text, updated_at=excluded.updated_at",
            (guild_id, user_id, game, emoji, mode, status_text, runtime.time.time()))
        runtime._db.commit()


    def _gr_get_preset(guild_id: int, user_id: int) -> dict | None:
        r = runtime._db.execute(
            "SELECT game, emoji, mode, status_text FROM game_room_presets "
            "WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)).fetchone()
        if not r:
            return None
        return {"game": r[0], "emoji": r[1], "mode": r[2], "status_text": r[3] or ""}


    def _gr_mode_limit(game: str, mode: str) -> int:
        """Return a finite Discord-safe team size, including the owner."""
        info = C.GAME_ROOM_MODES.get(mode, C.GAME_ROOM_MODES["general"])
        base_limit = info[3]
        raw_limit = C.SMART_GAME_SQUADS.get(game, 4) if base_limit is None else base_limit
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError, OverflowError):
            limit = 4
        if limit <= 0:
            limit = 4
        return min(99, max(1, limit))

    def _gr_mode_meta(mode: str) -> tuple:
        return C.GAME_ROOM_MODES.get(mode, C.GAME_ROOM_MODES["general"])


    def _gr_ascii_slug(value: str, fallback: str = "game") -> str:
        normalized = unicodedata.normalize("NFKD", str(value or ""))
        ascii_value = normalized.encode("ascii", "ignore").decode("ascii").lower()
        slug = re.sub(r"[^a-z0-9]+", "-", ascii_value).strip("-")[:36]
        return slug or fallback


    def _gr_channel_name(emoji: str, game: str, mode: str, *,
                         name_style: str = "game", owner_name: str = "",
                         owner_id: int = 0) -> str:
        """اسم ثنائي اللغة (عربي | إنجليزي) بطلب صريح من مالك السيرفر.
        الهوية الفعلية للروم تُدار بالمعرّفات في قاعدة البيانات (game_room_identity
        والحجوزات) — الاسم للعرض فقط، والـ slug الإنجليزي يبقى ثابتًا في الاسم
        للمطابقة الاحتياطية ولن يُفقد أبدًا."""
        _m_icon, mode_en, _, _, _ = runtime._gr_mode_meta(mode)
        mode_ar = runtime._GR_MODE_AR_SHORT.get(mode, "عام")
        if name_style == "owner":
            fallback = f"member-{owner_id}" if owner_id else "team-room"
            slug = _gr_ascii_slug(owner_name, fallback)
            owner_ar = C.bidi_name(str(owner_name or "").strip(), 24) or "المالك"
            return f"{(emoji or '🏠')[:16]}・روم {owner_ar}｜room-{slug}"[:100]
        game_slug = _gr_ascii_slug(game, "game")
        mode_slug = _gr_ascii_slug(mode_en, "team")
        label = f"{game_slug}-{mode_slug}"
        game_display = C.proper_english_case(str(game or "").strip())[:20] or "Gaming"
        return f"{(emoji or '🎮')[:16]}・روم {game_display} {mode_ar}｜{label}"[:100]


    def _gr_default_status(game: str, mode: str, limit_n: int) -> str:
        m_icon, m_en, _, _, _ = runtime._gr_mode_meta(mode)
        m_ar_short = runtime._GR_MODE_AR_SHORT.get(mode, "عام")
        g_clean = C.proper_english_case(game)
        if mode == "solo":
            return f"🧍 سولو Solo • {g_clean}"
        if mode == "general":
            return f"🌐 عام General • الكل مرحّب ｜ {g_clean}"
        return f"{m_icon} {m_ar_short} {m_en} ({limit_n} لاعبين) • {g_clean}"


    def _gr_can_rename(channel_id: int) -> tuple[bool, int]:
        """احترام حد ديسكورد (تعديلين فقط كل 10 دقائق لكل روم)."""
        now = runtime.time.time()
        lst = runtime_cache.bounded_get_or_create(
            runtime._GR_RENAME_TS, channel_id, list, max_entries=512)
        lst[:] = [t for t in lst if now - t < C.GAME_ROOM_RENAME_WINDOW]
        if len(lst) < C.GAME_ROOM_RENAME_MAX:
            return True, 0
        wait = int(C.GAME_ROOM_RENAME_WINDOW - (now - lst[0])) + 1
        return False, max(wait, 1)


    def _gr_record_rename(channel_id: int):
        now = runtime.time.time()
        lst = runtime_cache.bounded_append(
            runtime._GR_RENAME_TS, channel_id, now, max_entries=512,
            max_values=C.GAME_ROOM_RENAME_MAX)
        lst[:] = [t for t in lst if now - t < C.GAME_ROOM_RENAME_WINDOW]


    def _gr_schedule_deferred_rename(guild: discord.Guild, channel_id: int, wait_s: int):
        """جدولة تطبيق الاسم التلقائي بعد انتهاء كولداون ديسكورد.

        عند تطبيق تغيير (وضع/لعبة) أثناء منع إعادة التسمية كان الاسم يبقى قديمًا
        حتى حدث آخر بلا أي إعادة محاولة؛ هذه المحاولة المؤجلة تطبق الاسم المستحق
        مرة واحدة بأمان بعد انتهاء النافذة، ولا تفعل شيئًا لو اتغير الوضع بعدها.
        """
        if channel_id in _RENAME_RETRY_PENDING or wait_s <= 0:
            return
        wait_s = min(int(wait_s) + 5, C.GAME_ROOM_RENAME_WINDOW + 30)
        if not runtime_cache.bounded_add(_RENAME_RETRY_PENDING, channel_id, max_entries=512):
            return

        async def _apply_deferred_rename():
            try:
                await asyncio.sleep(wait_s)
                deferred_room = runtime._gr_row(channel_id)
                if deferred_room is None or deferred_room["name_pinned"]:
                    return
                deferred_vc = guild.get_channel(channel_id)
                if not isinstance(deferred_vc, discord.VoiceChannel):
                    return
                ok, _ = runtime._gr_can_rename(channel_id)
                if not ok:
                    return
                new_name = runtime._gr_channel_name(
                    deferred_room["emoji"], deferred_room["game"], deferred_room["mode"])
                if getattr(deferred_vc, "name", None) == new_name:
                    return
                try:
                    await deferred_vc.edit(
                        name=new_name, reason="auto-rename retry after Discord cooldown")
                    runtime._gr_record_rename(channel_id)
                except Exception:
                    log.exception("Deferred room rename retry failed")
            finally:
                _RENAME_RETRY_PENDING.discard(channel_id)

        _spawn_background(_apply_deferred_rename())


    def _gr_match_game_name(raw_name: str) -> tuple[str, str]:
        """مطابقة اسم لعبة من Presence مع ألعاب السيرفر (أو استخدام اسم اللعبة نفسها)."""
        clean = " ".join((raw_name or "").split())[:30] or "General"
        return "🎮", clean


    def _gr_canonical_game(game: str, emoji: str = "🎮") -> tuple[str, str]:
        """توحيد الاسم المستعار/الحالة الكتابية إلى اسم لعبة ثابت قبل البحث أو الإنشاء."""
        raw = (game or "Gamer").strip()[:30] or "Gamer"
        canonical_emoji, canonical_name = runtime._gr_match_game_name(raw)
        if canonical_emoji == "🎮" and canonical_name == raw:
            canonical_emoji = (emoji or "🎮")[:16]
        return canonical_emoji, canonical_name


    def _gr_find_active_game_room(guild: discord.Guild, canonical_game: str):
        """Locate the single active room of one game, or fail closed on ambiguity.

        إصلاح L7: كانت دالة ميتة (لا مستدعي). الحذف غير ممكن لأن bot.py
        يربط الاسم من مكوّنات الروومات (ملف خارج نطاق التعديل)، فُمنحت عقدًا واضحًا:
        لا تحذف سجلات ولا تختار بين رومات ملتبسة — ترفع RuntimeError للمراجعة.
        """
        target = canonical_game.casefold()
        rows = runtime._db.execute(
            "SELECT channel_id, game, emoji FROM game_rooms "
            "WHERE guild_id=? ORDER BY created_at ASC, channel_id ASC",
            (guild.id,),
        ).fetchall()
        matches = [(channel_id, saved_game, saved_emoji) for channel_id, saved_game, saved_emoji in rows
                   if runtime._gr_canonical_game(saved_game, saved_emoji)[1].casefold() == target]
        if len(matches) > 1:
            raise RuntimeError("روومات اللعبة متعددة؛ راجع السجلات | Duplicate game rooms require review")
        if not matches:
            return None, None
        channel_id = matches[0][0]
        channel = guild.get_channel(channel_id)
        room = runtime._gr_row(channel_id)
        if not isinstance(channel, discord.VoiceChannel) or room is None:
            raise RuntimeError("الروم المسجلة غير متاحة؛ لم ننشئ بديلًا | Recorded room unavailable")
        return room, channel


    @app_commands.command(name="game_room_audit", description="🔎 معاينة سجل روومات الألعاب المكررة دون تعديل")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def game_room_audit_cmd(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            groups, unresolved, truncated, shared = await asyncio.to_thread(
                game_room_identity.read_report, C.DB_FILE, interaction.guild.id, include_shared_channels=True)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            log.exception("Game room audit failed")
            return await interaction.followup.send(
                "❌ تعذّر فحص السجل؛ لم نغيّر شيئًا | Audit failed; no changes.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        try:
            intent_counts, intent_rows, intent_truncated = await asyncio.to_thread(
                room_instances.audit, C.DB_FILE, interaction.guild.id, limit=200)
        except (room_instances.RoomInstanceConflict, sqlite3.Error,
                OSError, ValueError, TypeError):
            log.warning("Room-instance intent audit unavailable")
            intent_counts = intent_rows = None
            intent_truncated = False
        lines = ["🎮 **مرشحات تكرار في السجل فقط | Read-only room candidates**",
                 "الأسماء الدقيقة قرائن؛ لا نفحص إشغالًا حيًا ولا نحذف أو ننقل."]
        omitted = False
        # إصلاح L11: مجموع طول الأسطر يُحسب تزايديًا بدل إعادة جمع O(n²) داخل الحلقة
        lines_len = sum(len(item) + 1 for item in lines)
        for (_guild_id, game_id), rooms in groups.items():
            rendered = ", ".join(f"<#{channel_id}>" for channel_id, _ in rooms[:6])
            line = f"• `{game_id}`: {rendered}" + (" …" if len(rooms) > 6 else "")
            if lines_len + len(line) > 1500:
                omitted = True
                break
            lines.append(line)
            lines_len += len(line) + 1
            omitted |= len(rooms) > 6
        if not groups:
            line = "لا مرشح تكرار معروف في السجل المفحوص | No known duplicate in scanned records."
            lines.append(line)
            lines_len += len(line) + 1
        for channel_id, names in shared.items():
            line = f"• ⚠️ <#{channel_id}>: {len(names)} سجلات لنفس القناة | Shared channel records"
            if lines_len + len(line) > 1500:
                omitted = True
                break
            lines.append(line)
            lines_len += len(line) + 1
        lines.append(f"⚠️ غير مصنف: {len(unresolved)}؛ {'السجل مقطوع' if truncated else 'ضمن حد الفحص'}؛ "
                     f"{'بعض النتائج غير معروضة' if omitted else 'لا نتائج معروفة مخفية'}. لا إثبات للشمول.")
        if intent_counts is None:
            lines.append("🗃️ سجل نوايا المالك غير متاح/غير مكتمل؛ لا حذف أو فك قيد تلقائي.")
        else:
            intent_summary = ", ".join(
                f"{state}={intent_counts[state]}" for state in
                ("recorded", "reserved", "dispatching", "unknown", "deleting", "delete_unknown"))
            lines.append(
                f"🗃️ إحصاء كامل لنوايا السيرفر: {intent_summary}"
                f"{' (الصفوف المعروضة عينة مقطوعة)' if intent_truncated else ''}.")
            for item in intent_rows[:3]:
                game_label = discord.utils.escape_markdown(
                    discord.utils.escape_mentions(str(item["game"])))[:36]
                channel_id = item["channel_id"]
                if channel_id and interaction.guild.get_channel(channel_id) is not None:
                    cache_state = "cached"
                elif channel_id:
                    cache_state = "not cached; absence is not proof"
                else:
                    cache_state = "no observed channel ID"
                lines.append(
                    f"• owner `{item['owner_id']}` · `{game_label}` · `{item['state']}` · {cache_state}")
            if len(intent_rows) > 3:
                lines.append("⚠️ توجد نوايا أخرى غير معروضة؛ راجع `/game_room_audit`.")
        return await interaction.followup.send("\n".join(lines), ephemeral=True,
                                               allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="game_room_intents", description="🔎 تدقيق سجل حجز غرف الألعاب دون تعديل")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def game_room_intents_cmd(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            counts, truncated = await asyncio.to_thread(game_room_reservations.audit_ledger, C.DB_FILE, interaction.guild.id)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            return await interaction.followup.send(
                "⚠️ سجل الحجز غير متاح أو غير مجهز؛ لم نغيّر شيئًا | Ledger unavailable.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        return await interaction.followup.send(
            "📋 **تدقيق سجلات الغرف والحجز | Read-only ledger audit**\n"
            f"غرف في العينة: {counts['rooms']}، حجز معلّق: {counts['reserved']}، "
            f"نتيجة مجهولة: {counts['unknown']}، مراجع مسجلة: {counts['recorded']}.\n"
            f"غرف بلا هوية: {counts['unresolved_rooms']}، ألعاب مكررة: {counts['duplicate_games']}، "
            f"نيات غير صالحة: {counts['invalid_intents']}.\n"
            f"حجوزات مالكين: {counts['owner_locks']}، نيات بلا مالك مطابق: {counts['unpaired_pending']}، "
            f"حجوزات مالكين بلا نية مطابقة: {counts['orphan_owner_locks']}، غير صالحة: {counts['invalid_owner_locks']}.\n"
            f"غرف بلا حجز مطابق: {counts['untracked_rooms']}، مراجع بلا غرفة مطابقة: {counts['stale_recorded']}.\n"
            f"{'⚠️ العينة مقطوعة؛ المقارنات غير شاملة. ' if truncated else ''}"
            "السجل لا يثبت حالة Discord؛ لا حذف أو تحرير أو إعادة إنشاء | No reconciliation performed.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    def _room_backfill_visible(guild, identities):
        """Check only cached channel identity; not a live or occupancy verification."""
        if not identities or len(identities) > runtime._ROOM_BACKFILL_PREVIEW_LIMIT:
            return False
        seen = set()
        for _game_id, channel_id in identities:
            channel = guild.get_channel(channel_id)
            if (channel_id in seen or not isinstance(channel, discord.VoiceChannel)
                    or getattr(channel, "id", None) != channel_id
                    or getattr(getattr(channel, "guild", None), "id", None) != guild.id):
                return False
            seen.add(channel_id)
        return True


    async def _apply_room_backfill(guild, identities, expected_digest):
        if not runtime._GAME_ROOM_BACKFILL_ENABLED:
            raise RuntimeError("الاعتماد معطّل للمراجعة | Backfill disabled")
        current, digest = await asyncio.to_thread(game_room_reservations.preview_backfill, C.DB_FILE, guild.id)
        if (current != identities or digest != expected_digest or not runtime._room_backfill_visible(guild, current)):
            raise RuntimeError("المعاينة تغيّرت أو الرومات غير ظاهرة | Preview changed or unavailable")
        # Atomic snapshot recheck and SQLite writes; no Discord requests while locked.
        return await asyncio.to_thread(game_room_reservations.backfill_reviewed, C.DB_FILE, guild.id, digest)


    class RoomBackfillConfirmView(_SafeView):
        def __init__(self, guild_id, user_id, identities, digest):
            super().__init__(timeout=120)
            self.guild_id, self.user_id = guild_id, user_id
            self.identities, self.digest = tuple(identities), digest
            self.used = False

        @discord.ui.button(label="اعتماد السجل | Confirm records", style=discord.ButtonStyle.danger)
        async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
            if (not interaction.guild or interaction.guild.id != self.guild_id
                    or not isinstance(interaction.user, discord.Member) or interaction.user.id != self.user_id
                    or runtime.staff_level(interaction.user) < 4):
                return await interaction.response.send_message("❌ غير مصرح | Not authorized.", ephemeral=True,
                                                               allowed_mentions=discord.AllowedMentions.none())
            if self.used:
                return await interaction.response.send_message("⚠️ التأكيد استُخدم | Already used.", ephemeral=True,
                                                               allowed_mentions=discord.AllowedMentions.none())
            self.used = True
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                count = await runtime._apply_room_backfill(interaction.guild, list(self.identities), self.digest)
            except (RuntimeError, ValueError, TypeError, sqlite3.Error, OSError):
                log.exception("Room reservation backfill failed")
                return await interaction.followup.send(
                    "❌ لم يكتمل الاعتماد؛ راجع السجل قبل أي محاولة | Review records.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            return await interaction.followup.send(
                f"✅ سُجّل {count} مرجع فقط؛ لم تُعدل أو تُحذف روم | Records saved only.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="game_room_prepare", description="🔎 معاينة اعتماد سجلات رومات الألعاب")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def game_room_prepare_cmd(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            identities, digest = await asyncio.to_thread(game_room_reservations.preview_backfill,
                                                         C.DB_FILE, interaction.guild.id)
        except (RuntimeError, ValueError, TypeError, sqlite3.Error, OSError):
            return await interaction.followup.send(
                "⚠️ السجل مكرر أو غير مصنف أو جدول الاعتماد غير جاهز؛ راجع الإدارة | Review required.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        lines = ["🔎 **معاينة فقط — اعتماد سجلات الألعاب | Read-only preview**",
                 "التقرير من السجل والكاش فقط؛ لا يثبت حالة الرومات أو إشغالها."]
        for game_id, channel_id in identities[:runtime._ROOM_BACKFILL_PREVIEW_LIMIT]:
            lines.append(f"• `{game_id}`: <#{channel_id}>")
        if len(identities) > runtime._ROOM_BACKFILL_PREVIEW_LIMIT:
            lines.append("⚠️ نتائج إضافية غير معروضة؛ الاعتماد متوقف | More results; approval blocked.")
        view = None
        if runtime._GAME_ROOM_BACKFILL_ENABLED and runtime._room_backfill_visible(interaction.guild, identities):
            view = runtime.RoomBackfillConfirmView(interaction.guild.id, interaction.user.id, identities, digest)
            lines.append("راجع كل روم أولًا؛ التأكيد يسجّل المرجع فقط ولا ينقل أو يحذف.")
        else:
            lines.append("⚠️ الاعتماد غير متاح أو الرومات غير ظاهرة؛ لم نغيّر شيئًا | Approval unavailable.")
        return await interaction.followup.send("\n".join(lines), ephemeral=True, view=view,
                                               allowed_mentions=discord.AllowedMentions.none())


    def _room_recovery_admin(interaction):
        guild = interaction.guild
        user = interaction.user
        if not guild or not isinstance(user, discord.Member):
            return False
        return (user.id == guild.owner_id or
                (runtime.staff_level(user) >= 4 and getattr(getattr(user, "guild_permissions", None), "administrator", False)))


    async def _room_recovery_live_check(guild, game_id, channel_id=None):
        """Conservative fresh REST snapshot; never infer absence from the cache."""
        me = guild.me
        if not me or not getattr(getattr(me, "guild_permissions", None), "administrator", False):
            raise RuntimeError("Bot needs administrator visibility for channel inspection")
        channels = await guild.fetch_channels()
        if len(channels) > 500:
            raise RuntimeError("Channel list exceeds safe scan limit")
        aliases = tuple(game_room_identity.normalize_name(alias) for alias in game_room_identity.aliases_for(game_id))
        for channel in channels:
            if channel_id is not None and getattr(channel, "id", None) == channel_id:
                return False
            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                continue
            if getattr(getattr(channel, "guild", None), "id", None) != guild.id:
                raise RuntimeError("Invalid channel snapshot")
            name = game_room_identity.normalize_name(channel.name)
            if any(alias in name for alias in aliases):
                return False
        return True


    async def _channel_exists_live(guild, channel_id):
        """القناة موجودة؟ True موجودة / False غياب مؤكد (fetch → 404) / None غير مؤكد.

        نفس نمط resolve_channel في delete_smart_room: الكاش يثبت الوجود فقط،
        والغياب يثبته ديسكورد نفسه عبر discord.NotFound لا غياب الكاش.
        """
        if type(channel_id) is not int or channel_id <= 0:
            return None
        cached = guild.get_channel(channel_id)
        if cached is not None:
            return True
        fetch = getattr(guild, "fetch_channel", None)
        if not callable(fetch):
            return None
        try:
            await fetch(channel_id)
        except discord.NotFound:
            return False
        except (discord.HTTPException, OSError, AttributeError, TypeError):
            return None
        return True


    async def _room_recovery_candidates(guild, game):
        """مرشحات الاستعادة من الوضع الفعلي الحي (إصلاح H7).

        (أ) نوايا المالك العالقة (dispatching/unknown) لهذه اللعبة في room_instance_intents،
        و(ب) مرجع legacy بحالة 'recorded' قناتُه لم تعد موجودة (تأكيد 404 حي لكل قناة مرصودة).
        يُفترض أن فحص _room_recovery_live_check قد مرّ قبلها؛ أي قناة مرصودة ما زالت حية
        أو نتيجة غير مؤكدة تُستبعد من المرشحات ولا تُحرر.
        """
        candidates = []
        try:
            pending = await asyncio.to_thread(
                room_instances.pending_intents, C.DB_FILE, guild.id,
                states=("dispatching", "unknown"), limit=25)
        except (room_instances.RoomInstanceConflict, sqlite3.Error, OSError,
                ValueError, TypeError):
            log.warning("Room-instance pending intents unavailable for recovery preview")
            pending = []
        for row in pending:
            if game_room_identity.identify(row["game"]) != game:
                continue
            if row["channel_id"] is not None:
                exists = await _channel_exists_live(guild, row["channel_id"])
                if exists is not False:
                    continue
            candidates.append({"kind": "intent", "owner_id": row["owner_id"],
                               "nonce": row["attempt_nonce"],
                               "channel_id": row["channel_id"], "state": row["state"]})
        try:
            reservation = await asyncio.to_thread(
                game_room_reservations.lookup, C.DB_FILE, guild.id, game)
        except (ValueError, TypeError, sqlite3.Error, OSError):
            log.warning("Legacy reservation lookup unavailable for recovery preview")
            reservation = None
        if (reservation is not None and reservation[0] == "recorded"
                and type(reservation[2]) is int and reservation[2] > 0
                and await _channel_exists_live(guild, reservation[2]) is False):
            # مالك المرجع من صف الغرفة المسجل؛ صف غائب = مرجع stale_recorded يتيم
            owner_row = runtime._db.execute(
                "SELECT owner_id FROM game_rooms WHERE guild_id=? AND channel_id=?",
                (guild.id, reservation[2])).fetchone()
            candidates.append({"kind": "recorded",
                               "owner_id": owner_row[0] if owner_row else None,
                               "nonce": reservation[1],
                               "channel_id": reservation[2], "state": "recorded"})
        return candidates


    class RoomRecoveryConfirmView(_SafeView):
        """تأكيد استعادة واحد لكل طلب: إما نية محمية قديمة أو مرشحات من الوضع الفعلي."""

        def __init__(self, guild_id, user_id, game_id, owner_id, nonce, timestamp, reason,
                     candidates=()):
            super().__init__(timeout=120)
            self.guild_id, self.user_id, self.game_id = guild_id, user_id, game_id
            self.owner_id, self.nonce, self.timestamp, self.reason = owner_id, nonce, timestamp, reason
            self.candidates = tuple(candidates or ())
            self.used = False

        async def _release_candidate(self, interaction, candidate):
            kind = candidate["kind"]
            if kind == "guarded":
                await asyncio.to_thread(
                    game_room_reservations.recover_guarded, C.DB_FILE, self.guild_id,
                    self.game_id, candidate["owner_id"], candidate["nonce"],
                    candidate["timestamp"], interaction.user.id, self.reason)
            elif kind == "intent":
                await asyncio.to_thread(
                    room_instances.release_stuck_intent, C.DB_FILE, self.guild_id,
                    candidate["owner_id"], candidate["nonce"])
            elif kind == "recorded":
                if candidate["owner_id"] is not None:
                    await asyncio.to_thread(
                        game_room_reservations.record_confirmed_deletion, C.DB_FILE,
                        self.guild_id, self.game_id, candidate["channel_id"],
                        candidate["owner_id"], candidate["nonce"])
                else:
                    await asyncio.to_thread(
                        game_room_reservations.release_stale_recorded, C.DB_FILE,
                        self.guild_id, self.game_id, candidate["channel_id"],
                        candidate["nonce"])
            else:
                raise ValueError("Unknown recovery candidate")

        @discord.ui.button(label="تأكيد الاستعادة | Confirm", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
            if (not runtime._GAME_ROOM_RESERVATIONS_ENABLED or not runtime._room_recovery_admin(interaction)
                    or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id):
                return await interaction.response.send_message("❌ غير مصرح | Not authorized.", ephemeral=True,
                                                               allowed_mentions=discord.AllowedMentions.none())
            if self.used:
                return await interaction.response.send_message("⚠️ التأكيد استُخدم | Already used.", ephemeral=True,
                                                               allowed_mentions=discord.AllowedMentions.none())
            self.used = True
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                if not await runtime._room_recovery_live_check(interaction.guild, self.game_id):
                    return await interaction.followup.send(
                        "❌ روم مطابقة موجودة؛ لم نحرر الحجز | Matching channel exists.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                if (not runtime._GAME_ROOM_RESERVATIONS_ENABLED or self.is_finished() or not runtime._room_recovery_admin(interaction)
                        or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id):
                    return await interaction.followup.send("❌ صلاحيتك أو التأكيد تغيّر | Authorization changed.",
                                                           ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if self.candidates:
                    for candidate in self.candidates:
                        await self._release_candidate(interaction, candidate)
                else:
                    await asyncio.to_thread(game_room_reservations.recover_guarded, C.DB_FILE, self.guild_id,
                                            self.game_id, self.owner_id, self.nonce, self.timestamp,
                                            interaction.user.id, self.reason)
            except (discord.HTTPException, discord.ClientException, RuntimeError, ValueError, TypeError,
                    sqlite3.Error, OSError):
                log.exception("Room recovery refused or outcome uncertain")
                return await interaction.followup.send(
                    "⚠️ تعذّر التأكد؛ الحجز يحتاج مراجعة | Recovery blocked or outcome unknown.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            log.info("room_recovery outcome=released operator_id=%s guild_id=%s game=%s owner_id=%s reason=%r",
                     interaction.user.id, self.guild_id, self.game_id, self.owner_id, self.reason)
            self.stop()
            return await interaction.followup.send("✅ تم تحرير الحجز وتسجيل المراجعة | Reservation released and audited.",
                                                   ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="game_room_recover", description="استعادة حجز غرفة لم يبدأ إنشاؤها | Emergency recovery")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(game="المعرف الداخلي للعبة | Canonical game ID", reason="سبب الاستعادة | Recovery reason")
    async def game_room_recover_cmd(interaction: discord.Interaction, game: str, reason: str):
        if not runtime._GAME_ROOM_RESERVATIONS_ENABLED:
            return await interaction.response.send_message(
                "⚠️ وضع الحجز الآمن معطّل | Guarded reservation mode disabled.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        if not runtime._room_recovery_admin(interaction):
            return await interaction.response.send_message("❌ للمالك أو الأدمن المعتمد فقط | Admin only.",
                                                           ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        game, reason = game.strip().lower(), reason.strip()
        if game not in game_room_identity.known_ids() or not 3 <= len(reason) <= 300:
            return await interaction.response.send_message("❌ معرّف أو سبب غير صالح | Invalid game or reason.",
                                                           ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.defer(ephemeral=True, thinking=True)
        guarded = None
        try:
            reservation = await asyncio.to_thread(game_room_reservations.lookup, C.DB_FILE, interaction.guild.id, game)
            reservation_channel = reservation[2] if reservation is not None else None
            if not await runtime._room_recovery_live_check(interaction.guild, game, reservation_channel):
                return await interaction.followup.send("❌ روم مطابقة موجودة | Matching channel exists.", ephemeral=True,
                                                       allowed_mentions=discord.AllowedMentions.none())
            try:
                owner_id, nonce, timestamp = await asyncio.to_thread(
                    game_room_reservations.recovery_preview, C.DB_FILE, interaction.guild.id, game)
                guarded = {"kind": "guarded", "owner_id": owner_id,
                           "nonce": nonce, "timestamp": timestamp, "state": "prepared"}
            except game_room_reservations.RoomReservationConflict:
                # إصلاح H7: لا حارس 'prepared' مكتوب في الإنتاج — المرشحات تُشتق من الوضع الفعلي
                guarded = None
            candidates = await _room_recovery_candidates(interaction.guild, game)
        except (discord.HTTPException, discord.ClientException, RuntimeError, ValueError, TypeError,
                sqlite3.Error, OSError):
            return await interaction.followup.send(
                "⚠️ الحجز حديث أو نتيجته غير مؤكدة أو الفحص غير متاح | Review required; no release.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if guarded is not None:
            candidates = [guarded, *candidates]
        if not candidates:
            return await interaction.followup.send(
                "⚠️ لا توجد حالة قابلة للاستعادة لهذه اللعبة أو نتيجتها غير مؤكدة | Review required; no release.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        lines = ["⚠️ استعادة حجز لم يبدأ إرساله | Confirm emergency recovery.",
                 f"اللعبة | Game: `{game}`",
                 f"السبب | Reason: {discord.utils.escape_markdown(reason)}",
                 "المرشحات من الوضع الفعلي | Live-state candidates:"]
        for candidate in candidates[:25]:
            if candidate["kind"] == "guarded":
                lines.append(f"• نية محمية قديمة `prepared` — owner `{candidate['owner_id']}`")
            else:
                channel_part = (f"<#{candidate['channel_id']}>" if candidate["channel_id"]
                                else "بلا قناة مرصودة")
                lines.append(f"• `{candidate['state']}` — owner `{candidate['owner_id']}` — {channel_part}")
        lines.append("راجع الرومات قبل التأكيد | Review channels before confirming.")
        view = RoomRecoveryConfirmView(interaction.guild.id, interaction.user.id, game,
                                       owner_id=None, nonce=None, timestamp=None,
                                       reason=reason, candidates=candidates)
        await interaction.followup.send("\n".join(lines), ephemeral=True, view=view,
                                        allowed_mentions=discord.AllowedMentions.none())


    class RoomReleaseConfirmView(_SafeView):
        """إصلاح H8/H9: تحرير النوايا والمطالبات العالقة فقط بعد فحص حي مؤكد.

        discord.NotFound على القناة المستهدفة = غياب مؤكد ⇒ تحرير آمن؛
        قناة لا تزال حية ⇒ رفض برسالة عربية؛ نتيجة غير مؤكدة (شبكة/HTTP) ⇒
        البقاء في حالة السجل دون تغيير.
        """

        def __init__(self, guild_id: int, user_id: int, stuck_intents, stale_claims):
            super().__init__(timeout=120)
            self.guild_id, self.user_id = guild_id, user_id
            self.stuck_intents = tuple(stuck_intents or ())
            self.stale_claims = tuple(stale_claims or ())
            self.used = False

        async def _resolve_channel_state(self, guild, channel_id):
            """True موجودة / False غياب مؤكد / None غير مؤكد (يستخدم فحص الاستعادة بالاسم)."""
            if type(channel_id) is not int or channel_id <= 0:
                return None
            return await _channel_exists_live(guild, channel_id)

        async def _release_intents(self, interaction, released, refused, uncertain):
            guild = interaction.guild
            for row in self.stuck_intents:
                try:
                    if row["channel_id"] is not None:
                        exists = await self._resolve_channel_state(guild, row["channel_id"])
                        if exists is None:
                            uncertain.append(row)
                            continue
                        if exists:
                            refused.append(row)
                            continue
                    else:
                        game_id = game_room_identity.identify(row["game"])
                        if game_id is None:
                            uncertain.append(row)
                            continue
                        absent = await runtime._room_recovery_live_check(guild, game_id)
                        if not absent:
                            refused.append(row)
                            continue
                    await asyncio.to_thread(
                        room_instances.release_stuck_intent, C.DB_FILE, self.guild_id,
                        row["owner_id"], row["attempt_nonce"])
                except (discord.HTTPException, OSError, RuntimeError, ValueError,
                        TypeError, sqlite3.Error,
                        room_instances.RoomInstanceConflict):
                    log.exception("Stuck intent release failed; record retained")
                    uncertain.append(row)
                    continue
                released.append(row)

        async def _release_claims(self, interaction, released, refused, uncertain):
            guild = interaction.guild
            for claim in self.stale_claims:
                try:
                    exists = await self._resolve_channel_state(guild, claim["channel_id"])
                    if exists is None:
                        uncertain.append(claim)
                        continue
                    if exists:
                        refused.append(claim)
                        continue
                    await asyncio.to_thread(
                        room_cleanup.release_claim, C.DB_FILE, self.guild_id,
                        claim["game_id"], claim["channel_id"], claim["owner_id"],
                        claim["reservation_nonce"], claim["attempt_nonce"])
                except (discord.HTTPException, OSError, ValueError, TypeError,
                        sqlite3.Error,
                        game_room_reservations.RoomReservationConflict):
                    log.exception("Stale cleanup claim release failed; record retained")
                    uncertain.append(claim)
                    continue
                released.append(claim)

        @discord.ui.button(label="🔓 تحرير العالق | Release stuck", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
            if (interaction.guild is None or interaction.guild.id != self.guild_id
                    or interaction.user.id != self.user_id
                    or runtime.staff_level(interaction.user) < 5):
                return await interaction.response.send_message("❌ غير مصرح | Not authorized.",
                                                               ephemeral=True,
                                                               allowed_mentions=discord.AllowedMentions.none())
            if self.used:
                return await interaction.response.send_message("⚠️ التأكيد استُخدم | Already used.",
                                                               ephemeral=True,
                                                               allowed_mentions=discord.AllowedMentions.none())
            self.used = True
            await interaction.response.defer(ephemeral=True, thinking=True)
            released, refused, uncertain = [], [], []
            await self._release_intents(interaction, released, refused, uncertain)
            await self._release_claims(interaction, released, refused, uncertain)
            self.stop()
            lines = [f"🔓 تم تحرير {len(released)} سجل عالق بعد تأكيد الغياب | Released: {len(released)}."]
            if refused:
                lines.append(f"🚫 رُفض تحرير {len(refused)} سجلًا — القناة ما زالت موجودة حيًا.")
            if uncertain:
                lines.append(f"⚠️ تُرك {len(uncertain)} سجلًا كما هو — الفحص غير مؤكد؛ لم نغيّر شيئًا فيها.")
            log.info("room_release operator_id=%s guild_id=%s released=%d refused=%d uncertain=%d",
                     interaction.user.id, self.guild_id, len(released), len(refused), len(uncertain))
            return await interaction.followup.send("\n".join(lines), ephemeral=True,
                                                   allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="room_release", description="تحرير نوايا إنشاء/حذف الغرف العالقة")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @runtime.need_level(5)
    async def room_release_cmd(interaction: discord.Interaction):
        """إصلاح H8: سرد النوايا العالقة (أقدم من 10 دقائق) وتحريرها بعد فحص حي فقط."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        try:
            stuck = await asyncio.to_thread(
                room_instances.pending_intents, C.DB_FILE, guild.id,
                states=("reserved", "dispatching", "unknown"),
                older_than=ROOM_STUCK_INTENT_AGE_SECONDS, limit=25)
        except (room_instances.RoomInstanceConflict, sqlite3.Error, OSError,
                ValueError, TypeError):
            log.warning("Stuck room intents unavailable for /room_release")
            stuck = []
        try:
            claims = await asyncio.to_thread(
                room_cleanup.stale_claims, C.DB_FILE, guild.id,
                older_than=ROOM_STUCK_INTENT_AGE_SECONDS, limit=25)
        except (game_room_reservations.RoomReservationConflict, sqlite3.Error, OSError,
                ValueError, TypeError):
            log.warning("Stale cleanup claims unavailable for /room_release")
            claims = []
        if not stuck and not claims:
            return await interaction.followup.send(
                "✅ مفيش نوايا إنشاء/حذف عالقة أقدم من 10 دقائق في السيرفر | Nothing stuck.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        lines = ["🗃️ **النوايا العالقة (أقدم من 10 دقائق) | Stuck intents**",
                 "التحرير يتم فقط بعد فحص حي يؤكد غياب القناة المستهدفة (404)."]
        for row in stuck[:25]:
            channel_part = f"<#{row['channel_id']}>" if row["channel_id"] else "بلا قناة مرصودة"
            lines.append(f"• نية مالك `{row['owner_id']}` — `{row['state']}` — {channel_part} — `{row['game'][:36]}`")
        for claim in claims[:25]:
            lines.append(f"• مطالبة تنظيف — `dispatching` — <#{claim['channel_id']}> — `{claim['game_id'][:36]}`")
        view = RoomReleaseConfirmView(guild.id, interaction.user.id, stuck, claims)
        await interaction.followup.send("\n".join(lines), ephemeral=True, view=view,
                                        allowed_mentions=discord.AllowedMentions.none())


    def _gr_detect_member_game(member: discord.Member) -> tuple[str, str] | None:
        """قراءة اللعبة المفتوحة حاليًا من حالة العضو في ديسكورد (Presence)."""
        for act in getattr(member, "activities", []) or []:
            name = getattr(act, "name", None)
            if (getattr(act, "type", None) == discord.ActivityType.playing
                    and isinstance(name, str) and name.strip()):
                return runtime._gr_match_game_name(name)
        return None


    def _gr_majority_game(vc: discord.VoiceChannel) -> tuple[str, str] | None:
        """حساب أغلبية اللعبة بين اللاعبين داخل الفويس (عند التعادل: الأقدم دخولًا يفوز)."""
        humans = [m for m in vc.members if not m.bot]
        if not humans:
            return None
        order = runtime._GR_JOIN_ORDER.get(vc.id, {})
        humans.sort(key=lambda m: order.get(m.id, float("inf")))
        counts: dict[str, int] = {}
        emoji_map: dict[str, str] = {}
        first_seen: dict[str, int] = {}
        for idx, m in enumerate(humans):
            det = runtime._gr_detect_member_game(m)
            if det:
                em, gn = det
                key = gn.casefold()
                counts[key] = counts.get(key, 0) + 1
                emoji_map.setdefault(key, (em, gn))
                first_seen.setdefault(key, idx)
        if not counts:
            return None
        best = max(counts.keys(), key=lambda g: (counts[g], -first_seen[g]))
        return emoji_map[best]


    def _gr_humans(vc: discord.VoiceChannel | None) -> list[discord.Member]:
        if vc is None:
            return []
        return [m for m in vc.members if not m.bot]


    def _gr_build_overwrites(guild: discord.Guild, owner_id: int, mode: str,
                             locked: bool, permitted_ids: list[int],
                             blocked_ids: list[int], *, limit_n: int = 0,
                             vc: discord.VoiceChannel | None = None) -> dict:
        """بناء صلاحيات الروم بأمان:
        - بدون manage_channels / move_members / mute_members الخام.
        - لو الروم مقفولة أو Solo أو السكواد مكتمل (is_full): اللي برّه الروم ما يقدروش يكتبوا في شاتها؛
          الكتابة تكون للموجودين داخل الفويس والمسموح لهم والمالك فقط."""
        is_closed = locked or (mode == "solo")
        in_room_members = runtime._gr_humans(vc) if vc is not None else []
        is_full = (limit_n > 0 and len(in_room_members) >= limit_n)
        chat_restricted = is_closed or is_full

        ows = {
            guild.default_role: runtime.ov(view_channel=False, **runtime._ZERO_NOISE_MEMBER_LOCK),
            guild.me: runtime.ov(view_channel=True, connect=True, speak=True,
                         send_messages=True, manage_channels=True,
                         manage_messages=True, move_members=True),
        }
        vr = runtime.get_role(guild, C.VERIFIED_ROLE)
        if vr:
            ows[vr] = runtime.ov(view_channel=True, read_message_history=True,
                         send_messages=not chat_restricted, speak=True, stream=True,
                         connect=not is_closed, **runtime._ZERO_NOISE_MEMBER_LOCK)
        blocked_set = set(blocked_ids or [])
        # الموجودون فعليًا داخل الفويس يقدروا يكتبوا في شاتها حتى لو اتقفلت أو اكتملت
        if chat_restricted:
            for m in in_room_members:
                if m.id not in blocked_set and m.id != owner_id:
                    ows[m] = runtime.ov(view_channel=True, connect=True, speak=True,
                                stream=True, send_messages=True,
                                read_message_history=True, **runtime._ZERO_NOISE_MEMBER_LOCK)
        # المسموح لهم (Permit / Knock Accept) يدخلوا ويكتبوا حتى لو الروم مقفولة أو Solo
        for uid in permitted_ids:
            m = guild.get_member(uid)
            if m and not m.bot and uid not in blocked_set:
                ows[m] = runtime.ov(view_channel=True, connect=True, speak=True,
                            stream=True, send_messages=True, read_message_history=True,
                            **runtime._ZERO_NOISE_MEMBER_LOCK)
        # المحظورين (Block) — مع حماية كاملة لرتب الإدارة
        for uid in blocked_ids:
            m = guild.get_member(uid)
            if m and not m.bot and not runtime._is_exempt(guild, m) and runtime.staff_level(m) < 2 and uid != owner_id:
                ows[m] = runtime.ov(view_channel=False, connect=False, send_messages=False)
        owner = guild.get_member(owner_id)
        if owner:
            ows[owner] = runtime.ov(view_channel=True, connect=True, speak=True,
                            stream=True, send_messages=True,
                            read_message_history=True, manage_messages=True,
                            **runtime._ZERO_NOISE_MEMBER_LOCK)
        ows.update(runtime.staff_ows(guild))
        return ows


    async def _gr_apply_status(vc: discord.VoiceChannel, status_text: str):
        """تحديث حالة الفويس الحيّة بأمان (Voice Channel Status)."""
        try:
            await vc.edit(status=(status_text or "").strip()[:500] or None,
                          reason="game room status")
        except Exception:
            log.exception("Room operation failed")


    def game_hub_panel_embed() -> discord.Embed:
        """Full rooms-system guide — single entry panel for all rooms of the clan."""
        e = discord.Embed(
            title="🎮 Room System | نظام الروومات الكامل",
            description=C.bilingual_text(
                "### 🏠 ده البيت بتاع كل الروومات — كل حاجة من هنا\n"
                "**🎮 إنشاء غرفة فريق** — اضغط «إنشاء غرفة فريق» تحت:\n"
                "• اختار اللعبة وحجم الفريق واسم القناة (اللعبة أو اسمك) — لكل فريق قناة منفصلة حتى للعبة واحدة.\n"
                "• الروم بتتولد بفويس + لوحة تحكم كاملة للمالك: قفل 🔒 • اسم ✏️ • حد أعضاء 👥 • طرد ⛔ • تسليم 👑 • حالة 💬 • حذف 🗑️.\n"
                "• السعة تشمل المالك، وحدود كل الأوضاع ضمن حدود Discord.\n"
                "**🔔 الدخول:** الروم المفتوحة ادخلها مباشرة من لستة الفويس؛ المقفولة اضغط «استئذان للدخول» والمالك يقبل من عنده.\n"
                "**📣 تجميع فريق:** كارت البحث عن فريق بيتحدث لوحده بالأعضاء والمقاعد الفاضية ويتقفل أول ما السكواد يتم.\n"
                "**💬 الشات:** الكتابة في شات الروم لأهل الروم بس — المقفولة أو الممتلئة تتحقق صلاحياتها تلقائيًا.\n"
                "### 🏠 الروومات الترفيهية (Hangout/Cinema) → `🏠・hangout-rooms`\n"
                "### 🛠️ الإدارة تنشئ/تعدل/تحذف أي روم → `🛠️・manage-rooms`\n"
                "-# ⚠️ Auto cleanup is **disabled** by default • Single creation entry • Owner included in capacity\n"
                "⚠️ التنظيف التلقائي متوقف افتراضيًا (disabled) للمراجعة اليدوية الآمنة.",
                "### The home of every room — everything starts here\n"
                "**🎮 Create a team room** with the button below: pick a game, team size and channel name (game or owner). Multiple teams may share one game; each gets its own channel.\n"
                "• Every room gets a voice channel + a full owner panel: lock 🔒 • rename ✏️ • limit 👥 • kick ⛔ • transfer 👑 • status 💬 • delete 🗑️.\n"
                "• The owner counts toward capacity; all limits stay within Discord's bounds.\n"
                "**🔔 Joining:** open rooms are joinable directly; locked rooms need «Knock» approval from the owner.\n"
                "**📣 LFG:** the find-team card auto-updates with members and free seats and closes when the squad is full.\n"
                "**💬 Chat:** room chat is for room members; locked/full rooms sync permissions automatically.\n"
                "### 🏠 Hangout/Cinema rooms → `🏠・hangout-rooms` • 🛠️ Staff tools → `🛠️・manage-rooms`\n"
                "-# ⚠️ Auto cleanup is **disabled** by default • Single creation entry • Owner included in capacity",
            ),
            color=0x5865F2)
        e.set_footer(text="Single creation entry • Separate teams • One panel for the whole system")
        return C.bidi_fix_embed(e)


    def _gr_panel_embed(room: dict, vc: discord.VoiceChannel | None = None) -> discord.Embed:
        m_icon, m_en, m_ar, _, _ = runtime._gr_mode_meta(room["mode"])
        humans = runtime._gr_humans(vc)
        cap = room["limit_n"]
        live_str = f"{len(humans)}/{cap}" if cap else f"{len(humans)} (مفتوح)"
        lock_str = "🔒 مقفولة" if (room["locked"] or room["mode"] == "solo") else "🔓 مفتوحة"
        pin_str = "📌 مثبّت" if room["name_pinned"] else "🤖 تلقائي"
        desc_lines = [
            f"👑 **المالك:** <@{room['owner_id']}>",
            f"🎮 **اللعبة:** {room['emoji']} **{room['game']}** • **الوضع:** {m_icon} **{m_en}** ({m_ar})",
            f"🔊 **اللاعبون الآن:** `{live_str}` • 🔥 **الذروة:** `{room['peak']}`",
            f"🔐 **الحالة:** {lock_str} • 🏷️ **الاسم:** {pin_str}",
        ]
        if room["status_text"]:
            desc_lines.append(f"💬 **حالة الفويس:** `{room['status_text']}`")
        desc_lines.append("⏳ الحذف التلقائي متوقف للمراجعة | Automatic cleanup disabled.")
        e = discord.Embed(
            title=f"🎛️ تحكم روم {room['emoji']} {room['game']}｜{m_en}",
            description="\n".join(desc_lines),
            color=0x2ECC71 if not (room["locked"] or room["mode"] == "solo") else 0xE67E22,
            timestamp=discord.utils.utcnow())
        e.set_footer(text="الأزرار الأساسية تحت • باقي الأدوات وسحب اسم اللعبة في القائمة المنسدلة ⚙️")
        return C.bidi_fix_embed(e)


    async def _gr_refresh_panel(room: dict, vc: discord.VoiceChannel | None = None):
        guild = runtime.bot.get_guild(room["guild_id"])
        if guild is None:
            return
        vc = vc or guild.get_channel(room["channel_id"])
        if not isinstance(vc, discord.VoiceChannel) or not room["panel_msg_id"]:
            return
        try:
            m = await vc.fetch_message(room["panel_msg_id"])
            await m.edit(embed=runtime._gr_panel_embed(room, vc), view=runtime.GameRoomPanelView())
        except Exception:
            log.exception("Room operation failed")


    async def _gr_refresh_lfg(room: dict, vc: discord.VoiceChannel | None = None):
        """تحديث كارت نداء السكواد في روم LFG تلقائيًا (مفتوح / مكتمل)."""
        if not room["lfg_msg_id"] or not room["lfg_channel_id"]:
            return
        guild = runtime.bot.get_guild(room["guild_id"])
        if guild is None:
            return
        lfg_ch = guild.get_channel(room["lfg_channel_id"])
        vc = vc or guild.get_channel(room["channel_id"])
        if not isinstance(lfg_ch, discord.TextChannel) or not isinstance(vc, discord.VoiceChannel):
            return
        humans = runtime._gr_humans(vc)
        cap = room["limit_n"]
        full = (cap > 0 and len(humans) >= cap)
        _m_icon, m_en, _, _, _ = runtime._gr_mode_meta(room["mode"])
        need = max(cap - len(humans), 0) if cap else 0
        if full:
            title = f"✅ مكتمل | Full — {room['emoji']} {room['game']} ({m_en})"
            color = 0x95A5A6
            status_line = f"🔒 السكواد اكتمل (`{len(humans)}/{cap}`)"
        else:
            need_txt = f"محتاجين **+{need}**" if cap else "مفتوح للجميع"
            title = f"📣 {room['emoji']} {room['game']}｜{m_en} — {need_txt}"
            color = 0x2ECC71
            status_line = f"🔊 ادخل مباشرة: {vc.mention} (`{len(humans)}/{cap or '∞'}`)"
        names = "، ".join(m.display_name for m in humans[:10]) or "في انتظار الدخول..."
        e = discord.Embed(
            title=title[:256],
            description=(
                f"👑 **القائد:** <@{room['owner_id']}>\n"
                f"{status_line}\n"
                f"👥 **داخل الروم:** {names}\n" +
                (f"💬 **الحالة:** `{room['status_text']}`\n" if room["status_text"] else "") +
                f"🕒 فتحت {C.discord_ts(room['created_at'], 'R')}"),
            color=color, timestamp=discord.utils.utcnow())
        e.set_footer(text="يتحدّث تلقائيًا ويُحذف فور إغلاق الروم | Auto-updates & auto-cleans")
        try:
            m = await lfg_ch.fetch_message(room["lfg_msg_id"])
            await m.edit(embed=e)
        except Exception:
            log.exception("Room operation failed")


    async def _notify_lfg_interested(guild, vc, room, *, actor=None):
        """Send bounded private notices only for an open, cached room with free seats."""
        if (not C.LFG_NOTIFICATIONS_ENABLED or not runtime.bot.is_ready()
                or guild is None or getattr(guild, "unavailable", True) is not False
                or getattr(guild, "get_channel", lambda _cid: None)(getattr(vc, "id", None)) is not vc
                or getattr(getattr(vc, "guild", None), "id", None) != getattr(guild, "id", None)
                or not isinstance(getattr(vc, "members", None), list)):
            return 0
        game_id = game_room_identity.identify(room.get("game") if isinstance(room, dict) else None)
        if game_id is None:
            return 0
        try:
            latest = await asyncio.to_thread(room_cleanup.read_room, C.DB_FILE, guild.id, vc.id)
            if (latest is None or latest["locked"] or latest["mode"] == "solo"
                    or game_room_identity.identify(latest["game"]) != game_id
                    or latest["owner_id"] != room.get("owner_id")
                    or await asyncio.to_thread(room_cleanup.has_pending, C.DB_FILE, guild.id, vc.id)):
                return 0
            if actor is not None and actor.id != latest["owner_id"] and runtime.staff_level(actor) < 3:
                return 0
            cap = int(latest["limit_n"] or 0)
            if cap > 0 and len(vc.members) >= cap:
                return 0
            interested = await asyncio.to_thread(
                content_game_preferences.list_lfg_interested, C.DB_FILE, guild.id, game_id, vc.id, 20)
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
            log.warning("LFG subscriptions or room state are unavailable")
            return 0

        notified = 0
        for user_id in interested:
            if (not C.LFG_NOTIFICATIONS_ENABLED or not runtime.bot.is_ready()
                    or getattr(guild, "unavailable", True) is not False
                    or guild.get_channel(vc.id) is not vc
                    or not isinstance(getattr(vc, "members", None), list)):
                break
            cap = int(latest["limit_n"] or 0)
            if cap > 0 and len(vc.members) >= cap:
                break
            member = guild.get_member(user_id)
            if (member is None or getattr(member, "bot", True)
                    or any(getattr(current, "id", None) == user_id for current in vc.members)):
                continue
            try:
                permissions = vc.permissions_for(member)
                if not permissions.view_channel or not permissions.connect:
                    continue
                if not await asyncio.to_thread(content_game_preferences.claim_lfg_notification,
                                               C.DB_FILE, guild.id, vc.id, user_id, game_id):
                    continue
                if not await asyncio.to_thread(content_game_preferences.read_lfg_interest,
                                               C.DB_FILE, guild.id, user_id, game_id):
                    continue
                latest = await asyncio.to_thread(room_cleanup.read_room, C.DB_FILE, guild.id, vc.id)
                if (latest is None or latest["locked"] or latest["mode"] == "solo"
                        or game_room_identity.identify(latest["game"]) != game_id
                        or latest["owner_id"] != room.get("owner_id")
                        or await asyncio.to_thread(room_cleanup.has_pending, C.DB_FILE, guild.id, vc.id)):
                    break
                cap = int(latest["limit_n"] or 0)
                permissions = vc.permissions_for(member)
                if (not C.LFG_NOTIFICATIONS_ENABLED or not runtime.bot.is_ready()
                        or getattr(guild, "unavailable", True) is not False
                        or guild.get_channel(vc.id) is not vc
                        or not isinstance(getattr(vc, "members", None), list)
                        or (cap > 0 and len(vc.members) >= cap)
                        or not permissions.view_channel or not permissions.connect):
                    break
                await member.send(
                    f"🎮 لعبة {game_id}: في مكان متاح في {vc.mention} | An open room is available.",
                    allowed_mentions=discord.AllowedMentions.none())
                notified += 1
            except (sqlite3.Error, OSError, ValueError, TypeError, discord.DiscordException,
                    aiohttp.ClientError, TimeoutError):
                log.warning("LFG delivery unavailable or uncertain; claim will not be retried")
        return notified


    async def _notify_room_open_lfg(guild, vc, room):
        try:
            await _notify_lfg_interested(guild, vc, dict(room))
        except Exception:
            log.exception("Automatic LFG notifications failed; unresolved claims are not retried")


    async def create_game_room(guild: discord.Guild, owner: discord.Member,
                               game: str, emoji: str, mode: str,
                               custom_status: str = "",
                               auto_move: bool = True,
                               name_style: str = "game") -> tuple[dict | None, str]:
        """Create one independent team room; same-game teams never share a slot."""
        owner_id = getattr(owner, "id", None)
        owner_guild_id = getattr(getattr(owner, "guild", None), "id", None)
        if (getattr(guild, "unavailable", False) or type(getattr(guild, "id", None)) is not int
                or type(owner_id) is not int or owner_id <= 0 or getattr(owner, "bot", False)
                or (owner_guild_id is not None and owner_guild_id != guild.id)):
            return None, "⚠️ السيرفر أو العضو غير متاح الآن؛ لم ننشئ غرفة."
        if name_style not in ("game", "owner"):
            name_style = "game"
        emoji, game = runtime._gr_canonical_game(game, emoji)
        if mode not in C.GAME_ROOM_MODES:
            mode = "general"
        limit_n = runtime._gr_mode_limit(game, mode)
        locked = C.GAME_ROOM_MODES[mode][4]
        status_text = (custom_status or "").strip() or runtime._gr_default_status(game, mode, limit_n)
        channel_name = runtime._gr_channel_name(
            emoji, game, mode, name_style=name_style,
            owner_name=owner.display_name, owner_id=owner.id)
        # الخطة المعتمدة: كل الروومات الديناميكية (ألعاب + ترفيه) تتولد في قسم Community
        category = runtime.find_category(guild, C.CAT_COMMUNITY)
        if category is None:
            return None, "⚠️ قسم Community غير موجود؛ شغّل `/setup` قبل إنشاء الغرفة."
        overwrites = runtime._gr_build_overwrites(
            guild, owner.id, mode, locked, [], [], limit_n=limit_n)

        inflight_key = ("room", guild.id, owner.id)
        if not runtime_cache.bounded_add(
                runtime._USER_CREATE_INFLIGHT, inflight_key, max_entries=4096):
            return None, "⏳ جاري إنشاء غرفة باسمك؛ انتظر لحظة."
        attempt = None
        try:
            now = runtime.time.time()
            last = runtime._GR_COOLDOWN.get((guild.id, owner.id), 0)
            if now - last < C.GAME_ROOM_COOLDOWN:
                wait = int(C.GAME_ROOM_COOLDOWN - (now - last)) + 1
                return None, f"⏳ انتظر {wait} ثانية قبل إنشاء غرفة أخرى."

            channels = getattr(guild, "channels", None)
            if channels is None or not hasattr(channels, "__len__"):
                return None, "⚠️ عدد قنوات السيرفر غير متاح؛ لم ننشئ غرفة."
            channel_count = len(channels)
            max_channels = max(
                1, C.DISCORD_GUILD_CHANNEL_LIMIT - C.GAME_ROOM_CHANNEL_RESERVE)
            try:
                attempt = await asyncio.to_thread(
                    room_instances.reserve, C.DB_FILE, guild.id, owner.id, game,
                    channel_count=channel_count, max_channels=max_channels,
                    max_active=C.GAME_ROOM_MAX_ACTIVE)
                await asyncio.to_thread(
                    room_instances.begin_create, C.DB_FILE, guild.id, owner.id, attempt)
            except (room_instances.RoomInstanceConflict, sqlite3.Error, OSError, ValueError, TypeError):
                log.warning("Team room reservation unavailable or conflicting; no Discord create attempted")
                return None, (
                    "⚠️ لديك غرفة قائمة/محاولة غير محسومة أو مخطط الغرف غير جاهز؛ "
                    "لم ننشئ غرفة مكررة. راجع الإدارة."
                )

            try:
                vc = await guild.create_voice_channel(
                    channel_name, category=category, overwrites=overwrites,
                    user_limit=limit_n,
                    reason=f"Team room ({game}/{mode}) — owner {owner.id}")
            except Exception as ex:  # Discord may have created the channel before the error reached us.
                try:
                    await asyncio.to_thread(
                        room_instances.mark_create_unknown,
                        C.DB_FILE, guild.id, owner.id, attempt)
                except (room_instances.RoomInstanceConflict, sqlite3.Error, OSError, ValueError, TypeError):
                    log.exception("Could not finalize the uncertain room-create intent")
                log.warning("Room-create result is uncertain; owner remains locked: %s", ex)
                return None, (
                    "⚠️ نتيجة إنشاء الغرفة غير مؤكدة؛ لم نحاول مرة أخرى. "
                    "راجع القنوات وسجل الغرف قبل أي استعادة."
                )

            room = {
                "channel_id": vc.id, "guild_id": guild.id, "owner_id": owner.id,
                "game": game, "emoji": emoji, "mode": mode, "limit_n": limit_n,
                "locked": locked, "name_pinned": name_style == "owner", "status_text": status_text,
                "panel_msg_id": 0, "lfg_msg_id": 0, "lfg_channel_id": 0,
                "permitted_ids": [], "blocked_ids": [], "peak": 0,
                "joined_ever": False, "empty_since": 0.0, "created_at": now,
            }
            try:
                await asyncio.to_thread(
                    room_instances.record_created,
                    C.DB_FILE, guild.id, owner.id, attempt, room)
            except (room_instances.RoomInstanceConflict, sqlite3.Error, OSError, ValueError, TypeError, KeyError):
                log.exception("Discord room exists but its database record is unresolved")
                try:
                    await asyncio.to_thread(
                        room_instances.mark_create_unknown,
                        C.DB_FILE, guild.id, owner.id, attempt, channel_id=vc.id)
                except (room_instances.RoomInstanceConflict, sqlite3.Error, OSError, ValueError, TypeError):
                    log.exception("Could not attach the observed channel to the unresolved intent")
                return None, (
                    "⚠️ الغرفة أُنشئت لكن تسجيلها غير مؤكد؛ لا تحذفها ولا تعِد الإنشاء. "
                    "تم إبقاء حجز المالك للمراجعة."
                )

            try:
                await runtime._gr_apply_status(vc, status_text)
            except Exception:
                log.exception("Could not apply initial team-room status")
            runtime._gr_save_preset(guild.id, owner.id, game, emoji, mode, status_text)
            runtime_cache.bounded_store(
                runtime._GR_COOLDOWN, (guild.id, owner.id), now, max_entries=2048)

            if auto_move and owner.voice and owner.voice.channel is not None:
                try:
                    await owner.move_to(vc, reason="Move owner into their new team room")
                    _remember_game_room_join(vc.id, owner.id, now)
                    room["joined_ever"] = True
                    room["peak"] = 1
                    runtime._gr_save(room)
                except Exception:
                    log.exception("Could not move the room owner into the new room")

            panel = None
            for _panel_attempt in range(2):
                try:
                    panel = await vc.send(
                        content=f"🎮 {owner.mention} — your team room is ready.",
                        embed=runtime._gr_panel_embed(room, vc),
                        view=runtime.GameRoomPanelView(),
                        allowed_mentions=discord.AllowedMentions(users=[owner], everyone=False, roles=False),
                    )
                    break
                except Exception:
                    if _panel_attempt == 0:
                        log.warning("Team-room controls publish failed; retrying once")
                        await asyncio.sleep(1)
                    else:
                        log.exception("Could not publish the team-room controls")
            if panel is not None:
                room["panel_msg_id"] = panel.id
                try:
                    runtime._gr_save(room)
                except Exception:
                    log.exception("Could not save the team-room panel message id")
            await _notify_room_open_lfg(guild, vc, room)
            return room, ""
        finally:
            runtime._USER_CREATE_INFLIGHT.discard(inflight_key)


    async def delete_game_room(room: dict, reason: str = "انتهت مهلة 10 ثوانٍ", *, cleanup_claim=None):
        """Delete only after a durable fence; release the owner lock on Discord success.

        إصلاح H6: دقة الكاش ليست دليلًا — الغياب يُثبت بـ fetch_channel؛
        عند تأكيد discord.NotFound تُكمل السجلات تحريرها تمامًا كمسار النجاح
        (القناة محذوفة فعلًا من ديسكورد)، والأخطاء غير المؤكدة (شبكة/HTTP)
        تحفظ حالة السجل كما هي وتعيد False.
        """
        cid = room.get("channel_id")
        guild_id = room.get("guild_id")
        owner_id = room.get("owner_id")
        if (type(cid) is not int or cid <= 0 or type(guild_id) is not int or guild_id <= 0
                or type(owner_id) is not int or owner_id <= 0):
            return False
        if not runtime_cache.bounded_add(runtime._GR_DELETING, cid, max_entries=512):
            return False
        try:
            guild = runtime.bot.get_guild(guild_id)
            if guild is None or getattr(guild, "unavailable", False):
                return False

            async def resolve_room_channel(channel_id):
                """نفس نمط delete_smart_room: كاش ثم fetch — فقط 404 دليل غياب مؤكد."""
                cached = guild.get_channel(channel_id)
                if (isinstance(cached, discord.VoiceChannel)
                        and getattr(getattr(cached, "guild", None), "id", None) == guild.id):
                    return cached, False
                fetch = getattr(guild, "fetch_channel", None)
                if not callable(fetch):
                    return None, False
                try:
                    fetched = await fetch(channel_id)
                except discord.NotFound:
                    return None, True
                except (discord.HTTPException, OSError, AttributeError, TypeError):
                    return None, False
                if (isinstance(fetched, discord.VoiceChannel)
                        and getattr(getattr(fetched, "guild", None), "id", None) == guild.id):
                    return fetched, False
                return None, False

            vc, absence_confirmed = await resolve_room_channel(cid)
            if vc is None and not absence_confirmed:
                # A cache miss is not proof that Discord deleted the room.
                return False
            if vc is not None and (not isinstance(vc, discord.VoiceChannel)
                    or getattr(getattr(vc, "guild", None), "id", None) != guild.id):
                return False

            has_instance_table = bool(runtime._db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='room_instance_intents'").fetchone())
            instance_intent = None
            if has_instance_table:
                try:
                    instance_intent = await asyncio.to_thread(
                        room_instances.for_channel, C.DB_FILE, guild.id, cid)
                except (room_instances.RoomInstanceConflict, sqlite3.Error,
                        OSError, ValueError, TypeError):
                    log.warning("Room-instance ledger unavailable; deletion blocked")
                    return False
            instance_attempt = None
            tracked = instance_intent is not None
            if tracked:
                if (instance_intent["owner_id"] != owner_id
                        or instance_intent["state"] != "recorded"
                        or instance_intent["channel_id"] != cid
                        or cleanup_claim is not None):
                    log.warning("Room intent is not an exact deletable record; deletion blocked")
                    return False
                try:
                    if await asyncio.to_thread(room_cleanup.has_pending, C.DB_FILE, guild.id, cid):
                        log.warning("Legacy cleanup claim conflicts with room-instance deletion")
                        return False
                    instance_attempt = await asyncio.to_thread(
                        room_instances.prepare_delete, C.DB_FILE, guild.id, cid, owner_id)
                except (room_instances.RoomInstanceConflict, sqlite3.Error,
                        OSError, ValueError, TypeError):
                    log.warning("Room-instance delete fence unavailable; no Discord delete attempted")
                    return False
            else:
                if has_instance_table:
                    # An owner intent for a different/no channel is unresolved; do not
                    # delete a legacy record that could conceal a newer attempt.
                    owner_intent = runtime._db.execute(
                        "SELECT state,channel_id FROM room_instance_intents "
                        "WHERE guild_id=? AND owner_id=?", (guild.id, owner_id),
                    ).fetchone()
                    if owner_intent is not None:
                        log.warning("Room owner has a different or unresolved room intent")
                        return False
                if cleanup_claim is None and not runtime._GAME_ROOM_RESERVATIONS_ENABLED:
                    try:
                        if not await asyncio.to_thread(
                                game_room_reservations.legacy_creation_permitted, C.DB_FILE):
                            log.warning("Legacy room deletion blocked by reservation schema")
                            return False
                    except (sqlite3.Error, OSError, ValueError, TypeError):
                        log.warning("Legacy room deletion state unavailable")
                        return False
                if cleanup_claim is None:
                    try:
                        if await asyncio.to_thread(room_cleanup.has_pending, C.DB_FILE, guild.id, cid):
                            log.warning("Room cleanup claim exists; manual deletion blocked")
                            return False
                    except (sqlite3.Error, OSError, ValueError, TypeError):
                        log.warning("Room cleanup state unavailable; deletion blocked")
                        return False

            reservation_nonce = None
            reservation_game = None
            manual_attempt = None
            if cleanup_claim is not None:
                reservation_game, reservation_nonce, attempt, observed_at = cleanup_claim
                if (tracked or not runtime._GAME_ROOM_RESERVATIONS_ENABLED
                        or not C.GAME_ROOM_CLEANUP_ENABLED):
                    return False
                if absence_confirmed and not C.GAME_ROOM_CLEANUP_ENABLED:
                    log.warning("Confirmed-absent cleanup release requires the guarded cleanup mode")
                    return False
                try:
                    await asyncio.to_thread(
                        room_cleanup.dispatch, C.DB_FILE, guild.id, reservation_game,
                        cid, owner_id, reservation_nonce, attempt)
                except (game_room_reservations.RoomReservationConflict, sqlite3.Error,
                        OSError, ValueError, TypeError):
                    log.warning("Cleanup dispatch is uncertain; claim retained")
                    return False
                if (not absence_confirmed and (
                        not runtime.bot.is_ready() or not runtime.bot.intents.voice_states
                        or getattr(guild, "unavailable", True) is not False
                        or guild.get_channel(cid) is not vc
                        or not isinstance(getattr(vc, "members", None), list) or vc.members
                        or cleanup_observations.get(cid) != observed_at
                        or not C.GAME_ROOM_CLEANUP_ENABLED)):
                    log.warning("Cleanup room state changed; claim retained for review")
                    return False
            elif not tracked and runtime._GAME_ROOM_RESERVATIONS_ENABLED:
                try:
                    reservation_game = game_room_identity.identify(room.get("game"))
                    if reservation_game is None:
                        return False
                    if not await asyncio.to_thread(room_cleanup.schema_installed, C.DB_FILE):
                        log.warning(
                            "Legacy guarded room deletion requires the durable cleanup-intent schema")
                        return False
                    reservation_nonce, manual_attempt = await asyncio.to_thread(
                        room_cleanup.prepare, C.DB_FILE, guild.id, reservation_game,
                        cid, owner_id)
                    await asyncio.to_thread(
                        room_cleanup.dispatch, C.DB_FILE, guild.id, reservation_game,
                        cid, owner_id, reservation_nonce, manual_attempt)
                except (game_room_reservations.RoomReservationConflict, sqlite3.Error,
                        OSError, ValueError, TypeError, KeyError):
                    log.warning("Legacy room reservation could not be verified; deletion blocked")
                    return False

            participants = list(dict.fromkeys(
                [owner_id] + list(runtime._GR_JOIN_ORDER.get(cid, {}))))
            if vc is not None:
                try:
                    await vc.delete(reason=f"Game team room: {reason}")
                except Exception:
                    if tracked:
                        try:
                            await asyncio.to_thread(
                                room_instances.mark_delete_unknown, C.DB_FILE, guild.id,
                                owner_id, cid, instance_attempt)
                        except (room_instances.RoomInstanceConflict, sqlite3.Error,
                                OSError, ValueError, TypeError):
                            log.exception("Could not mark the uncertain room deletion")
                    log.warning("Game room deletion is uncertain; owner lock retained")
                    return False
            # إصلاح H6: غياب مؤكد (fetch → 404) = القناة محذوفة بالفعل؛ نكمل تحرير السجلات
            # بنفس خطوات مسار النجاح بدون محاولة حذف ديسكورد ثانية.

            try:
                if tracked:
                    await asyncio.to_thread(
                        room_instances.record_deleted, C.DB_FILE, guild.id, owner_id,
                        cid, instance_attempt)
                elif cleanup_claim is not None:
                    await asyncio.to_thread(
                        room_cleanup.finish, C.DB_FILE, guild.id, reservation_game,
                        cid, owner_id, reservation_nonce, attempt)
                elif manual_attempt is not None:
                    await asyncio.to_thread(
                        room_cleanup.finish, C.DB_FILE, guild.id, reservation_game,
                        cid, owner_id, reservation_nonce, manual_attempt)
                elif reservation_nonce is not None:
                    await asyncio.to_thread(
                        game_room_reservations.record_confirmed_deletion, C.DB_FILE,
                        guild.id, reservation_game, cid, owner_id, reservation_nonce)
                else:
                    runtime._gr_delete_db(cid)
            except (room_instances.RoomInstanceConflict,
                    game_room_reservations.RoomReservationConflict, sqlite3.Error,
                    OSError, ValueError, TypeError):
                if tracked:
                    try:
                        await asyncio.to_thread(
                            room_instances.mark_delete_unknown, C.DB_FILE, guild.id,
                            owner_id, cid, instance_attempt)
                    except (room_instances.RoomInstanceConflict, sqlite3.Error,
                            OSError, ValueError, TypeError):
                        # A confirmed Discord deletion with an unresolved ledger still
                        # retains the existing deleting fence; never unlock by guess.
                        log.exception("Could not finalize confirmed room deletion")
                log.exception("Game room deletion record requires review")
                return False

            runtime._GR_JOIN_ORDER.pop(cid, None)
            runtime._GR_RENAME_TS.pop(cid, None)
            for key in [key for key in list(runtime._GR_KNOCK_CD) if key[1] == cid]:
                runtime._GR_KNOCK_CD.pop(key, None)
            if cleanup_claim is None and room.get("lfg_msg_id") and room.get("lfg_channel_id"):
                lfg_channel = guild.get_channel(room["lfg_channel_id"])
                if isinstance(lfg_channel, discord.TextChannel):
                    try:
                        lfg_message = await lfg_channel.fetch_message(room["lfg_msg_id"])
                        await lfg_message.delete()
                    except (discord.HTTPException, OSError):
                        log.warning("Game room announcement cleanup requires review")
            duration = max(int((runtime.time.time() - room.get("created_at", runtime.time.time())) / 60), 1)
            try:
                await runtime.F.send_after_action_card(guild, room, duration, participants)
            except Exception:
                log.exception("Room operation failed")
            await runtime._send_server_log(
                guild, "🧹 Game Team Room Closed",
                f"**{room.get('emoji', '🎮')} {room.get('game', 'Game')}** "
                f"({room.get('mode', 'general')}) — owner: <@{owner_id}>\n"
                f"Duration: ~{duration} min • Peak: {room.get('peak', 0)} players\nReason: {reason}",
                0x95A5A6,
            )
            return True
        finally:
            runtime._GR_DELETING.discard(cid)

    async def handle_game_join_voice(member: discord.Member, channel: discord.VoiceChannel):
        """Legacy compatibility hook: the gaming lobby is ordinary voice, not a creator."""
        return None


    def invalidate_cleanup_voice_observations(before, after):
        for state in (before, after):
            channel = getattr(state, "channel", None)
            if channel is not None:
                cleanup_observations.pop(getattr(channel, "id", None), None)

    async def _gr_transfer_owner(room: dict, new_owner: discord.Member) -> None:
        """Move the game-room identity while preserving whichever ledger owns it."""
        legacy_guarded = runtime._GAME_ROOM_RESERVATIONS_ENABLED and bool(runtime._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='game_room_cleanup_attempts'").fetchone())
        await asyncio.to_thread(
            room_instances.transfer_owner, C.DB_FILE, room["guild_id"],
            room["channel_id"], room["owner_id"], new_owner.id,
            require_legacy_reservation=legacy_guarded)
        room["owner_id"] = new_owner.id


    async def game_voice_track(member: discord.Member, before, after):
        """تتبع دخول/خروج روومات الألعاب: نقل ملكية تلقائي + عدّاد 60ث للحذف + تحديث الكارت و LFG."""
        invalidate_cleanup_voice_observations(before, after)
        guild = member.guild
        if guild is None or member.bot:
            return
        left_ch = before.channel if before and before.channel else None
        right_ch = after.channel if after and after.channel else None
        if left_ch and right_ch and left_ch.id == right_ch.id:
            return  # mute/deafen فقط — لا تغيير

        now = runtime.time.time()
        # 1) دخول روم لعبة
        if isinstance(right_ch, discord.VoiceChannel):
            room = runtime._gr_row(right_ch.id)
            if room is not None:
                _remember_game_room_join(right_ch.id, member.id, now)
                humans = runtime._gr_humans(right_ch)
                room["joined_ever"] = True
                room["empty_since"] = 0.0
                room["peak"] = max(room["peak"], len(humans))
                runtime._gr_save(room)
                # إذا كانت الروم مقفولة أو Solo أو وصلت للحد الأقصى للعدد ← قفل الشات عن اللي برّه والسماح للي جوه
                if room["locked"] or room["mode"] == "solo" or (room["limit_n"] > 0 and len(humans) >= room["limit_n"]):
                    try:
                        ows = runtime._gr_build_overwrites(
                            guild, room["owner_id"], room["mode"], room["locked"],
                            room["permitted_ids"], room["blocked_ids"],
                            limit_n=room["limit_n"], vc=right_ch)
                        await right_ch.edit(overwrites=ows, reason="game room chat access sync on join")
                    except Exception:
                        log.exception("Room operation failed")
                await runtime._gr_refresh_panel(room, right_ch)
                await runtime._gr_refresh_lfg(room, right_ch)
                await _gr_sync_presence_room(right_ch)

        # 2) خروج من روم لعبة
        if isinstance(left_ch, discord.VoiceChannel):
            room = runtime._gr_row(left_ch.id)
            if room is not None:
                runtime._GR_JOIN_ORDER.get(left_ch.id, {}).pop(member.id, None)
                humans = runtime._gr_humans(left_ch)
                if not humans:
                    # بدء عدّاد الـ 60 ثانية للحذف التلقائي
                    room["empty_since"] = now
                    runtime._gr_save(room)
                    await runtime._gr_refresh_panel(room, left_ch)
                    await runtime._gr_refresh_lfg(room, left_ch)
                    try:
                        await left_ch.send(
                            "⏳ الروم فاضية؛ الحذف التلقائي متوقف للمراجعة | Automatic cleanup disabled.",
                            delete_after=15,
                            allowed_mentions=discord.AllowedMentions.none())
                    except Exception:
                        log.exception("Room operation failed")
                else:
                    # Keep the cross-system one-room lock consistent during owner transfer.
                    owner_changed = False
                    new_owner = None
                    if member.id == room["owner_id"]:
                        order = runtime._GR_JOIN_ORDER.get(left_ch.id, {})
                        for candidate in sorted(humans, key=lambda m: order.get(m.id, float("inf"))):
                            try:
                                await _gr_transfer_owner(room, candidate)
                                runtime._gr_save(room)
                                new_owner = candidate
                                owner_changed = True
                                break
                            except (room_instances.RoomInstanceConflict, sqlite3.Error,
                                    OSError, ValueError, TypeError):
                                log.info("Room owner transfer skipped; candidate already owns or reserves a room")
                    # Sync chat permissions after owner transfer or an occupancy change.
                    if (owner_changed or room["locked"] or room["mode"] == "solo"
                            or (room["limit_n"] > 0 and len(humans) == room["limit_n"] - 1)):
                        try:
                            ows = runtime._gr_build_overwrites(
                                guild, room["owner_id"], room["mode"], room["locked"],
                                room["permitted_ids"], room["blocked_ids"],
                                limit_n=room["limit_n"], vc=left_ch)
                            await left_ch.edit(
                                overwrites=ows,
                                reason="auto-transfer game room owner" if owner_changed else "game room chat access sync on leave")
                        except Exception:
                            log.exception("Room operation failed")
                    if owner_changed and new_owner is not None:
                        try:
                            await left_ch.send(
                                f"👑 انتقلت ملكية الروم تلقائيًا إلى {new_owner.mention} (أقدم لاعب داخل الروم)!")
                        except Exception:
                            log.exception("Room operation failed")
                    await runtime._gr_refresh_panel(room, left_ch)
                    await runtime._gr_refresh_lfg(room, left_ch)
                    await _gr_sync_presence_room(left_ch)


    async def _gr_identity_change_allowed(room: dict, proposed_game: str) -> bool:
        """With reservation mode enabled, do not silently move a room to a new identity."""
        if not runtime._GAME_ROOM_RESERVATIONS_ENABLED:
            return True
        try:
            if "owner_id" in room:
                status = await asyncio.to_thread(
                    room_instances.identity_change_status, C.DB_FILE,
                    room["guild_id"], room["owner_id"], room["channel_id"])
                if status is not None:
                    return status
            current_id = game_room_identity.identify(room.get("game"))
            new_id = game_room_identity.identify(proposed_game)
            if current_id is None or current_id != new_id:
                return False
            reference = await asyncio.to_thread(game_room_reservations.lookup, C.DB_FILE,
                                                room["guild_id"], current_id)
            return (reference is not None and reference[0] == "recorded"
                    and reference[2] == room["channel_id"])
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError,
                room_instances.RoomInstanceConflict):
            return False


    async def game_presence_track(before: discord.Member, after: discord.Member):
        """اكتشاف تغيير اللعبة تلقائيًا وتحديث اسم الروم (مع احترام حد 2/10د وخيار تثبيت الاسم)."""
        if after.bot or after.guild is None:
            return
        if not after.voice or not isinstance(after.voice.channel, discord.VoiceChannel):
            return
        if runtime._gr_detect_member_game(before) == runtime._gr_detect_member_game(after):
            return
        await _gr_sync_presence_room(after.voice.channel)


    async def _gr_sync_presence_room(vc):
        """Update an unpinned room from the activity of its current occupants."""
        room = runtime._gr_row(vc.id)
        if room is None or room["name_pinned"]:
            return
        maj = runtime._gr_majority_game(vc)
        if maj is None:
            return
        new_emoji, new_game = maj
        if new_game == room["game"]:
            return
        if not await runtime._gr_identity_change_allowed(room, new_game):
            return
        ok, _ = runtime._gr_can_rename(vc.id)
        if not ok:
            return  # احترام حد ديسكورد بدون تهنيج
        new_limit = runtime._gr_mode_limit(new_game, room["mode"])
        new_name = runtime._gr_channel_name(new_emoji, new_game, room["mode"])
        edits = {"name": new_name}
        if room["mode"] == "squad" and new_limit != room["limit_n"]:
            edits["user_limit"] = new_limit or None
        try:
            await vc.edit(**edits, reason="تحديث تلقائي لاسم اللعبة")
            runtime._gr_record_rename(vc.id)
        except Exception:  # noqa: BLE001 - preserve legacy Discord failure handling
            return
        room["emoji"] = new_emoji
        room["game"] = new_game
        if room["mode"] == "squad":
            room["limit_n"] = new_limit
        room["status_text"] = runtime._gr_default_status(new_game, room["mode"], room["limit_n"])
        runtime._gr_save(room)
        await runtime._gr_apply_status(vc, room["status_text"])
        await runtime._gr_refresh_panel(room, vc)
        await runtime._gr_refresh_lfg(room, vc)


    async def game_owner_left_guild(member: discord.Member):
        """لو صاحب روم لعبة خرج من السيرفر — ننقل الملكية لأقدم لاعب أو نبدأ عدّاد الحذف."""
        rows = runtime._db.execute(
            "SELECT channel_id FROM game_rooms WHERE guild_id=? AND owner_id=?",
            (member.guild.id, member.id)).fetchall()
        for (cid,) in rows:
            room = runtime._gr_row(cid)
            if room is None:
                continue
            vc = member.guild.get_channel(cid)
            if not isinstance(vc, discord.VoiceChannel):
                if runtime._AUTO_ROOM_CLEANUP_ENABLED:
                    await runtime.delete_game_room(room, reason="الروم محذوفة")
                continue
            humans = runtime._gr_humans(vc)
            if humans:
                order = runtime._GR_JOIN_ORDER.get(cid, {})
                new_owner = None
                for candidate in sorted(humans, key=lambda m: order.get(m.id, float("inf"))):
                    try:
                        await _gr_transfer_owner(room, candidate)
                        runtime._gr_save(room)
                        new_owner = candidate
                        break
                    except (room_instances.RoomInstanceConflict, sqlite3.Error,
                            OSError, ValueError, TypeError):
                        log.info("Guild-leave owner transfer skipped; candidate already owns or reserves a room")
                if new_owner is not None:
                    try:
                        ows = runtime._gr_build_overwrites(
                            member.guild, new_owner.id, room["mode"], room["locked"],
                            room["permitted_ids"], room["blocked_ids"],
                            limit_n=room["limit_n"], vc=vc)
                        await vc.edit(overwrites=ows, reason="owner left guild — guarded auto-transfer")
                        await vc.send(f"👑 انتقلت ملكية الروم تلقائيًا إلى {new_owner.mention}!")
                    except Exception:
                        log.exception("Room operation failed")
                    await runtime._gr_refresh_panel(room, vc)
            else:
                room["empty_since"] = room["empty_since"] or runtime.time.time()
                runtime._gr_save(room)


    async def game_rooms_reconcile(guild: discord.Guild):
        """استعادة حالة روومات الألعاب بعد إعادة تشغيل البوت (نقل الملكية + تنظيف الفاضية)."""
        now = runtime.time.time()
        rows = runtime._db.execute(
            "SELECT channel_id FROM game_rooms WHERE guild_id=?",
            (guild.id,)).fetchall()
        for (cid,) in rows:
            try:
                room = runtime._gr_row(cid)
                if room is None:
                    continue
                vc = guild.get_channel(cid)
                if not isinstance(vc, discord.VoiceChannel):
                    if runtime._AUTO_ROOM_CLEANUP_ENABLED:
                        await runtime.delete_game_room(room, reason="تنظيف بعد إعادة التشغيل")
                    continue
                humans = runtime._gr_humans(vc)
                if humans:
                    for m in humans:
                        _remember_game_room_join(cid, m.id, now, preserve_existing=True)
                    room["empty_since"] = 0.0
                    room["joined_ever"] = True
                    # If the owner left during restart, transfer only after the owner lock moves too.
                    if room["owner_id"] not in {m.id for m in humans}:
                        order = runtime._GR_JOIN_ORDER.get(cid, {})
                        for candidate in sorted(humans, key=lambda m: order.get(m.id, float("inf"))):
                            try:
                                await _gr_transfer_owner(room, candidate)
                                new_owner = candidate
                                break
                            except (room_instances.RoomInstanceConflict, sqlite3.Error,
                                    OSError, ValueError, TypeError):
                                log.info("Restart owner transfer skipped; candidate already owns or reserves a room")
                        else:
                            new_owner = None
                        if new_owner is not None:
                            try:
                                ows = runtime._gr_build_overwrites(
                                    guild, new_owner.id, room["mode"], room["locked"],
                                    room["permitted_ids"], room["blocked_ids"],
                                    limit_n=room["limit_n"], vc=vc)
                                await vc.edit(overwrites=ows, reason="restart — guarded owner transfer")
                            except Exception:
                                log.exception("Room operation failed")
                            try:
                                await vc.send(
                                    f"👑 بعد إعادة تشغيل البوت، انتقلت ملكية الروم تلقائيًا إلى {new_owner.mention}!",
                                    allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False))
                            except Exception:
                                log.exception("Room operation failed")
                    runtime._gr_save(room)
                    await runtime._gr_refresh_panel(room, vc)
                    await runtime._gr_refresh_lfg(room, vc)
                elif room["joined_ever"]:
                    if room["empty_since"] <= 0:
                        room["empty_since"] = now
                        runtime._gr_save(room)
                    elif runtime._AUTO_ROOM_CLEANUP_ENABLED and now - room["empty_since"] >= C.GAME_ROOM_EMPTY_GRACE:
                        await runtime.delete_game_room(room, reason="اتلقت فاضية بعد إعادة التشغيل")
                elif runtime._AUTO_ROOM_CLEANUP_ENABLED and now - room["created_at"] >= C.GAME_ROOM_ABANDON_LIFE:
                    await runtime.delete_game_room(room, reason="اتلقت فاضية بعد إعادة التشغيل")
            except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                print(f"[game-rooms-reconcile] {cid}: {ex}")


    def _gr_btn_cooldown(guild_id: int, user_id: int, sec: float = 3.0) -> float:
        """كولداون خفيف لمنع سبام أزرار إنشاء الروومات وإجهاد البوت."""
        now = runtime.time.time()
        key = (guild_id, user_id)
        last = runtime._GR_BTN_CD.get(key, 0.0)
        if now - last < sec:
            return round(sec - (now - last), 1)
        runtime_cache.bounded_store(runtime._GR_BTN_CD, key, now, max_entries=2048)
        return 0.0


    def _gameroom_mention() -> str:
        """مينشن أمر /gameroom القابل للضغط إن وُجد مُزامَن؛ وإلا الكود النصي."""
        try:
            cmd = runtime.bot.tree.get_command("gameroom")
            cid = getattr(cmd, "command_id", None)
            if cmd is not None and cid:
                return f"</{cmd.qualified_name}:{cid}>"
        except Exception:
            pass
        return "`/gameroom`"


    async def open_team_room_wizard(interaction: discord.Interaction):
        """مدخل إنشاء غرفة الفريق الموحّد — مشترك بين واجهتي game-rooms وhangout-rooms
        (مصدر واحد للحقيقة؛ نفس الحرس والاكتشاف التلقائي والوارد ephemeral)."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        member = interaction.guild.get_member(interaction.user.id) or interaction.user
        if member.bot:
            return await interaction.response.send_message("لأعضاء السيرفر فقط.", ephemeral=True)
        wait = runtime._gr_btn_cooldown(interaction.guild.id, member.id, 3.0)
        if wait > 0:
            return await interaction.response.send_message(
                f"⏳ انتظر {wait}ث قبل المحاولة مرة أخرى.", ephemeral=True)
        verified_role = runtime.get_role(interaction.guild, C.VERIFIED_ROLE)
        if verified_role is None or verified_role not in member.roles:
            return await interaction.response.send_message(
                "⚠️ فعّل عضويتك أولًا قبل إنشاء غرفة فريق.", ephemeral=True)
        detected = runtime._gr_detect_member_game(member)
        game_note = (
            f"\n🤖 تم اكتشاف لعبتك المفتوحة: **{detected[0]} {detected[1]}**."
            if detected else
            "\n💡 اختر لعبة من القائمة أو استخدم الاكتشاف التلقائي."
        )
        embed = C.bidi_fix_embed(discord.Embed(
            title="🎮 Create a team room | إنشاء غرفة فريق",
            description=(
                "**كل غرفة لفريق مستقل.** يمكن إنشاء فرق متعددة للعبة نفسها؛ لكل فريق قناة منفصلة.\n"
                "اختر اللعبة وحجم الفريق واسم القناة (اللعبة أو المالك).\n"
                "السعة تشمل المالك: `Trio (3)` تعني المالك ولاعبين معه؛ جميع الحدود ضمن Discord."
                + game_note
            ),
            color=0x5865F2,
        ))
        await interaction.response.send_message(
            embed=embed, view=runtime.GameCreateWizardView(), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


    async def send_member_rooms_report(interaction: discord.Interaction):
        """تقرير «غرفي النشطة» لصاحب الروم نفسه — ephemeral ويختفي تلقائيًا."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        guild = interaction.guild
        lines: list[str] = []
        smart_rows = runtime._db.execute(
            "SELECT category_id, chat_id, kind, game, limit_n, locked, peak, created_at "
            "FROM smart_rooms WHERE guild_id=? AND owner_id=? ORDER BY created_at DESC LIMIT 10",
            (guild.id, interaction.user.id)).fetchall()
        for cat_id, chat_id, kind, game, limit_n, locked, peak, created_at in smart_rows:
            chat = guild.get_channel(chat_id)
            label = f"{game}" if game else ("سينما" if kind == "cinema" else "تجمّع")
            state = "🔒 مقفولة" if locked else "🔓 مفتوحة"
            lines.append(
                f"🛋️ **{label}** — {chat.mention if chat else f'`{chat_id}`'} • {state} • "
                f"ذروة {peak or 0} • حد {limit_n or 'بلا حدود'}")
        game_rows = runtime._db.execute(
            "SELECT channel_id FROM game_rooms WHERE guild_id=? AND owner_id=? ORDER BY created_at DESC LIMIT 10",
            (guild.id, interaction.user.id)).fetchall()
        for (chan_id,) in game_rows:
            vc = guild.get_channel(chan_id)
            gr = runtime._gr_row(chan_id)
            if gr is None:
                continue
            state = "🔒 مقفولة" if gr["locked"] else "🔓 مفتوحة"
            lines.append(f"🎮 **{vc.name if vc else chan_id}** — {state} • "
                         f"حد {gr['limit_n'] or 'بلا حدود'}")
        if not lines:
            return await interaction.response.send_message(
                "📭 معندكش روم نشطة — اعمل واحدة بزر **«🎮 إنشاء غرفة فريق»** هنا.", ephemeral=True)
        e = C.bidi_fix_embed(discord.Embed(
            title="👥 غرفي النشطة | My active rooms",
            description="\n".join(lines[:14]),
            color=0x9B59B6, timestamp=discord.utils.utcnow()))
        e.set_footer(text="التحكم الكامل من كارت الروم الحي أو زر «👑 لوحة غرفتي» • Private to you")
        await interaction.response.send_message(embed=e, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


    async def send_admin_rooms_report(interaction: discord.Interaction):
        """تقرير شامل لكل رومات السيرفر — للإدارة (L3+) فقط، ephemeral."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        if runtime.staff_level(interaction.user) < 3:
            return await interaction.response.send_message(
                "❌ التقرير ده للمشرف فما فوق (L3+).", ephemeral=True)
        guild = interaction.guild
        lines: list[str] = []
        empty_count = 0
        rows = runtime._db.execute(
            "SELECT category_id, chat_id, owner_id, kind, game, limit_n, locked, peak "
            "FROM smart_rooms WHERE guild_id=? ORDER BY created_at DESC LIMIT 20",
            (guild.id,)).fetchall()
        for cat_id, chat_id, owner_id, kind, game, limit_n, locked, peak in rows:
            chat = guild.get_channel(chat_id)
            owner = guild.get_member(owner_id)
            label = f"{game}" if game else ("سينما" if kind == "cinema" else "تجمّع")
            occupied = any(guild.get_channel(v) and len(guild.get_channel(v).members) > 0
                           for v in runtime._sr_voices(runtime._sr_row(cat_id) or {})) \
                if runtime._sr_row(cat_id) else False
            if not occupied:
                empty_count += 1
            lines.append(
                f"🛋️ **{label}** — {chat.mention if chat else f'`{chat_id}`'} • "
                f"👑 {owner.mention if owner else f'`{owner_id}`'} • "
                f"{'🔒' if locked else '🔓'} • ذروة {peak or 0}")
        game_rows = runtime._db.execute(
            "SELECT channel_id, owner_id FROM game_rooms WHERE guild_id=? ORDER BY created_at DESC LIMIT 20",
            (guild.id,)).fetchall()
        for chan_id, owner_id in game_rows:
            vc = guild.get_channel(chan_id)
            owner = guild.get_member(owner_id)
            if vc is not None and len(vc.members) == 0:
                empty_count += 1
            lines.append(
                f"🎮 **{vc.name if vc else chan_id}** — 👑 "
                f"{owner.mention if owner else f'`{owner_id}`'} • "
                f"{len(vc.members) if vc else 0} داخلين")
        if not lines:
            return await interaction.response.send_message(
                "📭 مفيش أي روم مسجّلة حاليًا.", ephemeral=True)
        e = C.bidi_fix_embed(discord.Embed(
            title="📊 تقرير الرومات | Rooms report",
            description="\n".join(lines[:18]),
            color=0xE67E22, timestamp=discord.utils.utcnow()))
        e.add_field(name="⚠️ فاضية تمامًا",
                    value=f"{empty_count} روم — راجعها للحذف اليدوي من «🗑️ حذف روم»",
                    inline=False)
        e.set_footer(text="للإدارة L3+ فقط • Staff only — ephemeral")
        await interaction.response.send_message(embed=e, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


    class GameHubPanelView(_SafeView):
        """Single persistent entry panel for creating independent team rooms."""
        def __init__(self):
            super().__init__(timeout=None)

        async def _open_create_wizard(self, interaction: discord.Interaction):
            await open_team_room_wizard(interaction)

        @discord.ui.button(label="🎮 Create team room | إنشاء غرفة فريق",
                           style=discord.ButtonStyle.success, custom_id="ghub_create")
        async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._open_create_wizard(interaction)

        @discord.ui.button(label="⚡ Auto-detect game | اكتشف اللعبة",
                           style=discord.ButtonStyle.primary, custom_id="ghub_autodetect")
        async def autodetect_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            # Kept for old persistent messages; it opens the same wizard and never creates directly.
            await self._open_create_wizard(interaction)

        @discord.ui.button(label="🔔 استئذان للدخول | Knock",
                           style=discord.ButtonStyle.secondary, custom_id="ghub_knock")
        async def knock_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            rows = runtime._db.execute(
                "SELECT channel_id FROM game_rooms WHERE guild_id=?",
                (interaction.guild.id,)).fetchall()
            opts = []
            truncated_knock_list = False
            # إصلاح L11: نوقف الفحص عند حد العرض (25) — استعلام كل روم يبقى للروومات المعروضة فقط
            for (cid,) in rows:
                if len(opts) >= ROOM_KNOCK_LIST_LIMIT:
                    truncated_knock_list = True
                    break
                room = runtime._gr_row(cid)
                if not room:
                    continue
                vc = interaction.guild.get_channel(cid)
                if not isinstance(vc, discord.VoiceChannel):
                    continue
                if room["owner_id"] == interaction.user.id:
                    continue
                humans = runtime._gr_humans(vc)
                if any(m.id == interaction.user.id for m in humans):
                    continue
                # نعرض الروومات المقفولة أو Solo أو الممتلئة (ما عدا اللي معاه إذن دخول بالفعل لو فيها مكان)
                is_full = room["limit_n"] > 0 and len(humans) >= room["limit_n"]
                if interaction.user.id in room["permitted_ids"] and not is_full:
                    continue
                is_closed = room["locked"] or room["mode"] == "solo" or is_full
                if is_closed:
                    _m_icon, m_en, _, _, _ = runtime._gr_mode_meta(room["mode"])
                    opts.append(discord.SelectOption(
                        label=f"{room['game']} ({m_en})"[:100],
                        value=str(cid),
                        emoji=room["emoji"] if len(room["emoji"]) <= 2 else "🎮",
                        description=f"عدد اللاعبين: {len(humans)}/{room['limit_n'] or '∞'}"))
            if not opts:
                return await interaction.response.send_message(
                    "🔓 مفيش روومات مقفولة حاليًا — كل الروومات الموجودة مفتوحة تقدر تدخلها مباشرة!",
                    ephemeral=True)
            # إصلاح L8: عند اقتطاع القائمة عند 25 خيارًا نُظهر ذلك بوضوح
            truncation_note = " (تم عرض أول 25 طلب)" if truncated_knock_list else ""
            await interaction.response.send_message(
                f"🔔 اختار الروم اللي عايز تستأذن تدخلها:{truncation_note}",
                view=runtime.GameKnockPickView(opts[:ROOM_KNOCK_LIST_LIMIT]), ephemeral=True)

        @discord.ui.button(label="👥 غرفي النشطة | My rooms",
                           style=discord.ButtonStyle.secondary, custom_id="ghub_my_rooms", row=1)
        async def my_rooms_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await send_member_rooms_report(interaction)

        @discord.ui.button(label="🧭 دليل الروومات | How it works",
                           style=discord.ButtonStyle.secondary, custom_id="ghub_howto", row=1)
        async def howto_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            e = C.bidi_fix_embed(discord.Embed(
                title="🧭 إزاي بتشتغل الروومات؟ | Rooms guide",
                description=C.bilingual_text(
                    "**1️⃣ إنشاء:** زر **«🎮 إنشاء غرفة فريق»** ← اختار اللعبة والحجم والاسم.\n"
                    "**2️⃣ الروم تتعمل:** فويس + شات خاصين بيك في قسم اللعبة، وكارت حي في "
                    "`🏠・hangout-rooms` بيتحدث لوحده بالأعضاء والذروة.\n"
                    "**3️⃣ التحكم:** أزرار الروم المدمجة (قفل/اسم/حجم/طرد/تسليم/حذف) من شات الفويس، "
                    "أو زر «👑 لوحة غرفتي» من الروم الرئيسية.\n"
                    "**4️⃣ استئذان:** الروم مقفولة؟ زر «🔔 استئذان للدخول» وصاحب الروم يوافق.\n"
                    "**5️⃣ الحذف:** الروم الفاضية بتتنبه لمراجعة يدوية — التنظيف التلقائي متوقف للسلامة.",
                    "**1. Create:** press **Create team room** → pick game, size, name.\n"
                    "**2. Room ready:** dedicated voice + chat in the game section, with a live card in hangout-rooms.\n"
                    "**3. Control:** built-in room buttons from the voice chat, or the My-room-panel button.\n"
                    "**4. Knock:** locked room? Press Knock and wait for the owner.\n"
                    "**5. Cleanup:** empty rooms are flagged for manual review — auto cleanup stays off.",
                ),
                color=0x5865F2))
            e.set_footer(text="كل نتيجة تظهر لك وحدك وتختفي تلقائيًا • Private and auto-vanishing")
            await interaction.response.send_message(embed=e, ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())


    class HangoutHubView(_SafeView):
        """واجهة الروومات الترفيهية الثابتة — نمط لوحة التحكم الكاملة (كل النتائج ephemeral)."""
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="👑 لوحة غرفتي | My room panel",
                           style=discord.ButtonStyle.primary, custom_id="hh_my_panel")
        async def my_panel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            guild = interaction.guild
            row = runtime._db.execute(
                "SELECT category_id FROM smart_rooms WHERE guild_id=? AND owner_id=? "
                "ORDER BY created_at DESC LIMIT 1",
                (guild.id, interaction.user.id)).fetchone()
            if row is not None:
                room = runtime._sr_row(row[0])
                if room is not None:
                    return await interaction.response.send_message(
                        embed=runtime._sr_panel_embed(room),
                        view=runtime.SmartOwnerPanelView(room["category_id"]), ephemeral=True)
            grow = runtime._db.execute(
                "SELECT channel_id FROM game_rooms WHERE guild_id=? AND owner_id=? LIMIT 1",
                (guild.id, interaction.user.id)).fetchone()
            if grow is not None:
                gr = runtime._gr_row(grow[0])
                vc = guild.get_channel(grow[0])
                if gr is not None and isinstance(vc, discord.VoiceChannel):
                    return await interaction.response.send_message(
                        content=("📍 روم اللعبة بتاعتك: " + vc.mention +
                                 " — الأزرار المدمجة من شات الروم، أو "
                                 f"{_gameroom_mention()} للفتح في أي وقت."),
                        embed=runtime._gr_panel_embed(gr, vc), ephemeral=True)
            return await interaction.response.send_message(
                "📭 معندكش روم نشطة — اعمل واحدة بزر **«🎮 إنشاء غرفة فريق»** تحت.", ephemeral=True)

        @discord.ui.button(label="🎮 إنشاء غرفة فريق | Create room",
                           style=discord.ButtonStyle.success, custom_id="hh_create")
        async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await open_team_room_wizard(interaction)

        @discord.ui.button(label="👥 غرفي النشطة | My rooms",
                           style=discord.ButtonStyle.secondary, custom_id="hh_my_rooms")
        async def my_rooms_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await send_member_rooms_report(interaction)

        @discord.ui.button(label="🧭 إزاي بتشتغل؟ | How it works",
                           style=discord.ButtonStyle.secondary, custom_id="hh_howto")
        async def howto_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            e = C.bidi_fix_embed(discord.Embed(
                title="🧭 إزاي بتشتغل الروومات الترفيهية؟",
                description=C.bilingual_text(
                    "**1️⃣ الإنشاء موحّد:** من زر «🎮 إنشاء غرفة فريق» هنا أو من `🎮・game-rooms`.\n"
                    "**2️⃣ الكارت الحي:** كل روم تتعمل ينزل كارتها هنا بيتحدث تلقائيًا بالأعضاء والذروة.\n"
                    "**3️⃣ التحكم:** زر «👑 لوحة غرفتي» هنا يفتح لك لوحة قفل/اسم/حد/طرد/تسليم/حذف فورًا.\n"
                    "**4️⃣ سينما 🎬:** اعرض فيلم أو بث للجميع في روم السينما — التحكم بنفس اللوحة.\n"
                    "**5️⃣ للإدارة:** إنشاء/تعديل/حذف أي روم من `🛠️・manage-rooms` (L3+).",
                    "**1. One unified creation entry.** **2. Live cards** appear here and self-update.\n"
                    "**3. My-room-panel** button opens full controls instantly. **4. Cinema** watch-together rooms.\n"
                    "**5. Staff** manage all rooms from manage-rooms.",
                ),
                color=0x9B59B6))
            e.set_footer(text="كل نتيجة تظهر لك وحدك وتختفي تلقائيًا • Private and auto-vanishing")
            await interaction.response.send_message(embed=e, ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())


    class GameNameInputModal(_SafeModal, title="Choose another game"):
        game_name = discord.ui.Label(
            text="Game name",
            component=discord.ui.TextInput(max_length=32, required=True),
        )

        def __init__(self, wizard):
            super().__init__()
            self.wizard = wizard

        async def on_submit(self, interaction: discord.Interaction):
            value = str(self.game_name.component.value or "").strip()
            if (not value or runtime.profanity_hit(value) is not None
                    or runtime._has_blocked_link(value)):
                return await interaction.response.send_message(
                    "اسم اللعبة غير صالح؛ لم نغيّر الغرفة.", ephemeral=True)
            self.wizard.game_choice = ("🎮", value[:32])
            await interaction.response.send_message(
                f"✅ تم اختيار اللعبة **{value[:32]}**. اختر حجم الفريق والاسم من القائمة.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class GameCreateWizardView(_SafeView):
        """One-room wizard: game, team cap, and game/owner-based channel name."""
        def __init__(self):
            super().__init__(timeout=120)
            self.game_choice = None
            self.name_style = "game"
            game_options = [discord.SelectOption(
                label="Auto-detect current game", value="auto",
                description="Uses Discord activity, if available")]
            game_options.append(discord.SelectOption(
                label="Other game…", value="other", description="Enter a game name"))
            game_select = discord.ui.Select(
                placeholder="1) Choose a game (default: auto-detect)",
                options=game_options, custom_id="grw_game", row=0)
            game_select.callback = self._pick_game
            self.add_item(game_select)

            name_select = discord.ui.Select(
                placeholder="2) Name the room after the game or its owner",
                options=[
                    discord.SelectOption(label="Game name", value="game", default=True),
                    discord.SelectOption(label="My name", value="owner"),
                ],
                custom_id="grw_name_style", row=1)
            name_select.callback = self._pick_name_style
            self.add_item(name_select)

        async def _pick_game(self, interaction: discord.Interaction):
            value = (interaction.data or {}).get("values", ["auto"])[0]
            if value == "other":
                return await interaction.response.send_modal(GameNameInputModal(self))
            if value == "auto":
                self.game_choice = None
            else:
                self.game_choice = None
            await interaction.response.defer(ephemeral=True)

        async def _pick_name_style(self, interaction: discord.Interaction):
            value = (interaction.data or {}).get("values", ["game"])[0]
            self.name_style = value if value in ("game", "owner") else "game"
            await interaction.response.defer(ephemeral=True)

        async def _spawn(self, interaction: discord.Interaction, mode: str):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            member = interaction.guild.get_member(interaction.user.id) or interaction.user
            verified_role = runtime.get_role(interaction.guild, C.VERIFIED_ROLE)
            if (member.bot or verified_role is None or verified_role not in member.roles):
                return await interaction.response.send_message(
                    "⚠️ فعّل عضويتك أولًا قبل إنشاء غرفة فريق.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            current_voice = getattr(getattr(member, "voice", None), "channel", None)
            selected = self.game_choice or (
                runtime._gr_majority_game(current_voice) if current_voice is not None else None)
            if selected:
                game_emoji, game_name = selected
            else:
                game_emoji, game_name = "🎮", "Gamer"
            # إصلاح L7: الإعدادات المحفوظة من آخر إنشاء (_gr_save_preset) بقت بتتقري فعلًا —
            # نفس اللعبة بتعيد استخدام حالة الفويس اللي ضبطها المالك آخر مرة؛
            # أي فشل قراءة يرجع للحالة الافتراضية بدون تعطيل الإنشاء.
            try:
                preset = runtime._gr_get_preset(interaction.guild.id, member.id) or {}
            except sqlite3.Error:
                log.warning("Room preset lookup unavailable; default status will be used")
                preset = {}
            custom_status = str(preset.get("status_text") or "") \
                if preset.get("game") == game_name else ""
            room, error = await runtime.create_game_room(
                interaction.guild, member, game_name, game_emoji, mode,
                custom_status=custom_status, auto_move=True, name_style=self.name_style)
            if error:
                self.stop()
                return await interaction.followup.send(error, ephemeral=True)
            voice = interaction.guild.get_channel(room["channel_id"])
            _icon, mode_name, _, _, _ = runtime._gr_mode_meta(room["mode"])
            owner_named = self.name_style == "owner"
            name_description = "اسم المالك" if owner_named else "اسم اللعبة"
            await interaction.followup.send(
                C.bidi_fix(
                    f"✅ اتعملت غرفة فريق مستقلة: {voice.mention if voice else room['game']}\n"
                    f"🎮 اللعبة: **{room['emoji']} {room['game']}** • الوضع: **{mode_name}**\n"
                    f"👥 السعة تشمل المالك: **{room['limit_n']}** • اسم القناة حسب: **{name_description}**.\n"
                    "الفرق الأخرى تستطيع إنشاء غرف مستقلة للعبة نفسها."),
                ephemeral=True)
            self.stop()

        @discord.ui.button(label="🌐 General (game team size)", style=discord.ButtonStyle.secondary,
                           custom_id="grw_mode_general", row=2)
        async def m_general(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._spawn(interaction, "general")

        @discord.ui.button(label="⚔️ Squad (game size)", style=discord.ButtonStyle.success,
                           custom_id="grw_mode_squad", row=2)
        async def m_squad(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._spawn(interaction, "squad")

        @discord.ui.button(label="🔺 Trio (3)", style=discord.ButtonStyle.primary,
                           custom_id="grw_mode_trio", row=2)
        async def m_trio(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._spawn(interaction, "trio")

        @discord.ui.button(label="✌️ Duo (2)", style=discord.ButtonStyle.primary,
                           custom_id="grw_mode_duo", row=2)
        async def m_duo(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._spawn(interaction, "duo")

        @discord.ui.button(label="🧍 Solo (1)", style=discord.ButtonStyle.danger,
                           custom_id="grw_mode_solo", row=2)
        async def m_solo(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._spawn(interaction, "solo")


    class GameKnockPickView(_SafeView):
        """اختيار روم لإرسال طلب استئذان (مع كولداون ضد السبام)."""
        def __init__(self, options: list):
            super().__init__(timeout=60)
            sel = discord.ui.Select(
                placeholder="🔔 اختار الروم للاستئذان",
                options=options, custom_id="grk_pick")
            sel.callback = self._pick
            self.add_item(sel)

        async def _pick(self, interaction: discord.Interaction):
            cid = int((interaction.data or {}).get("values", ["0"])[0])
            room = runtime._gr_row(cid)
            if room is None or interaction.guild is None:
                return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
            uid = interaction.user.id
            if uid in room["blocked_ids"]:
                return await interaction.response.send_message(
                    "🚫 غير مسموح لك بطلب دخول الروم دي.", ephemeral=True)
            now = runtime.time.time()
            cd_key = (uid, cid)
            last = runtime._GR_KNOCK_CD.get(cd_key, 0)
            if now - last < C.GAME_ROOM_KNOCK_COOLDOWN:
                wait = int(C.GAME_ROOM_KNOCK_COOLDOWN - (now - last)) + 1
                return await interaction.response.send_message(
                    f"⏳ استنى {wait} ثانية قبل ما تطلب دخول الروم دي تاني.", ephemeral=True)
            vc = interaction.guild.get_channel(cid)
            if not isinstance(vc, discord.VoiceChannel):
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            runtime_cache.bounded_store(runtime._GR_KNOCK_CD, cd_key, now, max_entries=1024)
            await interaction.response.defer(ephemeral=True)
            e = discord.Embed(
                title="🔔 طلب استئذان للدخول | Knock Request",
                description=(
                    f"{interaction.user.mention} يطلب إذن دخول الروم.\n"
                    f"المالك <@{room['owner_id']}>: اضغط **✅ قبول** للسماح له بالدخول فورًا."),
                color=0xF1C40F, timestamp=discord.utils.utcnow())
            e.set_footer(text=f"knock:{uid}")
            try:
                await vc.send(
                    content=f"<@{room['owner_id']}>",
                    embed=e, view=runtime.GameKnockApproveView())
            except Exception:  # noqa: BLE001 - send outcome uncertain (may have arrived)
                # [إصلاح البند 8 + 16] نتيجة الإرسال غير محسومة: الطلب قد يكون وصل
                # فعلًا — لا نؤكد الفشل ولا نعيد المحاولة عمياء، ونظهر رسالة محدودة.
                log.exception("Knock request send outcome uncertain")
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد إرسال طلب الاستئذان — قد يكون وصل فعلًا. "
                    "راجع الروم قبل إعادة المحاولة. | Knock outcome uncertain; check the room before retrying.",
                    ephemeral=True)
            await interaction.followup.send(
                f"🔔 تم إرسال طلب الاستئذان إلى صاحب الروم {vc.mention}!",
                ephemeral=True)
            self.stop()


    class GameKnockApproveView(_SafeView):
        """أزرار قبول/رفض طلب الاستئذان داخل شات الروم (تعمل حتى بعد restart)."""
        def __init__(self):
            super().__init__(timeout=None)

        def _requester_id(self, interaction: discord.Interaction) -> int:
            try:
                ft = interaction.message.embeds[0].footer.text or ""
                m = runtime.re.search(r"knock:(\d+)", ft)
                return int(m.group(1)) if m else 0
            except Exception:  # noqa: BLE001 - preserve legacy Discord failure handling
                return 0

        async def _handle(self, interaction: discord.Interaction, approve: bool):
            vc = interaction.channel
            if not isinstance(vc, discord.VoiceChannel) or interaction.guild is None:
                return await interaction.response.send_message("❌ الروم غير صالحة.", ephemeral=True)
            room = runtime._gr_row(vc.id)
            if room is None:
                return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
            req_id = self._requester_id(interaction)
            if not req_id:
                return await interaction.response.send_message("❌ مقدرتش أحدّد صاحب الطلب.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            req_member = interaction.guild.get_member(req_id)
            if approve:
                if req_id not in room["permitted_ids"]:
                    room["permitted_ids"].append(req_id)
                if req_id in room["blocked_ids"]:
                    room["blocked_ids"].remove(req_id)
                # لو الروم Solo أو ممتلئة: نرفع user_limit تلقائيًا +1 عشان المقبول يقدر يدخل بدون خطأ Channel is full
                # إصلاح H11: التوسيع فقط لو الطلب لسه معلق، وبسقف حد الوضع نفسه — لا تجاوز الحد أبدًا
                request_pending = True
                try:
                    request_pending = not str(
                        getattr(interaction.message, "content", "") or "").startswith(("✅", "❌"))
                except Exception:  # noqa: BLE001 - preserve legacy Discord failure handling
                    request_pending = True
                humans_now = runtime._gr_humans(vc)
                expanded_note = ""
                cap_note = ""
                if (room["limit_n"] > 0 and len(humans_now) >= room["limit_n"]
                        and request_pending):
                    mode_cap = runtime._gr_mode_limit(room.get("game", ""), room["mode"])
                    if room["limit_n"] >= mode_cap:
                        cap_note = " — الحد الأقصى للوضع ده وصل"
                    else:
                        room["limit_n"] = min(room["limit_n"] + 1, mode_cap)
                        expanded_note = f" (تم توسيع السعة تلقائيًا إلى `{room['limit_n']}`)"
                runtime._gr_save(room)
                try:
                    ows = runtime._gr_build_overwrites(
                        interaction.guild, room["owner_id"], room["mode"], room["locked"],
                        room["permitted_ids"], room["blocked_ids"],
                        limit_n=room["limit_n"], vc=vc)
                    await vc.edit(user_limit=room["limit_n"], overwrites=ows, reason="knock approved")
                except Exception:
                    log.exception("Room operation failed")
                await runtime._gr_refresh_panel(room, vc)
                await runtime._gr_refresh_lfg(room, vc)
                moved_note = ""
                if req_member and req_member.voice and req_member.voice.channel is not None:
                    try:
                        await req_member.move_to(vc, reason="knock approved — moved in")
                        moved_note = " وتم نقله للروم!"
                    except Exception:
                        log.exception("Room operation failed")
                try:
                    await interaction.message.edit(
                        content=f"✅ تم قبول <@{req_id}> بواسطة {interaction.user.mention}{moved_note}{expanded_note}",
                        view=None)
                except Exception:
                    log.exception("Room operation failed")
                await interaction.followup.send(
                    f"✅ تم السماح لـ <@{req_id}> بالدخول{expanded_note}{cap_note}.", ephemeral=True)
            else:
                try:
                    await interaction.message.edit(
                        content=f"❌ تم رفض طلب <@{req_id}> بواسطة {interaction.user.mention}.",
                        view=None)
                except Exception:
                    log.exception("Room operation failed")
                await interaction.followup.send("❌ تم رفض الطلب.", ephemeral=True)

        @discord.ui.button(label="✅ قبول وإدخال | Accept",
                           style=discord.ButtonStyle.success, custom_id="grk_accept")
        async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._handle(interaction, True)

        @discord.ui.button(label="❌ رفض | Deny",
                           style=discord.ButtonStyle.danger, custom_id="grk_deny")
        async def deny(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._handle(interaction, False)


    @app_commands.command(name="lfg_interest", description="🎮 اشترك أو ألغِ إشعارات لعبة | LFG preferences")
    @app_commands.guild_only()
    @app_commands.describe(game="معرّف لعبة معروف | Game ID", enabled="اشتراك أو إلغاء | Opt in or out")
    async def lfg_interest_cmd(interaction: discord.Interaction, game: str, enabled: bool):
        if not C.LFG_NOTIFICATIONS_ENABLED and enabled:
            return await interaction.response.send_message("⚠️ الإشعارات معطّلة | Notifications disabled.", ephemeral=True)
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("❌ للسيرفر فقط | Server only.", ephemeral=True)
        if game not in game_room_identity.known_ids():
            return await interaction.response.send_message("❌ لعبة غير معروفة | Unknown game.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            await asyncio.to_thread(content_game_preferences.set_lfg_interest, C.DB_FILE,
                                    interaction.guild.id, interaction.user.id, game, enabled)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            log.warning("LFG preference unavailable or outcome uncertain")
            return await interaction.followup.send("⚠️ الإعداد غير متاح | Preference unavailable.",
                                                   ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.followup.send("✅ تم تحديث اشتراكك | Preference updated.",
                                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class GameRoomDeleteConfirmView(_SafeView):
        """One-shot confirmation; stale clicks cannot delete a transferred/deleted room."""
        def __init__(self, guild_id: int, channel_id: int, requester_id: int):
            super().__init__(timeout=60)
            self.guild_id, self.channel_id, self.requester_id = guild_id, channel_id, requester_id
            self.used = False

        async def interaction_check(self, interaction: discord.Interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or getattr(interaction.user, "id", None) != self.requester_id):
                await interaction.response.send_message(
                    "❌ هذا التأكيد ليس لك أو للسيرفر الحالي.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="🗑️ تأكيد إغلاق الغرفة", style=discord.ButtonStyle.danger)
        async def confirm_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
            if self.used:
                return await interaction.response.send_message(
                    "⚠️ استُخدم التأكيد بالفعل.", ephemeral=True)
            if (interaction.guild is None or interaction.guild.id != self.guild_id
                    or not isinstance(interaction.user, discord.Member)):
                return await interaction.response.send_message("❌ تأكيد غير صالح.", ephemeral=True)
            room = runtime._gr_row(self.channel_id)
            if (room is None or room["guild_id"] != self.guild_id
                    or (interaction.user.id != room["owner_id"]
                        and runtime.staff_level(interaction.user) < 3)):
                return await interaction.response.send_message(
                    "⚠️ تغيّر المالك أو حالة الغرفة؛ لم نحذف شيئًا.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.used = True
            super().stop()
            await interaction.response.defer(ephemeral=True, thinking=True)
            deleted = await runtime.delete_game_room(
                room, reason=f"Manual closure confirmed by {interaction.user.id}")
            text = (
                "✅ أكد Discord حذف القناة، واكتمل تحرير قيد المالك."
                if deleted else
                "⚠️ لم يتأكد الإغلاق؛ احتفظنا بقيد المالك ولم نحاول الحذف مجددًا. راجع الإدارة."
            )
            await interaction.followup.send(
                text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="إلغاء | Cancel", style=discord.ButtonStyle.secondary)
        async def cancel_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
            if self.used:
                return await interaction.response.send_message(
                    "⚠️ انتهى التأكيد.", ephemeral=True)
            self.used = True
            super().stop()
            await interaction.response.send_message(
                "تم الإلغاء؛ لم نحذف الغرفة | Cancelled; no deletion attempted.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class GameRoomPanelView(_SafeView):
        """لوحة تحكم الروم الصوتي المدمجة — صفين فقط (4 أزرار أساسية + قائمة منسدلة لباقي الأدوات)."""
        def __init__(self):
            super().__init__(timeout=None)

        async def _check_owner(self, interaction: discord.Interaction):
            vc = interaction.channel
            if not isinstance(vc, discord.VoiceChannel) or interaction.guild is None:
                await interaction.response.send_message("❌ الروم غير صالحة.", ephemeral=True)
                return None, None
            room = runtime._gr_row(vc.id)
            if room is None:
                await interaction.response.send_message("❌ الروم دي مش مسجّلة.", ephemeral=True)
                return None, None
            if interaction.user.id != room["owner_id"] and runtime.staff_level(interaction.user) < 3:
                await interaction.response.send_message(
                    f"❌ التحكم لصاحب الروم أو الإدارة فقط.\n"
                    f"🔔 لو عايز تستأذن للدخول، اضغط **«🔔 استئذان للدخول | Knock»** في `{C.CH_GAME_PLAY}`.",
                    ephemeral=True)
                return None, None
            return vc, room

        @discord.ui.button(label="🔒 قفل/فتح", style=discord.ButtonStyle.secondary,
                           custom_id="grp_lock", row=0)
        async def lock_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            vc, room = await self._check_owner(interaction)
            if room is None:
                return
            await interaction.response.defer(ephemeral=True)
            room["locked"] = not room["locked"]
            if not room["locked"] and room["mode"] == "solo":
                room["mode"] = "duo"
                room["limit_n"] = 2
            runtime._gr_save(room)
            ows = runtime._gr_build_overwrites(
                interaction.guild, room["owner_id"], room["mode"], room["locked"],
                room["permitted_ids"], room["blocked_ids"],
                limit_n=room["limit_n"], vc=vc)
            try:
                await vc.edit(overwrites=ows, user_limit=room["limit_n"] or None,
                              reason="game room lock toggle")
            except Exception:
                log.exception("Room operation failed")
            await runtime._gr_refresh_panel(room, vc)
            await interaction.followup.send(
                "🔒 اتقفلت الروم — الدخول بالاستئذان (Knock) أو السماح (Permit) فقط."
                if room["locked"] else "🔓 اتفتحت الروم للجميع.", ephemeral=True)

        @discord.ui.button(label="🔄 الوضع", style=discord.ButtonStyle.primary,
                           custom_id="grp_mode", row=0)
        async def mode_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            vc, room = await self._check_owner(interaction)
            if room is None:
                return
            await interaction.response.send_message(
                f"🔄 اختار الوضع الجديد لروم **{room['emoji']} {room['game']}** (تبديل لحظي):",
                view=runtime.GameModeSwitchView(vc.id), ephemeral=True)

        @discord.ui.button(label="📣 نادي لاعبين", style=discord.ButtonStyle.success,
                           custom_id="grp_call", row=0)
        async def call_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            vc, room = await self._check_owner(interaction)
            if room is None:
                return
            guild = interaction.guild
            humans = runtime._gr_humans(vc)
            cap = room["limit_n"]
            if room["locked"] or room["mode"] == "solo":
                return await interaction.response.send_message(
                    "❌ الروم مقفولة أو Solo — افتحها الأول عشان تنادي لاعبين.", ephemeral=True)
            if cap > 0 and len(humans) >= cap:
                return await interaction.response.send_message(
                    f"✅ السكواد مكتمل بالفعل (`{len(humans)}/{cap}`)!", ephemeral=True)
            now = runtime.time.time()
            cd_key = (guild.id, interaction.user.id)
            last = runtime._GR_CALL_CD.get(cd_key, 0.0)
            if now - last < C.GAME_ROOM_CALL_COOLDOWN and runtime.staff_level(interaction.user) < 3:
                remain = int(C.GAME_ROOM_CALL_COOLDOWN - (now - last)) + 1
                mins, secs = divmod(remain, 60)
                wait_txt = f"{mins} دقيقة و {secs} ثانية" if mins else f"{secs} ثانية"
                return await interaction.response.send_message(
                    f"⏳ كولداون نداء السكواد شغّال (كل {C.GAME_ROOM_CALL_COOLDOWN // 60} دقائق) — "
                    f"جرّب تاني بعد **{wait_txt}**.", ephemeral=True)

            target_ch = runtime.find_text_channel(guild, C.GAM_CHAT)
            if target_ch is None:
                return await interaction.response.send_message(
                    f"❌ روم {C.GAM_CHAT} مش موجود — شغّل `/setup`.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)

            # No role, user or everyone pings; the private opt-in flow is separate.
            allowed = discord.AllowedMentions.none()

            # حذف الكارت القديم لو موجود عشان ما تتكدسش الإعلانات لنفس الروم
            if room["lfg_msg_id"] and room["lfg_channel_id"]:
                old_ch = guild.get_channel(room["lfg_channel_id"])
                if isinstance(old_ch, discord.TextChannel):
                    try:
                        old_m = await old_ch.fetch_message(room["lfg_msg_id"])
                        await old_m.delete()
                    except Exception:
                        log.exception("Room operation failed")

            _m_icon, m_en, _, _, _ = runtime._gr_mode_meta(room["mode"])
            need = max(cap - len(humans), 0) if cap else 0
            need_txt = f"محتاجين **+{need}**" if cap else "مفتوح للجميع"
            names = "، ".join(m.display_name for m in humans[:10]) or interaction.user.display_name
            e = discord.Embed(
                title=f"📣 {room['emoji']} {C.beautify_en(room['game'])} ｜ {m_en} — {need_txt}"[:256],
                description=(
                    f"👑 **القائد:** <@{room['owner_id']}>\n"
                    f"🔊 **ادخل مباشرة:** {vc.mention} (`{len(humans)}/{cap or '∞'}`)\n"
                    f"👥 **داخل الروم:** {names}\n"
                    + (f"💬 **الحالة:** `{room['status_text']}`\n" if room["status_text"] else "")
                    + "-# ✦ يتحدّث تلقائيًا ويُحذف فور إغلاق الروم • Auto-Updates & Auto-Cleans"),
                color=0x2ECC71, timestamp=discord.utils.utcnow())
            try:
                sent = await target_ch.send(
                    content=None,
                    embed=e, allowed_mentions=allowed)
            except Exception:  # noqa: BLE001 - send outcome uncertain (may have arrived)
                # [إصلاح البند 7 + 16] نتيجة النشر غير محسومة: النداء قد يكون وصل
                # فعلًا — لا نؤكد الفشل ولا نعيد المحاولة عمياء لتجنب النداء المكرر.
                log.exception("LFG callout send outcome uncertain")
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد نشر النداء — قد يكون وصل فعلًا. "
                    "راجع القناة قبل إعادة المحاولة عشان ما يتعملش نداء مكرر. "
                    "| Callout outcome uncertain; check the channel before retrying.",
                    ephemeral=True)

            room["lfg_msg_id"] = sent.id
            room["lfg_channel_id"] = target_ch.id
            try:
                runtime._gr_save(room)
            except Exception:
                # [إصلاح البند 7] النداء نُشر فعلًا لكن المرجع ما اتحفظش:
                # نتحدث بصدق — التحديث/الحذف التلقائي مش هيشتغل على النداء ده.
                log.exception("LFG callout published but reference save failed")
                runtime_cache.bounded_store(runtime._GR_CALL_CD, cd_key, now, max_entries=1024)
                return await interaction.followup.send(
                    f"📣 النداء **اتنشر فعلًا** في {target_ch.mention} لكن تعذّر حفظ مرجعه — "
                    "التحديث والحذف التلقائي مش هيشتغل عليه. "
                    "| Callout published but its reference could not be saved.",
                    ephemeral=True)
            runtime_cache.bounded_store(runtime._GR_CALL_CD, cd_key, now, max_entries=1024)
            await interaction.followup.send(
                f"📣 تم نشر نداء السكواد في {target_ch.mention}! "
                f"(سيتحدّث تلقائيًا ويُحذف فور إغلاق الروم — النداء التالي بعد {C.GAME_ROOM_CALL_COOLDOWN // 60} دقائق).",
                ephemeral=True)

        @discord.ui.button(label="🗑️ إغلاق", style=discord.ButtonStyle.danger,
                           custom_id="grp_delete", row=0)
        async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            vc, room = await self._check_owner(interaction)
            if room is None:
                return
            await interaction.response.send_message(
                f"⚠️ ستُحذف قناة الفريق <#{vc.id}>. لا يُفك قيد المالك إلا بعد تأكيد Discord. "
                "إذا كانت النتيجة مجهولة فستبقى الغرفة محجوزة للمراجعة. هل تريد المتابعة؟",
                view=runtime.GameRoomDeleteConfirmView(
                    interaction.guild.id, vc.id, interaction.user.id),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🔔 مهتمين | Notify Interested", style=discord.ButtonStyle.secondary,
                           custom_id="grp_notify_interested", row=2)
        async def notify_interested(self, interaction: discord.Interaction, button: discord.ui.Button):
            if not C.LFG_NOTIFICATIONS_ENABLED:
                return await interaction.response.send_message("⚠️ الإشعارات معطّلة | Notifications disabled.", ephemeral=True)
            vc, room = await self._check_owner(interaction)
            if room is None:
                return
            guild = interaction.guild
            game_id = game_room_identity.identify(room.get("game"))
            members = getattr(vc, "members", None)
            cap = int(room.get("limit_n") or 0)
            if (game_id is None or room.get("locked") or room.get("mode") == "solo"
                    or not isinstance(members, list) or (cap > 0 and len(members) >= cap)
                    or getattr(guild, "unavailable", True) is not False
                    or getattr(getattr(vc, "guild", None), "id", None) != guild.id):
                return await interaction.response.send_message(
                    "⚠️ الروم مقفولة أو ممتلئة أو حالتها غير مؤكدة | Room unavailable.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            # إصلاح L19: مسار إشعار واحد — نفس دالة الإنشاء التلقائي مع هوية الفاعل
            try:
                notified = await _notify_lfg_interested(guild, vc, dict(room), actor=interaction.user)
            except Exception:
                log.exception("Automatic LFG notifications failed; unresolved claims are not retried")
                notified = 0
            await interaction.followup.send(f"✅ تم إرسال {notified} إشعار خاص | Private notices sent: {notified}.",
                                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.select(
            placeholder="⚙️ أدوات إضافية (سحب اللعبة / الاسم / الحالة / السماح / البلوك / الأنشطة)",
            custom_id="grp_more", row=1,
            options=[
                discord.SelectOption(label="اسحب اسم لعبتي الآن | Auto-Detect Game", value="detect_game", emoji="⚡"),
                discord.SelectOption(label="تغيير اسم الروم | Rename", value="rename", emoji="✏️"),
                discord.SelectOption(label="تثبيت/إلغاء تثبيت الاسم التلقائي | Pin Name", value="pin_name", emoji="📌"),
                discord.SelectOption(label="تغيير حالة الفويس | Voice Status", value="status", emoji="💬"),
                discord.SelectOption(label="السماح لعضو بالدخول | Permit", value="permit", emoji="✅"),
                discord.SelectOption(label="حظر عضو من الروم | Block", value="block", emoji="🚫"),
                discord.SelectOption(label="تسليم الملكية | Transfer Owner", value="transfer", emoji="👑"),
                discord.SelectOption(label="إطلاق نشاط جماعي | Voice Activity", value="activity", emoji="🎬"),
                discord.SelectOption(label="تحدي السكواد العشوائي | Squad Wildcard", value="wildcard", emoji="🎲"),
                discord.SelectOption(label="لعبة مين الجاسوس | Who's the Spy", value="spy", emoji="🕵️"),
            ])
        async def more_menu(self, interaction: discord.Interaction, select: discord.ui.Select):
            vc, room = await self._check_owner(interaction)
            if room is None:
                return
            choice = select.values[0]
            if choice == "detect_game":
                ok, wait = runtime._gr_can_rename(vc.id)
                if not ok:
                    return await interaction.response.send_message(
                        f"⏳ ديسكورد يسمح بتغيير اسم الروم مرتين فقط كل 10 دقائق — جرّب بعد {wait} ثانية.",
                        ephemeral=True)
                det = runtime._gr_majority_game(vc)
                if not det:
                    return await interaction.response.send_message(
                        C.bidi_fix(
                            "ℹ️ لم يتم رصد أي لعبة مفتوحة حاليًا لديك أو لدى اللاعبين في الروم.\n"
                            "💡 تأكد من تفعيل `Display current activity` في إعدادات ديسكورد ثم افتح اللعبة واضغط تاني!"),
                        ephemeral=True)
                await interaction.response.defer(ephemeral=True)
                em, gn = det
                if not await runtime._gr_identity_change_allowed(room, gn):
                    return await interaction.followup.send(
                        "⚠️ تغيير هوية اللعبة يحتاج مراجعة؛ لم نعدّل الروم | Identity change requires review.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                room["emoji"] = em
                room["game"] = gn
                room["name_pinned"] = False
                new_name = runtime._gr_channel_name(em, gn, room["mode"])
                try:
                    await vc.edit(name=new_name, reason="auto-detect game rename")
                    runtime._gr_record_rename(vc.id)
                except Exception:
                    log.exception("Game room rename outcome uncertain")
                    return await interaction.followup.send(
                        "⚠️ تعذّر تأكيد تغيير اسم الروم؛ راجع الاسم قبل إعادة المحاولة. "
                        "| Rename outcome uncertain; check the room before retrying.", ephemeral=True)
                new_status = runtime._gr_default_status(gn, room["mode"], room["limit_n"])
                # إصلاح: القراءة ثم انتظار تعديل Discord ثم حفظ نسخة كاملة كان يسمح
                # بفقدان تعديل متوازٍ — ندمج الحقول المتغيرة فقط على أحدث صف من
                # القاعدة قبل الحفظ، والحذف المتزامن يفشل بأمان عبر حارس الحفظ.
                fresh = runtime._gr_row(vc.id)
                if fresh is None:
                    return await interaction.followup.send(
                        "⚠️ الروم اتقفلت أثناء التحديث؛ لم نحفظ شيئًا.", ephemeral=True)
                fresh["emoji"] = em
                fresh["game"] = gn
                fresh["name_pinned"] = False
                fresh["status_text"] = new_status
                runtime._gr_save(fresh)
                room = fresh
                await runtime._gr_apply_status(vc, new_status)
                await runtime._gr_refresh_panel(room, vc)
                return await interaction.followup.send(
                    C.bidi_fix(f"⚡ تم سحب اللعبة المفتوحة وتحديث اسم الروم إلى **{em} {gn}** بنجاح!"),
                    ephemeral=True)
            if choice == "rename":
                ok, wait = runtime._gr_can_rename(vc.id)
                if not ok:
                    return await interaction.response.send_message(
                        f"⏳ ديسكورد يسمح بتغيير اسم الروم مرتين فقط كل 10 دقائق — جرّب بعد {wait} ثانية.",
                        ephemeral=True)
                return await interaction.response.send_modal(runtime.GameRenameModal(vc.id))
            if choice == "pin_name":
                await interaction.response.defer(ephemeral=True)
                room["name_pinned"] = not room["name_pinned"]
                runtime._gr_save(room)
                await runtime._gr_refresh_panel(room, vc)
                return await interaction.followup.send(
                    "📌 تم **تثبيت اسم الروم** — لن يتغير تلقائيًا عند تغيير اللعبة."
                    if room["name_pinned"] else
                    "🤖 تم **تفعيل الاسم التلقائي** — سيتحدّث تلقائيًا حسب لعبة الأغلبية.",
                    ephemeral=True)
            if choice == "status":
                return await interaction.response.send_message(
                    "💬 اختار حالة سريعة للفويس أو اكتب حالة مخصصة:",
                    view=runtime.GameStatusView(vc.id), ephemeral=True)
            if choice == "permit":
                return await interaction.response.send_message(
                    "✅ اختار العضو المسموح له بدخول الروم (حتى وهي مقفولة):",
                    view=runtime.GamePermitSelectView(vc.id), ephemeral=True)
            if choice == "block":
                return await interaction.response.send_message(
                    "🚫 اختار العضو المراد حظره وفصله من الروم (الإدارة محمية):",
                    view=runtime.GameBlockSelectView(vc.id), ephemeral=True)
            if choice == "transfer":
                return await interaction.response.send_message(
                    "👑 اختار المالك الجديد للروم:",
                    view=runtime.GameTransferSelectView(vc.id), ephemeral=True)
            if choice == "activity":
                return await interaction.response.send_message(
                    "🎬 اختار نشاط جماعي يشتغل فورًا داخل الفويس:",
                    view=runtime.GameActivitySelectView(vc.id), ephemeral=True)
            if choice == "wildcard":
                return await runtime.F.launch_squad_wildcard(interaction)
            if choice == "spy":
                return await runtime.F.launch_spy_game(interaction, vc)


    class GameModeSwitchView(_SafeView):
        """تبديل الوضع لحظيًا داخل الروم (Solo ↔ Duo ↔ Trio ↔ Squad ↔ General)."""
        def __init__(self, channel_id: int):
            super().__init__(timeout=60)
            self.channel_id = channel_id

        async def _switch(self, interaction: discord.Interaction, new_mode: str):
            room = runtime._gr_row(self.channel_id)
            guild = interaction.guild
            if room is None or guild is None:
                return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
            vc = guild.get_channel(self.channel_id)
            if not isinstance(vc, discord.VoiceChannel):
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            new_limit = runtime._gr_mode_limit(room["game"], new_mode)
            new_locked = C.GAME_ROOM_MODES[new_mode][4]
            room["mode"] = new_mode
            room["limit_n"] = new_limit
            room["locked"] = new_locked
            room["status_text"] = runtime._gr_default_status(room["game"], new_mode, new_limit)
            runtime._gr_save(room)
            runtime._gr_save_preset(guild.id, room["owner_id"], room["game"], room["emoji"],
                            new_mode, room["status_text"])
            ows = runtime._gr_build_overwrites(
                guild, room["owner_id"], new_mode, new_locked,
                room["permitted_ids"], room["blocked_ids"],
                limit_n=new_limit, vc=vc)
            edits = {"overwrites": ows, "user_limit": new_limit or None}
            deferred_rename_wait = 0
            if not room["name_pinned"]:
                ok, rename_wait = runtime._gr_can_rename(vc.id)
                if ok:
                    edits["name"] = runtime._gr_channel_name(room["emoji"], room["game"], new_mode)
                else:
                    deferred_rename_wait = rename_wait
            try:
                await vc.edit(**edits, reason=f"mode switch → {new_mode}")
                if "name" in edits:
                    runtime._gr_record_rename(vc.id)
            except Exception:
                log.exception("Room operation failed")
            if deferred_rename_wait:
                # الوضع اتطبق والاسم اتفوّت بسبب كولداون ديسكورد — نطبقه تلقائيًا بعدها
                # بدل ما يفضل قديمًا لحد حدث آخر.
                runtime._gr_schedule_deferred_rename(guild, vc.id, deferred_rename_wait)
            await runtime._gr_apply_status(vc, room["status_text"])
            await runtime._gr_refresh_panel(room, vc)
            await runtime._gr_refresh_lfg(room, vc)
            m_icon, m_en, m_ar, _, _ = runtime._gr_mode_meta(new_mode)
            await interaction.followup.send(
                f"✅ تحولت الروم فورًا إلى **{m_icon} {m_en}** ({m_ar})!", ephemeral=True)
            self.stop()

        @discord.ui.button(label="🌐 General", style=discord.ButtonStyle.secondary, custom_id="grm_general")
        async def sw_gen(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._switch(interaction, "general")

        @discord.ui.button(label="⚔️ Squad", style=discord.ButtonStyle.success, custom_id="grm_squad")
        async def sw_sq(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._switch(interaction, "squad")

        @discord.ui.button(label="🔺 Trio (3)", style=discord.ButtonStyle.primary, custom_id="grm_trio")
        async def sw_trio(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._switch(interaction, "trio")

        @discord.ui.button(label="✌️ Duo (2)", style=discord.ButtonStyle.primary, custom_id="grm_duo")
        async def sw_duo(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._switch(interaction, "duo")

        @discord.ui.button(label="🧍 Solo (1)", style=discord.ButtonStyle.danger, custom_id="grm_solo")
        async def sw_solo(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._switch(interaction, "solo")


    class GameRenameModal(_SafeModal, title="✏️ تغيير اسم الروم | Rename Room"):
        new_name = discord.ui.Label(text="الاسم الجديد | New name", component=discord.ui.TextInput(max_length=40))

        def __init__(self, channel_id: int):
            super().__init__()
            self.channel_id = channel_id

        async def on_submit(self, interaction: discord.Interaction):
            room = runtime._gr_row(self.channel_id)
            if room is None or interaction.guild is None:
                return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
            val = str(self.new_name.component.value).strip()
            if not val:
                return await interaction.response.send_message("❌ الاسم فاضي.", ephemeral=True)
            if runtime.staff_level(interaction.user) < 3 and (
                    runtime.profanity_hit(val) is not None or runtime._has_blocked_link(val)):
                return await interaction.response.send_message("❌ الاسم ده غير مسموح به.", ephemeral=True)
            ok, wait = runtime._gr_can_rename(self.channel_id)
            if not ok:
                return await interaction.response.send_message(
                    f"⏳ استنى {wait} ثانية قبل تغيير الاسم تاني (حد ديسكورد: مرتين كل 10 دقايق).",
                    ephemeral=True)
            vc = interaction.guild.get_channel(self.channel_id)
            if not isinstance(vc, discord.VoiceChannel):
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            try:
                await vc.edit(name=C.bidi_name(val, 100), reason="rename game room")
                runtime._gr_record_rename(vc.id)
            except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                return await interaction.followup.send(f"❌ {ex}", ephemeral=True)
            room["name_pinned"] = True  # التسمية اليدوية تثبّت الاسم تلقائيًا
            runtime._gr_save(room)
            await runtime._gr_refresh_panel(room, vc)
            await interaction.followup.send(
                f"✅ تم تغيير الاسم إلى `{val}` (وتم تثبيت الاسم تلقائيًا).", ephemeral=True)


    class GameStatusModal(_SafeModal, title="💬 حالة الفويس الحيّة | Voice Status"):
        status_f = discord.ui.Label(text="الحالة (تظهر تحت اسم الروم)", component=discord.ui.TextInput(
             max_length=80,
            placeholder="مثال: 🎯 Ranked • محتاجين +2 مايك"))

        def __init__(self, channel_id: int):
            super().__init__()
            self.channel_id = channel_id

        async def on_submit(self, interaction: discord.Interaction):
            room = runtime._gr_row(self.channel_id)
            if room is None or interaction.guild is None:
                return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
            val = str(self.status_f.component.value).strip()
            if runtime.staff_level(interaction.user) < 3 and (
                    runtime.profanity_hit(val) is not None or runtime._has_blocked_link(val)):
                return await interaction.response.send_message("❌ النص ده غير مسموح به.", ephemeral=True)
            vc = interaction.guild.get_channel(self.channel_id)
            if not isinstance(vc, discord.VoiceChannel):
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            room["status_text"] = val
            runtime._gr_save(room)
            await runtime._gr_apply_status(vc, val)
            await runtime._gr_refresh_panel(room, vc)
            await runtime._gr_refresh_lfg(room, vc)
            await interaction.followup.send(f"💬 اتحدّثت حالة الفويس: `{val}`", ephemeral=True)


    class GameStatusView(_SafeView):
        """اختيار حالة فويس جاهزة أو كتابة حالة مخصصة."""
        def __init__(self, channel_id: int):
            super().__init__(timeout=60)
            self.channel_id = channel_id
            opts = [discord.SelectOption(label=txt[:100], value=f"{em} {txt}", emoji=em)
                    for em, txt in C.GAME_ROOM_STATUS_PRESETS]
            sel = discord.ui.Select(
                placeholder="💬 اختار حالة جاهزة", options=opts,
                custom_id="grs_preset", row=0)
            sel.callback = self._pick
            self.add_item(sel)

        async def _pick(self, interaction: discord.Interaction):
            val = (interaction.data or {}).get("values", [""])[0]
            room = runtime._gr_row(self.channel_id)
            if room is None or interaction.guild is None:
                return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
            vc = interaction.guild.get_channel(self.channel_id)
            if not isinstance(vc, discord.VoiceChannel):
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            room["status_text"] = val
            runtime._gr_save(room)
            await runtime._gr_apply_status(vc, val)
            await runtime._gr_refresh_panel(room, vc)
            await runtime._gr_refresh_lfg(room, vc)
            await interaction.followup.send(f"💬 حالة الفويس: `{val}`", ephemeral=True)
            self.stop()

        @discord.ui.button(label="✏️ كتابة حالة مخصصة", style=discord.ButtonStyle.primary,
                           custom_id="grs_custom", row=1)
        async def custom_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.send_modal(runtime.GameStatusModal(self.channel_id))

        @discord.ui.button(label="🧹 مسح الحالة", style=discord.ButtonStyle.secondary,
                           custom_id="grs_clear", row=1)
        async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            room = runtime._gr_row(self.channel_id)
            if room is None or interaction.guild is None:
                return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
            vc = interaction.guild.get_channel(self.channel_id)
            if not isinstance(vc, discord.VoiceChannel):
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            room["status_text"] = ""
            runtime._gr_save(room)
            await runtime._gr_apply_status(vc, "")
            await runtime._gr_refresh_panel(room, vc)
            await interaction.followup.send("🧹 تم مسح حالة الفويس.", ephemeral=True)
            self.stop()


    class GamePermitSelectView(_SafeView):
        """✅ السماح لعضو بالدخول حتى والروم مقفولة أو Solo."""
        def __init__(self, channel_id: int):
            super().__init__(timeout=60)
            self.channel_id = channel_id
            usel = discord.ui.UserSelect(
                placeholder="✅ اختار العضو المسموح له",
                custom_id="grp_permit_user")
            usel.callback = self._pick
            self.add_item(usel)

        async def _pick(self, interaction: discord.Interaction):
            room = runtime._gr_row(self.channel_id)
            guild = interaction.guild
            if room is None or guild is None:
                return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
            uid = int((interaction.data or {}).get("values", ["0"])[0])
            target = guild.get_member(uid)
            if target is None or target.bot:
                return await interaction.response.send_message("❌ اختار عضو حقيقي.", ephemeral=True)
            vc = guild.get_channel(self.channel_id)
            if not isinstance(vc, discord.VoiceChannel):
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            if uid not in room["permitted_ids"]:
                room["permitted_ids"].append(uid)
            if uid in room["blocked_ids"]:
                room["blocked_ids"].remove(uid)
            runtime._gr_save(room)
            try:
                ows = runtime._gr_build_overwrites(
                    guild, room["owner_id"], room["mode"], room["locked"],
                    room["permitted_ids"], room["blocked_ids"],
                    limit_n=room["limit_n"], vc=vc)
                await vc.edit(overwrites=ows, reason="permit member in game room")
            except Exception:
                log.exception("Room operation failed")
            await interaction.followup.send(
                f"✅ تم السماح لـ {target.mention} بدخول الروم في أي وقت.", ephemeral=True)
            self.stop()


    class GameBlockSelectView(_SafeView):
        """🚫 حظر عضو وفصله من الروم — مع حماية كاملة للإدارة."""
        def __init__(self, channel_id: int):
            super().__init__(timeout=60)
            self.channel_id = channel_id
            usel = discord.ui.UserSelect(
                placeholder="🚫 اختار العضو المراد حظره",
                custom_id="grp_block_user")
            usel.callback = self._pick
            self.add_item(usel)

        async def _pick(self, interaction: discord.Interaction):
            room = runtime._gr_row(self.channel_id)
            guild = interaction.guild
            if room is None or guild is None:
                return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
            uid = int((interaction.data or {}).get("values", ["0"])[0])
            if uid == room["owner_id"]:
                return await interaction.response.send_message("❌ مينفعش تحظر نفسك!", ephemeral=True)
            target = guild.get_member(uid)
            if target is None or target.bot:
                return await interaction.response.send_message("❌ اختار عضو حقيقي.", ephemeral=True)
            # حماية رتب الإدارة من البلوك والفصل
            if runtime._is_exempt(guild, target) or runtime.staff_level(target) >= 2:
                return await interaction.response.send_message(
                    "❌ ممنوع حظر أو فصل أحد أعضاء الإدارة.", ephemeral=True)
            vc = guild.get_channel(self.channel_id)
            if not isinstance(vc, discord.VoiceChannel):
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            if uid not in room["blocked_ids"]:
                room["blocked_ids"].append(uid)
            if uid in room["permitted_ids"]:
                room["permitted_ids"].remove(uid)
            runtime._gr_save(room)
            if target.voice and target.voice.channel and target.voice.channel.id == vc.id:
                try:
                    await target.move_to(None, reason="blocked from game room")
                except Exception:
                    log.exception("Room operation failed")
            try:
                ows = runtime._gr_build_overwrites(
                    guild, room["owner_id"], room["mode"], room["locked"],
                    room["permitted_ids"], room["blocked_ids"],
                    limit_n=room["limit_n"], vc=vc)
                await vc.edit(overwrites=ows, reason="block member in game room")
            except Exception:
                log.exception("Room operation failed")
            await interaction.followup.send(
                f"🚫 تم حظر {target.display_name} وفصله من الروم.", ephemeral=True)
            self.stop()


    class GameTransferSelectView(_SafeView):
        """👑 تسليم ملكية روم اللعبة يدويًا لعضو آخر."""
        def __init__(self, channel_id: int):
            super().__init__(timeout=60)
            self.channel_id = channel_id
            usel = discord.ui.UserSelect(
                placeholder="👑 اختار المالك الجديد",
                custom_id="grp_transfer_user")
            usel.callback = self._pick
            self.add_item(usel)

        async def _pick(self, interaction: discord.Interaction):
            room = runtime._gr_row(self.channel_id)
            guild = interaction.guild
            if room is None or guild is None:
                return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
            if interaction.user.id != room["owner_id"] and runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
            uid = int((interaction.data or {}).get("values", ["0"])[0])
            target = guild.get_member(uid)
            if target is None or target.bot:
                return await interaction.response.send_message("❌ اختار عضو حقيقي.", ephemeral=True)
            if uid == room["owner_id"]:
                return await interaction.response.send_message("👑 ده المالك أصلًا.", ephemeral=True)
            vc = guild.get_channel(self.channel_id)
            if not isinstance(vc, discord.VoiceChannel):
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            try:
                await runtime._gr_transfer_owner(room, target)
            except (room_instances.RoomInstanceConflict, sqlite3.Error,
                    OSError, ValueError, TypeError):
                return await interaction.followup.send(
                    "⚠️ لم يتم نقل الملكية؛ العضو يملك غرفة أخرى أو يوجد سجل غير محسوم.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if uid in room["blocked_ids"]:
                room["blocked_ids"].remove(uid)
            runtime._gr_save(room)
            try:
                ows = runtime._gr_build_overwrites(
                    guild, uid, room["mode"], room["locked"],
                    room["permitted_ids"], room["blocked_ids"],
                    limit_n=room["limit_n"], vc=vc)
                await vc.edit(overwrites=ows, reason="transfer game room ownership")
            except Exception:
                log.exception("Room operation failed")
            await runtime._gr_refresh_panel(room, vc)
            await runtime._gr_refresh_lfg(room, vc)
            await interaction.followup.send(
                f"👑 تم تسليم ملكية الروم إلى {target.mention}!", ephemeral=True)
            self.stop()


    class GameActivitySelectView(_SafeView):
        """🎬 إطلاق نشاط جماعي داخل الفويس (YouTube / Gartic / Chess / Sketch / Putt / Letter)."""
        def __init__(self, channel_id: int):
            super().__init__(timeout=60)
            self.channel_id = channel_id
            opts = [discord.SelectOption(label=name, value=key, emoji=em)
                    for key, em, name, _ in C.VOICE_ACTIVITIES]
            sel = discord.ui.Select(
                placeholder="🎬 اختار النشاط الجماعي",
                options=opts, custom_id="grp_activity_pick")
            sel.callback = self._pick
            self.add_item(sel)

        async def _pick(self, interaction: discord.Interaction):
            key = (interaction.data or {}).get("values", [""])[0]
            item = next((x for x in C.VOICE_ACTIVITIES if x[0] == key), None)
            if item is None or interaction.guild is None:
                return await interaction.response.send_message("❌ نشاط غير معروف.", ephemeral=True)
            # إصلاح M34: إطلاق نشاط جماعي لصاحب الروم أو الإدارة فقط — نفس بوابة
            # لوحة التحكم، كحماية إضافية لو وصلت الضغطة من خارج مسار الفتح.
            room = runtime._gr_row(self.channel_id)
            if room is None or (interaction.user.id != room["owner_id"] and runtime.staff_level(interaction.user) < 3):
                return await interaction.response.send_message("❌ لصاحب الروم أو الإدارة فقط.", ephemeral=True)
            vc = interaction.guild.get_channel(self.channel_id)
            if not isinstance(vc, discord.VoiceChannel):
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            _, em, name, app_id = item
            try:
                inv = await vc.create_invite(
                    max_age=3600,
                    target_type=discord.InviteTarget.embedded_application,
                    target_application_id=app_id,
                    reason=f"voice activity: {name}")
                await vc.send(C.bidi_fix(
                    f"{em} **{interaction.user.display_name}** بدأ نشاط **{name}**!\n"
                    f"⏳ صلاحية رابط الجلسة: **ساعة واحدة** (`1 Hour`)\n"
                    f"👉 اضغط هنا للانضمام معًا:\n"
                    f"\u200e{inv.url}"
                ))
                await interaction.followup.send(f"✅ تم إطلاق **{em} {name}** في شات الروم!", ephemeral=True)
            except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                await interaction.followup.send(
                    f"❌ مقدرتش أطلق النشاط (اتأكد من صلاحية Create Invite للبوت): {ex}",
                    ephemeral=True)
            self.stop()


    @app_commands.command(name="gameroom",
                      description="🎮 لوحة تحكم روم اللعبة الصوتي النشط | Your active game room")
    @app_commands.guild_only()
    async def gameroom_cmd(interaction: discord.Interaction):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        row = runtime._db.execute(
            "SELECT channel_id FROM game_rooms WHERE guild_id=? AND owner_id=?",
            (interaction.guild_id, interaction.user.id)).fetchone()
        if row is None and interaction.user.voice and interaction.user.voice.channel:
            r2 = runtime._gr_row(interaction.user.voice.channel.id)
            if r2 and r2["owner_id"] == interaction.user.id:
                row = (r2["channel_id"],)
        if row is None:
            return await interaction.response.send_message(
                f"❌ معندكش روم لعبة نشطة — اعمل واحدة من `{C.CH_GAME_PLAY}` أولًا.",
                ephemeral=True)
        room = runtime._gr_row(row[0])
        vc = interaction.guild.get_channel(row[0])
        if room is None or not isinstance(vc, discord.VoiceChannel):
            return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
        await interaction.response.send_message(
            content=f"📍 رومك النشطة: {vc.mention} (افتح شات الفويس للتحكم السريع)",
            embed=runtime._gr_panel_embed(room, vc), ephemeral=True)


    def admin_rooms_panel_embed() -> discord.Embed:
        return discord.Embed(
            title="🛠️ لوحة إدارة الرومات ｜ 𝗦𝘁𝗮𝗳𝗳 𝗥𝗼𝗼𝗺 𝗠𝗮𝗻𝗮𝗴𝗲𝗿",
            description=(
                "### ✦ **تحكّم كامل في رومات السيرفر بضغطة زر**\n"
                "> ➕ **إنشاء روم جديدة:** اختر القسم والنوع واللون، واكتب اسم الروم وتفاصيلها ومحتواها — "
                "والبوت يجمّل الاسم تلقائيًا (أول حرف كبير مضلّع + تنسيقات ديسكورد `###` • `**Bold**` • `>` • `-#`) ويثبّت اللوحة جواها!\n"
                "> ✏️ **تعديل روم / محتوى:** غيّر الاسم أو الوصف، انشر/حدّث رسالة منسّقة ومثبتة، أو اقفل/افتح الكتابة ووضع الصور والفيديو.\n"
                "> 🗑️ **حذف روم:** حذف آمن مع خطوة تأكيد وتسجيل فوري في سجل السيرفر.\n"
                "-# ✦ Staff Level 3+ Only • Auto-Beautifies English Names & Discord Formatting"),
            color=0x5865F2, timestamp=discord.utils.utcnow())


    def _parse_color_input(raw: str, default: int = 0x5865F2) -> int:
        s = (raw or "").strip().lower().lstrip("#")
        if s in C.PRESET_COLORS:
            return C.PRESET_COLORS[s][1]
        ar_map = {
            "أحمر": 0xFF0000, "احمر": 0xFF0000,
            "أخضر": 0x53FC18, "اخضر": 0x53FC18,
            "أسود": 0x111111, "اسود": 0x111111,
            "أزرق": 0x1877F2, "ازرق": 0x1877F2,
            "بنفسجي": 0x9146FF, "ذهبي": 0xF1C40F,
        }
        if s in ar_map:
            return ar_map[s]
        if len(s) == 6 and all(ch in "0123456789abcdef" for ch in s):
            try:
                return int(s, 16)
            except Exception:
                log.exception("Room operation failed")
        return default


    class AdminCreateRoomModal(_SafeModal, title="➕ إنشاء روم جديدة وتنسيق محتواها"):
        room_name = discord.ui.Label(text="اسم الروم | Room Name", component=discord.ui.TextInput(
            placeholder="مثال: 🎮・valorant-فالورانت أو 📰・عروض-الألعاب",
            max_length=90))
        room_topic = discord.ui.Label(text="وصف الروم (Topic) — يظهر أعلى القناة", component=discord.ui.TextInput(
            placeholder="مثال: كل أخبار وتحديثات لعبة فالورانت",
            required=False, max_length=250))
        content_title = discord.ui.Label(text="عنوان اللوحة المثبتة جوه الروم (اختياري)", component=discord.ui.TextInput(
            placeholder="مثال: مرحبًا بك في ساحة فالورانت",
            required=False, max_length=120))
        content_body = discord.ui.Label(text="محتوى وتفاصيل الروم (يُنسّق ويُثبّت تلقائيًا)", component=discord.ui.TextInput(
            placeholder="اكتب كل التفاصيل أو القواعد أو المعلومات — سطر لكل نقطة...",
            style=discord.TextStyle.paragraph, required=False, max_length=2000))

        def __init__(self, category_id: int, room_kind: str, color_key: str):
            super().__init__()
            self.category_id = category_id
            self.room_kind = room_kind
            self.color_key = color_key

        async def on_submit(self, interaction: discord.Interaction):
            guild = interaction.guild
            if guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            if runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للإدارة فقط.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)

            cat = guild.get_channel(self.category_id)
            if not isinstance(cat, discord.CategoryChannel):
                cat = None
            name = C.bidi_name(C.beautify_channel_name(
                str(self.room_name.component.value), is_voice=(self.room_kind == "voice")), 100)
            topic = C.proper_english_case(str(self.room_topic.component.value or "").strip())[:250]
            c_title = str(self.content_title.component.value or "").strip()
            c_body = str(self.content_body.component.value or "").strip()
            color_int = runtime._parse_color_input(self.color_key, 0x5865F2)
            sows = runtime.staff_ows(guild)

            ch = None
            # [إصلاح البند 4] الإنشاء والتسجيل عمليتان منفصلتان: نجاح الإنشاء لا
            # يُبلّغ عنه كفشل أبدًا حتى لو فشل تسجيل الميديا بعده (كان يوقع admin
            # في إعادة المحاولة فتتكرر القناة).
            try:
                if self.room_kind == "voice":
                    ows = {**runtime.verified_ows(guild, send=False), **sows}
                    ch = await guild.create_voice_channel(
                        name, category=cat, overwrites=ows,
                        reason=f"AdminRoomManager by {interaction.user}")
                else:
                    if self.room_kind == "readonly":
                        ows = {**runtime.verified_ows(guild, send=False), **runtime.panel_staff_ows(guild)}
                    elif self.room_kind == "media":
                        ows = runtime.media_ows(guild)
                    else:
                        ows = {**runtime.verified_ows(guild), **sows}
                    ch = await guild.create_text_channel(
                        name, category=cat, topic=topic or None, overwrites=ows,
                        reason=f"AdminRoomManager by {interaction.user}")
            except Exception:  # noqa: BLE001 - creation genuinely failed (no channel exists)
                log.exception("Admin room creation failed")
                return await interaction.followup.send(
                    "❌ مقدرتش أعمل الروم — اتأكد من صلاحيات البوت وجرّب تاني. "
                    "| Room creation failed; check bot permissions.", ephemeral=True)
            media_registration_failed = False
            if self.room_kind == "media" and isinstance(ch, discord.TextChannel):
                def _add_m(d):
                    lst = d.setdefault("media_channels", [])
                    if ch.id not in lst:
                        lst.append(ch.id)
                try:
                    await asyncio.to_thread(runtime.cfg_update, guild.id, _add_m)
                except Exception:
                    media_registration_failed = True
                    log.exception("Media room created but registration failed")

            # نشر وتنسيق المحتوى التلقائي المثبت داخل الروم إن وُجد
            posted_note = ""
            if isinstance(ch, discord.TextChannel) and (c_title or c_body):
                emb = C.format_discord_showcase(
                    title=c_title or name,
                    body=c_body or topic,
                    color=color_int,
                    subtitle=topic if (topic and c_body) else "",
                    footer=f"أُنشئت بواسطة {interaction.user.display_name} • {C.SERVER_NAME_PLAIN}")
                try:
                    m = await ch.send(embed=emb)
                    try:
                        await m.pin()
                    except Exception:
                        log.exception("Room operation failed")
                    posted_note = "\n✨ تم تنسيق المحتوى بأسلوب ديسكورد وتثبيته داخل الروم!"
                except Exception:
                    log.exception("Room operation failed")

            try:
                # إصلاح L20: سجل السيرفر لا يُسقط on_submit بعد إنشاء ناجح
                await runtime._send_server_log(
                    guild, "🛠️ إنشاء روم إدارية | Room Created",
                    f"بواسطة {interaction.user.mention}\n"
                    f"📌 الروم: {ch.mention} (`{self.room_kind}`)\n"
                    f"📂 القسم: `{cat.name if cat else 'بدون قسم'}`", 0x2ECC71)
            except Exception:
                log.exception("Room was created but its audit log could not be sent")
            await interaction.followup.send(
                f"✅ تم إنشاء الروم {ch.mention} بنجاح!{posted_note}"
                + ("\n⚠️ لكن تعذّر تسجيلها في قائمة رومات الميديا — بلّغ الإدارة لتسجيلها يدويًا."
                   if media_registration_failed else ""), ephemeral=True)


    class AdminRoomWizardView(_SafeView):
        """معالج إنشاء روم إدارية: القسم + النوع + اللون ← ثم فتح نموذج التفاصيل."""
        def __init__(self, guild: discord.Guild):
            super().__init__(timeout=180)
            self.category_id = guild.categories[0].id if guild.categories else 0
            self.room_kind = "text"
            self.color_key = "blue"

            cat_opts = [
                discord.SelectOption(label=c.name[:100], value=str(c.id))
                for c in guild.categories[:25]
            ] or [discord.SelectOption(label="بدون قسم", value="0")]
            csel = discord.ui.Select(
                placeholder="1️⃣ اختار القسم (Category)", options=cat_opts,
                custom_id="arm_cat", row=0)
            csel.callback = self._pick_cat
            self.add_item(csel)

            ksel = discord.ui.Select(
                placeholder="2️⃣ اختار نوع الروم وصلاحياتها",
                options=[
                    discord.SelectOption(label="💬 شات مفتوح للأعضاء", value="text", emoji="💬"),
                    discord.SelectOption(label="📢 للقراءة فقط (أخبار/إعلانات/قواعد)", value="readonly", emoji="📢"),
                    discord.SelectOption(label="🖼️ صور وفيديوهات فقط (ميديا)", value="media", emoji="🖼️"),
                    discord.SelectOption(label="🔊 روم صوتي (Voice)", value="voice", emoji="🔊"),
                ],
                custom_id="arm_kind", row=1)
            ksel.callback = self._pick_kind
            self.add_item(ksel)

            colsel = discord.ui.Select(
                placeholder="3️⃣ لون لوحة المحتوى (اختياري)",
                options=[
                    discord.SelectOption(label=lbl, value=k)
                    for k, (lbl, _) in C.PRESET_COLORS.items()
                ],
                custom_id="arm_color", row=2)
            colsel.callback = self._pick_color
            self.add_item(colsel)

        async def _pick_cat(self, interaction: discord.Interaction):
            self.category_id = int((interaction.data or {}).get("values", ["0"])[0])
            await interaction.response.defer()

        async def _pick_kind(self, interaction: discord.Interaction):
            self.room_kind = (interaction.data or {}).get("values", ["text"])[0]
            await interaction.response.defer()

        async def _pick_color(self, interaction: discord.Interaction):
            self.color_key = (interaction.data or {}).get("values", ["blue"])[0]
            await interaction.response.defer()

        @discord.ui.button(label="📝 كتابة الاسم والتفاصيل والمحتوى",
                           style=discord.ButtonStyle.success, custom_id="arm_open_modal", row=3)
        async def open_modal(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.send_modal(
                runtime.AdminCreateRoomModal(self.category_id, self.room_kind, self.color_key))


    class AdminEditMetaModal(_SafeModal, title="📝 تعديل اسم ووصف الروم"):
        new_name = discord.ui.Label(text="الاسم الجديد | New Name", component=discord.ui.TextInput(max_length=95))
        new_topic = discord.ui.Label(text="الوصف الجديد (Topic)", component=discord.ui.TextInput(
             required=False, max_length=250))

        def __init__(self, channel: discord.abc.GuildChannel):
            super().__init__()
            self.channel_id = channel.id
            self.new_name.component.default = channel.name[:95]
            if isinstance(channel, discord.TextChannel) and channel.topic:
                self.new_topic.component.default = channel.topic[:250]

        async def on_submit(self, interaction: discord.Interaction):
            if interaction.guild is None or runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للإدارة فقط.", ephemeral=True)
            ch = interaction.guild.get_channel(self.channel_id)
            if ch is None:
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            is_v = isinstance(ch, discord.VoiceChannel)
            edits = {"name": C.bidi_name(
                C.beautify_channel_name(str(self.new_name.component.value), is_voice=is_v), 100)}
            if isinstance(ch, discord.TextChannel):
                edits["topic"] = C.proper_english_case(str(self.new_topic.component.value or "").strip())[:250]
            try:
                await ch.edit(**edits, reason=f"AdminRoomManager edit by {interaction.user}")
                await interaction.followup.send(f"✅ تم تحديث {ch.mention}!", ephemeral=True)
            except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                await interaction.followup.send(f"❌ {ex}", ephemeral=True)


    class AdminPostContentModal(_SafeModal, title="🎨 نشر وتنسيق محتوى احترافي للروم"):
        title_in = discord.ui.Label(text="العنوان الرئيسي | Title", component=discord.ui.TextInput(
             max_length=120))
        subtitle_in = discord.ui.Label(text="سطر تمهيدي مختصر (اختياري)", component=discord.ui.TextInput(
             required=False, max_length=180))
        body_in = discord.ui.Label(text="التفاصيل والمحتوى (سطر لكل نقطة)", component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=2500))
        color_in = discord.ui.Label(text="اللون (أحمر/أخضر/أزرق/ذهبي/بنفسجي أو Hex)", component=discord.ui.TextInput(
            default="أزرق", required=False, max_length=20))

        def __init__(self, channel_id: int):
            super().__init__()
            self.channel_id = channel_id

        async def on_submit(self, interaction: discord.Interaction):
            if interaction.guild is None or runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للإدارة فقط.", ephemeral=True)
            ch = interaction.guild.get_channel(self.channel_id)
            if not isinstance(ch, discord.TextChannel):
                return await interaction.response.send_message("❌ اختار قناة نصية.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            col = runtime._parse_color_input(str(self.color_in.component.value or ""), 0x5865F2)
            emb = C.format_discord_showcase(
                title=str(self.title_in.component.value).strip(),
                body=str(self.body_in.component.value).strip(),
                color=col,
                subtitle=str(self.subtitle_in.component.value or "").strip(),
                footer=f"نُشر بواسطة {interaction.user.display_name} • {C.SERVER_NAME_PLAIN}")
            try:
                msg = await ch.send(embed=emb)
                try:
                    await msg.pin()
                except Exception:
                    log.exception("Room operation failed")
                await interaction.followup.send(
                    f"✨ تم تنسيق المحتوى ونشره وتثبيته داخل {ch.mention}!", ephemeral=True)
            except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                await interaction.followup.send(f"❌ {ex}", ephemeral=True)


    def _arm_critical_channel_names() -> set[str]:
        """أسماء قنوات الأمان/السجلات المحمية من الحذف — بمطابِقة التطبيع القياسية.

        إصلاح M34: المقارنة بالاسم الخام كانت تتفوّت أسماء مكتوبة بخط مضلّع أو
        بفروق أحرف/مسافات؛ استخدمنا C.normalize_discord_name المستخدمة في كل
        الكود للمطابقة القياسية (Bold Unicode ↔ ASCII، مسافات، حالة الأحرف).
        """
        return {C.normalize_discord_name(name) for name in
                (C.CH_ADMIN_ROOMS, C.CH_PUNISH_LOG, C.CH_SERVER_LOG, C.CH_TRAP)}


    def _arm_room_owner_id(channel_id: int):
        """معرّف مالك الروم المسجّلة (غرفة ألعاب أو فويس مؤقت) — None لو غير مسجّلة.

        إصلاح M34: يسمح لمالك الروم بإدارة رومه هو نفسه (قفل/فتح) دون مستوى
        إداري كامل، مع الحفاظ على عتبة الإدارة للقنوات غير المملوكة.
        """
        try:
            row = runtime._gr_row(channel_id)
            if row:
                owner = row.get("owner_id")
                if type(owner) is int and owner > 0:
                    return owner
        except (sqlite3.Error, OSError, AttributeError, TypeError, ValueError, KeyError):
            return None
        try:
            row = runtime._db.execute(
                "SELECT owner_id FROM temp_voices WHERE channel_id=?", (channel_id,)).fetchone()
            if row and type(row[0]) is int and row[0] > 0:
                return row[0]
        except (sqlite3.Error, OSError, AttributeError, TypeError, ValueError):
            return None
        return None


    class AdminEditRoomActionsView(_SafeView):
        """أزرار التحكم السريعة في الروم المختارة للتعديل."""
        def __init__(self, channel_id: int):
            super().__init__(timeout=180)
            self.channel_id = channel_id

        @discord.ui.button(label="📝 الاسم والوصف", style=discord.ButtonStyle.primary,
                           custom_id="arm_act_meta", row=0)
        async def edit_meta(self, interaction: discord.Interaction, button: discord.ui.Button):
            # إصلاح M34: بوابة مستوى إدارة قبل فتح نافذة التعديل (النافذة تعيد الفحص أيضًا).
            if runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للإدارة فقط (مستوى 3+).", ephemeral=True)
            ch = interaction.guild.get_channel(self.channel_id) if interaction.guild else None
            if ch is None:
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.send_modal(runtime.AdminEditMetaModal(ch))

        @discord.ui.button(label="🎨 نشر محتوى منسّق ومثبت", style=discord.ButtonStyle.success,
                           custom_id="arm_act_post", row=0)
        async def post_content(self, interaction: discord.Interaction, button: discord.ui.Button):
            # إصلاح M34: بوابة مستوى إدارة قبل فتح نافذة النشر (النافذة تعيد الفحص أيضًا).
            if runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للإدارة فقط (مستوى 3+).", ephemeral=True)
            await interaction.response.send_modal(runtime.AdminPostContentModal(self.channel_id))

        @discord.ui.button(label="🔒 قفل / فتح الكتابة", style=discord.ButtonStyle.secondary,
                           custom_id="arm_act_lock", row=1)
        async def toggle_lock(self, interaction: discord.Interaction, button: discord.ui.Button):
            guild = interaction.guild
            # إصلاح M34: القفل/الفتح لمستوى إدارة ≥3 للقنوات غير المملوكة،
            # ومالك الروم المسجّلة يُسمح له بقفل/فتح رومه هو نفسه — رفض صريح غير ذلك.
            if runtime.staff_level(interaction.user) < 3 and interaction.user.id != _arm_room_owner_id(self.channel_id):
                return await interaction.response.send_message(
                    "❌ القفل/الفتح للمشرف (مستوى 3+) أو مالك الروم نفسها فقط.", ephemeral=True)
            ch = guild.get_channel(self.channel_id) if guild else None
            if not isinstance(ch, discord.TextChannel):
                return await interaction.response.send_message("❌ للقنوات النصية فقط.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            vr = runtime.get_role(guild, C.VERIFIED_ROLE) or guild.default_role
            cur = ch.overwrites_for(vr)
            locked = cur.send_messages is False
            cur.send_messages = bool(locked)
            try:
                await ch.set_permissions(vr, overwrite=cur, reason=f"AdminRoomManager lock by {interaction.user}")
                await interaction.followup.send(
                    f"🔓 تم فتح الكتابة في {ch.mention}." if locked else f"🔒 تم قفل الكتابة (قراءة فقط) في {ch.mention}.",
                    ephemeral=True)
            except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                await interaction.followup.send(f"❌ {ex}", ephemeral=True)

        @discord.ui.button(label="🖼️ تبديل وضع صور وفيديو فقط", style=discord.ButtonStyle.secondary,
                           custom_id="arm_act_media", row=1)
        async def toggle_media(self, interaction: discord.Interaction, button: discord.ui.Button):
            guild = interaction.guild
            # إصلاح M34: وسم الميديا لمستوى إدارة ≥2 — رفض صريح غير ذلك.
            if runtime.staff_level(interaction.user) < 2:
                return await interaction.response.send_message(
                    "❌ وسم وضع الميديا لمستوى إدارة 2+ فقط.", ephemeral=True)
            ch = guild.get_channel(self.channel_id) if guild else None
            if not isinstance(ch, discord.TextChannel):
                return await interaction.response.send_message("❌ للقنوات النصية فقط.", ephemeral=True)
            cfg = runtime.get_cfg(guild.id)
            lst = list(cfg.get("media_channels", []))
            if ch.id in lst:
                lst.remove(ch.id)
                state = "❌ تم إلغاء وضع الميديا فقط"
            else:
                lst.append(ch.id)
                state = "🖼️ تم تفعيل وضع الصور والفيديوهات فقط (يمسح النص الفاضي تلقائيًا + يسمح برفع الصور لكل الموثّقين)"
                vr = runtime.get_role(guild, C.VERIFIED_ROLE)
                if vr:
                    try:
                        cur = ch.overwrites_for(vr)
                        cur.attach_files = True
                        cur.embed_links = True
                        await ch.set_permissions(vr, overwrite=cur,
                                                 reason=f"AdminRoomManager media attach_files by {interaction.user}")
                    except Exception:
                        log.exception("Room operation failed")
            await asyncio.to_thread(runtime.cfg_update, guild.id, lambda d: d.__setitem__("media_channels", lst))
            await interaction.response.send_message(f"{state} في {ch.mention}.", ephemeral=True)


    class AdminEditChannelPickView(_SafeView):
        def __init__(self):
            super().__init__(timeout=120)
            csel = discord.ui.ChannelSelect(
                placeholder="✏️ اختار الروم اللي عايز تعدّلها أو تنشر فيها محتوى",
                channel_types=[discord.ChannelType.text, discord.ChannelType.voice],
                custom_id="arm_pick_edit")
            csel.callback = self._pick
            self.add_item(csel)

        async def _pick(self, interaction: discord.Interaction):
            # إصلاح M34: بوابة مستوى إدارة عند الاختيار نفسه (ما كانتش موجودة هنا).
            if runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للإدارة فقط (مستوى 3+).", ephemeral=True)
            cid = int((interaction.data or {}).get("values", ["0"])[0])
            ch = interaction.guild.get_channel(cid) if interaction.guild else None
            if ch is None:
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.send_message(
                f"🛠️ اختر الإجراء المطلوب لـ {ch.mention}:",
                view=runtime.AdminEditRoomActionsView(ch.id), ephemeral=True)


    class AdminDeleteConfirmView(_SafeView):
        def __init__(self, channel_id: int, channel_name: str, requester_id: int):
            super().__init__(timeout=60)
            self.channel_id = channel_id
            self.channel_name = channel_name
            # إصلاح M34: التأكيد مرتبط بمَن فتحه — الضغطة من عضو آخر (حتى لو إدارة)
            # تُرفض، وإعادة فحص الحماية بالاسم المطابِق القياسي تجري عند التأكيد أيضًا.
            self.requester_id = requester_id

        @discord.ui.button(label="⚠️ تأكيد الحذف النهائي", style=discord.ButtonStyle.danger,
                           custom_id="arm_del_yes")
        async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
            guild = interaction.guild
            if guild is None or runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للإدارة فقط.", ephemeral=True)
            if interaction.user.id != self.requester_id:
                return await interaction.response.send_message(
                    "❌ التأكيد مرتبط بالعضو اللي فتحه بس — افتح الحذف من جديد بنفسك.", ephemeral=True)
            ch = guild.get_channel(self.channel_id)
            if ch is None:
                return await interaction.response.send_message("❌ الروم محذوفة بالفعل.", ephemeral=True)
            # إصلاح M34: إعادة فحص حماية القنوات الحرجة وقت التأكيد (الاسم ممكن يكون اتغير).
            if C.normalize_discord_name(getattr(ch, "name", "")) in _arm_critical_channel_names():
                return await interaction.response.send_message(
                    "🛡️ القناة دي من قنوات الأمان/السجلات الأساسية ومحمية من الحذف.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            try:
                await ch.delete(reason=f"AdminRoomManager delete by {interaction.user}")
                await runtime._send_server_log(
                    guild, "🗑️ حذف روم إدارية | Room Deleted",
                    f"بواسطة {interaction.user.mention}\nالروم: `#{self.channel_name}`", 0xE74C3C)
                await interaction.followup.send(f"🗑️ تم حذف `#{self.channel_name}` نهائيًا.", ephemeral=True)
            except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                await interaction.followup.send(f"❌ {ex}", ephemeral=True)
            self.stop()


    class AdminDeleteChannelPickView(_SafeView):
        def __init__(self):
            super().__init__(timeout=120)
            csel = discord.ui.ChannelSelect(
                placeholder="🗑️ اختار الروم اللي عايز تحذفها",
                channel_types=[discord.ChannelType.text, discord.ChannelType.voice],
                custom_id="arm_pick_del")
            csel.callback = self._pick
            self.add_item(csel)

        async def _pick(self, interaction: discord.Interaction):
            # إصلاح M34: بوابة مستوى إدارة عند الاختيار نفسه (ما كانتش موجودة هنا).
            if runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للإدارة فقط (مستوى 3+).", ephemeral=True)
            cid = int((interaction.data or {}).get("values", ["0"])[0])
            ch = interaction.guild.get_channel(cid) if interaction.guild else None
            if ch is None:
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            # إصلاح M34: حماية القنوات الحرجة بالمطابِقة القياسية (تطبيع Bold/مسافات/أحرف).
            if C.normalize_discord_name(getattr(ch, "name", "")) in _arm_critical_channel_names():
                return await interaction.response.send_message(
                    "🛡️ القناة دي من قنوات الأمان/السجلات الأساسية ومحمية من الحذف.", ephemeral=True)
            await interaction.response.send_message(
                f"⚠️ متأكد إنك عايز تحذف {ch.mention} نهائيًا؟",
                view=runtime.AdminDeleteConfirmView(ch.id, ch.name, interaction.user.id), ephemeral=True)


    class AdminRoomManagerView(_SafeView):
        """اللوحة الثابتة في 🛠️・manage-rooms-إدارة-الرومات (للإدارة فقط)."""
        def __init__(self):
            super().__init__(timeout=None)

        def _is_staff(self, interaction: discord.Interaction) -> bool:
            return interaction.guild is not None and isinstance(interaction.user, discord.Member) \
                and runtime.staff_level(interaction.user) >= 3

        @discord.ui.button(label="➕ إنشاء روم جديدة | Create Room",
                           style=discord.ButtonStyle.success, custom_id="arm_create", row=0)
        async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            if not self._is_staff(interaction):
                return await interaction.response.send_message("❌ للإدارة فقط (مشرف فأعلى).", ephemeral=True)
            await interaction.response.send_message(
                "### 🛠️ **معالج إنشاء روم جديدة**\n"
                "1. اختر القسم.\n"
                "2. اختر نوع الروم.\n"
                "3. اختر اللون، إذا رغبت.\n"
                "4. اضغط الزر الأخضر لكتابة الاسم والتفاصيل والمحتوى:",
                view=runtime.AdminRoomWizardView(interaction.guild), ephemeral=True)

        @discord.ui.button(label="✏️ تعديل روم / محتوى | Edit Room",
                           style=discord.ButtonStyle.primary, custom_id="arm_edit", row=0)
        async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            if not self._is_staff(interaction):
                return await interaction.response.send_message("❌ للإدارة فقط (مشرف فأعلى).", ephemeral=True)
            await interaction.response.send_message(
                "✏️ اختار الروم اللي عايز تعدّلها أو تنشر فيها محتوى منسّق:",
                view=runtime.AdminEditChannelPickView(), ephemeral=True)

        @discord.ui.button(label="🗑️ حذف روم | Delete Room",
                           style=discord.ButtonStyle.danger, custom_id="arm_delete", row=0)
        async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            if not self._is_staff(interaction):
                return await interaction.response.send_message("❌ للإدارة فقط (مشرف فأعلى).", ephemeral=True)
            await interaction.response.send_message(
                "🗑️ اختار الروم المراد حذفها:",
                view=runtime.AdminDeleteChannelPickView(), ephemeral=True)

        @discord.ui.button(label="📊 تقرير الرومات | Rooms report",
                           style=discord.ButtonStyle.secondary, custom_id="arm_report", row=1)
        async def report_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await send_admin_rooms_report(interaction)


    @app_commands.command(name="managerooms",
                      description="🛠️ لوحة الإدارة لإنشاء أو تعديل أو تنسيق رومات السيرفر")
    @app_commands.guild_only()
    @app_commands.default_permissions(kick_members=True)
    @runtime.need_level(3)
    async def manage_rooms_cmd(interaction: discord.Interaction):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        await interaction.response.send_message(
            embed=runtime.admin_rooms_panel_embed(), view=runtime.AdminRoomManagerView(), ephemeral=True)


    @tasks.loop(seconds=30)
    async def temp_voice_cleanup():
        """Delete empty temp voices through a durable, no-blind-retry intent."""
        if not runtime._AUTO_ROOM_CLEANUP_ENABLED:
            return
        try:
            if not runtime.bot.is_ready() or not runtime.bot.intents.voice_states:
                return
            now = runtime.time.time()
            if type(now) not in (int, float) or not math.isfinite(now):
                return
            rows = runtime._db.execute(
                "SELECT guild_id, channel_id, owner_id, created_at FROM temp_voices").fetchall()
            for gid, cid, owner_id, created in rows:
                try:
                    if (type(gid) is not int or gid <= 0 or type(cid) is not int or cid <= 0
                            or type(owner_id) is not int or owner_id <= 0
                            or type(created) not in (int, float) or not math.isfinite(created)
                            or now - created < 10):
                        continue  # Delay after creation; malformed/future rows are not empty proof.
                    guild = runtime.bot.get_guild(gid)
                    if guild is None or getattr(guild, "unavailable", True) is not False:
                        continue
                    ch = guild.get_channel(cid)
                    if (not isinstance(ch, discord.VoiceChannel)
                            or getattr(ch, "id", None) != cid
                            or getattr(getattr(ch, "guild", None), "id", None) != gid
                            or guild.get_channel(cid) is not ch):
                        # A cache miss or wrong resource is not proof of deletion.
                        continue
                    members = getattr(ch, "members", None)
                    if not isinstance(members, list) or any(
                            getattr(member, "bot", None) is not True for member in members):
                        # Missing membership data and humans both block cleanup.
                        continue

                    intent = await runtime.connection.run_serialized_async(
                        runtime._db, temp_voice_deletion.prepare,
                        gid, cid, owner_id, created, now=now)
                    if intent is None:
                        # A previous dispatch, unknown outcome, or confirmed deletion is a fence.
                        continue
                    intent_id = intent["intent_id"]
                    nonce = intent["attempt_nonce"]

                    # Revalidate cache evidence after reserving and immediately before dispatch.
                    fresh = guild.get_channel(cid)
                    fresh_members = getattr(fresh, "members", None)
                    cache_still_empty = (
                        runtime.bot.is_ready() and runtime.bot.intents.voice_states
                        and getattr(guild, "unavailable", True) is False and fresh is ch
                        and isinstance(fresh_members, list)
                        and all(getattr(member, "bot", None) is True for member in fresh_members)
                    )
                    if not cache_still_empty:
                        await runtime.connection.run_serialized_async(
                            runtime._db, temp_voice_deletion.cancel_prepared,
                            intent_id, nonce, now=runtime.time.time())
                        continue

                    dispatching = await runtime.connection.run_serialized_async(
                        runtime._db, temp_voice_deletion.mark_dispatching,
                        intent_id, nonce, now=runtime.time.time())
                    if not dispatching:
                        continue
                    try:
                        await ch.delete(reason="فويس مؤقت فاضي")
                    except Exception:
                        log.exception("Temporary voice cleanup delete outcome is uncertain")
                        try:
                            await runtime.connection.run_serialized_async(
                                runtime._db, temp_voice_deletion.mark_unknown,
                                intent_id, nonce, now=runtime.time.time())
                        except Exception:
                            # The committed dispatching state itself remains a no-retry fence.
                            log.exception("Temporary voice uncertainty could not be finalized")
                        continue

                    try:
                        removed = await runtime.connection.run_serialized_async(
                            runtime._db, temp_voice_deletion.finalize_deleted,
                            intent_id, nonce, now=runtime.time.time())
                        if removed is not True:
                            log.warning(
                                "Discord confirmed temp-voice deletion; ledger finalization needs review")
                    except (sqlite3.Error, TypeError, ValueError):
                        # The durable dispatching claim remains and blocks another delete.
                        log.exception("Confirmed temp-voice deletion needs ledger review")
                except Exception:
                    log.exception("Temporary voice cleanup skipped an uncertain room")
        except Exception:
            log.exception("Temporary voice cleanup could not read its ledger")


    @temp_voice_cleanup.before_loop
    async def _before_tvc():
        await runtime.bot.wait_until_ready()


    @tasks.loop(seconds=30)
    async def smart_room_cleanup():
        """⏳ شبكة الأمان الدورية: روم فاضية = حذف فوري."""
        if not runtime._AUTO_ROOM_CLEANUP_ENABLED:
            return
        try:
            now = runtime.time.time()
            rows = runtime._db.execute("SELECT category_id FROM smart_rooms").fetchall()
            for (cat_id,) in rows:
                try:
                    room = runtime._sr_row(cat_id)
                    if room is None:
                        continue
                    if runtime._sr_in_voice(room):
                        continue
                    age = now - room["created_at"]
                    if room["category_id"] in runtime.SR_JOINED:
                        # كانت شغالة — بتموت أول ما تفضى (بعد مهلة الأمان القصيرة)
                        if age >= C.SMART_EMPTY_GRACE:
                            await runtime.delete_smart_room(room,
                                                    reason="الفويس فضى — حذف تلقائي")
                    elif age >= C.SMART_MIN_LIFE:
                        # محدش دخلها خالص — بتتحذف عشان مفيش رومات مهجورة
                        await runtime.delete_smart_room(room,
                                                reason="محدش دخلها — حذف تلقائي")
                except Exception as ex:  # noqa: BLE001 - preserve cleanup failure boundary
                    print(f"[smart-room-cleanup] {cat_id}: {ex}")
        except Exception as ex:  # noqa: BLE001 - preserve cleanup failure boundary
            print(f"[smart-room-cleanup] {ex}")


    @smart_room_cleanup.before_loop
    async def _before_smart_cleanup():
        await runtime.bot.wait_until_ready()


    async def guarded_cleanup_pass():
        if (not C.GAME_ROOM_CLEANUP_ENABLED or not runtime._GAME_ROOM_RESERVATIONS_ENABLED
                or not runtime.bot.is_ready() or not runtime.bot.intents.voice_states):
            cleanup_observations.clear()
            return
        # إصلاح H9: إعادة المطالبة بمطالبات التنظيف العالقة (dispatching أقدم من 10 دقائق)
        # قبل المطالبة بجديدة، عشان انقطاع أثناء الحذف ما يسدّش تنظيف الروومات للأبد.
        try:
            records = await asyncio.to_thread(room_cleanup.candidates, C.DB_FILE)
        except (sqlite3.Error, OSError, ValueError, game_room_reservations.RoomReservationConflict):
            # إصلاح M27: أكثر من 500 روم ما بيسقطش الدورة — نصفّح على صفحات محدودة العدد
            records = []
            try:
                for _page in range(8):  # 8 × 500 = 4000 روم كحد أقصى لكل دورة
                    batch = await asyncio.to_thread(
                        room_cleanup.candidates, C.DB_FILE, 500, _page * 500, False)
                    records.extend(batch)
                    if len(batch) < 500:
                        break
            except (sqlite3.Error, OSError, ValueError,
                    game_room_reservations.RoomReservationConflict):
                cleanup_observations.clear()
                log.warning("Cleanup records unavailable or truncated; no deletion attempted")
                return
        if records:
            stale_guild_ids = {row[0] for row in records}
            for stale_guild_id in list(stale_guild_ids)[:64]:
                try:
                    await asyncio.to_thread(room_cleanup.reclaim_stale, C.DB_FILE, stale_guild_id)
                except (sqlite3.Error, OSError, ValueError,
                        game_room_reservations.RoomReservationConflict):
                    log.exception("Stale cleanup claim reclaim failed for guild %s", stale_guild_id)
        now = runtime.time.monotonic()
        present = set()
        for guild_id, channel_id, owner_id, game in records:
            present.add(channel_id)
            guild = runtime.bot.get_guild(guild_id)
            vc = guild.get_channel(channel_id) if guild else None
            if (guild is None or getattr(guild, "unavailable", True) is not False
                    or not isinstance(vc, discord.VoiceChannel)
                    or getattr(getattr(vc, "guild", None), "id", None) != guild_id
                    or not isinstance(getattr(vc, "members", None), list) or vc.members):
                cleanup_observations.pop(channel_id, None)
                continue
            observed = cleanup_observations.get(channel_id)
            if observed is None:
                observed = runtime_cache.bounded_store(
                    cleanup_observations, channel_id, now, max_entries=500)
            if now < observed or now - observed < C.GAME_ROOM_CLEANUP_GRACE_SECONDS:
                continue
            try:
                game_id = game_room_identity.identify(game)
                if game_id is None:
                    continue
                room = await asyncio.to_thread(room_cleanup.read_room, C.DB_FILE, guild_id, channel_id)
                if room is None or room["owner_id"] != owner_id:
                    continue
                nonce, attempt = await asyncio.to_thread(room_cleanup.prepare, C.DB_FILE, guild_id,
                                                         game_id, channel_id, owner_id)
                await runtime.delete_game_room(room, reason="Empty room grace period",
                                               cleanup_claim=(game_id, nonce, attempt, observed))
            except (sqlite3.Error, OSError, ValueError, TypeError, game_room_reservations.RoomReservationConflict):
                log.warning("Cleanup reservation unavailable or uncertain; no automatic retry")
        for channel_id in set(cleanup_observations) - present:
            cleanup_observations.pop(channel_id, None)

    @tasks.loop(seconds=10)
    async def guarded_room_cleanup():
        # M-fix: حماية خارجية للدورة كاملة — استثناء غير متوقع من أي مسار
        # ما يلغيش المهمة صامتًا (الـ catches الداخلية حصرية بأنواع معروفة)
        try:
            await guarded_cleanup_pass()
        except Exception:  # noqa: BLE001 — الدورة الجاية تعيد المحاولة
            log.exception("guarded_room_cleanup pass failed safely")

    @guarded_room_cleanup.before_loop
    async def wait_guarded_room_cleanup():
        await runtime.bot.wait_until_ready()

    @tasks.loop(seconds=10)
    async def game_room_cleanup():
        """تنظيف روومات الألعاب الفاضية بعد مهلة الـ 10 ثوانٍ بالظبط (أو 90ث لو محدش دخلها)."""
        if not runtime._AUTO_ROOM_CLEANUP_ENABLED:
            return
        try:
            now = runtime.time.time()
            rows = runtime._db.execute("SELECT channel_id FROM game_rooms").fetchall()
            for (cid,) in rows:
                try:
                    room = runtime._gr_row(cid)
                    if room is None:
                        continue
                    guild = runtime.bot.get_guild(room["guild_id"])
                    if guild is None:
                        continue
                    vc = guild.get_channel(cid)
                    if not isinstance(vc, discord.VoiceChannel):
                        await runtime.delete_game_room(room, reason="القناة لم تعد موجودة")
                        continue
                    humans = runtime._gr_humans(vc)
                    if humans:
                        if room["empty_since"] > 0:
                            room["empty_since"] = 0.0
                            runtime._gr_save(room)
                        continue
                    if room["joined_ever"]:
                        if room["empty_since"] <= 0:
                            room["empty_since"] = now
                            runtime._gr_save(room)
                        elif now - room["empty_since"] >= C.GAME_ROOM_EMPTY_GRACE:
                            await runtime.delete_game_room(
                                room, reason=f"فاضية لمدة {C.GAME_ROOM_EMPTY_GRACE} ثانية")
                    else:
                        if now - room["created_at"] >= C.GAME_ROOM_ABANDON_LIFE:
                            await runtime.delete_game_room(room, reason="محدش دخلها خلال 90 ثانية")
                except Exception as ex:  # noqa: BLE001 - preserve cleanup failure boundary
                    print(f"[game-room-cleanup] {cid}: {ex}")
        except Exception as ex:  # noqa: BLE001 - preserve cleanup failure boundary
            print(f"[game-room-cleanup] {ex}")


    @game_room_cleanup.before_loop
    async def _before_game_room_cleanup():
        await runtime.bot.wait_until_ready()

    def room_cleanup_status() -> dict:
        temp_running = temp_voice_cleanup.is_running()
        smart_running = smart_room_cleanup.is_running()
        fast_running = game_room_cleanup.is_running()
        guarded_running = guarded_room_cleanup.is_running()
        return {
            "legacy_enabled": bool(runtime._AUTO_ROOM_CLEANUP_ENABLED),
            "temp_voice_enabled": bool(runtime._AUTO_ROOM_CLEANUP_ENABLED),
            "temp_voice_running": temp_running,
            "smart_enabled": bool(runtime._AUTO_ROOM_CLEANUP_ENABLED),
            "smart_running": smart_running,
            "fast_enabled": bool(runtime._AUTO_ROOM_CLEANUP_ENABLED),
            "fast_running": fast_running,
            "guarded_enabled": bool(C.GAME_ROOM_CLEANUP_ENABLED
                                     and runtime._GAME_ROOM_RESERVATIONS_ENABLED),
            "guarded_running": guarded_running,
            "cleanup_running": any((temp_running, smart_running, fast_running, guarded_running)),
            "empty_grace_seconds": int(C.GAME_ROOM_EMPTY_GRACE),
            "never_joined_seconds": int(C.GAME_ROOM_ABANDON_LIFE),
            "guarded_grace_seconds": int(C.GAME_ROOM_CLEANUP_GRACE_SECONDS),
        }

    async def start_room_cleanup_tasks() -> dict:
        """Start only cleanup loops whose independent safety gates are already enabled."""
        requested = []
        if runtime._AUTO_ROOM_CLEANUP_ENABLED:
            for name, task in (("TempVoice", temp_voice_cleanup),
                               ("SmartRooms", smart_room_cleanup),
                               ("GameRooms", game_room_cleanup)):
                if not task.is_running():
                    task.start()
                    requested.append(name)
        if C.GAME_ROOM_CLEANUP_ENABLED and runtime._GAME_ROOM_RESERVATIONS_ENABLED:
            if not guarded_room_cleanup.is_running():
                guarded_room_cleanup.start()
                requested.append("GuardedCleanup")
        await asyncio.sleep(0)
        return {"requested": requested, "status": room_cleanup_status()}

    async def stop_room_cleanup_tasks() -> dict:
        requested = []
        for name, task in (("TempVoice", temp_voice_cleanup),
                           ("SmartRooms", smart_room_cleanup),
                           ("GameRooms", game_room_cleanup),
                           ("GuardedCleanup", guarded_room_cleanup)):
            if task.is_running():
                task.cancel()
                requested.append(name)
        await asyncio.sleep(0)
        return {"requested": requested, "status": room_cleanup_status()}

    def _mover_authorized(member: discord.Member) -> bool:
        """النقل محصور على رتبة النقل أو الدعم الفني فما فوق.

        [Zero-Betrayal] رتبة النقل صلاحياتها صفر على مستوى السيرفر — النقل يتم حصريًا
        عبر أمر البوت المسجّل والمراقَب، فتقدر تعمل «ناقل أعضاء» بدون administrator
        ولا أي صلاحية خطيرة، وكل عملية تُسجّل في punishment-log باسم المنفّذ.
        """
        if runtime.staff_level(member) >= 2:
            return True
        mover = runtime.get_role(member.guild, C.MOVER_ROLE)
        return bool(mover and mover in member.roles)

    @app_commands.command(name="move",
                          description="🚚 نقل عضو لروم صوتي (رتبة النقل/الإدارة) | Move a member")
    @app_commands.guild_only()
    @app_commands.describe(member="العضو المراد نقله", channel="الروم الصوتي الهدف")
    async def move_member_cmd(interaction: discord.Interaction, member: discord.Member,
                              channel: discord.VoiceChannel):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("❌ للسيرفر فقط | Server only.", ephemeral=True)
        if not _mover_authorized(interaction.user):
            return await interaction.response.send_message(
                f"❌ النقل محصور على رتبة **{C.MOVER_ROLE}** أو الإدارة الفنية فما فوق.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        if member.bot:
            return await interaction.response.send_message("❌ لا يمكن نقل البوتات.", ephemeral=True)
        source = member.voice.channel if member.voice else None
        if source is None:
            return await interaction.response.send_message(
                f"❌ {member.display_name} مش في أي روم صوتي الآن.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        if source.id == channel.id:
            return await interaction.response.send_message(
                "⚠️ العضو في الروم الهدف أصلًا.", ephemeral=True)
        try:
            await member.move_to(channel, reason=f"نقل عبر /move بواسطة {interaction.user}")
        except Exception:
            return await interaction.response.send_message(
                "❌ تعذّر النقل — تأكد إن العضو لسه في الفويس وأن البوت يقدر يشوف الرومين.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.send_message(
            f"✅ تم نقل **{member.display_name}** من `{source.name}` إلى `{channel.name}`.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await runtime.log_action(
            interaction.guild, "🚚 نقل عضو عبر /move",
            f"المنفّذ: {interaction.user.mention}\nالعضو: {member.mention}\n"
            f"من `{source.name}` إلى `{channel.name}`", 0x16A085)

    @app_commands.command(name="move_all",
                          description="🚚 نقل كل أعضاء روم صوتي لروم آخر (رتبة النقل/الإدارة) | Mass move")
    @app_commands.guild_only()
    @app_commands.describe(source="الروم المصدر", target="الروم الهدف")
    async def move_all_cmd(interaction: discord.Interaction, source: discord.VoiceChannel,
                           target: discord.VoiceChannel):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("❌ للسيرفر فقط | Server only.", ephemeral=True)
        if not _mover_authorized(interaction.user):
            return await interaction.response.send_message(
                f"❌ النقل محصور على رتبة **{C.MOVER_ROLE}** أو الإدارة الفنية فما فوق.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        if source.id == target.id:
            return await interaction.response.send_message(
                "⚠️ المصدر والهدف نفس الروم.", ephemeral=True)
        members = [m for m in source.members if not m.bot]
        if not members:
            return await interaction.response.send_message(
                f"❌ روم `{source.name}` فاضي (مفيش أعضاء بشر).", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.defer(ephemeral=True, thinking=True)
        moved, failed = 0, 0
        for m in members:
            try:
                await m.move_to(target, reason=f"نقل جماعي /move_all بواسطة {interaction.user}")
                moved += 1
            except Exception:
                failed += 1
        result_txt = (f"✅ تم نقل **{moved}/{len(members)}** من `{source.name}` إلى `{target.name}`."
                      + (f"\n⚠️ فشل نقل {failed} عضو/أعضاء." if failed else ""))
        await interaction.followup.send(result_txt,
                                        ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())
        await runtime.log_action(
            interaction.guild, "🚚 نقل جماعي عبر /move_all",
            f"المنفّذ: {interaction.user.mention}\n"
            f"من `{source.name}` إلى `{target.name}` — نجح {moved} وفشل {failed}", 0x16A085)

    return SimpleNamespace(
        _before_game_room_cleanup=_before_game_room_cleanup,
        game_room_cleanup=game_room_cleanup,
        clear_cleanup_observations=cleanup_observations.clear,
        invalidate_cleanup_voice_observations=invalidate_cleanup_voice_observations,
        guarded_cleanup_pass=guarded_cleanup_pass,
        guarded_room_cleanup=guarded_room_cleanup,
        room_cleanup_status=room_cleanup_status,
        start_room_cleanup_tasks=start_room_cleanup_tasks,
        stop_room_cleanup_tasks=stop_room_cleanup_tasks,
        _before_smart_cleanup=_before_smart_cleanup,
        smart_room_cleanup=smart_room_cleanup,
        _before_tvc=_before_tvc,
        temp_voice_cleanup=temp_voice_cleanup,
        handle_temp_voice_join=handle_temp_voice_join,
        TempVoiceNameModal=TempVoiceNameModal,
        _tv_build_overwrites=_tv_build_overwrites,
        _tv_sync_overwrites=_tv_sync_overwrites,
        TempVoiceControlView=TempVoiceControlView,
        TempVoiceMoveView=TempVoiceMoveView,
        TempVoiceLimitView=TempVoiceLimitView,
        _sr_row=_sr_row,
        _sr_by_chat=_sr_by_chat,
        _sr_by_voice=_sr_by_voice,
        _sr_save=_sr_save,
        _sr_names=_sr_names,
        _sr_title=_sr_title,
        _sr_voices=_sr_voices,
        _sr_in_voice=_sr_in_voice,
        _sr_owner_overwrite=_sr_owner_overwrite,
        _sr_color=_sr_color,
        _sr_card_embed=_sr_card_embed,
        _sr_panel_embed=_sr_panel_embed,
        sr_panel_embed=sr_panel_embed,
        hangout_hub_panel_embed=hangout_hub_panel_embed,
        create_smart_room=create_smart_room,
        _create_smart_room_inner=_create_smart_room_inner,
        _sr_announce_lfg=_sr_announce_lfg,
        delete_smart_room=delete_smart_room,
        sr_update_card=sr_update_card,
        _sr_transfer=_sr_transfer,
        _sr_wizard_embed=_sr_wizard_embed,
        _sr_game_embed=_sr_game_embed,
        SmartRoomCreateView=SmartRoomCreateView,
        SmartWizardView=SmartWizardView,
        SmartCardView=SmartCardView,
        SmartRoomDeleteConfirmView=SmartRoomDeleteConfirmView,
        SmartOwnerPanelView=SmartOwnerPanelView,
        SmartLimitSelectView=SmartLimitSelectView,
        SmartKickSelectView=SmartKickSelectView,
        SmartTransferSelectView=SmartTransferSelectView,
        SmartRenameModal=SmartRenameModal,
        smart_owner_left_guild=smart_owner_left_guild,
        smart_voice_track=smart_voice_track,
        _sr_sweep_empty=_sr_sweep_empty,
        smart_reconcile=smart_reconcile,
        _gr_row=_gr_row,
        _gr_save=_gr_save,
        _gr_delete_db=_gr_delete_db,
        _gr_save_preset=_gr_save_preset,
        _gr_get_preset=_gr_get_preset,
        _gr_mode_limit=_gr_mode_limit,
        _gr_mode_meta=_gr_mode_meta,
        _gr_channel_name=_gr_channel_name,
        _gr_default_status=_gr_default_status,
        _gr_can_rename=_gr_can_rename,
        _gr_record_rename=_gr_record_rename,
        _gr_schedule_deferred_rename=_gr_schedule_deferred_rename,
        _gr_match_game_name=_gr_match_game_name,
        _gr_canonical_game=_gr_canonical_game,
        _gr_find_active_game_room=_gr_find_active_game_room,
        game_room_audit_cmd=game_room_audit_cmd,
        game_room_intents_cmd=game_room_intents_cmd,
        _room_backfill_visible=_room_backfill_visible,
        _apply_room_backfill=_apply_room_backfill,
        RoomBackfillConfirmView=RoomBackfillConfirmView,
        game_room_prepare_cmd=game_room_prepare_cmd,
        _room_recovery_admin=_room_recovery_admin,
        _room_recovery_live_check=_room_recovery_live_check,
        _channel_exists_live=_channel_exists_live,
        _room_recovery_candidates=_room_recovery_candidates,
        RoomRecoveryConfirmView=RoomRecoveryConfirmView,
        game_room_recover_cmd=game_room_recover_cmd,
        room_release_cmd=room_release_cmd,
        RoomReleaseConfirmView=RoomReleaseConfirmView,
        _gr_detect_member_game=_gr_detect_member_game,
        _gr_majority_game=_gr_majority_game,
        _gr_humans=_gr_humans,
        _gr_build_overwrites=_gr_build_overwrites,
        _gr_apply_status=_gr_apply_status,
        game_hub_panel_embed=game_hub_panel_embed,
        _gr_panel_embed=_gr_panel_embed,
        _gr_refresh_panel=_gr_refresh_panel,
        _gr_refresh_lfg=_gr_refresh_lfg,
        create_game_room=create_game_room,
        _notify_lfg_interested=_notify_lfg_interested,
        _notify_room_open_lfg=_notify_room_open_lfg,
        delete_game_room=delete_game_room,
        _gr_transfer_owner=_gr_transfer_owner,
        handle_game_join_voice=handle_game_join_voice,
        game_voice_track=game_voice_track,
        _gr_identity_change_allowed=_gr_identity_change_allowed,
        game_presence_track=game_presence_track,
        game_owner_left_guild=game_owner_left_guild,
        game_rooms_reconcile=game_rooms_reconcile,
        _gr_btn_cooldown=_gr_btn_cooldown,
        _gameroom_mention=_gameroom_mention,
        open_team_room_wizard=open_team_room_wizard,
        send_member_rooms_report=send_member_rooms_report,
        send_admin_rooms_report=send_admin_rooms_report,
        HangoutHubView=HangoutHubView,
        GameHubPanelView=GameHubPanelView,
        GameCreateWizardView=GameCreateWizardView,
        GameKnockPickView=GameKnockPickView,
        GameKnockApproveView=GameKnockApproveView,
        GameRoomDeleteConfirmView=GameRoomDeleteConfirmView,
        GameRoomPanelView=GameRoomPanelView,
        lfg_interest_cmd=lfg_interest_cmd,
        GameModeSwitchView=GameModeSwitchView,
        GameRenameModal=GameRenameModal,
        GameStatusModal=GameStatusModal,
        GameStatusView=GameStatusView,
        GamePermitSelectView=GamePermitSelectView,
        GameBlockSelectView=GameBlockSelectView,
        GameTransferSelectView=GameTransferSelectView,
        GameActivitySelectView=GameActivitySelectView,
        gameroom_cmd=gameroom_cmd,
        admin_rooms_panel_embed=admin_rooms_panel_embed,
        _parse_color_input=_parse_color_input,
        AdminCreateRoomModal=AdminCreateRoomModal,
        AdminRoomWizardView=AdminRoomWizardView,
        AdminEditMetaModal=AdminEditMetaModal,
        AdminPostContentModal=AdminPostContentModal,
        AdminEditRoomActionsView=AdminEditRoomActionsView,
        AdminEditChannelPickView=AdminEditChannelPickView,
        AdminDeleteConfirmView=AdminDeleteConfirmView,
        AdminDeleteChannelPickView=AdminDeleteChannelPickView,
        AdminRoomManagerView=AdminRoomManagerView,
        # إصلاح M34: مساعدات الصلاحيات والحماية مكشوفة للاختبارات.
        _arm_critical_channel_names=_arm_critical_channel_names,
        _arm_room_owner_id=_arm_room_owner_id,
        manage_rooms_cmd=manage_rooms_cmd,
        move_member_cmd=move_member_cmd,
        move_all_cmd=move_all_cmd,
        _mover_authorized=_mover_authorized,
    )


class Rooms(commands.Cog):
    """Room controls with existing runtime state and safety guards."""

    def __init__(self, bindings, safe_view, safe_modal):
        self.components = _make_components(_Runtime(bindings), safe_view, safe_modal)

    async def cog_load(self):
        if C.GAME_ROOM_CLEANUP_ENABLED and C.GAME_ROOM_RESERVATIONS_ENABLED:
            self.components.guarded_room_cleanup.start()

    async def cog_unload(self):
        self.components.guarded_room_cleanup.cancel()

    @commands.Cog.listener()
    async def on_disconnect(self):
        self.components.clear_cleanup_observations()

    @commands.Cog.listener()
    async def on_guild_unavailable(self, guild):
        self.components.clear_cleanup_observations()

    def register_persistent_views(self, bot):
        ui = self.components
        for view in (ui.TempVoiceControlView, ui.SmartRoomCreateView, ui.SmartCardView,
                     ui.GameHubPanelView, ui.GameRoomPanelView, ui.GameKnockApproveView,
                     ui.AdminRoomManagerView, ui.HangoutHubView):
            bot.add_view(view())
