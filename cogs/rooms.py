"""Smart rooms, temporary voice and game-room controls.

Shared services are resolved lazily from the host; import does not open a DB
or contact Discord. Reservation and cleanup feature flags remain with the host.
"""
import asyncio
import logging
import math
import sqlite3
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
from db import room_cleanup, temp_voice_deletion

log = logging.getLogger(__name__)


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
        guild = member.guild
        key = (guild.id, member.id)
        now = runtime.time.time()
        if now - runtime.TEMP_VOICE_COOLDOWN.get(key, 0) < 10:
            return
        inflight_key = ("tv", guild.id, member.id)
        if not runtime_cache.bounded_add(
                runtime._USER_CREATE_INFLIGHT, inflight_key, max_entries=4096):
            return
        runtime_cache.bounded_store(runtime.TEMP_VOICE_COOLDOWN, key, now, max_entries=2048)
        try:
            # اسم الروم = اللعبة التي يلعبها العضو حاليًا من نشاط ديسكورد (أو اسمه)
            detected = runtime._gr_detect_member_game(member)
            if detected:
                em, gn = detected
                ch_name = C.bidi_name(f"{em}・{C.beautify_en(gn)} ｜ {member.display_name}", 32)
            else:
                ch_name = C.bidi_name(f"🔊・{member.display_name}", 32)
            vcat = runtime.find_category(guild, C.CAT_VOICE) or channel.category
            # بدون manage_channels أو move_members الخام — التحكم عبر اللوحة،
            # وكل أعضاء السكواد يقدروا يكتبوا في شات الفويس (مع قفل الإزعاج والتطبيقات الخارجية والـ Polls)
            overwrites = {
                **runtime.verified_ows(guild, send=True),
                member: runtime.ov(view_channel=True, connect=True, speak=True, stream=True,
                           send_messages=True, read_message_history=True,
                           **runtime._ZERO_NOISE_MEMBER_LOCK),
                **runtime.staff_ows(guild),
            }
            try:
                vc = await guild.create_voice_channel(ch_name, category=vcat,
                                                      overwrites=overwrites,
                                                      user_limit=4,
                                                      reason=f"فويس مؤقت — {member.display_name}")
            except Exception:
                log.exception("Unable to create temporary voice channel")
                return
            runtime._db.execute("INSERT OR REPLACE INTO temp_voices (guild_id, channel_id, owner_id, "
                        "created_at) VALUES (?,?,?,?)",
                        (guild.id, vc.id, member.id, runtime.time.time()))
            runtime._db.commit()
            try:
                await member.move_to(vc, reason="فويس مؤقت")
            except Exception:
                log.exception("Room operation failed")
            # لوحة تحكم في شات الفويس
            try:
                await vc.send(
                    f"🎛️ **{member.display_name}** — ده رومك الخاص!",
                    view=runtime.TempVoiceControlView(vc.id, member.id))
            except Exception:
                log.exception("Room operation failed")
        finally:
            runtime._USER_CREATE_INFLIGHT.discard(inflight_key)


    class TempVoiceNameModal(_SafeModal, title="✏️ تغيير اسم الروم"):
        new_name = discord.ui.Label(text="الاسم الجديد", component=discord.ui.TextInput(max_length=32))

        def __init__(self, channel_id: int):
            super().__init__()
            self.channel_id = channel_id

        async def on_submit(self, interaction: discord.Interaction):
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
            row = runtime._db.execute("SELECT owner_id FROM temp_voices WHERE channel_id=?",
                              (ch.id,)).fetchone()
            old_owner = interaction.guild.get_member(row[0]) if row else None
            if old_owner and old_owner.voice and old_owner.voice.channel == ch:
                return await interaction.response.send_message(
                    "❌ صاحب الروم لسه موجود جواه.", ephemeral=True)
            runtime._db.execute("UPDATE temp_voices SET owner_id=? WHERE channel_id=?",
                        (member.id, ch.id))
            runtime._db.commit()
            await runtime._tv_sync_overwrites(ch, reason="claim ownership")
            await interaction.response.send_message(
                f"👑 {member.mention} استلم ملكية الروم!", ephemeral=True)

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

        async def _pick_member(self, interaction: discord.Interaction):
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
                return await interaction.response.send_message(f"❌ مقدرتش أنقله: {e}",
                                                               ephemeral=True)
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
            ch = interaction.guild.get_channel(self.channel_id)
            if ch is None:
                return await interaction.response.send_message("❌ مش موجود.", ephemeral=True)
            await ch.edit(user_limit=n, reason="temp voice limit")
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
        runtime._db.execute(
            "INSERT OR REPLACE INTO smart_rooms (guild_id, category_id, chat_id, "
            "voice_ids, owner_id, kind, game, limit_n, locked, peak, card_id, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (room["guild_id"], room["category_id"], room["chat_id"],
             runtime.json.dumps(room["voice_ids"]), room["owner_id"], room["kind"],
             room["game"], room["limit_n"], int(room["locked"]), room["peak"],
             room["card_id"], room["created_at"]))
        runtime._db.commit()


    def _sr_delete(category_id: int):
        runtime._db.execute("DELETE FROM smart_rooms WHERE category_id=?", (category_id,))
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


    async def create_smart_room(guild: discord.Guild, owner: discord.Member,
                                kind: str, game_tuple=None):
        """إنشاء روم ذكية كاملة — يرجع (room أو None، رسالة خطأ)."""
        inflight_key = ("sr", guild.id, owner.id)
        if not runtime_cache.bounded_add(
                runtime._USER_CREATE_INFLIGHT, inflight_key, max_entries=4096):
            return None, "جاري إنشاء رومك دلوقتي بالفعل — استنى لحظة."
        try:
            return await runtime._create_smart_room_inner(guild, owner, kind, game_tuple)
        finally:
            runtime._USER_CREATE_INFLIGHT.discard(inflight_key)


    async def _create_smart_room_inner(guild: discord.Guild, owner: discord.Member,
                                       kind: str, game_tuple=None):
        now = runtime.time.time()
        # ── حواجز الذكاء ضد الفوضى ──
        last = runtime.SR_COOLDOWN.get((guild.id, owner.id), 0)
        if now - last < C.SMART_COOLDOWN:
            return None, (f"استنى {C.SMART_COOLDOWN - int(now - last)} ثانية "
                          "بين كل روم والتانية.")
        n_own = runtime._db.execute(
            "SELECT COUNT(*) FROM smart_rooms WHERE guild_id=? AND owner_id=?",
            (guild.id, owner.id)).fetchone()[0]
        if n_own >= C.SMART_MAX_PER_OWNER:
            return None, ("عندك روم ذكية شغالة أصلًا — افتحها بـ `/myroom` "
                          "وامسحها بـ 🗑️ الأول.")
        n_all = runtime._db.execute("SELECT COUNT(*) FROM smart_rooms WHERE guild_id=?",
                            (guild.id,)).fetchone()[0]
        if n_all >= C.SMART_MAX_ACTIVE:
            return None, (f"السيرفر مليان الروومات دلوقتي ({C.SMART_MAX_ACTIVE}) "
                          "— استنى واحدة تفضى.")

        cat_name, chat_name, voice_base, title = runtime._sr_names(kind, game_tuple)
        cat_name = C.bidi_name(cat_name, 100)
        chat_name = C.bidi_name(chat_name, 100)
        voice_names = [C.bidi_name(f"🔊・{voice_base} {index}", 100) for index in (1, 2)]
        v_role = runtime.get_role(guild, C.VERIFIED_ROLE)
        ows = {guild.default_role: runtime.ov(view_channel=False)}
        if v_role:
            ows[v_role] = runtime.ov(view_channel=True, send_messages=True,
                             read_message_history=True, connect=True, speak=True,
                             stream=True)
        ows[owner] = runtime._sr_owner_overwrite()
        ows.update(runtime.staff_ows(guild))

        # التصنيف بيقع بعد منطقة الصوت مباشرة
        pos = None
        vcat = discord.utils.get(guild.categories, name=C.CAT_VOICE)
        if vcat:
            pos = vcat.position + 1
        try:
            cat = await guild.create_category(cat_name, overwrites=ows,
                                              reason=f"روم ذكية — {owner.display_name}")
        except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
            return None, f"مقدرتش أعمل تصنيف الروم: {ex}"
        if pos is not None:
            try:
                await cat.edit(position=pos, reason="ترتيب الرومات الذكية")
            except Exception:
                log.exception("Room operation failed")

        try:
            chat = await cat.create_text_channel(
                chat_name,
                topic=(f"⏳ روم مؤقتة للـ {title} — بتتحذف لو الفويس فضى | "
                       f"Temporary room for {title}"),
                reason="روم ذكية")
            limit = 0
            if kind == "game" and game_tuple:
                limit = C.SMART_GAME_SQUADS.get(game_tuple[1], 0)
            v1 = await cat.create_voice_channel(
                voice_names[0], user_limit=limit or None, reason="روم ذكية")
            v2 = await cat.create_voice_channel(
                voice_names[1], user_limit=limit or None, reason="روم ذكية")
        except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
            for ch in [c for c in (locals().get("chat"), locals().get("v1"),
                                   locals().get("v2")) if c]:
                try:
                    await ch.delete(reason="تراجع إنشاء الروم")
                except Exception:
                    log.exception("Room operation failed")
            try:
                await cat.delete(reason="تراجع إنشاء الروم")
            except Exception:
                log.exception("Room operation failed")
            return None, f"مقدرتش أعمل رومات الروم: {ex}"

        room = {"guild_id": guild.id, "category_id": cat.id, "chat_id": chat.id,
                "voice_ids": [v1.id, v2.id], "owner_id": owner.id, "kind": kind,
                "game": title, "limit_n": limit, "locked": False, "peak": 0,
                "card_id": 0, "created_at": now}
        runtime._sr_save(room)

        # كارت الروم الحي — stateless من قاعدة البيانات، بيشتغل بعد أي restart
        try:
            card = await chat.send(embed=runtime._sr_card_embed(room), view=runtime.SmartCardView())
            room["card_id"] = card.id
            runtime._sr_save(room)
        except Exception:
            log.exception("Room operation failed")
        try:
            await chat.send(
                f"🎮 **روم «{title}» جاهزة!** | Room is live!\n"
                f"👑 {owner.mention} أنت المالك — عدّل كل حاجة من زر "
                f"**🎛️ التحكم** في الكارت فوق.\n"
                "⏳ الحذف التلقائي متوقف للمراجعة | Automatic cleanup disabled.")
        except Exception:
            log.exception("Room operation failed")
        runtime_cache.bounded_store(
            runtime.SR_COOLDOWN, (guild.id, owner.id), now, max_entries=2048)

        # تم إلغاء روم البحث عن فريق — اللاعب يفتح رومه وينتظر أصحابه مباشرة دون إعلان إضافي
        return room, ""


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
        """Delete only verified recorded resources; preserve records on uncertainty."""
        guild = runtime.bot.get_guild(room["guild_id"])
        if guild is None:
            return False
        cat = guild.get_channel(room["category_id"])
        if (not isinstance(cat, discord.CategoryChannel)
                or getattr(getattr(cat, "guild", None), "id", None) != guild.id):
            return False
        ids = [*room["voice_ids"], room["chat_id"]]
        if (not ids or len(ids) != len(set(ids))
                or {channel.id for channel in cat.channels} != set(ids)):
            return False
        channels = [guild.get_channel(channel_id) for channel_id in ids]
        if (any(not isinstance(channel, discord.VoiceChannel) for channel in channels[:-1])
                or not isinstance(channels[-1], discord.TextChannel)
                or any(getattr(channel, "category_id", None) != cat.id
                       or getattr(getattr(channel, "guild", None), "id", None) != guild.id
                       for channel in channels)):
            return False
        # No extra channel is ever deleted merely because it is in the category.
        # A partial or uncertain network outcome keeps the SQLite record for review.
        for channel in channels:
            try:
                await channel.delete(reason=f"روم ذكية: {reason}")
            except (discord.HTTPException, OSError):
                log.warning("Smart room deletion requires review")
                return False
        if any(channel.id not in set(ids) for channel in cat.channels):
            return False
        try:
            await cat.delete(reason=f"روم ذكية: {reason}")
        except (discord.HTTPException, OSError):
            log.warning("Smart room category deletion requires review")
            return False
        try:
            runtime._sr_delete(room["category_id"])
        except sqlite3.Error:
            log.exception("Smart room deletion record requires review")
            return False
        runtime.SR_OWNER_GONE.discard(room["category_id"])
        dur = max(1, int(runtime.time.time() - room["created_at"]))
        await runtime._send_server_log(
            guild, "🗑️ روم ذكية اتقفلت | Smart room closed",
            f"الروم: **{runtime._sr_title(room)}**\n"
            f"👑 المالك: <@{room['owner_id']}>\n"
            f"⏱️ عاشت: {dur // 60} دقيقة و{dur % 60} ثانية\n"
            f"🔥 الذروة: {room['peak']} عضو\n"
            f"السبب: {reason}", 0x95A5A6)

        return True


    async def sr_update_card(room: dict, force: bool = False):
        """تحديث الكارت الحي — مع debounce عشان موجة الانضمامات ما تضغطش الرسايل."""
        key = (room["guild_id"], room["category_id"])
        now = runtime.time.time()
        if not force and now - runtime.SR_CARD_DEBOUNCE.get(key, 0) < 2:
            if not runtime.SR_PENDING.get(key):
                runtime_cache.bounded_store(runtime.SR_PENDING, key, now, max_entries=512)

                async def _later():
                    await asyncio.sleep(3)
                    if runtime.SR_PENDING.pop(key, None) is not None:
                        fresh = runtime._sr_row(room["category_id"])
                        if fresh:
                            await runtime.sr_update_card(fresh, force=True)

                asyncio.create_task(_later())
            return
        runtime_cache.bounded_store(runtime.SR_CARD_DEBOUNCE, key, now, max_entries=512)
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


    async def _sr_transfer(guild: discord.Guild, room: dict,
                           new_owner: discord.Member):
        """نقل الملكية: صلاحيات + قاعدة بيانات + كارت + إعلان."""
        cat = guild.get_channel(room["category_id"])
        old_id = room["owner_id"]
        if isinstance(cat, discord.CategoryChannel):
            try:
                ows = {k: v for k, v in cat.overwrites.items()
                       if not (isinstance(k, discord.Member) and k.id == old_id)}
                ows[new_owner] = runtime._sr_owner_overwrite()
                await cat.edit(overwrites=ows, reason="نقل ملكية الروم")
            except Exception:
                log.exception("Room operation failed")
        room["owner_id"] = new_owner.id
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
            member = interaction.user
            if not isinstance(member, discord.Member):
                return await interaction.response.send_message(
                    "للسيرفرات فقط.", ephemeral=True)
            v_role = runtime.get_role(interaction.guild, C.VERIFIED_ROLE)
            if v_role is None:
                return await interaction.response.send_message(
                    "⚠️ السيرفر متجهزش — شغّل `/setup` الأول.", ephemeral=True)
            if v_role not in member.roles:
                return await interaction.response.send_message(
                    "⚠️ فعّل عضويتك الأول من روم التفعيل.", ephemeral=True)
            n_own = runtime._db.execute(
                "SELECT COUNT(*) FROM smart_rooms WHERE guild_id=? AND owner_id=?",
                (interaction.guild_id, member.id)).fetchone()[0]
            if n_own >= C.SMART_MAX_PER_OWNER:
                return await interaction.response.send_message(
                    "🎮 عندك روم شغالة أصلًا — استخدمها أو افتحها بـ `/myroom` "
                    "وامسحها الأول.", ephemeral=True)
            await interaction.response.send_message(embed=runtime._sr_wizard_embed(),
                                                    view=runtime.SmartWizardView(),
                                                    ephemeral=True)


    class SmartWizardView(_SafeView):
        """معالج الإنشاء: نوع → (لعبة) → إنشاء فوري + لوحة تحكم."""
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
            old = interaction.guild.get_member(room["owner_id"])
            if old and old.voice and old.voice.channel.id in room["voice_ids"]:
                return await interaction.response.send_message(
                    "❌ المالك لسه موجود في الفويس.", ephemeral=True)
            await runtime._sr_transfer(interaction.guild, room, member)
            await interaction.response.send_message(
                f"👑 {member.mention} استلم ملكية الروم — مبروك!",
                ephemeral=True)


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
            await interaction.response.defer(ephemeral=True)
            deleted = await runtime.delete_smart_room(
                room, reason=f"حذف يدوي بواسطة {interaction.user.display_name}")
            if not deleted:
                return await interaction.followup.send(
                    "⚠️ الإغلاق غير مكتمل أو غير مؤكد؛ السجل يحتاج مراجعة | Review required.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            await interaction.followup.send(
                "🗑️ اتمسحت الروم وقنواتها المسجلة | Recorded room closed.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
            self.stop()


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
            await runtime._sr_transfer(interaction.guild, room, member)
            await interaction.followup.send(
                f"👑 الملكية اتسلمت لـ {member.display_name}.", ephemeral=True)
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
                asyncio.create_task(runtime._sr_sweep_empty(left_room["category_id"]))


    async def _sr_sweep_empty(cat_id: int):
        if not runtime._AUTO_ROOM_CLEANUP_ENABLED:
            return
        await asyncio.sleep(max(1, C.SMART_EMPTY_GRACE))
        room = runtime._sr_row(cat_id)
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
        # In guarded mode with phase 9, prevent stale UI/event snapshots from
        # updating a claimed room or resurrecting it after confirmed deletion.
        guarded = runtime._GAME_ROOM_RESERVATIONS_ENABLED and bool(runtime._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_room_cleanup_attempts'").fetchone())
        clause = (" SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,? "
                  "WHERE EXISTS (SELECT 1 FROM game_room_reservations WHERE guild_id=? AND channel_id=? AND state='recorded') "
                  "AND NOT EXISTS (SELECT 1 FROM game_room_cleanup_attempts WHERE guild_id=? AND channel_id=?)"
                  if guarded else " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
        args = (room["channel_id"], room["guild_id"], room["owner_id"],
                room["game"], room["emoji"], room["mode"], int(room["limit_n"]),
                int(room["locked"]), int(room["name_pinned"]), room["status_text"],
                int(room["panel_msg_id"]), int(room["lfg_msg_id"]), int(room["lfg_channel_id"]),
                runtime.json.dumps(room["permitted_ids"]), runtime.json.dumps(room["blocked_ids"]),
                int(room["peak"]), int(room["joined_ever"]), float(room["empty_since"]), float(room["created_at"]))
        if guarded:
            args += (room["guild_id"], room["channel_id"], room["guild_id"], room["channel_id"])
        cursor = runtime._db.execute(
            "INSERT OR REPLACE INTO game_rooms "
            "(channel_id, guild_id, owner_id, game, emoji, mode, limit_n, "
            "locked, name_pinned, status_text, panel_msg_id, lfg_msg_id, "
            "lfg_channel_id, permitted_ids, blocked_ids, peak, joined_ever, "
            "empty_since, created_at)" + clause, args)
        runtime._db.commit()
        if guarded and cursor.rowcount != 1:
            raise game_room_reservations.RoomReservationConflict("Room is deleting or no longer recorded")


    def _gr_delete_db(channel_id: int):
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
        """يرجّع الحد الأقصى للروم حسب اللعبة والوضع (0 = مفتوح بلا حدود)."""
        info = C.GAME_ROOM_MODES.get(mode, C.GAME_ROOM_MODES["general"])
        base_limit = info[3]
        if base_limit is None:  # squad = حسب اللعبة
            return C.SMART_GAME_SQUADS.get(game, 4)
        return int(base_limit)


    def _gr_mode_meta(mode: str) -> tuple:
        return C.GAME_ROOM_MODES.get(mode, C.GAME_ROOM_MODES["general"])


    def _gr_channel_name(emoji: str, game: str, mode: str) -> str:
        m_icon, m_en, _, _, _ = runtime._gr_mode_meta(mode)
        m_ar_short = runtime._GR_MODE_AR_SHORT.get(mode, "عام")
        if game == "General":
            if mode == "general":
                name = f"{m_icon}・لعب عام ｜ {C.beautify_en('General')}"
            else:
                name = f"{m_icon}・عام ｜ {m_ar_short} {C.beautify_en(m_en)}"
        else:
            name = f"{emoji}・{C.beautify_en(game)} ｜ {m_ar_short} {C.beautify_en(m_en)}"
        return C.bidi_name(name, 100)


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


    def _gr_match_game_name(raw_name: str) -> tuple[str, str]:
        """مطابقة اسم لعبة من Presence مع ألعاب السيرفر (أو استخدام اسم اللعبة نفسها)."""
        low = (raw_name or "").strip().lower()
        if low in C.GAME_ACTIVITY_ALIASES:
            return C.GAME_ACTIVITY_ALIASES[low]
        for k, pair in C.GAME_ACTIVITY_ALIASES.items():
            if k in low:
                return pair
        for em, gn in C.GAMES:
            if gn.lower() in low or low in gn.lower():
                return em, gn
        clean = (raw_name or "General").strip()[:30]
        return "🎮", clean


    def _gr_canonical_game(game: str, emoji: str = "🎮") -> tuple[str, str]:
        """توحيد الاسم المستعار/الحالة الكتابية إلى اسم لعبة ثابت قبل البحث أو الإنشاء."""
        raw = (game or "Gamer").strip()[:30] or "Gamer"
        canonical_emoji, canonical_name = runtime._gr_match_game_name(raw)
        if canonical_emoji == "🎮" and canonical_name == raw:
            canonical_emoji = (emoji or "🎮")[:16]
        return canonical_emoji, canonical_name


    def _gr_find_active_game_room(guild: discord.Guild, canonical_game: str):
        """Do not erase records or choose among ambiguous or invisible rooms."""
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
        lines = ["🎮 **مرشحات تكرار في السجل فقط | Read-only room candidates**",
                 "الأسماء الدقيقة قرائن؛ لا نفحص إشغال أو حالة القنوات ولا نحذف أو ننقل."]
        omitted = False
        for (_guild_id, game_id), rooms in groups.items():
            rendered = ", ".join(f"<#{channel_id}>" for channel_id, _ in rooms[:6])
            line = f"• `{game_id}`: {rendered}" + (" …" if len(rooms) > 6 else "")
            if sum(len(item) + 1 for item in lines) + len(line) > 1500:
                omitted = True
                break
            lines.append(line)
            omitted |= len(rooms) > 6
        if not groups:
            lines.append("لا مرشح تكرار معروف في السجل المفحوص | No known duplicate in scanned records.")
        for channel_id, names in shared.items():
            line = f"• ⚠️ <#{channel_id}>: {len(names)} سجلات لنفس القناة | Shared channel records"
            if sum(len(item) + 1 for item in lines) + len(line) > 1500:
                omitted = True
                break
            lines.append(line)
        lines.append(f"⚠️ غير مصنف: {len(unresolved)}؛ {'السجل مقطوع' if truncated else 'ضمن حد الفحص'}؛ "
                     f"{'بعض النتائج غير معروضة' if omitted else 'لا نتائج معروفة مخفية'}. لا إثبات للشمول.")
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


    class RoomRecoveryConfirmView(_SafeView):
        def __init__(self, guild_id, user_id, game_id, owner_id, nonce, timestamp, reason):
            super().__init__(timeout=120)
            self.guild_id, self.user_id, self.game_id = guild_id, user_id, game_id
            self.owner_id, self.nonce, self.timestamp, self.reason = owner_id, nonce, timestamp, reason
            self.used = False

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
        try:
            reservation = await asyncio.to_thread(game_room_reservations.lookup, C.DB_FILE, interaction.guild.id, game)
            if reservation is None:
                raise game_room_reservations.RoomReservationConflict("Reservation missing")
            if not await runtime._room_recovery_live_check(interaction.guild, game, reservation[2]):
                return await interaction.followup.send("❌ روم مطابقة موجودة | Matching channel exists.", ephemeral=True,
                                                       allowed_mentions=discord.AllowedMentions.none())
            owner_id, nonce, timestamp = await asyncio.to_thread(game_room_reservations.recovery_preview,
                                                                 C.DB_FILE, interaction.guild.id, game)
        except (discord.HTTPException, discord.ClientException, RuntimeError, ValueError, TypeError, sqlite3.Error, OSError):
            return await interaction.followup.send(
                "⚠️ الحجز حديث أو نتيجته غير مؤكدة أو الفحص غير متاح | Review required; no release.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        view = runtime.RoomRecoveryConfirmView(interaction.guild.id, interaction.user.id, game, owner_id, nonce, timestamp, reason)
        await interaction.followup.send(
            f"⚠️ استعادة حجز لم يبدأ إرساله | Confirm emergency recovery.\n"
            f"اللعبة | Game: `{game}`\nالسبب | Reason: {discord.utils.escape_markdown(reason)}\n"
            "راجع الرومات قبل التأكيد | Review channels before confirming.",
            ephemeral=True, view=view, allowed_mentions=discord.AllowedMentions.none())


    def _gr_detect_member_game(member: discord.Member) -> tuple[str, str] | None:
        """قراءة اللعبة المفتوحة حاليًا من حالة العضو في ديسكورد (Presence)."""
        for act in getattr(member, "activities", []) or []:
            if getattr(act, "type", None) == discord.ActivityType.playing and getattr(act, "name", None):
                return runtime._gr_match_game_name(act.name)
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
                counts[gn] = counts.get(gn, 0) + 1
                emoji_map.setdefault(gn, em)
                first_seen.setdefault(gn, idx)
        if not counts:
            return None
        best = max(counts.keys(), key=lambda g: (counts[g], -first_seen[g]))
        return emoji_map[best], best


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
        """لوحة ساحة الألعاب: إنشاء روم عام والتحكم في رومات اللعب."""
        e = discord.Embed(
            title="🎮 ساحة الألعاب",
            description=C.bilingual_text(
                "**أنشئ روم لعبك**\n"
                "• اختر حجم الروم من زر الإنشاء: عام، سكواد، تريو، ديو، أو سولو.\n"
                "• استخدم اكتشاف اللعبة لتسمية الروم تلقائيًا إذا كانت لعبتك ظاهرة في Discord.\n"
                "• نراجع الروم المسجلة؛ لو في التباس مش هنختار أو ننشئ بديل.\n"
                "• استأذن المالك قبل دخول الرومات المقفولة.\n"
                "• الحذف التلقائي متوقف للمراجعة؛ قد تحتاج الغرف الفارغة لمراجعة يدوية.",
                "Create or join a game room and choose its size. Ask the owner before joining a locked room. Automatic room cleanup is disabled for review.",
            ),
            color=0x5865F2)
        e.set_footer(text="إنشاء روم • اكتشاف اللعبة • طلب الإذن للدخول")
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
                               auto_move: bool = True) -> tuple[dict | None, str]:
        """استخدم رومًا مشتركة واحدة لكل لعبة canonical، أو أنشئها إن لم تكن موجودة."""
        requested_game = game
        emoji, game = runtime._gr_canonical_game(game, emoji)
        if (guild.id, game.casefold()) in runtime._GAME_CREATE_INFLIGHT:
            return None, f"⏳ روم لعبة **{game}** قيد الإنشاء بالفعل — استنى لحظات وجرب تاني."
        if not runtime._GAME_ROOM_RESERVATIONS_ENABLED:
            try:
                legacy_allowed = await asyncio.to_thread(game_room_reservations.legacy_creation_permitted, C.DB_FILE)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.warning("Legacy game room creation blocked: reservation state unavailable")
                return None, "⚠️ سجل الحجز غير متاح؛ لم ننشئ روم | Reservation state unavailable."
            if not legacy_allowed:
                log.warning("Legacy game room creation blocked: reservation schema requires guarded mode")
                return None, "⚠️ وضع الحجز يحتاج مراجعة؛ لم ننشئ روم | Guarded reservation mode required."
        reservation_game = None
        if runtime._GAME_ROOM_RESERVATIONS_ENABLED:
            try:
                reservation_game = game_room_identity.identify(requested_game)
                canonical_id = game_room_identity.identify(game)
            except (TypeError, ValueError):
                reservation_game = canonical_id = None
            if reservation_game is None or canonical_id != reservation_game:
                return None, "⚠️ هوية اللعبة غير معروفة أو ملتبسة؛ راجع الإدارة | Unknown or ambiguous game identity."
        try:
            active_room, active_channel = runtime._gr_find_active_game_room(guild, game)
        except RuntimeError as ex:
            return None, str(ex)
        if active_room is not None:
            if runtime._GAME_ROOM_RESERVATIONS_ENABLED:
                try:
                    intent = await asyncio.to_thread(game_room_reservations.lookup, C.DB_FILE, guild.id, reservation_game)
                except (sqlite3.Error, OSError, ValueError, TypeError):
                    return None, "⚠️ سجل الحجز غير متاح؛ راجع الإدارة | Reservation unavailable."
                if intent is None or intent[0] != "recorded" or intent[2] != active_room["channel_id"]:
                    return None, "⚠️ سجل الحجز لا يطابق الروم؛ راجع الإدارة | Reservation mismatch."
                try:
                    if await asyncio.to_thread(room_cleanup.has_pending, C.DB_FILE, guild.id, active_room["channel_id"]):
                        return None, "⚠️ الروم قيد المراجعة | Room requires review."
                except (sqlite3.Error, OSError, ValueError, TypeError):
                    return None, "⚠️ حالة الروم غير متاحة | Room state unavailable."
            humans = runtime._gr_humans(active_channel)
            already_inside = any(member.id == owner.id for member in humans)
            cap = int(active_room["limit_n"] or 0)
            if cap > 0 and len(humans) >= cap and not already_inside:
                return None, (
                    f"⛔ الروم المشتركة للعبة **{active_room['game']}** ممتلئة بالفعل "
                    f"(`{len(humans)}/{cap}`): <#{active_room['channel_id']}>. "
                    "مش هنعمل نسخة تانية؛ جرّب لاحقًا أو استأذن صاحب الروم من لوحة الألعاب."
                )

            permitted = owner.id in active_room["permitted_ids"]
            join_blocked = bool(
                (active_room["locked"] or active_room["mode"] == "solo")
                and owner.id != active_room["owner_id"]
                and not permitted
                and not already_inside
            )
            move_failed = False
            if (auto_move and owner.voice and owner.voice.channel is not None
                    and not join_blocked and not already_inside):
                try:
                    await owner.move_to(
                        active_channel, reason="الانضمام إلى روم اللعبة المشتركة")
                except Exception:  # noqa: BLE001 - preserve legacy Discord failure handling
                    latest_humans = runtime._gr_humans(active_channel)
                    if (cap > 0 and len(latest_humans) >= cap
                            and not any(member.id == owner.id for member in latest_humans)):
                        return None, (
                            f"⛔ الروم المشتركة للعبة **{active_room['game']}** امتلأت أثناء الانضمام "
                            f"(`{len(latest_humans)}/{cap}`): <#{active_room['channel_id']}>. "
                            "مش هنعمل نسخة تانية؛ جرّب بعد ما يفضى مكان."
                        )
                    move_failed = True
            reused_room = dict(active_room)
            reused_room["reused"] = True
            reused_room["join_blocked"] = join_blocked
            reused_room["move_failed"] = move_failed
            return reused_room, ""

        game_key = (guild.id, game.casefold())
        if game_key in runtime._GAME_CREATE_INFLIGHT:
            return None, f"⏳ روم لعبة **{game}** قيد الإنشاء بالفعل — استنى لحظات وجرب تاني."

        inflight_key = ("gr", guild.id, owner.id)
        if not runtime_cache.bounded_add(
                runtime._GAME_CREATE_INFLIGHT, game_key, max_entries=512):
            return None, f"⏳ روم لعبة **{game}** قيد الإنشاء بالفعل — استنى لحظات وجرب تاني."
        if not runtime_cache.bounded_add(
                runtime._USER_CREATE_INFLIGHT, inflight_key, max_entries=4096):
            runtime._GAME_CREATE_INFLIGHT.discard(game_key)
            return None, "⏳ جاري إنشاء رومك دلوقتي بالفعل — انتظر ثانية."
        try:
            now = runtime.time.time()
            last = runtime._GR_COOLDOWN.get((guild.id, owner.id), 0)
            if now - last < C.GAME_ROOM_COOLDOWN:
                wait = int(C.GAME_ROOM_COOLDOWN - (now - last)) + 1
                return None, f"⏳ استنى {wait} ثانية قبل إنشاء روم جديدة."
            # تحقق من عدم وجود روم نشطة مملوكة لنفس العضو
            own_rows = runtime._db.execute(
                "SELECT channel_id FROM game_rooms WHERE guild_id=? AND owner_id=?",
                (guild.id, owner.id)).fetchall()
            alive_own = []
            for (cid,) in own_rows:
                if isinstance(guild.get_channel(cid), discord.VoiceChannel):
                    alive_own.append(cid)
                else:
                    return None, "⚠️ روم مسجلة باسمك غير متاحة؛ راجعها قبل الإنشاء | Recorded room unavailable."
            if len(alive_own) >= C.GAME_ROOM_MAX_PER_OWNER:
                return None, f"📍 عندك روم لعبة شغّالة بالفعل: <#{alive_own[0]}> — استخدم `/gameroom` أو اقفلها الأول."
            n_all = runtime._db.execute(
                "SELECT COUNT(*) FROM game_rooms WHERE guild_id=?",
                (guild.id,)).fetchone()[0]
            if n_all >= C.GAME_ROOM_MAX_ACTIVE:
                return None, f"⚠️ عدد روومات الألعاب وصل للحد الأقصى ({C.GAME_ROOM_MAX_ACTIVE}) — استنى روم تفضى."

            if mode not in C.GAME_ROOM_MODES:
                mode = "general"
            limit_n = runtime._gr_mode_limit(game, mode)
            locked = C.GAME_ROOM_MODES[mode][4]
            status_text = (custom_status or "").strip() or runtime._gr_default_status(game, mode, limit_n)
            ch_name = runtime._gr_channel_name(emoji, game, mode)
            cat = runtime.find_category(guild, C.CAT_GAMING)
            ows = runtime._gr_build_overwrites(guild, owner.id, mode, locked, [], [], limit_n=limit_n)

            reservation_nonce = None
            if runtime._GAME_ROOM_RESERVATIONS_ENABLED:
                try:
                    reservation_nonce = await asyncio.to_thread(
                        game_room_reservations.reserve_reviewed, C.DB_FILE, guild.id, reservation_game,
                        owner.id, C.GAME_ROOM_MAX_PER_OWNER, C.GAME_ROOM_MAX_ACTIVE, guarded=True)
                except (game_room_reservations.RoomReservationConflict, sqlite3.Error, OSError, ValueError, TypeError):
                    return None, "⚠️ السجل أو الحجز يحتاج مراجعة؛ لم ننشئ روم | Reservation requires review."
            if reservation_nonce is not None:
                try:
                    await asyncio.to_thread(game_room_reservations.begin_guarded_create, C.DB_FILE,
                                            guild.id, reservation_game, reservation_nonce)
                except (game_room_reservations.RoomReservationConflict, sqlite3.Error, OSError, ValueError, TypeError):
                    log.exception("Room dispatch guard failed; no Discord create attempted")
                    return None, "⚠️ الحجز تغيّر أو غير جاهز؛ لم ننشئ روم | Create blocked."
            try:
                vc = await guild.create_voice_channel(
                    ch_name, category=cat, overwrites=ows,
                    user_limit=limit_n or None,
                    reason=f"روم لعبة ذكية ({game}/{mode}) — {owner.display_name}")
            except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                if reservation_nonce is not None:
                    # An API error may still mean the channel was created. Leave the
                    # durable intent reserved and never retry automatically.
                    return None, "⚠️ نتيجة الإنشاء غير مؤكدة؛ راجع الإدارة قبل إعادة المحاولة | Creation uncertain."
                return None, f"❌ مقدرتش أعمل الروم: {ex}"

            if reservation_nonce is None:
                await runtime._gr_apply_status(vc, status_text)
            room = {
                "channel_id": vc.id, "guild_id": guild.id, "owner_id": owner.id,
                "game": game, "emoji": emoji, "mode": mode, "limit_n": limit_n,
                "locked": locked, "name_pinned": False, "status_text": status_text,
                "panel_msg_id": 0, "lfg_msg_id": 0, "lfg_channel_id": 0,
                "permitted_ids": [], "blocked_ids": [], "peak": 0,
                "joined_ever": False, "empty_since": 0.0, "created_at": now,
            }
            if reservation_nonce is not None:
                try:
                    await asyncio.to_thread(game_room_reservations.record_created, C.DB_FILE,
                                            guild.id, reservation_game, reservation_nonce, room, guarded=True)
                except (game_room_reservations.RoomReservationConflict, sqlite3.Error, OSError, ValueError, TypeError, KeyError):
                    log.exception("Created room could not be recorded; intent retained")
                    return None, "⚠️ نتيجة تسجيل الروم غير مؤكدة؛ راجع الإدارة ولا تعِد الإنشاء | Review required."
                await runtime._gr_apply_status(vc, status_text)
            else:
                runtime._gr_save(room)
            runtime._gr_save_preset(guild.id, owner.id, game, emoji, mode, status_text)
            runtime_cache.bounded_store(
                runtime._GR_COOLDOWN, (guild.id, owner.id), now, max_entries=2048)

            # نقل العضو فورًا لو داخل أي روم صوتي
            if auto_move and owner.voice and owner.voice.channel is not None:
                try:
                    await owner.move_to(vc, reason="نقل لروم اللعبة الذكية")
                    _remember_game_room_join(vc.id, owner.id, now)
                    room["joined_ever"] = True
                    room["peak"] = 1
                    runtime._gr_save(room)
                except Exception:
                    log.exception("Room operation failed")

            # إرسال لوحة التحكم النظيفة داخل الشات المدمج للفويس
            try:
                pmsg = await vc.send(
                    content=f"🎮 {owner.mention} — رومك جاهزة!",
                    embed=runtime._gr_panel_embed(room, vc),
                    view=runtime.GameRoomPanelView())
                room["panel_msg_id"] = pmsg.id
                runtime._gr_save(room)
            except Exception:
                log.exception("Room operation failed")
            await _notify_room_open_lfg(guild, vc, room)
            return room, ""
        finally:
            runtime._USER_CREATE_INFLIGHT.discard(inflight_key)
            runtime._GAME_CREATE_INFLIGHT.discard(game_key)


    async def delete_game_room(room: dict, reason: str = "انتهت مهلة 10 ثوانٍ", *, cleanup_claim=None):
        """حذف روم اللعبة الصوتي (مع شاته المدمج وكل رسايله + حذف كارت LFG تلقائيًا)."""
        cid = room["channel_id"]
        if not runtime_cache.bounded_add(runtime._GR_DELETING, cid, max_entries=512):
            return False
        try:
            guild = runtime.bot.get_guild(room["guild_id"])
            if guild is None:
                return False
            vc = guild.get_channel(cid)
            if (not isinstance(vc, discord.VoiceChannel)
                    or getattr(getattr(vc, "guild", None), "id", None) != guild.id):
                return False
            reservation_nonce = None
            reservation_game = None
            manual_attempt = None
            if cleanup_claim is None and not runtime._GAME_ROOM_RESERVATIONS_ENABLED:
                try:
                    if not await asyncio.to_thread(game_room_reservations.legacy_creation_permitted, C.DB_FILE):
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
            if cleanup_claim is not None:
                reservation_game, reservation_nonce, attempt, observed_at = cleanup_claim
                if not runtime._GAME_ROOM_RESERVATIONS_ENABLED or not C.GAME_ROOM_CLEANUP_ENABLED:
                    return False
                try:
                    await asyncio.to_thread(room_cleanup.dispatch, C.DB_FILE, guild.id, reservation_game,
                                            cid, room["owner_id"], reservation_nonce, attempt)
                except (game_room_reservations.RoomReservationConflict, sqlite3.Error, OSError, ValueError, TypeError):
                    log.warning("Cleanup dispatch is uncertain; claim retained")
                    return False
                if (not runtime.bot.is_ready() or not runtime.bot.intents.voice_states
                        or getattr(guild, "unavailable", True) is not False or guild.get_channel(cid) is not vc
                        or not isinstance(getattr(vc, "members", None), list) or vc.members
                        or cleanup_observations.get(cid) != observed_at or not C.GAME_ROOM_CLEANUP_ENABLED):
                    log.warning("Cleanup room state changed; claim retained for review")
                    return False
            elif runtime._GAME_ROOM_RESERVATIONS_ENABLED:
                try:
                    reservation_game = game_room_identity.identify(room["game"])
                    if reservation_game is None:
                        return False
                    if await asyncio.to_thread(room_cleanup.schema_installed, C.DB_FILE):
                        reservation_nonce, manual_attempt = await asyncio.to_thread(
                            room_cleanup.prepare, C.DB_FILE, guild.id, reservation_game, cid, room["owner_id"])
                        await asyncio.to_thread(room_cleanup.dispatch, C.DB_FILE, guild.id, reservation_game,
                                                cid, room["owner_id"], reservation_nonce, manual_attempt)
                    else:
                        reservation_nonce = await asyncio.to_thread(
                            game_room_reservations.inspect_recorded_for_deletion, C.DB_FILE,
                            guild.id, reservation_game, cid, room["owner_id"])
                except (game_room_reservations.RoomReservationConflict, sqlite3.Error, OSError, ValueError, TypeError, KeyError):
                    log.warning("Room reservation could not be verified; deletion blocked")
                    return False
            participants = list(dict.fromkeys([room["owner_id"]] + list(runtime._GR_JOIN_ORDER.get(cid, []))))
            try:
                await vc.delete(reason=f"روم لعبة ذكية: {reason}")
            except (discord.DiscordException, aiohttp.ClientError, OSError):
                log.warning("Game room deletion requires review")
                return False
            try:
                if cleanup_claim is not None:
                    await asyncio.to_thread(room_cleanup.finish, C.DB_FILE, guild.id, reservation_game,
                                            cid, room["owner_id"], reservation_nonce, attempt)
                elif manual_attempt is not None:
                    await asyncio.to_thread(room_cleanup.finish, C.DB_FILE, guild.id, reservation_game,
                                            cid, room["owner_id"], reservation_nonce, manual_attempt)
                elif reservation_nonce is not None:
                    await asyncio.to_thread(game_room_reservations.record_confirmed_deletion, C.DB_FILE,
                                            guild.id, reservation_game, cid, room["owner_id"], reservation_nonce)
                else:
                    runtime._gr_delete_db(cid)
            except (game_room_reservations.RoomReservationConflict, sqlite3.Error, OSError, ValueError, TypeError):
                log.exception("Game room deletion record requires review")
                return False
            runtime._GR_JOIN_ORDER.pop(cid, None)
            runtime._GR_RENAME_TS.pop(cid, None)
            for k in [k for k in list(runtime._GR_KNOCK_CD) if k[1] == cid]:
                runtime._GR_KNOCK_CD.pop(k, None)
            # Optional announcement cleanup occurs only after the room is removed.
            if cleanup_claim is None and room["lfg_msg_id"] and room["lfg_channel_id"]:
                lfg_ch = guild.get_channel(room["lfg_channel_id"])
                if isinstance(lfg_ch, discord.TextChannel):
                    try:
                        lmsg = await lfg_ch.fetch_message(room["lfg_msg_id"])
                        await lmsg.delete()
                    except (discord.HTTPException, OSError):
                        log.warning("Game room announcement cleanup requires review")
            dur = max(int((runtime.time.time() - room["created_at"]) / 60), 1)
            try:
                await runtime.F.send_after_action_card(guild, room, dur, participants)
            except Exception:
                log.exception("Room operation failed")
            await runtime._send_server_log(
                guild, "🧹 إغلاق روم لعبة ذكية | Game Room Closed",
                f"**{room['emoji']} {room['game']}** ({room['mode']}) — "
                f"المالك: <@{room['owner_id']}>\n"
                f"⏱️ المدة: ~{dur} دقيقة • 🔥 الذروة: {room['peak']} لاعب\n"
                f"السبب: {reason}", 0x95A5A6)
            return True
        finally:
            runtime._GR_DELETING.discard(cid)


    async def handle_game_join_voice(member: discord.Member, channel: discord.VoiceChannel):
        """دخول Join-to-Play يفضّل روم اللعبة المكتشفة، ثم يرجع للروم الشخصية عند غياب اللعبة."""
        guild = member.guild
        # اللعبة الحالية لها الأولوية على أي روم قديمة يملكها العضو.
        preset = runtime._gr_get_preset(guild.id, member.id)
        detected = runtime._gr_detect_member_game(member)
        if detected:
            emoji, game = detected
            preset_game = runtime._gr_canonical_game(preset["game"], preset["emoji"])[1] if preset else ""
            mode = preset["mode"] if (
                preset and preset_game.casefold() == game.casefold()
            ) else "squad"
            _, error = await runtime.create_game_room(
                guild, member, game, emoji, mode, auto_move=True)
            if error:
                try:
                    await channel.send(
                        f"{member.mention} — {error}", delete_after=15,
                        allowed_mentions=discord.AllowedMentions(
                            users=[member], everyone=False, roles=False),
                    )
                except Exception:
                    log.exception("Room operation failed")
            return

        # بدون لعبة ظاهرة، رجّعه لرومه الحالية إن وجدت؛ وإلا استخدم الروم العامة المشتركة.
        own = runtime._db.execute(
            "SELECT channel_id FROM game_rooms WHERE guild_id=? AND owner_id=?",
            (guild.id, member.id),
        ).fetchone()
        if own:
            existing = guild.get_channel(own[0])
            if isinstance(existing, discord.VoiceChannel):
                try:
                    await member.move_to(existing, reason="رجوع لروم اللعبة النشطة")
                except Exception:
                    log.exception("Room operation failed")
                return
            try:
                await channel.send(
                    "⚠️ رومك المسجلة غير متاحة؛ راجع الإدارة قبل إنشاء بديل | Recorded room unavailable.",
                    delete_after=15, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                log.warning("Could not notify about an unavailable recorded game room")
            return

        _, error = await runtime.create_game_room(
            guild, member, "Gamer", "🎮", "general", auto_move=True)
        if error:
            try:
                await channel.send(
                    f"{member.mention} — {error}", delete_after=15,
                    allowed_mentions=discord.AllowedMentions(
                        users=[member], everyone=False, roles=False),
                )
            except Exception:
                log.exception("Room operation failed")


    def invalidate_cleanup_voice_observations(before, after):
        for state in (before, after):
            channel = getattr(state, "channel", None)
            if channel is not None:
                cleanup_observations.pop(getattr(channel, "id", None), None)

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
                            allowed_mentions=discord.AllowedMentions.none())
                    except Exception:
                        log.exception("Room operation failed")
                else:
                    # نقل الملكية التلقائي لأقدم لاعب موجود لو المالك خرج!
                    owner_changed = False
                    if member.id == room["owner_id"]:
                        order = runtime._GR_JOIN_ORDER.get(left_ch.id, {})
                        new_owner = min(humans, key=lambda m: order.get(m.id, float("inf")))
                        room["owner_id"] = new_owner.id
                        runtime._gr_save(room)
                        owner_changed = True
                    # مزامنة شات الفويس عند تغيّر المالك أو الخروج من روم مقفولة/Solo أو لم تعد مكتملة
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
                    if owner_changed:
                        try:
                            await left_ch.send(
                                f"👑 انتقلت ملكية الروم تلقائيًا إلى {new_owner.mention} (أقدم لاعب داخل الروم)!")
                        except Exception:
                            log.exception("Room operation failed")
                    await runtime._gr_refresh_panel(room, left_ch)
                    await runtime._gr_refresh_lfg(room, left_ch)


    async def _gr_identity_change_allowed(room: dict, proposed_game: str) -> bool:
        """With reservation mode enabled, do not silently move a room to a new identity."""
        if not runtime._GAME_ROOM_RESERVATIONS_ENABLED:
            return True
        try:
            current_id = game_room_identity.identify(room.get("game"))
            new_id = game_room_identity.identify(proposed_game)
            if current_id is None or current_id != new_id:
                return False
            reference = await asyncio.to_thread(game_room_reservations.lookup, C.DB_FILE,
                                                room["guild_id"], current_id)
            return (reference is not None and reference[0] == "recorded"
                    and reference[2] == room["channel_id"])
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
            return False


    async def game_presence_track(before: discord.Member, after: discord.Member):
        """اكتشاف تغيير اللعبة تلقائيًا وتحديث اسم الروم (مع احترام حد 2/10د وخيار تثبيت الاسم)."""
        if after.bot or after.guild is None:
            return
        if not after.voice or not isinstance(after.voice.channel, discord.VoiceChannel):
            return
        vc = after.voice.channel
        room = runtime._gr_row(vc.id)
        if room is None or room["name_pinned"]:
            return
        old_g = runtime._gr_detect_member_game(before)
        new_g = runtime._gr_detect_member_game(after)
        if old_g == new_g:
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
                new_owner = min(humans, key=lambda m: order.get(m.id, float("inf")))
                room["owner_id"] = new_owner.id
                runtime._gr_save(room)
                try:
                    ows = runtime._gr_build_overwrites(
                        member.guild, new_owner.id, room["mode"], room["locked"],
                        room["permitted_ids"], room["blocked_ids"],
                        limit_n=room["limit_n"], vc=vc)
                    await vc.edit(overwrites=ows, reason="owner left guild — auto-transfer")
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
                    # لو صاحب الروم خرج أثناء الريستارت: نقل الملكية تلقائيًا لأحد الموجودين
                    if room["owner_id"] not in {m.id for m in humans}:
                        new_owner = humans[0]
                        room["owner_id"] = new_owner.id
                        try:
                            ows = runtime._gr_build_overwrites(
                                guild, new_owner.id, room["mode"], room["locked"],
                                room["permitted_ids"], room["blocked_ids"],
                                limit_n=room["limit_n"], vc=vc)
                            await vc.edit(overwrites=ows, reason="استعادة ملكية الروم بعد إعادة التشغيل")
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


    class GameHubPanelView(_SafeView):
        """لوحة مدخل ساحة الألعاب في 🎮・play-ابدأ-اللعب (3 أزرار نظيفة بدون قائمة ألعاب ثابتة)."""
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="🎮 إنشاء/دخول روم اللعبة | Create / Join",
                           style=discord.ButtonStyle.success, custom_id="ghub_create")
        async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            wait = runtime._gr_btn_cooldown(interaction.guild.id, interaction.user.id, 3.0)
            if wait > 0:
                return await interaction.response.send_message(
                    f"⏳ انتظر {wait}ث قبل الضغط مرة أخرى.", ephemeral=True)
            det = runtime._gr_detect_member_game(interaction.user)
            det_line = (
                f"\n🤖 **تم اكتشاف لعبتك المفتوحة:** {det[0]} **{det[1]}** — هنستخدم الروم المشتركة أو ننشئها لو مش موجودة."
                if det else
                "\n💡 الروم بيتفتح عام (`🎮 Gamer`)، وأول ما تفتح أي لعبة على ديسكورد البوت هيسحب اسمها تلقائيًا!"
            )
            e = C.bidi_fix_embed(discord.Embed(
                title="🎮 إنشاء أو دخول روم اللعبة | Create or Join",
                description=(
                    "**اختار الوضع المطلوب لو هتتعمل روم جديدة:**\n"
                    "◈ 🌐 `General` (مفتوح) • ⚔️ `Squad` (4) • 🔺 `Trio` (3) • ✌️ `Duo` (2) • 🧍 `Solo` (1)"
                    "\n♻️ هنستخدم الروم الموجودة لنفس اللعبة؛ لو ممتلئة مش هنعمل نسخة تانية."
                    + det_line),
                color=0x5865F2))
            await interaction.response.send_message(
                embed=e, view=runtime.GameCreateWizardView(), ephemeral=True)

        @discord.ui.button(label="⚡ اسحب لعبتي تلقائيًا | Auto-Detect Game",
                           style=discord.ButtonStyle.primary, custom_id="ghub_autodetect")
        async def autodetect_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            wait = runtime._gr_btn_cooldown(interaction.guild.id, interaction.user.id, 4.0)
            if wait > 0:
                return await interaction.response.send_message(
                    f"⏳ انتظر {wait}ث قبل المحاولة مرة أخرى.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            member = interaction.guild.get_member(interaction.user.id) or interaction.user
            det = runtime._gr_detect_member_game(member)
            if det:
                em, gn = det
                mode = "squad" if gn in C.SMART_GAME_SQUADS else "general"
                room, err = await runtime.create_game_room(
                    interaction.guild, member, gn, em, mode, auto_move=True)
                if err:
                    return await interaction.followup.send(err, ephemeral=True)
                vc = interaction.guild.get_channel(room["channel_id"])
                if room.get("reused"):
                    if room.get("join_blocked"):
                        return await interaction.followup.send(
                            C.bidi_fix(
                                f"🔒 لقيت الروم المشتركة للعبة **{room['game']}** لكنها مقفولة: "
                                f"{vc.mention if vc else ''}\n"
                                f"استخدم زر **Knock / استئذان للدخول** من `{C.CH_GAME_PLAY}`."),
                            ephemeral=True)
                    if room.get("move_failed"):
                        return await interaction.followup.send(
                            C.bidi_fix(
                                f"♻️ الروم المشتركة موجودة: {vc.mention if vc else ''}\n"
                                "تعذر نقلك تلقائيًا؛ اضغط الروم للانضمام يدويًا."),
                            ephemeral=True)
                    return await interaction.followup.send(
                        C.bidi_fix(
                            f"♻️ استخدمنا الروم المشتركة الموجودة للعبة **{room['emoji']} {room['game']}**: "
                            f"{vc.mention if vc else ''}\n"
                            "لو مش كنت داخل فويس، اضغط الروم للانضمام. مفيش نسخة تانية اتعملت."),
                        ephemeral=True)
                return await interaction.followup.send(
                    C.bidi_fix(
                        f"✅ **اتعملت الروم المشتركة للعبتك المفتوحة!**\n"
                        f"🎮 الروم جاهزة باسم **{em} {gn}**: {vc.mention if vc else ''}"),
                    ephemeral=True)
            # لو العضو لسه ما فتحش لعبة على ديسكورد → ننشئ له روم عام Gamer ويتحدّث أول ما يفتحها
            room, err = await runtime.create_game_room(
                interaction.guild, member, "Gamer", "🎮", "general", auto_move=True)
            if err:
                return await interaction.followup.send(err, ephemeral=True)
            vc = interaction.guild.get_channel(room["channel_id"])
            if room.get("reused"):
                if room.get("join_blocked"):
                    return await interaction.followup.send(
                        f"🔒 الروم العامة المشتركة موجودة لكنها مقفولة: {vc.mention if vc else ''} — "
                        f"اطلب الإذن من `{C.CH_GAME_PLAY}`.", ephemeral=True)
                return await interaction.followup.send(
                    f"♻️ الروم العامة المشتركة موجودة بالفعل: {vc.mention if vc else ''} — "
                    "لو مش داخل فويس، اضغط الروم للانضمام.", ephemeral=True)
            await interaction.followup.send(
                C.bidi_fix(
                    f"🎮 لم نجد لعبة مفتوحة حاليًا في حالة ديسكورد (`Activity Status`) — فتحنالك روم عام **🎮 Gamer**: {vc.mention if vc else ''}\n"
                    "💡 أول ما تفتح أي لعبة على جهازك (مع تفعيل **Display current activity** في إعدادات ديسكورد)، "
                    "البوت هيسحب اسمها تلقائيًا أو اضغط **⚡ اسحب اسم لعبتي الآن** داخل قائمة أدوات الروم!"),
                ephemeral=True)

        @discord.ui.button(label="🔔 استئذان للدخول | Knock",
                           style=discord.ButtonStyle.secondary, custom_id="ghub_knock")
        async def knock_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            rows = runtime._db.execute(
                "SELECT channel_id FROM game_rooms WHERE guild_id=?",
                (interaction.guild.id,)).fetchall()
            opts = []
            for (cid,) in rows:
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
            await interaction.response.send_message(
                "🔔 اختار الروم اللي عايز تستأذن تدخلها:",
                view=runtime.GameKnockPickView(opts[:25]), ephemeral=True)


    class GameCreateWizardView(_SafeView):
        """اختيار الوضع فقط (General / Squad / Trio / Duo / Solo) لروم جيمرز عام بدون قائمة ألعاب ثابتة."""
        def __init__(self):
            super().__init__(timeout=120)

        async def _spawn(self, interaction: discord.Interaction, mode: str):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            member = interaction.guild.get_member(interaction.user.id) or interaction.user
            # لو فاتح لعبة على ديسكورد بالفعل نسحب اسمها تلقائيًا، وإلا ننشئ روم عام Gamer
            det = runtime._gr_detect_member_game(member)
            if det:
                g_em, g_name = det
            else:
                g_em, g_name = "🎮", "Gamer"
            room, err = await runtime.create_game_room(
                interaction.guild, member, g_name, g_em, mode, auto_move=True)
            if err:
                self.stop()
                return await interaction.followup.send(err, ephemeral=True)
            vc = interaction.guild.get_channel(room["channel_id"])
            if room.get("reused"):
                self.stop()
                if room.get("join_blocked"):
                    return await interaction.followup.send(
                        C.bidi_fix(
                            f"🔒 الروم المشتركة للعبة **{room['game']}** موجودة لكنها مقفولة: "
                            f"{vc.mention if vc else ''}\n"
                            f"اطلب الإذن من زر Knock في `{C.CH_GAME_PLAY}`."),
                        ephemeral=True)
                if room.get("move_failed"):
                    return await interaction.followup.send(
                        C.bidi_fix(
                            f"♻️ الروم المشتركة موجودة: {vc.mention if vc else ''}\n"
                            "تعذر نقلك تلقائيًا؛ اضغط الروم للانضمام يدويًا."),
                        ephemeral=True)
                m_icon, m_en, _, _, _ = runtime._gr_mode_meta(room["mode"])
                humans = runtime._gr_humans(vc)
                cap = room["limit_n"] or "∞"
                return await interaction.followup.send(
                    C.bidi_fix(
                        f"♻️ استخدمنا الروم المشتركة الموجودة للعبة **{room['emoji']} {room['game']}**: "
                        f"{vc.mention if vc else ''}\n"
                        f"الوضع: {m_icon} {m_en} • اللاعبون: `{len(humans)}/{cap}`\n"
                        "لو مش كنت داخل فويس، اضغط الروم للانضمام."),
                    ephemeral=True)
            m_icon, m_en, _, _, _ = runtime._gr_mode_meta(room["mode"])
            auto_note = (
                "⚡ تم سحب اسم لعبتك المفتوحة تلقائيًا!"
                if det else
                "🤖 أول ما تفتح أي لعبة على ديسكورد هيتحدّث اسم الروم تلقائيًا!"
            )
            await interaction.followup.send(
                C.bidi_fix(
                    f"✅ اتعملت روم **{room['emoji']} {room['game']} ({m_icon} {m_en})**: "
                    f"{vc.mention if vc else ''}\n"
                    f"{auto_note}\n"
                    "💬 لوحة التحكم جوّه شات الفويس المدمج!"),
                ephemeral=True)
            self.stop()

        @discord.ui.button(label="🌐 General", style=discord.ButtonStyle.secondary,
                           custom_id="grw_mode_general", row=0)
        async def m_general(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._spawn(interaction, "general")

        @discord.ui.button(label="⚔️ Squad (4)", style=discord.ButtonStyle.success,
                           custom_id="grw_mode_squad", row=0)
        async def m_squad(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._spawn(interaction, "squad")

        @discord.ui.button(label="🔺 Trio (3)", style=discord.ButtonStyle.primary,
                           custom_id="grw_mode_trio", row=0)
        async def m_trio(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._spawn(interaction, "trio")

        @discord.ui.button(label="✌️ Duo (2)", style=discord.ButtonStyle.primary,
                           custom_id="grw_mode_duo", row=0)
        async def m_duo(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._spawn(interaction, "duo")

        @discord.ui.button(label="🧍 Solo (1)", style=discord.ButtonStyle.danger,
                           custom_id="grw_mode_solo", row=0)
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
                await interaction.followup.send(
                    f"🔔 تم إرسال طلب الاستئذان إلى صاحب الروم {vc.mention}!",
                    ephemeral=True)
            except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                await interaction.followup.send(f"❌ مقدرتش أبعت الطلب: {ex}", ephemeral=True)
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
                humans_now = runtime._gr_humans(vc)
                expanded_note = ""
                if room["limit_n"] > 0 and len(humans_now) >= room["limit_n"]:
                    room["limit_n"] = min(room["limit_n"] + 1, 99)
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
                    f"✅ تم السماح لـ <@{req_id}> بالدخول{expanded_note}.", ephemeral=True)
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
            except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                return await interaction.followup.send(f"❌ مقدرتش أنشر النداء: {ex}", ephemeral=True)

            room["lfg_msg_id"] = sent.id
            room["lfg_channel_id"] = target_ch.id
            runtime._gr_save(room)
            runtime_cache.bounded_store(runtime._GR_CALL_CD, cd_key, now, max_entries=1024)
            await interaction.followup.send(
                f"📣 تم نشر نداء السكواد في {target_ch.mention}! "
                f"(سيتحدّث تلقائيًا ويُحذف فور إغلاق الروم — النداء التالي بعد {C.GAME_ROOM_CALL_COOLDOWN // 60} دقائق).",
                ephemeral=True)

        @discord.ui.button(label="🗑️ إغلاق", style=discord.ButtonStyle.danger,
                           custom_id="grp_delete", row=0)
        async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            _vc, room = await self._check_owner(interaction)
            if room is None:
                return
            await interaction.response.defer(ephemeral=True)
            deleted = await runtime.delete_game_room(
                room, reason=f"إغلاق يدوي بواسطة {interaction.user.display_name}")
            if not deleted:
                await interaction.followup.send(
                    "⚠️ الإغلاق غير مكتمل أو غير مؤكد؛ راجع الإدارة | Review required.",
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
            try:
                interested = await asyncio.to_thread(content_game_preferences.list_lfg_interested,
                                                     C.DB_FILE, guild.id, game_id, vc.id)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                return await interaction.followup.send("⚠️ الاشتراكات غير متاحة | Preferences unavailable.",
                                                       ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            notified = 0
            for uid in interested:
                if (not C.LFG_NOTIFICATIONS_ENABLED or not runtime.bot.is_ready()
                        or getattr(guild, "unavailable", True) is not False or guild.get_channel(vc.id) is not vc
                        or not isinstance(getattr(vc, "members", None), list)
                        or (cap > 0 and len(vc.members) >= cap)):
                    break
                member = guild.get_member(uid)
                if member is None or getattr(member, "bot", True) or any(m.id == uid for m in vc.members):
                    continue
                try:
                    perms = vc.permissions_for(member)
                    if not perms.view_channel or not perms.connect:
                        continue
                    if not await asyncio.to_thread(content_game_preferences.claim_lfg_notification,
                                                   C.DB_FILE, guild.id, vc.id, uid, game_id):
                        continue
                    if not await asyncio.to_thread(content_game_preferences.read_lfg_interest, C.DB_FILE,
                                                   guild.id, uid, game_id):
                        continue
                    latest = await asyncio.to_thread(room_cleanup.read_room, C.DB_FILE, guild.id, vc.id)
                    if (latest is None or latest["locked"] or latest["mode"] == "solo"
                            or game_room_identity.identify(latest["game"]) != game_id
                            or (interaction.user.id != latest["owner_id"] and runtime.staff_level(interaction.user) < 3)
                            or await asyncio.to_thread(room_cleanup.has_pending, C.DB_FILE, guild.id, vc.id)):
                        break
                    cap = int(latest["limit_n"] or 0)
                    if (not C.LFG_NOTIFICATIONS_ENABLED or not runtime.bot.is_ready()
                            or getattr(guild, "unavailable", True) is not False or guild.get_channel(vc.id) is not vc
                            or not isinstance(getattr(vc, "members", None), list)
                            or (cap > 0 and len(vc.members) >= cap)
                            or not vc.permissions_for(member).view_channel or not vc.permissions_for(member).connect):
                        break
                    await member.send(f"🎮 لعبة {game_id}: في مكان متاح في {vc.mention} | An open room is available.",
                                      allowed_mentions=discord.AllowedMentions.none())
                    notified += 1
                except (sqlite3.Error, OSError, ValueError, TypeError, discord.DiscordException, aiohttp.ClientError):
                    log.warning("LFG delivery unavailable or uncertain; claim will not be retried")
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
                member = interaction.guild.get_member(interaction.user.id) or interaction.user
                det = runtime._gr_detect_member_game(member) or runtime._gr_majority_game(vc)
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
                except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                    return await interaction.followup.send(f"❌ تعذر تحديث اسم الروم: {ex}", ephemeral=True)
                room["status_text"] = runtime._gr_default_status(gn, room["mode"], room["limit_n"])
                runtime._gr_save(room)
                await runtime._gr_apply_status(vc, room["status_text"])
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
            if not room["name_pinned"]:
                ok, _ = runtime._gr_can_rename(vc.id)
                if ok:
                    edits["name"] = runtime._gr_channel_name(room["emoji"], room["game"], new_mode)
            try:
                await vc.edit(**edits, reason=f"mode switch → {new_mode}")
                if "name" in edits:
                    runtime._gr_record_rename(vc.id)
            except Exception:
                log.exception("Room operation failed")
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
            room["owner_id"] = uid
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
                f"❌ معندكش روم لعبة نشطة — اعمل واحدة من `{C.CH_GAME_PLAY}` أو ادخل `{C.CH_GAME_JOIN}`.",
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
                    if self.room_kind == "media":
                        def _add_m(d):
                            lst = d.setdefault("media_channels", [])
                            if ch.id not in lst:
                                lst.append(ch.id)
                        runtime.cfg_update(guild.id, _add_m)
            except Exception as ex:  # noqa: BLE001 - preserve legacy Discord failure handling
                return await interaction.followup.send(f"❌ مقدرتش أعمل الروم: {ex}", ephemeral=True)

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

            await runtime._send_server_log(
                guild, "🛠️ إنشاء روم إدارية | Room Created",
                f"بواسطة {interaction.user.mention}\n"
                f"📌 الروم: {ch.mention} (`{self.room_kind}`)\n"
                f"📂 القسم: `{cat.name if cat else 'بدون قسم'}`", 0x2ECC71)
            await interaction.followup.send(
                f"✅ تم إنشاء الروم {ch.mention} بنجاح!{posted_note}", ephemeral=True)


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


    class AdminEditRoomActionsView(_SafeView):
        """أزرار التحكم السريعة في الروم المختارة للتعديل."""
        def __init__(self, channel_id: int):
            super().__init__(timeout=180)
            self.channel_id = channel_id

        @discord.ui.button(label="📝 الاسم والوصف", style=discord.ButtonStyle.primary,
                           custom_id="arm_act_meta", row=0)
        async def edit_meta(self, interaction: discord.Interaction, button: discord.ui.Button):
            ch = interaction.guild.get_channel(self.channel_id) if interaction.guild else None
            if ch is None:
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.send_modal(runtime.AdminEditMetaModal(ch))

        @discord.ui.button(label="🎨 نشر محتوى منسّق ومثبت", style=discord.ButtonStyle.success,
                           custom_id="arm_act_post", row=0)
        async def post_content(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.send_modal(runtime.AdminPostContentModal(self.channel_id))

        @discord.ui.button(label="🔒 قفل / فتح الكتابة", style=discord.ButtonStyle.secondary,
                           custom_id="arm_act_lock", row=1)
        async def toggle_lock(self, interaction: discord.Interaction, button: discord.ui.Button):
            guild = interaction.guild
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
            runtime.cfg_update(guild.id, lambda d: d.__setitem__("media_channels", lst))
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
            cid = int((interaction.data or {}).get("values", ["0"])[0])
            ch = interaction.guild.get_channel(cid) if interaction.guild else None
            if ch is None:
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            await interaction.response.send_message(
                f"🛠️ اختر الإجراء المطلوب لـ {ch.mention}:",
                view=runtime.AdminEditRoomActionsView(ch.id), ephemeral=True)


    class AdminDeleteConfirmView(_SafeView):
        def __init__(self, channel_id: int, channel_name: str):
            super().__init__(timeout=60)
            self.channel_id = channel_id
            self.channel_name = channel_name

        @discord.ui.button(label="⚠️ تأكيد الحذف النهائي", style=discord.ButtonStyle.danger,
                           custom_id="arm_del_yes")
        async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
            guild = interaction.guild
            if guild is None or runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للإدارة فقط.", ephemeral=True)
            ch = guild.get_channel(self.channel_id)
            if ch is None:
                return await interaction.response.send_message("❌ الروم محذوفة بالفعل.", ephemeral=True)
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
            cid = int((interaction.data or {}).get("values", ["0"])[0])
            ch = interaction.guild.get_channel(cid) if interaction.guild else None
            if ch is None:
                return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
            if ch.name in (C.CH_ADMIN_ROOMS, C.CH_PUNISH_LOG, C.CH_SERVER_LOG, C.CH_TRAP):
                return await interaction.response.send_message(
                    "🛡️ القناة دي من قنوات الأمان/السجلات الأساسية ومحمية من الحذف.", ephemeral=True)
            await interaction.response.send_message(
                f"⚠️ متأكد إنك عايز تحذف {ch.mention} نهائيًا؟",
                view=runtime.AdminDeleteConfirmView(ch.id, ch.name), ephemeral=True)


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
        try:
            records = await asyncio.to_thread(room_cleanup.candidates, C.DB_FILE)
        except (sqlite3.Error, OSError, ValueError, game_room_reservations.RoomReservationConflict):
            cleanup_observations.clear()
            log.warning("Cleanup records unavailable or truncated; no deletion attempted")
            return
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
        await guarded_cleanup_pass()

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

    return SimpleNamespace(
        _before_game_room_cleanup=_before_game_room_cleanup,
        game_room_cleanup=game_room_cleanup,
        clear_cleanup_observations=cleanup_observations.clear,
        invalidate_cleanup_voice_observations=invalidate_cleanup_voice_observations,
        guarded_cleanup_pass=guarded_cleanup_pass,
        guarded_room_cleanup=guarded_room_cleanup,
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
        _sr_delete=_sr_delete,
        _sr_names=_sr_names,
        _sr_title=_sr_title,
        _sr_voices=_sr_voices,
        _sr_in_voice=_sr_in_voice,
        _sr_owner_overwrite=_sr_owner_overwrite,
        _sr_color=_sr_color,
        _sr_card_embed=_sr_card_embed,
        _sr_panel_embed=_sr_panel_embed,
        sr_panel_embed=sr_panel_embed,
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
        RoomRecoveryConfirmView=RoomRecoveryConfirmView,
        game_room_recover_cmd=game_room_recover_cmd,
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
        handle_game_join_voice=handle_game_join_voice,
        game_voice_track=game_voice_track,
        _gr_identity_change_allowed=_gr_identity_change_allowed,
        game_presence_track=game_presence_track,
        game_owner_left_guild=game_owner_left_guild,
        game_rooms_reconcile=game_rooms_reconcile,
        _gr_btn_cooldown=_gr_btn_cooldown,
        GameHubPanelView=GameHubPanelView,
        GameCreateWizardView=GameCreateWizardView,
        GameKnockPickView=GameKnockPickView,
        GameKnockApproveView=GameKnockApproveView,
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
        manage_rooms_cmd=manage_rooms_cmd,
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
                     ui.AdminRoomManagerView):
            bot.add_view(view())
