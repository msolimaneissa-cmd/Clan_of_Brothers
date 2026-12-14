"""Moderation and anti-abuse workflows using injected host services.

Importing this module does not initialize a database or contact Discord.
"""
import asyncio
import copy
import logging
import sqlite3
from types import SimpleNamespace

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config as C
import runtime_cache
from db import operations, profanity

log = logging.getLogger(__name__)


class _LockdownConflict(Exception):
    """Lockdown state changed while an operation was in progress."""


class _ChannelLockConflict(Exception):
    """A saved manual lock must be reconciled before another transition."""


class _Runtime:
    def __init__(self, bindings):
        self._bindings = bindings

    def __getattr__(self, name):
        try:
            return self._bindings[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _make_components(runtime, _SafeView):
    """Bind shared state and Safe UI base without importing the bot."""
    # إصلاح M5: مهل تنبيهات المصيدة لكل عضو — حساب بوت واحد ما يقدرش يغرق الخاص وسجل الإدارة.
    _TRAP_ALERT_COOLDOWN_SEC = 60.0
    _TRAP_ALERTS: dict[tuple[int, int], float] = {}

    async def _touch_lockdown(guild_id: int):
        """كل مخالفة جديدة أثناء الطوارئ بتجدّد عدّاد الهدوء —
        عشان الطوارئ ما تتفكش إمبرافطة والهجوم لسه شغّال.
        إصلاح M2: التحديث بيعدي من نفس قفل الطوارئ بتاع start/end —
        قراءة cfg ثم كتابتها خارج القفل كانت ممكن تروّس حالة طوارئ قديمة
        فوق حالة أحدث (read-modify-write race) أو تضيّع تحديث داخل عملية جارية."""
        lock = runtime_cache.get_or_create_lock(
            runtime._LOCKDOWN_LOCKS, guild_id, max_entries=128)
        async with lock:
            # Re-read inside the write transaction so this heartbeat cannot
            # replace unrelated settings or a newer manual-lock snapshot.
            if not runtime.get_cfg(guild_id).get("lockdown", {}).get("active"):
                return
            def touch(cfg):
                ld = cfg.get("lockdown", {})
                if ld.get("active"):
                    ld["last_activity"] = runtime.time.time()
            await asyncio.to_thread(runtime.cfg_update, guild_id, touch)


    def _is_exempt(guild, member) -> bool:
        """المالك والرتب الإدارية الموثوقة فقط مستثنون من مراقبة المصيدة والعقوبات."""
        if member is None or getattr(member, "bot", False):
            return True
        if member.id in C.OWNER_IDS or (guild and member.id == guild.owner_id):
            return True
        return runtime.staff_level(member) >= C.STAFF_LEVELS[C.CO_FOUNDER_ROLE]


    def _strip_zw(s: str) -> str:
        """إزالة الحروف غير المرئية (Zero-Width) لمنع التحايل على الفلاتر."""
        return runtime._ZW_RX.sub("", s or "")


    def _ar_norm(s: str) -> str:
        """توحيد الحروف العربية + إزالة التشكيل والحروف غير المرئية والتطويل."""
        s = runtime._strip_zw(s)
        s = runtime.re.sub(r"[\u064B-\u0652\u0670\u0640]", "", s)   # تشكيل + تطويل
        s = runtime.re.sub(r"[\u0623\u0625\u0622\u0671]", "\u0627", s)  # أ إ آ ٱ ← ا
        s = s.replace("\u0629", "\u0647").replace("\u0649", "\u064a")  # ة ← ه ، ى ← ي
        s = s.replace("\u0624", "\u0648").replace("\u0626", "\u064a")  # ؤ ← و ، ئ ← ي
        return s.lower()


    def _en_pattern(word: str) -> runtime.re.Pattern:
        """كل حرف لازم يظهر فعليًا وبترتيبه — الرموز/المسافات مسموحين كفواصل
        بين الحروف بس (f*ck / f.u.c.k / f u c k)، وحروف العلة بعد الأول ممكن
        تتشال خالص (sht) أو تتكتب leet (f0ck / sh1t). حدود الكلمة (?<![a-z0-9]) و (?![a-z0-9])
        بتمنع False Positives مع الأرقام والكلمات العادية زي class/pass/7/10/500."""
        leet = {"o": "0", "u": "0", "i": "1!|", "e": "3"}
        sep = r"[^a-z0-9]*"          # فاصل بين الحروف: رموز ومسافات — مش أرقام
        body = ""
        for idx, ch in enumerate(word):
            chset = "[" + runtime.re.escape(ch) + leet.get(ch, "") + "]"
            if idx > 0 and ch in "aeiou":
                body += f"(?:{sep}{chset})?"   # حرف علة بعد الأول: اختياري (sht من shit)
            else:
                body += f"{sep}{chset}"        # أول حرف + السواكن: لازم يظهر
        return runtime.re.compile(r"(?<![a-z0-9])" + body + r"(?![a-z0-9])")


    def profanity_hit(content: str):
        """يرجع السبب لو الرسالة فيها شتيمة (عربي بكل اللهجات / فرانكو / لغات عالمية)، و None لو نضيف."""
        if not content:
            return None
        norm = runtime._ar_norm(content)
        flat = runtime.re.sub(r"[\s._*\-]+", "", norm)
        for w in runtime._AR_SUB:
            if w and w in flat:
                return w
        tokens = {t for t in runtime.re.split(r"[^\u0600-\u06FF]+", norm) if t}
        for w in runtime._AR_WORD:
            if w in tokens:
                return w
        low = runtime._strip_zw(content).lower()
        for rx in runtime._EN_RX:
            if rx.search(low):
                return "intl"
        if runtime._CYR_SUB:
            cyr_flat = runtime.re.sub(r"[\s._*\-]+", "", low)
            for cw in runtime._CYR_SUB:
                if cw in cyr_flat:
                    return "cyr"
        return None


    def profanity_penalty(strikes: int) -> tuple[int, bool, str, str]:
        """يرجع (دقائق الكتم، سحب Verified؟، وصف عربي، وصف إنجليزي) حسب رقم المخالفة."""
        idx = max(0, min(int(strikes) - 1, len(C.PROFANITY_LADDER) - 1))
        mins, strip_v, ar_lbl, en_lbl = C.PROFANITY_LADDER[idx]
        strip_v = strip_v or (int(strikes) >= C.PROFANITY_STRIP_VERIFIED_STRIKE)
        return mins, strip_v, ar_lbl, en_lbl


    async def _record_profanity_strike(guild_id: int, user_id: int, now: float | None = None) -> int:
        """يسجّل مخالفة شتيمة في SQLite مع تصفير تلقائي بعد PROFANITY_DECAY_DAYS يوم التزام.

        [إصلاح البند 15] العملية تُنفّذ في thread منفصل عن حلقة الأحداث —
        انتظار قفل SQLite المتزامن ما يجمّدش تفاعلات ديسكورد.
        """
        now = runtime.time.time() if now is None else now
        return await asyncio.to_thread(
            profanity.record_strike, runtime._db, guild_id, user_id, now,
            C.PROFANITY_DECAY_DAYS * 86400)


    async def handle_profanity(message: discord.Message, member: discord.Member) -> bool:
        """فلتر الشتائم المتدرج:
        مسح فوري + تحذير مسجّل + طرد من الفويس + كتم متصاعد (دقايق → ساعة → أيام)
        + سحب رتبة Verified مع التكرار. شات الإدارة والرتب العليا مستثنون."""
        if C.normalize_discord_name(message.channel.name) == C.normalize_discord_name(C.CH_ADMIN):
            return False
        if runtime._is_exempt(message.guild, member) or runtime.staff_level(member) >= 2:
            return False
        hit = runtime.profanity_hit(message.content or "")
        if hit is None:
            return False
        now = runtime.time.time()
        strikes = await runtime._record_profanity_strike(message.guild.id, member.id, now)
        mins, strip_verified, ar_lbl, en_lbl = runtime.profanity_penalty(strikes)

        # 1) مسح الرسالة فورًا
        deleted_ok = False
        try:
            await message.delete()
            deleted_ok = True
        except Exception:
            log.exception("Moderation operation failed")

        # 2) طرد من الفويس لو العضو داخل روم صوتي
        kicked_voice = False
        if member.voice and member.voice.channel is not None:
            try:
                await member.move_to(None, reason=f"طرد من الفويس — شتيمة #{strikes}")
                kicked_voice = True
            except Exception:
                log.exception("Moderation operation failed")

        # 3) كتم متصاعد (دقايق → ساعة → أيام)
        until = discord.utils.utcnow() + runtime.timedelta(minutes=mins)
        muted_ok = False
        try:
            await member.timeout(until, reason=f"شتيمة متدرجة #{strikes} ({ar_lbl}): {hit}")
            muted_ok = True
        except Exception:
            log.exception("Moderation operation failed")

        # 4) سحب رتبة Verified مع التكرار (عشان يعيد التحقق بعد انتهاء العقوبة)
        verified_stripped = False
        if strip_verified:
            v_role = runtime.get_role(message.guild, C.VERIFIED_ROLE)
            if v_role and v_role in member.roles:
                try:
                    await member.remove_roles(
                        v_role, reason=f"سحب Verified — تكرار الشتائم (مخالفة #{strikes})")
                    verified_stripped = True
                except Exception:
                    log.exception("Moderation operation failed")
            # إزالة أي overwrite فردي قديم على روم التفعيل عشان يقدر يعيد التفعيل لاحقًا
            v_ch = discord.utils.get(message.guild.text_channels, name=C.CH_VERIFY)
            if v_ch and member in v_ch.overwrites:
                try:
                    await v_ch.set_permissions(member, overwrite=None,
                                               reason="إتاحة إعادة التفعيل بعد سحب Verified")
                except Exception:
                    log.exception("Moderation operation failed")

        # 5) تحذير مسجّل في قاعدة البيانات
        # [R2] السجل بيقول الحقيقة: نوثّق فقط ما نجح فعلًا (مسح/كتم)، وفشل أي إجراء
        # يظهر باسمه بدل افتراض نجاح كل شيء.
        actions_ar = []
        if deleted_ok:
            actions_ar.append("مسح الرسالة")
        if muted_ok:
            actions_ar.append(f"كتم {ar_lbl}")
        if kicked_voice:
            actions_ar.append("طرد من الفويس")
        if verified_stripped:
            actions_ar.append("سحب رتبة Verified")
        if not actions_ar:
            actions_ar.append("فشلت كل الإجراءات التلقائية — مراجعة يدوية")
        def _log_warning(db):
            db.execute("INSERT INTO warnings (guild_id, user_id, reason, by_id, created_at) "
                       "VALUES (?,?,?,?,?)",
                       (message.guild.id, member.id,
                        f"شتيمة/إساءة — مخالفة #{strikes} ({' + '.join(actions_ar)})",
                        runtime.bot.user.id if runtime.bot.user else 0, now))
            db.commit()

        # تسجيل التحذير خارج حلقة الأحداث — حماية الـ event loop من أي انتظار قفل كتابة
        await runtime.connection.run_serialized_async(runtime._db, _log_warning)

        # 6) تنبيه خفيف في الشات + رسالة خاصة مفصلة بتوقيت بلد العضو
        until_ts = C.discord_ts_full(until)
        try:
            extra_ch = " + سحب رتبة التوثيق" if verified_stripped else ""
            voice_ch = " + طرد من الفويس" if kicked_voice else ""
            if muted_ok:
                chat_txt = (f"⚠️ {member.mention} **تحذير #{strikes}** — ممنوع الألفاظ البذيئة! "
                            f"(كتم **{ar_lbl}**{voice_ch}{extra_ch} — ينتهي {C.discord_ts(until, 'R')})")
            else:
                chat_txt = (f"⚠️ {member.mention} **تحذير #{strikes}** — ممنوع الألفاظ البذيئة! "
                            "(تعذّر الكتم تلقائيًا — مراجعة الإدارة)")
            await message.channel.send(chat_txt, delete_after=8)
        except Exception:
            log.exception("Moderation operation failed")
        try:
            _next_mins, next_strip, next_ar, _ = runtime.profanity_penalty(strikes + 1)
            # [إصلاح البند 23] غلق بولد المفتوح حتى لا يظهر التنسيق مكسورًا في الخاص.
            next_note = (f"المخالفة الجاية: كتم **{next_ar}**"
                         + (" + سحب رتبة Verified" if next_strip else ""))
            dm_lines = [
                f"⚠️ **تحذير #{strikes}** — ألفاظ بذيئة في `{message.channel.name}`",
            ]
            if muted_ok:
                dm_lines.append(f"🔇 اتكتمت **{ar_lbl}** — ينتهي: {until_ts}")
            else:
                dm_lines.append("⚠️ تعذّر تطبيق الكتم تلقائيًا — الإدارة هتراجع المخالفة يدويًا.")
            if kicked_voice:
                dm_lines.append("🔊 تم طردك من الروم الصوتي تلقائيًا.")
            if verified_stripped:
                dm_lines.append(
                    f"🚫 بسبب التكرار تم **سحب رتبة {C.VERIFIED_ROLE}** — هتحتاج تعيد التفعيل بعد انتهاء الكتم.")
            dm_lines.append(f"📈 {next_note}")
            dm_lines.append("───────────────")
            dm_lines.append(
                f"Strike **#{strikes}**: muted **{en_lbl}** (ends {until_ts})."
                if muted_ok else
                f"Strike **#{strikes}**: mute **{en_lbl}** could NOT be applied — manual review.")
            dm_lines.append(
                (" Disconnected from voice." if kicked_voice else "")
                + (" Verified role removed due to repeat offenses." if verified_stripped else ""))
            await member.send("\n".join(dm_lines), delete_after=300)  # [إصلاح F-18] إشعار المخالفة في الخاص مؤقت
        except Exception:
            log.exception("Moderation operation failed")

        await runtime.log_action(
            message.guild, f"🤬 فلتر الشتائم المتدرج — مخالفة #{strikes}",
            f"{member.mention} في {message.channel.mention}\n"
            f"الرسالة: `{(message.content or '')[:120]}`\n"
            f"⚡ الإجراء: **{' + '.join(actions_ar)}**\n"
            + (f"⏳ ينتهي الكتم: {until_ts}" if muted_ok else
               "⚠️ تعذّر تطبيق الكتم تلقائيًا — مراجعة يدوية فورية"),
            0xE74C3C)
        return True


    async def handle_trap(message: discord.Message, member: discord.Member) -> bool:
        """يرجع True لو الرسالة اتعالجت كمصيدة (وعشان كده ما تتعالجش تاني)."""
        guild = message.guild
        if C.normalize_discord_name(message.channel.name) != C.normalize_discord_name(C.CH_TRAP):
            return False
        if runtime._is_exempt(guild, member) or runtime.staff_level(member) >= 2:
            return False
        # مسح فوري + Timeout 7 أيام
        try:
            await message.delete()
        except Exception:
            log.exception("Moderation operation failed")
        until = discord.utils.utcnow() + runtime.timedelta(days=C.TRAP_TIMEOUT_DAYS)
        # إصلاح M5 (3): نتتبع نجاح/فشل التايم آوت — السجل يقول الحقيقة مش يزوّر نجاح
        timeout_ok = False
        try:
            await member.edit(timed_out_until=until, reason="كتابة في مصيدة dont-type")
            timeout_ok = True
        except Exception:
            log.exception("Moderation operation failed")
        # إصلاح M5 (1): مهل تنبيه لكل عضو — الحذف والتايم آوت دايمًا، بس الخاص/الإيمبد/اللوج
        # مرة واحدة كل 60 ثانية عشان حساب بوت واحد ما يقدرش يغرق التنبيهات.
        now_ts = runtime.time.time()
        alert_key = (guild.id, member.id)
        last_alert = _TRAP_ALERTS.get(alert_key)
        alert_allowed = (last_alert is None
                         or (now_ts - last_alert) >= _TRAP_ALERT_COOLDOWN_SEC)
        if alert_allowed:
            # قاموس محدود الحجم: أقدم إدخال يُطرد عند الامتلاء (runtime_cache)
            runtime_cache.bounded_store(_TRAP_ALERTS, alert_key, now_ts, max_entries=512)
        if alert_allowed:
            # رسالة خاصة بالعربي والإنجليزي
            try:
                await member.send(C.DM_TRAP_TEXT, delete_after=300)  # [إصلاح F-18] رسالة المصيدة مؤقتة
            except Exception:
                log.exception("Moderation operation failed")
            # تنبيه سجل الإدارة بأزرار فك التايم آوت / الحظر
            log_ch = await runtime.log_channel(guild, C.CH_PUNISH_LOG)
            if log_ch:
                # إصلاح M5 (3): النص بيقول الحالة الحقيقية — نجاح التايم آوت أو فشله
                if timeout_ok:
                    outcome = (f"⏱️ تايم آوت {C.TRAP_TIMEOUT_DAYS} أيام تلقائيًا "
                               f"— ينتهي {C.discord_ts_full(until)}")
                else:
                    outcome = ("⚠️ تعذّر تطبيق التايم آوت تلقائيًا — تحتاج مراجعة يدوية فورية")
                e = discord.Embed(
                    title="🚨 مصيدة dont-type — مخالفة",
                    description=(f"{member.mention} كتب في `{C.CH_TRAP}`\n"
                                 f"{outcome}\n"
                                 f"**{member.name}** | id:{member.id}"),
                    color=0xE74C3C, timestamp=discord.utils.utcnow())
                # إصلاح M5 (2): target_id متخزّن في الـ view عند الإنشاء —
                # التحليل الاحتياطي بعد الريستارت بياخد آخر رقم id في الوصف
                # (الرقم الحقيقي دايمًا في الآخر، بعيد عن اسم العضو اللي ممكن ينتحله).
                # M-fix: فشل إرسال لوج الإدارة ما يوقفش بقية معالجة الرسالة.
                try:
                    await log_ch.send(embed=e, view=runtime.TrapAlertView(member.id))
                except Exception:  # noqa: BLE001 — الحذف والتايم آوت اتنفذوا فعلًا
                    log.exception("تعذّر إرسال تنبيه المصيدة لقناة الإدارة")
            await runtime.log_action(guild, "🚨 مصيدة أمنية",
                             f"{member.mention} التقط المصيدة — "
                             + (f"اتايم-آوت {C.TRAP_TIMEOUT_DAYS} أيام\n"
                                f"⏳ ينتهي: {C.discord_ts_full(until)}"
                                if timeout_ok else
                                "⚠️ فشل تطبيق التايم آوت — تحتاج مراجعة يدوية"),
                             0xE74C3C)
        return True


    class TrapAlertView(_SafeView):
        """أزرار المصيدة — stateless عشان تفضل شغالة بعد أي restart."""
        def __init__(self, target_id: int = 0):
            super().__init__(timeout=None)
            self.target_id = target_id

        def _resolve(self, interaction) -> int:
            if self.target_id:
                return self.target_id
            # بعد restart: نقرأ الـ id من نص الإيمبد المحفوظ في الرسالة.
            # إصلاح M5 (2): ناخد آخر تطابق مش أول واحد — اسم العضو (اللي جاي قبل الـ id)
            # ممكن يكون انتحل صيغة "id:رقم" عشان يحوّل زرار الحظر على عضو بريء.
            try:
                found = []
                for e in interaction.message.embeds:
                    found.extend(runtime.re.findall(r"id:(\d+)", e.description or ""))
                if found:
                    return int(found[-1])
            except Exception:
                log.exception("Moderation operation failed")
            return 0

        @discord.ui.button(label="🔓 فك التايم آوت | Unmute",
                           style=discord.ButtonStyle.success, custom_id="trap_unmute")
        async def unmute(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 2:
                return await interaction.response.send_message("❌ للإدارة فقط.",
                                                               ephemeral=True)
            guild = interaction.guild
            target_id = self._resolve(interaction)
            member = guild.get_member(target_id) if guild else None
            if member is None:
                return await interaction.response.send_message("❌ العضو مش موجود.",
                                                               ephemeral=True)
            try:
                await member.edit(timed_out_until=None, reason="فك تايم آوت من المصيدة")
            except discord.Forbidden:
                return await interaction.response.send_message(
                    "❌ البوت مش قادر يفك التايم آوت عن العضو ده.", ephemeral=True)
            await interaction.response.send_message(
                f"🔓 اتفك التايم آوت عن {member.mention}.", ephemeral=True)

        @discord.ui.button(label="🔨 حظر نهائي | Ban",
                           style=discord.ButtonStyle.danger, custom_id="trap_ban")
        async def ban(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للمشرف فما فوق.",
                                                               ephemeral=True)
            guild = interaction.guild
            target_id = self._resolve(interaction)
            if not target_id or guild is None:
                return await interaction.response.send_message(
                    "❌ مقدرتش أحدّد رقم العضو.", ephemeral=True)
            member = guild.get_member(target_id)
            if member is not None:  # noqa: SIM102 - preserve existing behavior
                if runtime._is_exempt(guild, member) or runtime.staff_level(member) >= runtime.staff_level(interaction.user):
                    return await interaction.response.send_message(
                        "❌ ممنوع حظر عضو برتبتك أو أعلى.", ephemeral=True)
            target = member or discord.Object(id=target_id)
            try:
                await guild.ban(target, reason=f"حظر من مصيدة dont-type بواسطة {interaction.user}")
            except Exception:  # noqa: BLE001 - preserve existing behavior
                # [إصلاح M-5] نص الاستثناء الخام كان يظهر للمستخدم (وقد يكشف تفاصيل داخلية) —
                # رسالة ثابتة آمنة للمستخدم + التفاصيل كاملة في السجل داخليًا.
                log.exception("Trap-ban failed for target %s in guild %s", target_id, guild.id)
                return await interaction.response.send_message(
                    "❌ تعذّر تنفيذ الحظر — راجع سجلات الإدارة أو جرّب تاني بعد قليل.", ephemeral=True)
            await interaction.response.send_message("🔨 اتحظر نهائيًا.", ephemeral=True)
            await runtime.log_action(guild, "🔨 حظر (مصيدة)",
                             f"<@{target_id}> بواسطة {interaction.user.mention}",
                             0xE74C3C)


    async def handle_everyone_here_guard(message: discord.Message, member: discord.Member) -> bool:
        """سياسة «صفر إزعاج»: حذف فوري لأي رسالة فيها @everyone أو @here من غير الإدارة العليا (level < 4)
        حتى لو الرسالة لم ترسل إشعارًا فعليًا."""
        if message.guild is None or member is None or member.bot:
            return False
        if runtime._is_exempt(message.guild, member) or runtime.staff_level(member) >= 4:
            return False
        content = message.content or ""
        if not (message.mention_everyone or runtime._EVERYONE_HERE_RX.search(content)):
            return False
        try:
            await message.delete()
        except Exception:
            log.exception("Moderation operation failed")
        try:
            await message.channel.send(
                f"🔕 {member.mention} منشن `@everyone` و `@here` ممنوع تمامًا — للإدارة العليا فقط.",
                delete_after=5,
                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[member]))
        except Exception:
            log.exception("Moderation operation failed")
        return True


    async def handle_spam(message: discord.Message, member: discord.Member) -> bool:
        """يرجع True لو الرسالة ماسحة/اتعاقب عليها."""
        guild = message.guild
        gid, uid = guild.id, member.id
        if runtime._is_exempt(guild, member) or runtime.staff_level(member) >= 3:
            return False
        now = runtime.time.time()

        # ── فلاتر السبام الخمسة: معدل الإرسال + التكرار + سبام القنوات المتعددة + المنشن + إغراق السطور ──
        raw_content = message.content or ""
        norm_txt = runtime.re.sub(r"\s+", " ", raw_content.strip().lower())

        # 1) منع جدران النص وإغراق السطور الفارغة (Wall-of-Text / Newline Flood)
        # إصلاح M6: عقوبة متدرجة بذاكرة بدل تحذير بلا أثر — نسجّل مخالفة في جدول
        # profanity_strikes (نفس مساعد الشتائم مع تصفيره التلقائي): الأولى مسح+تحذير،
        # التانية كتم ساعة، التالتة كتم يوم كامل.
        if (raw_content.count("\n") >= C.SPAM_MAX_LINES or len(raw_content) > C.SPAM_MAX_CHARS) and runtime.staff_level(member) < 2:
            try:
                await message.delete()
            except Exception:
                log.exception("Moderation operation failed")
            wall_strikes = await runtime._record_profanity_strike(gid, uid, now)
            if wall_strikes >= 3:
                wall_mins = 1440                      # المخالفة الثالثة فما فوق: يوم كامل
            elif wall_strikes == 2:
                wall_mins = C.SPAM_FIRST_TIMEOUT_MIN  # المخالفة الثانية: كتم ساعة
            else:
                wall_mins = 0                         # أول مخالفة: مسح + تحذير بس
            wall_until = None
            if wall_mins:
                wall_until = discord.utils.utcnow() + runtime.timedelta(minutes=wall_mins)
                try:
                    await member.edit(timed_out_until=wall_until,
                                      reason=f"إغراق الشات — مخالفة #{wall_strikes}")
                except Exception:
                    log.exception("Moderation operation failed")
            try:
                wall_extra = (f"\n🔇 اتكتمت **{'يوم كامل' if wall_mins == 1440 else 'ساعة'}**"
                              f" (ينتهي {C.discord_ts(wall_until, 'R')})" if wall_mins else "")
                await message.channel.send(
                    f"⚠️ {member.mention} ممنوع إغراق الشات برسائل طويلة جدًا أو سطور فارغة كثيرة.{wall_extra}\n"
                    "-# Please avoid walls of text or excessive empty lines.",
                    delete_after=6,
                    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[member]))
            except Exception:
                log.exception("Moderation operation failed")
            await runtime.log_action(guild, "📜 مانع جدران النص",
                             f"{member.mention} مخالفة #{wall_strikes} — إغراق الشات"
                             + (f" + كتم {wall_mins} دقيقة" if wall_mins else ""),
                             0xE67E22)
            return True

        buf = runtime_cache.bounded_nested_value(
            runtime.SPAM_BUF, gid, uid, list, max_outer=64, max_entries=4096)
        buf[:] = [x for x in buf if now - x[0] < C.SPAM_RATE_WINDOW]
        buf.append((now, raw_content))
        if len(buf) > 32:
            del buf[:-32]

        # 2) صائد السبام العابر للقنوات (حساب مخترق يبعت نفس الإعلان/الرسالة في 3 رومات مختلفة خلال 20 ثانية!)
        is_cross_ch = False
        if len(norm_txt) >= 12:
            cbuf = runtime_cache.bounded_nested_value(
                runtime._CROSS_CH_SPAM, gid, uid, list, max_outer=64, max_entries=4096)
            cbuf[:] = [x for x in cbuf if now - x[0] < C.CROSS_CH_SPAM_WINDOW]
            cbuf.append((now, message.channel.id, message.id, norm_txt))
            if len(cbuf) > 32:
                del cbuf[:-32]
            same_chs = {cid for _, cid, _, txt in cbuf if txt == norm_txt}
            if len(same_chs) >= C.CROSS_CH_SPAM_COUNT:
                is_cross_ch = True
                # مسح الرسائل المكررة من القنوات الأخرى فورًا
                for _, cid, mid, txt in list(cbuf):
                    if txt == norm_txt and cid != message.channel.id:
                        other_ch = guild.get_channel(cid)
                        if other_ch is not None:
                            try:
                                om = await other_ch.fetch_message(mid)
                                await om.delete()
                            except Exception:
                                log.exception("Moderation operation failed")
                runtime._CROSS_CH_SPAM.get(gid, {}).pop(uid, None)

        is_rate = len(buf) >= C.SPAM_RATE_COUNT                       # 5 في 4 ثوانٍ
        same = [c for _, c in buf if c and c == raw_content]
        is_dup = len(same) >= C.SPAM_DUP_COUNT                        # نفس الرسالة ×3
        raw_mentions = len(runtime.re.findall(r"<@[!&]?\d+>", raw_content))
        mentions = max(
            len(message.mentions) + len(message.role_mentions),
            raw_mentions,
        ) + (2 if message.mention_everyone else 0)
        is_mention = mentions >= C.SPAM_MENTION_COUNT                 # أكثر من 3 منشن (4+) = سبام

        if not (is_rate or is_dup or is_mention or is_cross_ch):
            return False

        # ── مسح رسايل السبامر في الروم ده ──
        try:
            def _mine(m):
                return m.author.id == uid
            # إصلاح M6: 15 رسالة كانت تغطي جزء صغير من الإغراق — 100 هو الحد الأقصى
            # المسموح من ديسكورد لكل استدعاء purge (قيمة محدودة مش غير محدودة).
            await message.channel.purge(limit=100, check=_mine, reason="صيد السبام")
        except Exception:  # noqa: BLE001 - preserve existing behavior
            try:
                await message.delete()
            except Exception:
                log.exception("Moderation operation failed")
        runtime.SPAM_BUF.get(gid, {}).pop(uid, None)

        # تسجيل المخالفة في قاعدة البيانات — عدّاد دائم يتصفّر تلقائيًا بعد 7 أيام التزام
        # (يبقى السلّم شغال عبر إعادة التشغيل بدل ذاكرة in-process بتضيع مع كل restart)
        spam_strikes = await runtime._record_profanity_strike(gid, uid, now)
        runtime_cache.bounded_append(
            runtime.LOCKDOWN_ATTACKERS, gid, (now, uid), max_entries=64, max_values=128)
        # هجوم مستمر؟ نجدد عدّاد الهدوء عشان الطوارئ ما تتفكش امبرافطة
        await runtime._touch_lockdown(gid)

        # ── سلّم الرسائل المشبوهة (قرار المالك): الأولى كتم 10 دقايق → الثانية ساعة →
        #    الثالثة حظر نهائي — العدّاد محفوظ في DB ولا يوجد حظر فوري ──
        if spam_strikes >= C.SPAM_BAN_STRIKE:
            try:
                await member.send(
                    f"🔨 اتحظرت نهائيًا — مخالفة السبام رقم {spam_strikes}.\n"
                    f"You were banned for repeated spam (strike {spam_strikes}).",
                    delete_after=300)
            except Exception:
                log.exception("Moderation operation failed")
            ban_ok = False
            fallback_ok = False
            try:
                await guild.ban(discord.Object(id=uid),
                                reason=f"سلّم السبام — المخالفة رقم {spam_strikes}")
                ban_ok = True
            except Exception:  # noqa: BLE001 - preserve existing behavior
                fallback_ok = False
                try:
                    until = discord.utils.utcnow() + runtime.timedelta(days=C.NUKE_TIMEOUT_DAYS)
                    await member.edit(timed_out_until=until,
                                      reason="سلّم السبام (فشل الحظر؛ طُبّق كتم 7 أيام)")
                    fallback_ok = True
                except Exception:
                    log.exception("Moderation operation failed")
                # [R2] العضو لسه في السيرفر (الحظر فشل) — نصحّح رسالة الحظر
                # المبكرة بما حدث فعلًا بدل تركها زائفة.
                try:
                    if fallback_ok:
                        await member.send(
                            "⚠️ تعذر تنفيذ الحظر الدائم — طُبّق بدله كتم 7 أيام. "
                            "The ban failed; a 7-day timeout was applied instead.",
                            delete_after=300)
                    else:
                        await member.send(
                            "⚠️ تعذّر تنفيذ الحظر والكتم البديل — المخالفة معلّقة لمراجعة الإدارة. "
                            "Both the ban and the fallback timeout failed; staff will review.",
                            delete_after=300)
                except Exception:
                    log.exception("Moderation operation failed")
            # [R2] السجل بيقول الحقيقة: نوثّق النتيجة الفعلية (حظر/كتم بديل/فشل كلي).
            if ban_ok:
                await runtime.log_action(guild, "🔨 سلّم السبام — حظر نهائي",
                                 f"{member.mention} اتحظر — المخالفة رقم {spam_strikes} "
                                 "(بعد كتمين متصاعدين)", 0xE74C3C)
            elif fallback_ok:
                await runtime.log_action(guild, "🔨 سلّم السبام",
                                 f"{member.mention} فشل الحظر — طُبّق كتم {C.NUKE_TIMEOUT_DAYS} أيام بدلًا منه "
                                 "(مراجعة الحظر يدويًا)", 0xE74C3C)
            else:
                await runtime.log_action(guild, "🔨 سلّم السبام",
                                 f"{member.mention} فشل الحظر والكتم البديل — "
                                 "مراجعة يدوية فورية", 0xE74C3C)
        else:
            mins = C.SPAM_LADDER_MIN[spam_strikes - 1]
            strike_label = "10 دقايق" if mins == 10 else "ساعة"
            strike_label_en = "10 minutes" if mins == 10 else "1 hour"
            until = discord.utils.utcnow() + runtime.timedelta(minutes=mins)
            timeout_ok = False
            try:
                await member.edit(timed_out_until=until,
                                  reason=f"سبام — المخالفة رقم {spam_strikes} ({strike_label})")
                timeout_ok = True
            except Exception:
                log.exception("Moderation operation failed")
            try:
                if timeout_ok:
                    await message.channel.send(
                        f"🔇 {member.mention} اتكتم **{strike_label}** بسبب السبام — مخالفة #{spam_strikes} "
                        f"(ينتهي {C.discord_ts(until, 'R')}) | muted for spamming.", delete_after=15)
                else:
                    await message.channel.send(
                        f"⚠️ {member.mention} سبام — تعذّر الكتم تلقائيًا، مراجعة الإدارة. "
                        "Spam detected; the mute failed and needs manual review.", delete_after=15)
            except Exception:
                log.exception("Moderation operation failed")
            # [R2] سجل الإدارة يوثّق النتيجة الفعلية للكتم.
            if timeout_ok:
                await runtime.log_action(guild, "🔇 صائد السبام",
                                 f"{member.mention} تايم آوت {strike_label} (مخالفة #{spam_strikes})\n"
                                 f"⏳ ينتهي: {C.discord_ts_full(until)}", 0xE67E22)
            else:
                await runtime.log_action(guild, "🔇 صائد السبام",
                                 f"{member.mention} (مخالفة #{spam_strikes}) — تعذّر تطبيق الكتم تلقائيًا؛ "
                                 "مراجعة يدوية", 0xE67E22)
            # تنبيه العضو بالسلّم الجاي: الأولى → ساعة، الثانية → حظر نهائي
            try:
                if spam_strikes + 1 >= C.SPAM_BAN_STRIKE:
                    nxt_ar = "🚫 المخالفة الجاية = **حظر نهائي** من السيرفر."
                    nxt_en = "Next strike = a permanent server ban."
                else:
                    mins_next = C.SPAM_LADDER_MIN[spam_strikes]
                    nxt_ar = ("📈 المخالفة الجاية: كتم **ساعة**." if mins_next == 60
                              else f"📈 المخالفة الجاية: كتم **{mins_next} دقيقة**.")
                    nxt_en = "Next strike: a 1-hour mute."
                await member.send(
                    f"⚠️ مخالفة سبام #{spam_strikes} — اتكتمت **{strike_label}**.\n"
                    f"{nxt_ar}\n{nxt_en}\n"
                    f"───────\n"
                    f"Strike **#{spam_strikes}**: muted **{strike_label_en}**.",
                    delete_after=300)
            except Exception:
                log.exception("Moderation operation failed")

        # ── الهجوم الجماعي: 3 مهاجمين مختلفين في 15 ثانية → وضع طوارئ ──
        win = [(t, u) for t, u in runtime.LOCKDOWN_ATTACKERS.get(gid, [])
               if now - t <= C.MASS_SPAM_WINDOW]
        runtime_cache.bounded_store(runtime.LOCKDOWN_ATTACKERS, gid, win, max_entries=64)
        distinct = {u for _, u in win}
        if len(distinct) >= C.MASS_SPAM_ATTACKERS:
            # حظر المهاجمين
            for _, u in win:
                try:
                    await guild.ban(discord.Object(id=u), reason="هجوم سبام جماعي")
                except Exception:
                    log.exception("Moderation operation failed")
            win.clear()
            await runtime.start_lockdown(guild, "attack",
                                 f"🚨 **هجوم سبام جماعي** | Coordinated spam raid\n"
                                 f"{C.MASS_SPAM_ATTACKERS} مهاجمين في {int(C.MASS_SPAM_WINDOW)} ثانية — "
                                 "اتحظروا والرومات اتقفلت.")
        return True


    async def handle_join_raid(member: discord.Member) -> bool:
        """يرجع True لو العضو ده اتحظر — عشان نتخطى الترحيب عليه."""
        guild = member.guild
        gid = guild.id
        now = runtime.time.time()
        buf = runtime_cache.bounded_append(
            runtime.RAID_BUF, gid, (now, member.id), max_entries=64, max_values=128)
        buf[:] = [(t, m) for (t, m) in buf if now - t <= C.JOIN_RAID_WINDOW]

        lockdown = runtime.get_cfg(gid).get("lockdown", {})
        during = lockdown.get("active")

        # إصلاح H2: أثناء الطوارئ الحسابات الجديدة تُكتَم مؤقتًا لمراجعة بشرية بدل الحظر الدائم —
        # مع استثناء الإدارة والتسجيل في punishment-log (6 حسابات مسيئة ما تتحولش لأداة حظر لأعضاء شرعيين).
        age = (now - member.created_at.replace(tzinfo=runtime.timezone.utc).timestamp())
        fresh = age < C.MIN_ACCOUNT_AGE_DAYS * 86400
        if during and fresh and not runtime._is_exempt(guild, member):
            until = discord.utils.utcnow() + runtime.timedelta(hours=C.JOIN_RAID_TIMEOUT_HOURS)
            try:
                await member.edit(timed_out_until=until,
                                  reason="حساب جديد دخل أثناء وضع الطوارئ — كتم مؤقت للمراجعة")
            except Exception:
                log.exception("Moderation operation failed")
            await runtime.log_action(guild, "🚪 دخول أثناء الطوارئ",
                             f"{member.mention} حساب جديد أقل من {C.MIN_ACCOUNT_AGE_DAYS} أيام — "
                             f"كتم مؤقت {C.JOIN_RAID_TIMEOUT_HOURS} ساعة بدل حظر دائم\n"
                             f"⏳ ينتهي: {C.discord_ts_full(until)}",
                             0xE67E22)
            return True

        if len(buf) >= C.JOIN_RAID_COUNT:
            # ✅ الحظر محصور في اللي دخلوا داخل نافذة الموجة فقط
            # (النسخة القديمة كانت بتمسح آخر 50 عضو في السيرفر — ممكن تمس بريئين)
            wave_ids = {m for (_, m) in buf}
            buf.clear()
            timed = 0
            # إصلاح M7: المطابقة النصية لاسم الرتبة بتغلط لما الاسم يتكتب بصيغة تانية —
            # بنستخدم مساعد get_role الموحّد (تطبيع الأسماء) بدل قائمة الأسماء الحرفية.
            vr_raid = runtime.get_role(guild, C.VERIFIED_ROLE)
            for m in list(guild.members):
                if m.id not in wave_ids or m.bot or runtime._is_exempt(guild, m):
                    continue
                if vr_raid is not None and vr_raid in m.roles:
                    continue                      # عدّى الكابتشا = إنسان مؤكد
                acc_age = (now - m.created_at.replace(tzinfo=runtime.timezone.utc).timestamp())
                # إصلاح C1: Asset.is_default غير موجودة في discord.py 2.x — الفحص الصحيح m.avatar is None
                # إصلاح H2: كتم مؤقت موحّد بدل حظر دائم، مع تسجيل كل حالة في punishment-log
                if acc_age < C.MIN_ACCOUNT_AGE_DAYS * 86400:
                    until = discord.utils.utcnow() + runtime.timedelta(hours=C.JOIN_RAID_TIMEOUT_HOURS)
                    try:
                        await m.edit(timed_out_until=until,
                                     reason="موجة دخول وهمية — حساب جديد: كتم مؤقت للمراجعة")
                        timed += 1
                    except Exception:
                        log.exception("Moderation operation failed")
                    await runtime.log_action(guild, "🚪 موجة دخول",
                                     f"{m.mention} حساب جديد داخل الموجة — كتم مؤقت "
                                     f"{C.JOIN_RAID_TIMEOUT_HOURS} ساعة للمراجعة", 0xE67E22)
                elif m.avatar is None:
                    # حساب قديم بدون صورة → تايم آوت مؤقت قصير بدل الحظر
                    try:
                        until = discord.utils.utcnow() + runtime.timedelta(minutes=30)
                        await m.edit(timed_out_until=until,
                                     reason="دخل أثناء موجة دخول مشبوهة — مراجعة")
                        timed += 1
                    except Exception:
                        log.exception("Moderation operation failed")
            await runtime.start_lockdown(guild, "joinraid",
                                 f"🚪 **موجة دخول وهمية** | Join raid\n"
                                 f"{C.JOIN_RAID_COUNT} حسابات في {int(C.JOIN_RAID_WINDOW)} ثانية — "
                                 f"اتكتم {timed} حساب للمراجعة والبوابة اتقفلت.")
            return member.id in wave_ids and age < C.MIN_ACCOUNT_AGE_DAYS * 86400
        return False


    def _has_blocked_link(text: str) -> bool:
        """فحص وجود رابط احتيالي أو رابط دعوة سيرفر داخل أي نص (نماذج المتجر/الرومات)."""
        cleaned = runtime._strip_zw(text)
        if not cleaned:
            return False
        if (runtime.URL_RX.search(cleaned) is not None and
                any(rx.search(cleaned) for rx in runtime.SCAM_RX)):
            return True
        if any(rx.search(cleaned) for rx in runtime.STRONG_SCAM_RX):
            return True
        return bool(any(rx.search(cleaned) for rx in runtime.INVITE_RX))


    async def handle_links(message: discord.Message, member: discord.Member) -> bool:
        guild = message.guild
        content = runtime._strip_zw(message.content or "")
        if not content:
            return False
        # الاستثناء الأول: الإدارة العليا محدش يمس رسايلها ولا يتلمس أبدًا
        if runtime._is_exempt(guild, member) or runtime.staff_level(member) >= 3:
            return False
        # الاحتيال: رابط + كلمة احتيالية، أو دومين مزيّف معروف لوحده
        is_scam = (runtime.URL_RX.search(content) is not None and
                   any(rx.search(content) for rx in runtime.SCAM_RX)) or \
            any(rx.search(content) for rx in runtime.STRONG_SCAM_RX)
        if is_scam:
            # إصلاح H3: استجابة متدرجة بدل حظر دائم فوري — عضو جديد يلصق نص فيه steam gift
            # كان يُحظر نهائيًا من أول مرة. التدرج: حذف+تحذير ← كتم ← حظر، وكل فشل يُسجَّل بوضوح.
            try:
                await message.delete()
            except Exception:
                log.exception("Moderation operation failed")
            now = runtime.time.time()
            marks = runtime.get_cfg(guild.id).get("scam_marks", {})
            mark = marks.get(str(member.id)) or [0, 0]
            strikes = int(mark[1]) if len(mark) >= 2 else 0

            def _upd_scam_marks(d):
                sm = d.setdefault("scam_marks", {})
                # تنظيف العلامات المنتهية حتى لا يتضخم guild_cfg
                for k, v in list(sm.items()):
                    if now - v[0] >= C.SCAM_REPEAT_WINDOW:
                        sm.pop(k, None)
                sm[str(member.id)] = [now, strikes + 1]

            await asyncio.to_thread(runtime.cfg_update, guild.id, _upd_scam_marks)
            stage = strikes + 1  # 1 = تحذير، 2 = كتم، 3+ = حظر
            if stage == 1:
                try:
                    await message.channel.send(
                        f"🚨 {member.mention} الرابط اللي بعته شكله احتيال (نيترو وهمي/نصب) — "
                        f"اتمسح. التكرار يؤدي للكتم ثم الحظر.",
                        delete_after=8)
                except Exception:
                    log.exception("Moderation operation failed")
                await runtime.log_action(guild, "🚨 صائد الاحتيال — تحذير",
                                 f"{member.mention} مخالفة 1/3 — رابط احتيالي: `{content[:80]}`",
                                 0xE67E22)
                return True
            if stage == 2:
                until = discord.utils.utcnow() + runtime.timedelta(hours=C.SCAM_TIMEOUT_HOURS)
                try:
                    await member.edit(timed_out_until=until,
                                      reason="تكرار رابط احتيالي خلال أسبوع")
                except Exception:
                    log.exception("Moderation operation failed")
                await runtime.log_action(guild, "🚨 صائد الاحتيال — كتم",
                                 f"{member.mention} مخالفة 2/3 — كتم {C.SCAM_TIMEOUT_HOURS} ساعة\n"
                                 f"⏳ ينتهي: {C.discord_ts_full(until)}",
                                 0xE67E22)
                return True
            try:
                await member.send(
                    "🚨 اتحظرت لإرسال روابط احتيالية متكررة (نيترو وهمي/نصب).\n"
                    "Banned for repeated scam/fake-nitro links.",
                    delete_after=300)
            except Exception:
                log.exception("Moderation operation failed")
            ban_ok = False
            try:
                await guild.ban(member, reason="روابط احتيال متكررة/نيترو وهمي")
                ban_ok = True
            except Exception as ex:
                log.exception("Moderation operation failed")
                await runtime.log_action(guild, "⚠️ صائد الاحتيال — فشل الحظر",
                                 f"{member.mention} فشل الحظر ({ex}) — يحتاج تدخل يدوي فوري.",
                                 0xE74C3C)
            if ban_ok:
                await runtime.log_action(guild, "🚨 صائد الاحتيال — حظر",
                                 f"{member.mention} مخالفة {stage}/3 — حظر: `{content[:80]}`",
                                 0xE74C3C)
            return True

        is_invite = any(rx.search(content) for rx in runtime.INVITE_RX)
        if is_invite:
            try:
                await message.delete()
            except Exception:
                log.exception("Moderation operation failed")
            now = runtime.time.time()
            last = runtime.get_cfg(guild.id).get("invite_marks", {}).get(str(member.id), 0)
            repeat = (now - last) < C.INVITE_REPEAT_WINDOW

            def _upd_inv_marks(d):
                marks = d.setdefault("invite_marks", {})
                # تنظيف العلامات المنتهية حتى لا يتضخم guild_cfg
                for k in [k for k, ts in list(marks.items())
                          if now - ts >= C.INVITE_REPEAT_WINDOW * 2]:
                    marks.pop(k, None)
                marks[str(member.id)] = now

            await asyncio.to_thread(runtime.cfg_update, guild.id, _upd_inv_marks)
            # لو اتكررت خلال ساعة → Timeout 24 ساعة
            if repeat:
                until = discord.utils.utcnow() + runtime.timedelta(hours=C.INVITE_TIMEOUT_HOURS)
                # [إصلاح البند 6] النتيجة تتتبَّع فعليًا: فشل التايم آوت لا يُسجّل كنجمة أبدًا.
                muted_ok = False
                try:
                    await member.edit(timed_out_until=until,
                                      reason="تكرار روابط دعوات خلال ساعة")
                    muted_ok = True
                except Exception:
                    log.exception("Invite-repeat timeout failed")
                if muted_ok:
                    await runtime.log_action(guild, "🔗 دعوات متكررة",
                                     f"{member.mention} تايم آوت {C.INVITE_TIMEOUT_HOURS} ساعة\n"
                                     f"⏳ ينتهي: {C.discord_ts_full(until)}",
                                     0xE67E22)
                else:
                    await runtime.log_action(guild, "⚠️ دعوات متكررة — فشل الكتم",
                                     f"{member.mention} فشل تطبيق التايم آوت تلقائيًا "
                                     f"({C.INVITE_TIMEOUT_HOURS} ساعة) — تدخل يدوي فوري مطلوب.",
                                     0xE67E22)
            else:
                try:
                    await message.channel.send(
                        f"⚠️ {member.mention} ممنوع نشر روابط الدعوات — أول تحذير.\n"
                        "No invite links — first warning.", delete_after=8)
                except Exception:
                    log.exception("Moderation operation failed")
                await runtime.log_action(guild, "🔗 تحذير دعوة",
                                 f"{member.mention} أول تحذير — رابط دعوة", 0xE67E22)
            return True
        return False


    async def handle_audit_entry(entry: discord.AuditLogEntry):
        guild = entry.guild
        if guild is None or entry.action not in runtime.DESTRUCTIVE:
            return
        actor = entry.user
        if actor is None:
            return
        # إصلاح H1: البوتات لم تعد معفاة صمتًا — بوت مخترق بصلاحيات إدارية هو أداة النوكة المفضلة.
        # لا عقوبة آلية على البوتات (لتفادي مطابقة أدوات إدارة شرعية)، لكن الحدث يُسجَّل بصوت عالٍ
        # في punishment-log وفي anti_nuke_events كي يراجعه المالك فورًا.
        if actor.bot:
            try:
                await asyncio.to_thread(
                    operations.record_anti_nuke, C.DB_FILE, guild.id,
                    "infra" if entry.action in runtime.DESTRUCTIVE_INFRA else "mod",
                    created_at=runtime.time.time())
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.warning("Anti-Nuke bot-actor event could not be stored")
            # [إصلاح البند 17] الرسالة توضح صراحةً أن البوتات لا تُعاقب آليًا —
            # الحماية هنا = تسجيل مرتفع + تدخل بشري سريع.
            await runtime.log_action(guild, "🤖 Anti-Nuke — نشاط بوت مشبوه",
                             f"البوت {actor.mention} نفّذ عملية تدميرية "
                             f"({getattr(entry.action, 'name', entry.action)}) — راجع صلاحياته فورًا.\n"
                             "ℹ️ لا عقوبة تلقائية على البوتات (تجنّبًا لتعطيل أدوات إدارة شرعية) — "
                             "التدخل هنا يدوي: عطّل البوت أو اسحب صلاحياته.",
                             0xE67E22)
            return
        # 🔒 Zero-Betrayal: Anti-Nuke يستثني المالك الحقيقي فقط (guild.owner_id / OWNER_IDS) — لا يستثني النائب ولا أي رتبة!
        if actor.id in C.OWNER_IDS or actor.id == guild.owner_id:
            return
        if entry.action in runtime.DESTRUCTIVE_INFRA:
            bucket = "infra"
            max_ops = C.ANTINUKE_OPS
            window_sec = C.ANTINUKE_WINDOW
            kind_label = "تدمير بنية (قناة/رتبة/ويب هوك/بوت)"
        else:
            bucket = "mod"
            max_ops = C.ANTINUKE_MOD_OPS
            window_sec = C.ANTINUKE_MOD_WINDOW
            kind_label = "طرد/حظر جماعي (Mass Kick/Ban)"
        now = runtime.time.time()
        gid = guild.id
        lst = runtime_cache.bounded_nested_value(
            runtime.NUKE_AUDIT, gid, (actor.id, bucket), list,
            max_outer=64, max_entries=4096)
        lst.append(now)
        if len(lst) > 16:
            del lst[:-16]
        lst[:] = [t for t in lst if now - t <= window_sec]
        if len(lst) < max_ops:
            return
        lst.clear()
        try:
            await asyncio.to_thread(
                operations.record_anti_nuke, C.DB_FILE, gid, bucket, created_at=now)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            log.warning("Anti-Nuke summary event could not be stored")
        member = guild.get_member(actor.id)
        if member is None:
            return
        # [إصلاح البند 3] سحب كل الرتب فورًا + Timeout 7 أيام — النتيجة تتتبَّع
        # فعليًا والسجل والتنبيهات تعكس ما حدث فعلًا (نجاح/جزئي/فشل) لا ادعاء نجاح.
        roles_outcome = "ok"
        try:
            await member.edit(roles=[], reason=f"Anti-Nuke: {kind_label}")
        except Exception:  # noqa: BLE001 - keep partial-removal fallback below
            log.exception("Anti-Nuke bulk role removal failed; trying per-role fallback")
            failed = 0
            removable = 0
            for r in member.roles:
                if not r.is_default() and not r.managed and r < guild.me.top_role:
                    removable += 1
                    try:
                        await member.remove_roles(r, reason="Anti-Nuke")
                    except Exception:
                        failed += 1
                        log.exception("Anti-Nuke role removal failed for %s", r.name)
            if removable == 0:
                roles_outcome = "none"          # لا رتب قابلة للسحب أصلًا
            elif failed == 0:
                roles_outcome = "ok"
            else:
                roles_outcome = "partial"
        until = discord.utils.utcnow() + runtime.timedelta(days=C.NUKE_TIMEOUT_DAYS)
        timeout_ok = False
        try:
            await member.edit(timed_out_until=until, reason="Anti-Nuke")
            timeout_ok = True
        except Exception:
            log.exception("Anti-Nuke timeout failed")
        # نصوص صادقة حسب النتيجة الفعلية
        roles_txt = {
            "ok": "اتسحبت كل رتبه",
            "partial": "اتسحبت رتبه **جزئيًا فقط** (فشل سحب بعض الرتب — تدخل يدوي مطلوب)",
            "none": "ما كانش عنده رتب قابلة للسحب",
        }[roles_outcome]
        timeout_txt = (f"واتتايم-آوت {C.NUKE_TIMEOUT_DAYS} أيام"
                       if timeout_ok else
                       "**تعذّر تطبيق التايم آوت تلقائيًا** — كتم يدوي فوري مطلوب")
        # تنبيه أحمر في السجل + خاص صاحب السيرفر
        await runtime.log_action(guild, "🔴 ANTI-NUKE",
                         f"{member.mention} نفذ **{max_ops}** عمليات ({kind_label}) خلال **{window_sec}** ثانية — "
                         f"{roles_txt} — {timeout_txt}!\n"
                         + (f"⏳ ينتهي: {C.discord_ts_full(until)}\n" if timeout_ok else "")
                         + ("⚠️ العقوبة غير مكتملة — الإدارة تُكمل التدخل يدويًا." if not (roles_outcome == "ok" and timeout_ok) else ""),
                         0xFF0000)
        log_ch = await runtime.log_channel(guild, C.CH_PUNISH_LOG)
        if log_ch:
            e = discord.Embed(
                title="🔴 تنبيه أحمر — ANTI-NUKE",
                description=(f"**{member}** ({member.id})\n"
                             f"الرتب المتبقية: @{member.top_role.name if member.top_role else '-'}\n"
                             f"{roles_txt} + {timeout_txt} "
                             + (f"(ينتهي {C.discord_ts_full(until)})." if timeout_ok else ".")),
                color=0xFF0000, timestamp=discord.utils.utcnow())
            try:
                await log_ch.send(
                    content="@everyone", embed=e,
                    allowed_mentions=discord.AllowedMentions(everyone=True))
            except Exception:
                log.exception("Moderation operation failed")
        notify_ids = set(C.OWNER_IDS)
        if guild.owner_id:
            notify_ids.add(guild.owner_id)
        for oid in notify_ids:
            owner = guild.get_member(oid) or (guild.owner if oid == guild.owner_id else None)
            if owner:
                try:
                    await owner.send(
                        f"🔴 **تنبيه ANTI-NUKE في {guild.name}**\n"
                        f"{member.mention} نفذ **{max_ops}** عمليات ({kind_label}) خلال **{window_sec}** ثانية.\n"
                        f"{roles_txt} — {timeout_txt}.")
                except Exception:
                    log.exception("Moderation operation failed")


    async def start_lockdown(guild: discord.Guild, kind: str, desc: str):
        lock = runtime_cache.get_or_create_lock(
            runtime._LOCKDOWN_LOCKS, guild.id, max_entries=128)
        async with lock:
            return await runtime._start_lockdown_inner(guild, kind, desc)


    async def _start_lockdown_inner(guild: discord.Guild, kind: str, desc: str):
        cfg = runtime.get_cfg(guild.id)
        if cfg.get("lockdown", {}).get("active"):
            def touch_existing(data):
                if data.get("lockdown", {}).get("active"):
                    data["lockdown"]["last_activity"] = runtime.time.time()
            await asyncio.to_thread(runtime.cfg_update, guild.id, touch_existing)
            return "already"
        # حفظ صلاحيات الرومات الحالية قبل القفل — لـ @everyone ورتبة الموثّق
        # (لأن صلاحيات الرتبة بتغلب @everyone فالقفل على everyone لوحده ما بيرفعش
        #  الكتابة عن الموثّقين — والحفظ pair كامل عشان الاسترجاع مضمون)
        vr = runtime.get_role(guild, C.VERIFIED_ROLE)
        cr = runtime.get_role(guild, C.CLAN_ROLE)
        saved = {}
        # إصلاح M1: كل الـ snapshots بتتجمع وخطة التعديلات بتتجهز قبل أي API call —
        # الحالة بتتكتب في cfg قبل تطبيق أي قفل، فلو العملية اتقطعت في نص اللوب
        # (crash/cancel) السنابشوت محفوظ وفك الطوارئ يقدر يرجّع الرومات المقفولة.
        plan = []
        preparation_failed = False
        # الأقسام العامة اللي بتتقفل — غرفة العمليات ما بتتقفلش في الطوارئ
        public_norms = {C.normalize_discord_name(n) for n in C.MAIN_CATEGORIES if n != C.CAT_OPS}
        if C.GAME_SECTIONS_SEPARATE:
            public_norms |= {C.normalize_discord_name(f"{e} {n}") for e, n in C.GAMES}
        skip_norms = {
            C.normalize_discord_name(C.CH_VERIFY),
            C.normalize_discord_name(C.CH_TRAP),
            C.normalize_discord_name(C.CH_AFK),
            C.normalize_discord_name(C.CH_STATS),
        }
        clan_norm = C.normalize_discord_name(C.CH_CLAN_CHAT)
        stats_cid = cfg.get("stats_channel_id")
        for cat in guild.categories:
            if (C.normalize_discord_name(cat.name) in public_norms
                    or runtime._is_streamer_category_name(cat.name)):
                for ch in cat.channels:
                    try:
                        # إصلاح M4: القفل بيغطي رومات الفورم والستيج كمان مش نصية/صوتية بس
                        if not isinstance(ch, (discord.TextChannel, discord.VoiceChannel,
                                               discord.ForumChannel, discord.StageChannel)):
                            continue
                        ch_norm = C.normalize_discord_name(ch.name)
                        if (ch.id == stats_cid or ch.name.startswith("👥・الأعضاء")
                                or ch_norm in skip_norms):
                            continue  # البوابة لها قفل مخصص، والمصيدة/AFK/الإحصائيات لا تُقفل
                        entry = {}
                        new_ows = dict(ch.overwrites)
                        targets = [guild.default_role] + ([vr] if vr else [])
                        if cr and ch_norm == clan_norm:
                            targets.append(cr)
                        for role in targets:
                            key = ("everyone" if role is guild.default_role
                                   else ("clan" if role is cr else "verified"))
                            ow = ch.overwrites_for(role)
                            allow, deny = ow.pair()
                            entry[key] = {"allow": allow.value, "deny": deny.value}
                            # إصلاح M4: الفورم بيتقفل بحقل send_messages (نشر بوستات)،
                            # والستيج بيتقفل بالدخول + الكلام معًا، والصوتي بالدخول بس.
                            if isinstance(ch, (discord.TextChannel, discord.ForumChannel)):
                                kw = {"send_messages": False}
                            elif isinstance(ch, discord.StageChannel):
                                kw = {"connect": False, "send_messages": False}
                            else:
                                kw = {"connect": False}
                            new_ows[role] = runtime.ov(view_channel=ow.view_channel, **kw)
                        saved[str(ch.id)] = entry
                        plan.append((ch, new_ows, "وضع الطوارئ"))
                    except Exception:
                        preparation_failed = True
                        log.exception("Moderation operation failed")
        # إغلاق بوابة التفعيل مؤقتًا (الزائر + الموثّق)
        verify_ch = runtime.find_text_channel(guild, C.CH_VERIFY)
        if verify_ch:
            try:
                entry = {"gate": True}
                new_ows = dict(verify_ch.overwrites)
                for role in [guild.default_role] + ([vr] if vr else []):
                    key = "everyone" if role is guild.default_role else "verified"
                    ow = verify_ch.overwrites_for(role)
                    allow, deny = ow.pair()
                    entry[key] = {"allow": allow.value, "deny": deny.value}
                    new_ows[role] = runtime.ov(view_channel=False)
                saved[str(verify_ch.id)] = entry
                plan.append((verify_ch, new_ows, "وضع الطوارئ — إغلاق البوابة"))
            except Exception:
                preparation_failed = True
                log.exception("Moderation operation failed")

        now = runtime.time.time()
        # Reserve the snapshot in a write transaction before Discord edits.
        # Never replace an active snapshot reserved by another writer.
        snapshot = {"active": True, "kind": kind, "started": now,
                    "last_activity": now, "saved": saved, "locked": []}
        def reserve(data):
            if data.get("lockdown", {}).get("active"):
                raise _LockdownConflict("another lockdown is active")
            data["lockdown"] = copy.deepcopy(snapshot)
        try:
            await asyncio.to_thread(runtime.cfg_update, guild.id, reserve)
        except _LockdownConflict:
            return "already"
        locked = []
        for ch, new_ows, reason in plan:
            try:
                await ch.edit(overwrites=new_ows, reason=reason)
                locked.append(ch.id)
            except Exception:
                log.exception("Moderation operation failed")
        changed = False
        if locked:
            def save_locked(data):
                current = data.get("lockdown", {})
                if (not current.get("active") or current.get("started") != now
                        or current.get("saved") != saved):
                    raise _LockdownConflict("lockdown snapshot changed")
                current["locked"] = locked
            try:
                await asyncio.to_thread(runtime.cfg_update, guild.id, save_locked)
            except _LockdownConflict:
                changed = True
                log.error("Lockdown snapshot changed during application; manual review required")

        outcome = "partial" if changed or preparation_failed or not plan or len(locked) != len(plan) else "ok"

        # إنذار عاجل للإدارة (منشن لرتبة رئيس الإدارة فقط — بدون @everyone) مع زر إنهاء الطوارئ
        alert_ch = None
        for nm in (C.CH_ADMIN, C.CH_PUNISH_LOG, C.CH_ANNOUNCE):
            alert_ch = runtime.find_text_channel(guild, nm)
            if alert_ch:
                break
        if alert_ch:
            warning = ("⚠️ التطبيق جزئي أو غير مؤكد؛ راجع القنوات. | "
                       "Lockdown is partial or uncertain; review channels.\n" if outcome == "partial" else "")
            full_desc = (f"{desc}\n\n{warning}🕒 بدأ: {C.discord_ts_full(now)}\n"
                         f"🔓 فك تلقائي عند الهدوء: {C.discord_ts(now + C.LOCKDOWN_RELEASE_SECONDS, 'R')}")
            e = C.lockdown_alert("🚨 وضع الطوارئ مفعّل | EMERGENCY LOCKDOWN", full_desc, 0xFF0000)
            ha = runtime._trusted_staff_role(guild, C.HEAD_ADMIN_ROLE)
            try:
                await alert_ch.send(
                    content=ha.mention if ha else None,
                    embed=e, view=runtime.LockdownEndView(),
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False, users=False, roles=[ha] if ha else False))
            except Exception:
                # A failed response may follow a delivered alert; do not resend blindly.
                log.exception("Lockdown alert delivery uncertain")
        return outcome


    async def end_lockdown(guild: discord.Guild, by: str, manual: bool = True):
        lock = runtime_cache.get_or_create_lock(
            runtime._LOCKDOWN_LOCKS, guild.id, max_entries=128)
        async with lock:
            return await runtime._end_lockdown_inner(guild, by, manual)


    async def _end_lockdown_inner(guild: discord.Guild, by: str, manual: bool = True):
        """يرجع 'ok' لو كل الاسترجاعات نجحت، أو 'partial' لو في رومات فشل استرجاعها
        (الحالة تفضل مفعّلة لحد ما الإدارة تعيد المحاولة)، أو 'none' لو مفيش طوارئ."""
        cfg = runtime.get_cfg(guild.id)
        ld = cfg.get("lockdown", {})
        if not ld.get("active"):
            return "none"
        if not manual:
            if ld.get("release_review_required"):
                return "partial"
            # The watchdog may have waited for the process-local lockdown lock
            # after its initial read; an attack can reset the quiet timer meanwhile.
            now = runtime.time.time()
            if now - ld.get("last_activity", now) < C.LOCKDOWN_RELEASE_SECONDS:
                return "partial"
        # استرجاع الصلاحيات المحفوظة بدقة + حراسة القنوات الحساسة (الميديا/الكلان/القراءة فقط)
        vr = runtime.get_role(guild, C.VERIFIED_ROLE)
        cr = runtime.get_role(guild, C.CLAN_ROLE)
        media_norms = {C.normalize_discord_name(n) for n in C.MEDIA_ONLY_CHANNELS}
        custom_media = set(cfg.get("media_channels", []))
        readonly_norms = {C.normalize_discord_name(n) for n in C.READONLY_CHANNELS} | {
            C.normalize_discord_name(C.CH_ROLES),
            C.normalize_discord_name(C.CH_GAME_PLAY),
            C.normalize_discord_name(C.CH_RULES),
            C.normalize_discord_name(C.CH_WELCOME),
        }
        clan_norm = C.normalize_discord_name(C.CH_CLAN_CHAT)

        def _restore(new_ows: dict, target, st: dict):
            """رجّع الحالة الأصلية بالظبط:
            كانت فيها صلاحيات → نستبدلها كما كانت.
            كانت فاضية (الروم كانت بتورث من القسم) → نشيل الـ overwrite
            اللي ضفناه في القفل — عشان القفل ما يفضلش ساري للأبد."""
            if st.get("allow") or st.get("deny"):
                new_ows[target] = discord.PermissionOverwrite.from_pair(
                    discord.Permissions(st["allow"]),
                    discord.Permissions(st["deny"]))
            else:
                new_ows.pop(target, None)

        def _build_new_ows(ch, state: dict) -> dict:
            """يبني الـ overwrites النهائية للفك:
            إصلاح M3: الرجوع من الـ snapshot المحفوظ قبل القفل أولًا (حتى رومات
            الميديا/الكلان — مش من القوالب الافتراضية اللي كانت بتكسر أي تخصيص)،
            وبعدين تحصين الحد الأدنى الأمني فوق المرجوع."""
            ch_norm = C.normalize_discord_name(ch.name)
            if "allow" in state or "everyone" in state or "verified" in state or "clan" in state:
                new_ows = dict(ch.overwrites)
                if "allow" in state:      # الشكل القديم — everyone بس
                    _restore(new_ows, guild.default_role, state)
                else:
                    if "everyone" in state:
                        _restore(new_ows, guild.default_role, state["everyone"])
                    if "verified" in state and vr is not None:
                        _restore(new_ows, vr, state["verified"])
                    if "clan" in state and cr is not None:
                        _restore(new_ows, cr, state["clan"])
            else:
                # مفيش snapshot (حالة قديمة من نسخة سابقة أو قناة اتضافت بعد البدء)
                # → نرجع للقوالب الافتراضية كحل أخير بس.
                if ch_norm == clan_norm:
                    return runtime.clan_chat_ows(guild)
                if (ch_norm in media_norms or ch.id in custom_media) and isinstance(ch, discord.TextChannel):
                    return runtime.media_ows(guild)
                new_ows = dict(ch.overwrites)
            # حراسة إضافية: قنوات القراءة فقط تبقى send_messages=False للأعضاء أبدًا
            if ch_norm in readonly_norms and isinstance(ch, discord.TextChannel) and vr is not None:
                cur = new_ows.get(vr) or runtime.ov(view_channel=True, read_message_history=True)
                cur.send_messages = False
                cur.mention_everyone = False
                new_ows[vr] = cur
            return new_ows

        # Mark before network I/O: interruption leaves a durable review flag so
        # the watchdog cannot blindly repeat a potentially successful edit.
        expected = copy.deepcopy(ld)
        def mark_review(data):
            current = data.get("lockdown", {})
            if current != expected:
                raise _LockdownConflict("lockdown changed before release")
            current["release_review_required"] = True
        try:
            await asyncio.to_thread(runtime.cfg_update, guild.id, mark_review)
        except _LockdownConflict:
            return "partial"
        expected["release_review_required"] = True

        # إصلاح M1: الاسترجاع بيغطي كل قنوات الـ snapshot حتى لو locked ناقصة
        # (بداية طوارئ اتقطعت في نص التعديلات). لا نكرر الطلب الفاشل آليًا؛
        # قد يكون نجح وضاعت الاستجابة، فتبقى الحالة محفوظة للمراجعة.
        restore_ids = list(dict.fromkeys(
            list(ld.get("locked", []))
            + ([] if ld.get("release_failed_only") else
               [int(cid) for cid in ld.get("saved", {}) if str(cid).isdigit()])))
        failed = []
        for ch_id in restore_ids:
            ch = guild.get_channel(ch_id)
            state = ld.get("saved", {}).get(str(ch_id), {})
            if ch is None:
                # Cache absence is not proof of deletion. Preserve the snapshot
                # for an administrator to reconcile rather than reporting success.
                failed.append(ch_id)
                continue
            try:
                await ch.edit(overwrites=_build_new_ows(ch, state),
                              reason=f"فك الطوارئ بواسطة {by}")
            except Exception:
                log.exception("Moderation operation failed")
                failed.append(ch_id)
        # A lost Discord response can mean the edit succeeded. A second edit can
        # overwrite subsequent administrator changes; preserve the snapshot for review.
        if failed:
            def record_failure(data):
                current = data.get("lockdown", {})
                if current != expected:
                    raise _LockdownConflict("lockdown changed during release")
                current["locked"] = failed
                current["release_failed_only"] = True
                current["last_activity"] = runtime.time.time()
            try:
                await asyncio.to_thread(runtime.cfg_update, guild.id, record_failure)
            except _LockdownConflict:
                log.error("Lockdown snapshot changed during failed release")
            names = " ".join(f"<#{cid}>" for cid in failed[:20])
            await runtime.log_action(guild, "⚠️ فك الطوارئ — استرجاع ناقص",
                             f"فشل استرجاع صلاحيات {len(failed)} روم: {names}\n"
                             "الوضع لسه مفعّل — راجع القنوات وحالة الصلاحيات قبل إعادة المحاولة.",
                             0xE67E22, C.CH_SERVER_LOG)
            return "partial"
        def finish_release(data):
            if data.get("lockdown", {}) != expected:
                raise _LockdownConflict("lockdown changed during release")
            data["lockdown"] = {"active": False, "kind": "", "saved": {}, "locked": [],
                                "released": runtime.time.time()}
        try:
            await asyncio.to_thread(runtime.cfg_update, guild.id, finish_release)
        except _LockdownConflict:
            log.error("Lockdown snapshot changed during release; manual review required")
            return "partial"
        await runtime.log_action(guild, "🔓 فك الطوارئ",
                         f"اتفك وضع الطوارئ {'يدويًا' if manual else 'تلقائيًا (هدوء 15 دقيقة)'} "
                         f"— بواسطة {by}", 0x2ECC71, C.CH_SERVER_LOG)
        return "ok"


    class LockdownEndView(_SafeView):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="🔓 إنهاء وضع الطوارئ | End lockdown",
                           style=discord.ButtonStyle.success, custom_id="lockdown_end")
        async def end(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للمشرف فما فوق.",
                                                               ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            # إصلاح M1: النتيجة ممكن تكون 'partial' — استرجاعات فاشلة والحالة لسا مفعّلة
            status = await runtime.end_lockdown(interaction.guild, str(interaction.user.mention))
            if status == "ok":
                text = "🔓 انتهى وضع الطوارئ."
            elif status == "partial":
                text = ("⚠️ في رومات فشل استرجاع صلاحياتها — الطوارئ لسه مفعّلة؛ "
                        "راجع القنوات والسجل قبل إعادة المحاولة. | Review channels before retrying.")
            else:
                text = "مفيش طوارئ شغّال دلوقتي."
            await interaction.followup.send(text, ephemeral=True)


    @tasks.loop(seconds=60)
    async def lockdown_watchdog():
        """يفك الطوارئ أوتوماتيك بعد 15 دقيقة هدوء تام."""
        try:
            now = runtime.time.time()
            for guild in list(runtime.bot.guilds):
                try:
                    cfg = runtime.get_cfg(guild.id)
                    ld = cfg.get("lockdown", {})
                    if (ld.get("active") and not ld.get("release_review_required")
                            and now - ld.get("last_activity", now) >= C.LOCKDOWN_RELEASE_SECONDS):
                        await runtime.end_lockdown(guild, "المراقب الزمني", manual=False)
                except Exception as ex:  # noqa: BLE001 - preserve existing behavior
                    print(f"[lockdown-watchdog] {guild.id}: {ex}")
        except Exception as ex:  # noqa: BLE001 - preserve existing behavior
            print(f"[lockdown-watchdog] {ex}")


    @lockdown_watchdog.before_loop
    async def _before_watchdog():
        await runtime.bot.wait_until_ready()


    async def run_fixperms(guild: discord.Guild):
        errors = []
        sows = runtime.staff_ows(guild)
        psows = runtime.panel_staff_ows(guild)
        ops_all_ows = {guild.default_role: runtime.ov(view_channel=False), **sows}
        ops_mod_ows = {guild.default_role: runtime.ov(view_channel=False), **runtime.staff_ows(guild, min_level=3)}
        cat_defs = runtime._setup_category_overwrites(guild)
        # [إصلاح البند 2] إعادة التسمية أُزيلت تمامًا من /fixperms — الأمر لا يغيّر
        # أسماء أي قسم/قناة/رتبة إطلاقًا (قرار المالك: لا تعديل على الأسماء القديمة).
        # ترقية الأسماء مسارها الوحيد المعتمد: /wipe ثم /setup (بناء نظيف من الصفر).
        # خريطة التطبيع تُستخدم فقط لاختيار قالب الصلاحيات الصحيح لقناة ذات اسم قديم.
        canonical_by_norm = {C.normalize_discord_name(k): k for k in C.CHANNEL_SPECS}
        canonical_by_norm[C.normalize_discord_name(C.CH_STATS)] = C.CH_STATS
        for old_nm, new_nm in C.LEGACY_CHANNEL_RENAMES.items():
            # قالب صلاحيات الاسم القديم يطابق الهدف الموحّد، دون إعادة تسمية.
            canonical_by_norm[C.normalize_discord_name(old_nm)] = new_nm
        fixed = 0
        for name, ows in cat_defs.items():
            cat = runtime.find_category(guild, name)
            if cat is None:
                errors.append(f"تصنيف ناقص: {name} — شغّل /setup")
                continue
            try:
                # الصلاحيات فقط — الاسم لا يُمس (إصلاح البند 2).
                await cat.edit(overwrites=ows, reason="/fixperms")
                fixed += 1
            except Exception as e:  # noqa: BLE001 - preserve existing behavior
                errors.append(f"{name}: {e}")
            # الرومات المتخصصة جوّه (نصية + صوتية)
            for ch in cat.channels:
                try:
                    norm = C.normalize_discord_name(ch.name)
                    spec_name = canonical_by_norm.get(norm, ch.name)
                    # [إصلاح البند 2] لا إعادة تسمية — القناة تحصل على صلاحيات قالبها
                    # المقصود فقط، واسمها يبقى كما هو تمامًا.
                    if spec_name == C.CH_TRAP:
                        await ch.edit(
                            overwrites=runtime.trap_ows(guild),
                            reason="/fixperms trap (verified-only honeypot)")
                        fixed += 1
                    elif spec_name == C.CH_RULES and isinstance(ch, discord.TextChannel):
                        await ch.edit(overwrites=runtime.gateway_unverified_ows(guild, hide_for_verified=False),
                                      reason="/fixperms rules (unverified+verified readonly)")
                        fixed += 1
                    elif spec_name == C.CH_WELCOME and isinstance(ch, discord.TextChannel):
                        await ch.edit(overwrites={**runtime.verified_ows(guild, send=False), **psows},
                                      reason="/fixperms welcome (verified-only readonly)")
                        fixed += 1
                    elif spec_name == C.CH_ADMIN:
                        await ch.edit(overwrites=ops_all_ows,
                                      reason="/fixperms ops chat")
                        fixed += 1
                    elif spec_name == C.CH_ADMIN_ROOMS:
                        await ch.edit(overwrites=ops_mod_ows,
                                      reason="/fixperms ops rooms (mod+)")
                        fixed += 1
                    elif spec_name == C.CH_ADMIN_VOICE and isinstance(ch, discord.VoiceChannel):
                        await ch.edit(overwrites=ops_all_ows,
                                      reason="/fixperms ops voice")
                        fixed += 1
                    elif spec_name in (C.CH_PUNISH_LOG, C.CH_SERVER_LOG):
                        await ch.edit(overwrites=runtime.audit_log_ows(guild),
                                      reason="/fixperms readonly audit log")
                        fixed += 1
                    elif spec_name == C.CH_CLAN_CHAT:
                        await ch.edit(overwrites=runtime.clan_chat_ows(guild),
                                      reason="/fixperms secret clan chat")
                        fixed += 1
                    elif spec_name == C.CH_INVITES and isinstance(ch, discord.TextChannel):
                        topic, slow = C.CHANNEL_SPECS.get(spec_name, (None, None))
                        edits = {"overwrites": {**runtime.verified_ows(guild, send=False), **psows}}
                        if topic and ch.topic != topic:
                            edits["topic"] = topic
                        if slow is not None and ch.slowmode_delay != slow:
                            edits["slowmode_delay"] = slow
                        await ch.edit(**edits, reason="/fixperms invites readonly hub")
                        fixed += 1
                    elif spec_name in C.MEDIA_ONLY_CHANNELS and isinstance(ch, discord.TextChannel):
                        topic, slow = C.CHANNEL_SPECS.get(spec_name, (None, None))
                        edits = {"overwrites": runtime.media_ows(guild)}
                        if topic and ch.topic != topic:
                            edits["topic"] = topic
                        if slow is not None and ch.slowmode_delay != slow:
                            edits["slowmode_delay"] = slow
                        await ch.edit(**edits, reason="/fixperms media attach_files")
                        fixed += 1
                    elif spec_name in C.STREAM_PLATFORM_CHANNELS and isinstance(ch, discord.TextChannel):
                        topic, slow = C.CHANNEL_SPECS.get(spec_name, (None, None))
                        edits = {"overwrites": runtime.stream_channel_ows(guild)}
                        if topic and ch.topic != topic:
                            edits["topic"] = topic
                        if slow is not None and ch.slowmode_delay != slow:
                            edits["slowmode_delay"] = slow
                        await ch.edit(**edits, reason="/fixperms stream readonly (bot+streamers+staff)")
                        fixed += 1
                    elif spec_name in C.READONLY_CHANNELS and isinstance(ch, discord.TextChannel):
                        await ch.edit(
                            overwrites={**runtime.verified_ows(guild, send=False), **psows},
                                      reason="/fixperms readonly")
                        fixed += 1
                    elif spec_name == C.CH_VERIFY and isinstance(ch, discord.TextChannel):
                        await ch.edit(
                            overwrites=runtime.gateway_unverified_ows(guild, hide_for_verified=True),
                                      reason="/fixperms verify gate (unverified-only)")
                        fixed += 1
                    elif spec_name == C.CH_ROLES and isinstance(ch, discord.TextChannel):
                        await ch.edit(
                            overwrites={**runtime.verified_ows(guild, send=False), **psows},
                                      reason="/fixperms roles panel")
                        fixed += 1
                    elif spec_name == C.CH_GAME_PLAY and isinstance(ch, discord.TextChannel):
                        await ch.edit(
                            overwrites={**runtime.verified_ows(guild, send=False), **psows},
                                      reason="/fixperms game hub panel")
                        fixed += 1
                    elif spec_name == C.CH_AFK and isinstance(ch, discord.VoiceChannel):
                        await ch.edit(overwrites=runtime.afk_voice_ows(guild),
                                      reason="/fixperms afk silent")
                        fixed += 1
                    elif isinstance(ch, discord.VoiceChannel) and (
                            ch.name.startswith("👥・الأعضاء") or spec_name == C.CH_STATS):
                        await ch.edit(
                            overwrites={**runtime.verified_ows(guild, send=False, connect=False), **psows},
                            reason="/fixperms stats (verified-only)")
                        fixed += 1
                    elif spec_name in (C.CH_VOICE_MAIN, C.CH_TEMP_VOICE, C.CH_GAME_JOIN) and isinstance(ch, discord.VoiceChannel):
                        await ch.edit(
                            overwrites={**runtime.verified_ows(guild, send=False), **sows},
                                      reason="/fixperms voice")
                        fixed += 1
                    elif spec_name in C.CHANNEL_SPECS and isinstance(ch, discord.TextChannel):
                        topic, slow = C.CHANNEL_SPECS[spec_name]
                        # [إصلاح البند 2] لا إعادة تسمية هنا أيضًا — المواصفات فقط.
                        edits = {}
                        if topic and ch.topic != topic:
                            edits["topic"] = topic
                        if slow is not None and ch.slowmode_delay != slow:
                            edits["slowmode_delay"] = slow
                        # الرومات العامة: صلاحياتها لازم تجي من القسم مباشرة —
                        # نشيل أي قفل غربي (بقايا طوارئ قديمة أو لعب يدوي)
                        if spec_name in C.INHERIT_CHANNELS:
                            vr = runtime.get_role(guild, C.VERIFIED_ROLE)
                            stray = [k for k in ch.overwrites
                                     if k in (guild.default_role, vr)]
                            if stray:
                                new_ows = dict(ch.overwrites)
                                for k in stray:
                                    new_ows.pop(k, None)
                                edits["overwrites"] = new_ows
                        if edits:
                            await ch.edit(**edits, reason="/fixperms specs")
                            fixed += 1
                except Exception as e:  # noqa: BLE001 - preserve existing behavior
                    errors.append(f"{ch.name}: {e}")
        def _db_read_streamer_rows_1566(db):
            return db.execute(
                "SELECT user_id,category_id FROM streamers WHERE guild_id=?",
                (guild.id,),
            ).fetchall()
        for user_id, category_id in await runtime.connection.run_serialized_async(runtime._db, _db_read_streamer_rows_1566):
            category = guild.get_channel(category_id) if category_id else None
            if not isinstance(category, discord.CategoryChannel):
                errors.append(f"قسم الصانع {user_id} غير موجود؛ شغّل /update لإعادة إنشائه")
                continue
            wanted_overwrites = runtime.stream_channel_ows(guild)
            # [إصلاح البند 2] صلاحيات قسم الصانع فقط — الاسم لا يُعدّل إطلاقًا.
            edits = {}
            if dict(getattr(category, "overwrites", {}) or {}) != wanted_overwrites:
                edits["overwrites"] = wanted_overwrites
            if edits:
                try:
                    await category.edit(**edits, reason="/fixperms — مزامنة قسم صانع المحتوى")
                    fixed += 1
                except Exception as ex:  # noqa: BLE001 - preserve existing behavior
                    errors.append(f"{category.name}: {ex}")
        # التقوية الأمنية نفسها بتاعة /setup (رتب + @everyone + إعدادات السيرفر)
        await runtime.harden_guild(guild, errors)
        return fixed, errors


    @app_commands.command(
        name="fixperms",
        # [إصلاح البند 2 + البند 22] الوصف الصادق: صلاحيات ومواصفات فقط، بدون أي إعادة تسمية.
        description="إصلاح صلاحيات ومواصفات الرومات (بدون إعادة تسمية أي شيء) | Fix channel permissions/topics only")
    @app_commands.default_permissions(ban_members=True)
    # إصلاح C7: الأمر ينفّذ run_fixperms + harden_guild (تصفير كل الرتب غير المعروفة) —
    # عملية مدمّرة مكافئة لـ/update الكامل، فبقت للمؤسس فقط بدل مستوى 4 بلا تأكيد.
    # [إصلاح البند 2] الأمر لم يعد يعيد تسمية أقسام/قنوات/رتب — صلاحيات ومواصفات فقط.
    @runtime.need_level(5)
    async def fixperms_cmd(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        fixed, errors = await runtime.run_fixperms(interaction.guild)
        msg = (f"🔧 اتصلّحت **{fixed}** صلاحية/مواصفة — بدون أي إعادة تسمية.\n"
               "Fixes applied to permissions/topics only — no renames.")
        if errors:
            msg += "\n⚠️: " + " | ".join(errors[:5])
        await interaction.followup.send(msg, ephemeral=True)


    @app_commands.command(name="raidmode", description="تفعيل أو إنهاء الطوارئ | Start or release lockdown")
    @app_commands.describe(mode="اختار الحالة")
    @app_commands.choices(mode=[
        app_commands.Choice(name="🚨 تفعيل الطوارئ | Lockdown", value="on"),
        app_commands.Choice(name="🔓 إنهاء الطوارئ | Release", value="off"),
    ])
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def raidmode_cmd(interaction: discord.Interaction,
                           mode: app_commands.Choice[str]):
        await interaction.response.defer(ephemeral=True)
        if mode.value == "on":
            status = await runtime.start_lockdown(interaction.guild, "manual",
                                 f"🚨 **طوارئ يدوي** | Manual lockdown بواسطة "
                                 f"{interaction.user.mention}")
            if status == "ok":
                text = "🚨 تم تطبيق وضع الطوارئ على القنوات المحددة. | Lockdown applied."
            elif status == "already":
                text = "ℹ️ وضع الطوارئ مسجل بالفعل؛ راجع حالة القنوات. | Lockdown already active; review channels."
            else:
                text = ("⚠️ تطبيق الطوارئ جزئي أو غير مؤكد؛ راجع القنوات والسجل. "
                        "| Lockdown partial or uncertain; review channels.")
            await interaction.followup.send(text, ephemeral=True)
        else:
            # إصلاح M1: 'partial' يعني استرجاعات فشلت والحالة لسا شغّالة — مش "اتفتح"
            status = await runtime.end_lockdown(interaction.guild, str(interaction.user.mention))
            if status == "ok":
                text = "🔓 تم فك الطوارئ."
            elif status == "partial":
                text = ("⚠️ في رومات فشل استرجاع صلاحياتها — الطوارئ لسه مفعّلة؛ "
                        "راجع القنوات والسجل قبل إعادة المحاولة. | Review channels before retrying.")
            else:
                text = "مفيش طوارئ شغّال."
            await interaction.followup.send(text, ephemeral=True)


    @app_commands.command(name="warn", description="إنذار لعضو | Warn a member")
    @app_commands.describe(member="العضو", reason="السبب")
    @app_commands.default_permissions(moderate_members=True)
    @runtime.need_level(2)
    async def warn_cmd(interaction: discord.Interaction, member: discord.Member,
                       reason: str = "بدون سبب"):
        if member.bot or runtime.staff_level(member) >= runtime.staff_level(interaction.user):
            return await interaction.response.send_message(
                "❌ مقدرش تعاقب عضو بنفس مستواك أو أعلى.", ephemeral=True)
        # Discord interactions must be acknowledged before any DM network wait.
        await interaction.response.defer(ephemeral=True, thinking=True)
        reason = str(reason or "بدون سبب").strip() or "بدون سبب"

        def _record_warning(db):
            cursor = db.execute("INSERT INTO warnings (guild_id, user_id, reason, by_id, created_at) "
                                "VALUES (?,?,?,?,?)",
                                (interaction.guild_id, member.id, reason,
                                 interaction.user.id, runtime.time.time()))
            db.commit()
            total = db.execute("SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
                               (interaction.guild_id, member.id)).fetchone()[0]
            return cursor.lastrowid, total

        # التسجيل والعدّ في تشغيل واحد خارج حلقة الأحداث
        warning_id, n = await runtime.connection.run_serialized_async(runtime._db, _record_warning)
        dm_header = (f"⚠️ إنذار في **{interaction.guild.name}**\n"
                     f"Warning in **{interaction.guild.name}**\nالسبب / Reason: ")
        reason_limit = max(0, 2000 - len(dm_header))
        dm_reason = reason if len(reason) <= reason_limit else reason[:max(0, reason_limit - 1)] + "…"
        try:
            await member.send(runtime._format_outgoing_text(dm_header + dm_reason),
                              allowed_mentions=discord.AllowedMentions.none(),
                              delete_after=300)  # [إصلاح F-18] إشعار الإنذار مؤقت
            delivery = "✅ أرسلنا إشعار الخاص | DM sent."
        except discord.Forbidden:
            log.info("Warning recorded but DM was forbidden for member %s", member.id)
            delivery = "⚠️ تعذّر إرسال الخاص؛ تحقق من إعدادات الرسائل | DM forbidden."
        except Exception:
            # A lost response does not prove the message was not delivered.
            log.exception("Warning recorded but DM outcome uncertain for member %s", member.id)
            delivery = "⚠️ لم نتأكد من إرسال الخاص | DM delivery uncertain."
        await interaction.followup.send(
            f"✅ تم تسجيل الإنذار **#{warning_id}**. إجمالي إنذارات العضو: **{n}**. "
            f"| Warning ID **#{warning_id}**; total: **{n}**. {delivery}",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await runtime.log_action(interaction.guild, "⚠️ إنذار",
                         f"{member.mention} من {interaction.user.mention} — "
                         f"{reason[:3299] + '…' if len(reason) > 3300 else reason}",
                         0xE67E22)


    @app_commands.command(name="warnings", description="عرض إنذارات عضو | View member warnings")
    @app_commands.describe(member="العضو")
    @app_commands.default_permissions(moderate_members=True)
    @runtime.need_level(2)
    async def warnings_cmd(interaction: discord.Interaction, member: discord.Member):
        def _db_read_rows_1703(db):
            return db.execute("SELECT id, reason, by_id FROM warnings WHERE guild_id=? "
                               "AND user_id=? ORDER BY id DESC LIMIT 15",
                               (interaction.guild_id, member.id)).fetchall()
        rows = await runtime.connection.run_serialized_async(runtime._db, _db_read_rows_1703)
        if not rows:
            return await interaction.response.send_message(
                "🕊️ لا توجد إنذارات مسجّلة لهذا العضو. | No warnings recorded for this member.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        lines = []
        shortened = 0
        for i, reason, by_id in rows:
            reason = " ".join(str(reason or "بدون سبب").split())
            if len(reason) > 180:
                reason = reason[:179] + "…"
                shortened += 1
            lines.append(f"`#{i}` {reason} — بواسطة <@{by_id}>")
        if shortened:
            lines.append(f"… تم اختصار أسباب {shortened} إنذارًا لتناسب عرض Discord.")
        e = discord.Embed(title=f"⚠️ آخر إنذارات {member.display_name} ({len(rows)} معروضة)",
                          description="\n".join(lines), color=0xE67E22)
        await interaction.response.send_message(
            embed=e, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="clearwarn", description="حذف إنذار أو الكل | Clear one or all warnings")
    @app_commands.describe(member="العضو | Member", warn_id="رقم الإنذار؛ 0 يحذف الكل ويصفر مخالفات الألفاظ | ID; 0 clears all and profanity strikes")
    @app_commands.default_permissions(kick_members=True)
    @runtime.need_level(3)
    async def clearwarn_cmd(interaction: discord.Interaction, member: discord.Member,
                            warn_id: app_commands.Range[int, 0] = 0):
        if member.bot or runtime.staff_level(member) >= runtime.staff_level(interaction.user):
            return await interaction.response.send_message(
                "❌ لا يمكنك تعديل سجل عضو بنفس رتبتك أو أعلى. | Cannot modify a peer or higher-ranked member.",
                ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        # [إصلاح البند 15] معاملة الحذف كاملة في thread منفصل — انتظار قفل
        # SQLite ما يوقفش حلقة الأحداث، والحذفان يبقيان معًا في نفس المعاملة.
        db = runtime._db

        def _delete_warnings():
            db.execute("BEGIN IMMEDIATE")
            try:
                if warn_id:
                    cur = db.execute("DELETE FROM warnings WHERE guild_id=? AND user_id=? AND id=?",
                                     (interaction.guild_id, member.id, warn_id))
                    strikes_cleared = False
                else:
                    cur = db.execute("DELETE FROM warnings WHERE guild_id=? AND user_id=?",
                                     (interaction.guild_id, member.id))
                    strikes_cleared = bool(db.execute(
                        "DELETE FROM profanity_strikes WHERE guild_id=? AND user_id=?",
                        (interaction.guild_id, member.id)).rowcount)
                count = cur.rowcount
                db.commit()
                return count, strikes_cleared
            except BaseException:
                try:
                    db.rollback()
                except Exception:
                    log.exception("Warning deletion rollback failed")
                raise

        try:
            count, strikes_cleared = await asyncio.to_thread(_delete_warnings)
        except Exception:
            log.exception("Warning deletion failed or commit outcome uncertain")
            return await interaction.followup.send(
                "⚠️ تعذّر تأكيد نتيجة الحذف؛ راجع السجل قبل إعادة المحاولة. "
                "| Deletion outcome uncertain; check records before retrying.", ephemeral=True)
        extra = (" تم أيضًا تصفير سجل مخالفات الألفاظ." if strikes_cleared else
                 " لم يكن هناك سجل مخالفات ألفاظ لتصفيره.") if not warn_id else ""
        english = (" Profanity strike record cleared." if strikes_cleared else
                   " No profanity strike record to clear.") if not warn_id else ""
        await interaction.followup.send(
            f"🧹 تم حذف {count} إنذار/إنذارات.{extra} | Deleted {count} warning(s).{english}",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await runtime.log_action(interaction.guild, "🧹 مسح إنذارات | Warnings cleared",
                         f"{member.mention} من {interaction.user.mention} — {count} • "
                         f"all={not bool(warn_id)} • profanity_record_cleared={strikes_cleared}",
                         0x2ECC71)


    @app_commands.command(name="mute", description="كتم عضو مؤقت | Timeout a member")
    @app_commands.describe(member="العضو", minutes="بالدقايق (1-40320)", reason="السبب")
    @app_commands.default_permissions(moderate_members=True)
    @runtime.need_level(2)
    async def mute_cmd(interaction: discord.Interaction, member: discord.Member,
                       minutes: app_commands.Range[int, 1, 40320] = 10,
                       reason: str = "بدون سبب"):
        if member.bot or runtime.staff_level(member) >= runtime.staff_level(interaction.user):
            return await interaction.response.send_message("❌ ممنوع. | Not permitted.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        until = discord.utils.utcnow() + runtime.timedelta(minutes=minutes)
        try:
            await member.edit(timed_out_until=until,
                              reason=f"كتم من {interaction.user}: {reason}"[:512])
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ لا يملك البوت صلاحية كتم العضو. | Missing permission to timeout.", ephemeral=True)
        except Exception:
            log.exception("Timeout outcome uncertain for member %s", member.id)
            return await interaction.followup.send(
                "⚠️ تعذّر تأكيد الكتم؛ راجع حالة العضو وسجل التدقيق قبل إعادة المحاولة. "
                "| Timeout outcome uncertain; check the member and audit log before retrying.", ephemeral=True)
        notice = (f"🔇 تم كتمك مؤقتًا في **{interaction.guild.name}** لمدة {minutes} دقيقة. "
                  f"| You were timed out for {minutes} minutes.\nالسبب / Reason: {reason}")
        try:
            await asyncio.wait_for(member.send(notice[:2000],
                                   allowed_mentions=discord.AllowedMentions.none(),
                                   delete_after=300), timeout=3)
        except Exception:
            # Timeout was confirmed, but a lost DM response is not retried.
            log.warning("Timeout notice unavailable or uncertain for member %s", member.id)
        await interaction.followup.send(
            f"🔇 تم كتم العضو لمدة {minutes} دقيقة (ينتهي {C.discord_ts_full(until)}). "
            "| Timeout applied; notice was attempted.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await runtime.log_action(interaction.guild, "🔇 كتم",
                         f"{member.mention} {minutes}د من {interaction.user.mention} — {reason[:1000]}\n"
                         f"⏳ ينتهي: {C.discord_ts_full(until)}",
                         0xE67E22)


    @app_commands.command(name="unmute", description="فك الكتم | Remove timeout")
    @app_commands.describe(member="العضو")
    @app_commands.default_permissions(moderate_members=True)
    @runtime.need_level(2)
    async def unmute_cmd(interaction: discord.Interaction, member: discord.Member):
        if member.bot or runtime.staff_level(member) >= runtime.staff_level(interaction.user):
            return await interaction.response.send_message(
                "❌ لا يمكنك فك كتم عضو بنفس رتبتك أو أعلى. | Not permitted.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await member.edit(timed_out_until=None, reason=f"فك من {interaction.user}"[:512])
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ لا يملك البوت صلاحية فك الكتم. | Missing permission to remove timeout.", ephemeral=True)
        except Exception:
            log.exception("Remove-timeout outcome uncertain for member %s", member.id)
            return await interaction.followup.send(
                "⚠️ تعذّر تأكيد فك الكتم؛ راجع حالة العضو وسجل التدقيق قبل إعادة المحاولة. "
                "| Remove-timeout outcome uncertain; check the member and audit log before retrying.",
                ephemeral=True)
        await interaction.followup.send(
            "🔊 تم فك الكتم عن العضو المحدد. | Timeout removed.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await runtime.log_action(interaction.guild, "🔊 فك كتم",
                         f"{member.mention} من {interaction.user.mention}", 0x2ECC71)


    @app_commands.command(name="kick", description="طرد عضو | Kick a member")
    @app_commands.describe(member="العضو", reason="السبب")
    @app_commands.default_permissions(kick_members=True)
    @runtime.need_level(3)
    async def kick_cmd(interaction: discord.Interaction, member: discord.Member,
                       reason: str = "بدون سبب"):
        if member.bot or runtime.staff_level(member) >= runtime.staff_level(interaction.user):
            return await interaction.response.send_message("❌ ممنوع.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        notice = (f"👢 قد تُطرد من **{interaction.guild.name}** بعد مراجعة الإدارة. "
                  f"| A moderator is considering a kick.\nالسبب / Reason: {reason}")
        try:
            await asyncio.wait_for(member.send(notice[:2000],
                                   allowed_mentions=discord.AllowedMentions.none(),
                                   delete_after=300), timeout=3)
        except Exception:
            # Notice delivery may be uncertain; it must not block moderation.
            log.warning("Kick notice unavailable or uncertain for member %s", member.id)
        try:
            await member.kick(reason=f"{interaction.user}: {reason}"[:512])
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ لا يملك البوت صلاحية طرد العضو. | Missing permission to kick.", ephemeral=True)
        except Exception:
            log.exception("Kick outcome uncertain for member %s", member.id)
            return await interaction.followup.send(
                "⚠️ تعذّر تأكيد الطرد؛ راجع حالة العضو وسجل التدقيق قبل إعادة المحاولة. "
                "| Kick outcome uncertain; check audit logs before retrying.", ephemeral=True)
        await interaction.followup.send(
            "👢 تم تنفيذ الطرد؛ حاولنا إرسال إشعار مسبق. | Kick completed; notice was attempted.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await runtime.log_action(interaction.guild, "👢 طرد",
                         f"{member.mention} من {interaction.user.mention} — {reason[:1000]}",
                         0xE74C3C)


    @app_commands.command(name="ban", description="حظر عضو | Ban a member")
    @app_commands.describe(member="العضو", reason="السبب")
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def ban_cmd(interaction: discord.Interaction, member: discord.Member,
                      reason: str = "بدون سبب"):
        if member.bot or runtime.staff_level(member) >= runtime.staff_level(interaction.user):
            return await interaction.response.send_message("❌ ممنوع.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        notice = (f"🔨 قد تُحظر من **{interaction.guild.name}** بعد مراجعة الإدارة. "
                  f"| A moderator is considering a ban.\nالسبب / Reason: {reason}")
        try:
            await asyncio.wait_for(member.send(notice[:2000],
                                   allowed_mentions=discord.AllowedMentions.none(),
                                   delete_after=300), timeout=3)
        except Exception:
            # Notice delivery may be uncertain; it must not block moderation.
            log.warning("Ban notice unavailable or uncertain for member %s", member.id)
        try:
            await member.ban(reason=f"{interaction.user}: {reason}"[:512])
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ لا يملك البوت صلاحية حظر العضو. | Missing permission to ban.", ephemeral=True)
        except Exception:
            log.exception("Ban outcome uncertain for member %s", member.id)
            return await interaction.followup.send(
                "⚠️ تعذّر تأكيد الحظر؛ راجع حالة العضو وسجل التدقيق قبل إعادة المحاولة. "
                "| Ban outcome uncertain; check audit logs before retrying.", ephemeral=True)
        await interaction.followup.send(
            "🔨 تم تنفيذ الحظر؛ حاولنا إرسال إشعار مسبق. | Ban completed; notice was attempted.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await runtime.log_action(interaction.guild, "🔨 حظر",
                         f"{member.mention} من {interaction.user.mention} — {reason[:1000]}",
                         0xE74C3C)


    @app_commands.command(name="clear", description="حذف رسائل | Delete messages")
    @app_commands.describe(count="العدد (1-100) | Number of messages")
    @app_commands.default_permissions(manage_messages=True)
    @runtime.need_level(3)
    async def clear_cmd(interaction: discord.Interaction,
                        count: app_commands.Range[int, 1, 100] = 10):
        await interaction.response.defer(ephemeral=True)
        if not isinstance(interaction.channel, discord.TextChannel):
            return await interaction.followup.send(
                "❌ هذا الأمر للقنوات النصية فقط. | Text channels only.", ephemeral=True)
        try:
            deleted = await interaction.channel.purge(
                limit=count, reason=f"/clear by user {interaction.user.id}")
        except Exception:
            # purge may perform multiple Discord requests: even Forbidden can
            # occur after some messages were deleted. Never retry blindly.
            log.exception("Message purge outcome uncertain")
            return await interaction.followup.send(
                "⚠️ تعذّر تأكيد نتيجة الحذف؛ ربما حُذفت بعض الرسائل. "
                "راجع القناة وسجل التدقيق قبل إعادة المحاولة. "
                "| Deletion may be partial; check the channel and audit log before retrying.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.followup.send(
            f"🧹 تم حذف **{len(deleted)}** رسالة. | Deleted **{len(deleted)}** messages.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await runtime.log_action(interaction.guild, "🧹 حذف رسائل | Messages deleted",
                                 f"{interaction.channel.mention} • {interaction.user.mention} • {len(deleted)}",
                                 0xE67E22)


    # إصلاح M8: حدود ثابتة للقفل اليدوي — everyone + أعلى 25 رتبة بالمنصب كفاية
    # لسدّ أي رتبة علوية بتتكتب، والسجل محدود بعدد قنوات (أقدم قفل يِتطرد).
    _LOCK_MAX_ROLES = 25
    _CHANNEL_LOCKS_MAX = 64
    # [إصلاح البند 10] عملية قفل/فتح عالقة أطول من كده تعتبر انقطعت (crash)
    # وتتسترجع آليًا من /unlock بدل ما تفضل مسدودة للأبد.
    _LOCK_STALE_SECONDS = 600.0

    @app_commands.command(name="lock", description="قفل الروم الحالي")
    @app_commands.guild_only()
    @app_commands.default_permissions(moderate_members=True)
    @runtime.need_level(2)
    async def lock_cmd(interaction: discord.Interaction):
        ch = interaction.channel
        if not isinstance(ch, discord.TextChannel) or interaction.guild is None:
            return await interaction.response.send_message("❌ روم نصي فقط.", ephemeral=True)
        await interaction.response.defer()
        guild = interaction.guild
        try:
            # إصلاح M8 (1): قفل everyone و Verified بس ما بيمنعش رتبة علوية معاها
            # allow للكتابة (صلاحية الرتبة بتغلب everyone) — فبنقفل everyone +
            # أعلى 25 رتبة، مع حفظ الـ overwrites الأصلية قبل أي تعديل عشان
            # فك القفل يرجّعها بالظبط ومسّاريهاش (زي سنابشوت الطوارئ).
            roles = [r for r in sorted(guild.roles, key=lambda r: r.position, reverse=True)
                     if not r.is_default()][:_LOCK_MAX_ROLES]
            targets = [guild.default_role] + roles
            saved_ows = {}
            touched_ids = []
            new_ows = dict(ch.overwrites)
            for role in targets:
                touched_ids.append(role.id)
                if role in ch.overwrites:
                    ow = ch.overwrites_for(role)
                    allow, deny = ow.pair()
                    saved_ows[str(role.id)] = {"allow": allow.value, "deny": deny.value}
                locked_ow = ch.overwrites_for(role)
                locked_ow.send_messages = False
                new_ows[role] = locked_ow

            def _save_lock(d):
                locks = d.setdefault("channel_locks", {})
                if str(ch.id) in locks:
                    raise _ChannelLockConflict("already reserved")
                if len(locks) >= _CHANNEL_LOCKS_MAX:
                    raise _ChannelLockConflict("capacity")
                # [إصلاح البند 10] طابع زمني حقيقي يميّز العملية الجارية من المتعطلة.
                locks[str(ch.id)] = {"touched": touched_ids, "overwrites": saved_ows,
                                     "phase": "applying", "at": runtime.time.time()}

            # Reserve atomically before Discord; never overwrite a prior snapshot.
            await asyncio.to_thread(runtime.cfg_update, guild.id, _save_lock)
            await ch.edit(overwrites=new_ows, reason=f"lock by {interaction.user}")

            def _mark_locked(d):
                entry = d.get("channel_locks", {}).get(str(ch.id))
                if not entry or entry.get("phase") != "applying":
                    raise _ChannelLockConflict("reservation changed")
                entry["phase"] = "locked"
                entry["at"] = runtime.time.time()
            await asyncio.to_thread(runtime.cfg_update, guild.id, _mark_locked)
        except _ChannelLockConflict:
            return await interaction.followup.send(
                "⚠️ يوجد قفل أو عملية غير محسومة، أو سجل الأقفال ممتلئ؛ لم نكرر القفل، راجع الحالة. "
                "| Lock exists, needs review, or capacity reached.", ephemeral=True)
        except discord.Forbidden:
            return await interaction.followup.send(
                "⚠️ تعذّر تعديل الروم؛ حالة القفل المحفوظة تحتاج مراجعة. | Review the lock state.", ephemeral=True)
        except Exception:  # noqa: BLE001 - فشل غير متوقع من ديسكورد/التخزين
            log.exception("Moderation operation failed")
            return await interaction.followup.send(
                "⚠️ لم نتأكد من نتيجة القفل؛ راجع الإدارة قبل إعادة المحاولة. | Lock outcome requires review.", ephemeral=True)
        await interaction.followup.send(
            f"🔒 اتقفل {ch.mention}.\n"
            # [إصلاح البند 5] رسالة صادقة عن حدود التغطية — لا ادعاء منع شامل.
            "ℹ️ التغطية: @everyone وأعلى 25 رتبة. Overwrite خاص لعضو، أو صلاحية "
            "Administrator، قد يسمح لعضو بالكتابة رغم القفل.\n"
            "Coverage: @everyone + top 25 roles; member overwrites or Administrator may bypass.",
            # [إصلاح F-17] الأعضاء لازم يشوفوا سبب منع الكتابة — ظاهرة مؤقتًا مع تنظيف تلقائي.
            delete_after=120, allowed_mentions=discord.AllowedMentions.none())
        await runtime.log_action(interaction.guild, "🔒 قفل روم",
                         f"{ch.mention} من {interaction.user.mention} "
                         f"(تغطية everyone + أعلى {_LOCK_MAX_ROLES} رتبة)", 0xE67E22)


    @app_commands.command(name="unlock", description="فتح الروم الحالي")
    @app_commands.guild_only()
    @app_commands.default_permissions(moderate_members=True)
    @runtime.need_level(2)
    async def unlock_cmd(interaction: discord.Interaction):
        ch = interaction.channel
        if not isinstance(ch, discord.TextChannel) or interaction.guild is None:
            return await interaction.response.send_message("❌ روم نصي فقط.", ephemeral=True)
        await interaction.response.defer()
        guild = interaction.guild
        state = runtime.get_cfg(guild.id).get("channel_locks", {}).get(str(ch.id))
        # [إصلاح البند 10] استرجاع تلقائي للحالات العالقة من مرحلة 'applying' فقط:
        # الأقدم من _LOCK_STALE_SECONDS (أو بلا طابع زمني من نسخة قديمة) = عملية
        # انقطعت بالكراش قبل تطبيق القفل؛ استعادة السنابشوت آمنة ومتماثلة.
        # حالة 'releasing' تظل محجوبة دائمًا (نتيجة فك القفل غير محسومة — مراجعة إدارية)،
        # والحالات الطازجة تُرفض في _claim_release برسالة التعارض المعتادة.
        stale_recovery = False
        if (state and state.get("phase") == "applying"):
            recorded_at = state.get("at")
            age = (runtime.time.time() - float(recorded_at)) if recorded_at else _LOCK_STALE_SECONDS
            stale_recovery = age >= _LOCK_STALE_SECONDS
        modified_during_lock = []
        try:
            if state:
                # Claim the release before Discord; applying/releasing means an
                # in-flight or interrupted operation that must not be retried.
                def _claim_release(d):
                    current = d.get("channel_locks", {}).get(str(ch.id))
                    if not current or current != state:
                        raise _ChannelLockConflict("release already in progress or state changed")
                    if (current.get("phase", "locked") != "locked"
                            and not (stale_recovery and current.get("phase") == "applying")):
                        raise _ChannelLockConflict("release already in progress or state changed")
                    current["phase"] = "releasing"
                await asyncio.to_thread(runtime.cfg_update, guild.id, _claim_release)
                # إصلاح M8 (2): الفك متماثل مع القفل — الرتب اللي كان ليها
                # overwrite قبل القفل بترجع بالـ pair المحفوظ زي ما كانت (شاملة
                # allows مخصوصة ما بتتمسحش)، والرتب اللي القفل هو اللي ضافها
                # من غير حالة سابقة نشيل منهم الـ overwrite خالص.
                saved_ows = state.get("overwrites", {})
                new_ows = dict(ch.overwrites)
                # [إصلاح البند 11] كشف الرتب اللي اتعدلت أثناء القفل (لا تطابق
                # الحالة المحفوظة ولا حالة القفل نفسها) وإبلاغ الإدارة بها
                # قبل الاستعادة — الاستعادة نفسها محفوظة بالسلوك المعتمد.
                modified_during_lock = []
                for rid in state.get("touched", []):
                    role = guild.get_role(int(rid)) if str(rid).isdigit() else None
                    if role is None:
                        continue
                    st = saved_ows.get(str(rid))
                    current_ow = ch.overwrites_for(role)
                    cur_allow, cur_deny = current_ow.pair()
                    if st:
                        saved_allow = int(st["allow"])
                        saved_deny = int(st["deny"])
                        locked_probe = discord.PermissionOverwrite.from_pair(
                            discord.Permissions(saved_allow), discord.Permissions(saved_deny))
                        locked_probe.send_messages = False
                        locked_allow, locked_deny = locked_probe.pair()
                        if not ((cur_allow.value == saved_allow and cur_deny.value == saved_deny)
                                or (cur_allow.value == locked_allow.value
                                    and cur_deny.value == locked_deny.value)):
                            modified_during_lock.append(role)
                    elif (role in ch.overwrites) and current_ow.send_messages is not False:
                        modified_during_lock.append(role)
                for rid in state.get("touched", []):
                    role = guild.get_role(int(rid)) if str(rid).isdigit() else None
                    if role is None:
                        continue  # الرتبة اتشالت من السيرفر — مفيش حاجة نرجّعها
                    st = saved_ows.get(str(rid))
                    if st:
                        new_ows[role] = discord.PermissionOverwrite.from_pair(
                            discord.Permissions(st["allow"]),
                            discord.Permissions(st["deny"]))
                    else:
                        new_ows.pop(role, None)
                await ch.edit(overwrites=new_ows, reason=f"unlock by {interaction.user}")

                def _drop_lock(d):
                    locks = d.get("channel_locks")
                    if not locks or locks.get(str(ch.id), {}).get("phase") != "releasing":
                        raise _ChannelLockConflict("release reservation changed")
                    locks.pop(str(ch.id))
                await asyncio.to_thread(runtime.cfg_update, guild.id, _drop_lock)
            else:
                # فك قفل قديم اتعمل بنسخة قبل الإصلاح (مفيش حالة محفوظة) —
                # سلوك قديم محدود: everyone و Verified بس.
                await ch.set_permissions(guild.default_role, send_messages=None,
                                         reason=f"unlock by {interaction.user}")
                vr = runtime.get_role(guild, C.VERIFIED_ROLE)
                if vr:
                    custom_media = runtime.get_cfg(guild.id).get("media_channels", [])
                    if ch.name in C.MEDIA_ONLY_CHANNELS or ch.id in custom_media:
                        await ch.set_permissions(vr, send_messages=True,
                                                 attach_files=True, embed_links=True,
                                                 reason=f"unlock media by {interaction.user}")
                    elif ch.name in C.INHERIT_CHANNELS:
                        await ch.set_permissions(vr, overwrite=None,
                                                 reason=f"unlock by {interaction.user}")
                    else:
                        await ch.set_permissions(vr, send_messages=None,
                                                 reason=f"unlock by {interaction.user}")
        except _ChannelLockConflict:
            return await interaction.followup.send(
                "⚠️ القفل قيد التنفيذ أو يحتاج مراجعة؛ لم نكرر فتح القناة. "
                "| Lock transition requires review.", ephemeral=True)
        except discord.Forbidden:
            return await interaction.followup.send(
                "⚠️ تعذّر تعديل الروم؛ حالة القفل المحفوظة تحتاج مراجعة. | Review the lock state.", ephemeral=True)
        except Exception:  # noqa: BLE001 - فشل غير متوقع من ديسكورد/التخزين
            log.exception("Moderation operation failed")
            return await interaction.followup.send(
                "⚠️ لم نتأكد من نتيجة فتح الروم؛ راجع الإدارة قبل إعادة المحاولة. | Unlock outcome requires review.", ephemeral=True)
        await interaction.followup.send(
            f"🔓 اتفتح {ch.mention}."
            + ("\n🛠️ ده كان قفل/فتح انقطع سابقًا واتسترجع من الحالة المحفوظة (استرجاع تلقائي)."
               if stale_recovery else "")
            + ("\n⚠️ رتب كانت متعدلة أثناء القفل ورجعت لحالة ما قبل القفل: "
               + ", ".join(f"@{r.name}" for r in modified_during_lock[:8])
               + (" …" if len(modified_during_lock) > 8 else "")
               if modified_during_lock else ""),
            # [إصلاح F-17] ظاهرة مؤقتًا للأعضاء مع تنظيف تلقائي بعد دقيقتين.
            delete_after=120, allowed_mentions=discord.AllowedMentions.none())
        await runtime.log_action(
            interaction.guild, "🔓 فتح روم",
            f"{ch.mention} من {interaction.user.mention}"
            + (" • استرجاع عملية منقطعة" if stale_recovery else "")
            + (f" • رتب متعدلة أثناء القفل رجعت: {len(modified_during_lock)}" if modified_during_lock else ""),
            0x2ECC71)


    @app_commands.command(name="slowmode", description="تحديد السلو مود | Set slowmode")
    @app_commands.guild_only()
    @app_commands.describe(seconds="الثواني (0-21600) | Seconds")
    @app_commands.default_permissions(moderate_members=True)
    @runtime.need_level(2)
    async def slowmode_cmd(interaction: discord.Interaction,
                           seconds: app_commands.Range[int, 0, 21600] = 0):
        ch = interaction.channel
        if not isinstance(ch, discord.TextChannel):
            return await interaction.response.send_message(
                "❌ هذا الأمر للقنوات النصية فقط. | Text channels only.", ephemeral=True)
        await interaction.response.defer()
        try:
            await ch.edit(slowmode_delay=seconds, reason=f"slowmode by user {interaction.user.id}")
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ لا يملك البوت صلاحية تعديل السلو مود. | Missing permission to set slowmode.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.exception("Slowmode change outcome uncertain")
            return await interaction.followup.send(
                "⚠️ تعذّر تأكيد التغيير؛ راجع إعداد القناة قبل إعادة المحاولة. "
                "| Slowmode outcome uncertain; check the channel before retrying.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.followup.send(
            f"🐢 السلو مود في {ch.mention}: **{seconds}** ثانية. | Slowmode: **{seconds}** seconds.",
            # [إصلاح F-17] إشعار مؤقت مرئي للأعضاء (ليه ما يقدروش يكتبوا) مع تنظيف تلقائي.
            delete_after=120, allowed_mentions=discord.AllowedMentions.none())
        await runtime.log_action(interaction.guild, "🐢 السلو مود | Slowmode",
                                 f"{ch.mention} • {interaction.user.mention} • {seconds}s", 0xE67E22)

    return SimpleNamespace(
        _touch_lockdown=_touch_lockdown,
        _TRAP_ALERTS=_TRAP_ALERTS,
        _TRAP_ALERT_COOLDOWN_SEC=_TRAP_ALERT_COOLDOWN_SEC,
        _is_exempt=_is_exempt,
        _strip_zw=_strip_zw,
        _ar_norm=_ar_norm,
        _en_pattern=_en_pattern,
        profanity_hit=profanity_hit,
        profanity_penalty=profanity_penalty,
        _record_profanity_strike=_record_profanity_strike,
        handle_profanity=handle_profanity,
        handle_trap=handle_trap,
        TrapAlertView=TrapAlertView,
        handle_everyone_here_guard=handle_everyone_here_guard,
        handle_spam=handle_spam,
        handle_join_raid=handle_join_raid,
        _has_blocked_link=_has_blocked_link,
        handle_links=handle_links,
        handle_audit_entry=handle_audit_entry,
        start_lockdown=start_lockdown,
        _start_lockdown_inner=_start_lockdown_inner,
        end_lockdown=end_lockdown,
        _end_lockdown_inner=_end_lockdown_inner,
        LockdownEndView=LockdownEndView,
        lockdown_watchdog=lockdown_watchdog,
        _before_watchdog=_before_watchdog,
        run_fixperms=run_fixperms,
        fixperms_cmd=fixperms_cmd,
        raidmode_cmd=raidmode_cmd,
        warn_cmd=warn_cmd,
        warnings_cmd=warnings_cmd,
        clearwarn_cmd=clearwarn_cmd,
        mute_cmd=mute_cmd,
        unmute_cmd=unmute_cmd,
        kick_cmd=kick_cmd,
        ban_cmd=ban_cmd,
        clear_cmd=clear_cmd,
        lock_cmd=lock_cmd,
        unlock_cmd=unlock_cmd,
        slowmode_cmd=slowmode_cmd,
    )


class Moderation(commands.Cog):
    """Moderation and security controls with existing safety checks."""

    def __init__(self, bindings, safe_view):
        self.components = _make_components(_Runtime(bindings), safe_view)

    def register_persistent_views(self, bot):
        bot.add_view(self.components.LockdownEndView())
        bot.add_view(self.components.TrapAlertView())
