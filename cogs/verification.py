"""Verification and process-local CAPTCHA, with injected application services.

No database is initialized on import. Safe UI bases and shared services are
bound by the host, including when the bot is executed as __main__.
"""
import asyncio
import io
import logging
import os
import secrets
import sqlite3
import time
from datetime import timedelta
from types import SimpleNamespace

import discord
from discord.ext import commands

import config as C
from db import operations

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
    """Bind Safe UI bases and services without importing or initializing the bot."""
    _CAPTCHA_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    _CAPTCHA_STATES = {}
    _CAPTCHA_LIFETIME = 120.0
    _CAPTCHA_COOLDOWN = 5.0
    _CAPTCHA_LOCKOUT = 600.0
    _CAPTCHA_MAX_STATES = 2048


    def _captcha_state(user_id, guild_id, now):
        key = (guild_id, user_id)
        state = _CAPTCHA_STATES.get(key)
        if state and now >= state["retain_until"] and now >= state["locked_until"]:
            _CAPTCHA_STATES.pop(key, None)
            state = None
        return state


    def _persisted_captcha_lockout(user_id, guild_id, now_wall):
        """[إصلاح البند 18] حصار المحاولات المسجّل في guild_cfg بزمن حقيقي —
        يفضل شغال بعد إعادة تشغيل العملية (خلاف حالة الذاكرة الفانية)."""
        try:
            locks = runtime.get_cfg(guild_id).get("captcha_lockouts", {})
        except Exception:
            return False            # قراءة الإعدادات فشلت: ما نحجبش المستخدم ظلمًا
        until = locks.get(str(user_id), 0) if isinstance(locks, dict) else 0
        return isinstance(until, (int, float)) and now_wall < until

    def _captcha_issue(user_id, guild_id, now):
        # [إصلاح البند 18] الحصار المسجّل في قاعدة البيانات يُفحص أولًا —
        # إعادة التشغيل ما بتصفّرش عدّاد إساءة استخدام الكابتشا.
        if _persisted_captcha_lockout(user_id, guild_id, time.time()):
            return "locked", None
        # Expired, inactive entries are discarded on future challenge requests.
        for key in list(_CAPTCHA_STATES):
            _captcha_state(key[1], key[0], now)
        key = (guild_id, user_id)
        state = _captcha_state(user_id, guild_id, now)
        if state and now < state["locked_until"]:
            return "locked", None
        if state is None and len(_CAPTCHA_STATES) >= _CAPTCHA_MAX_STATES:
            # Reclaim only an inactive, unlocked entry without failed attempts.
            # Never evict a live challenge or lockout to make room: if none can
            # safely be reclaimed, ask the new user to retry later.
            reclaim = next((k for k, entry in _CAPTCHA_STATES.items()
                            if now >= entry.get("locked_until", 0)
                            and not entry.get("failures", 0)
                            and (not entry.get("code") or now >= entry.get("expires_at", 0))), None)
            if reclaim is None:
                return "capacity", None
            _CAPTCHA_STATES.pop(reclaim, None)
        if state and now < state["issued_at"] + _CAPTCHA_COOLDOWN:
            return "cooldown", None
        if state is None:
            state = {"failures": 0, "locked_until": 0.0}
            _CAPTCHA_STATES[key] = state
        code = "".join(secrets.choice(_CAPTCHA_ALPHABET) for _ in range(5))
        # Reissuing must not bypass the attempt limit. Failures age out when
        # the retained state expires, or after successful verification.
        state.update(code=code, guild_id=guild_id, challenge_id=secrets.token_hex(16),
                     issued_at=now, expires_at=now + _CAPTCHA_LIFETIME,
                     retain_until=now + _CAPTCHA_LOCKOUT)
        return "ok", state["challenge_id"]


    def _captcha_expire(user_id, guild_id, challenge_id):
        state = _CAPTCHA_STATES.get((guild_id, user_id))
        if state and state["challenge_id"] == challenge_id:
            state.pop("code", None)


    def _captcha_check(user_id, guild_id, challenge_id, entered, now):
        key = (guild_id, user_id)
        state = _captcha_state(user_id, guild_id, now)
        if state and now < state["locked_until"]:
            return "locked"
        if (not state or state["guild_id"] != guild_id
                or state["challenge_id"] != challenge_id or now >= state["expires_at"]
                or "code" not in state):
            return "expired"
        if entered.isascii() and secrets.compare_digest(entered.upper(), state["code"]):
            _CAPTCHA_STATES.pop(key, None)
            return "ok"
        state["failures"] += 1
        state["retain_until"] = now + _CAPTCHA_LOCKOUT
        if state["failures"] >= 3:
            state["locked_until"] = now + _CAPTCHA_LOCKOUT
            state["code"] = ""
            return "timeout"
        return "wrong"


    def _render_captcha(code):
        from PIL import Image, ImageDraw, ImageFont

        with Image.new("RGB", (360, 110), (245, 247, 250)) as image:
            draw = ImageDraw.Draw(image)
            for _ in range(4):
                points = [(secrets.randbelow(360), secrets.randbelow(110)) for _ in range(2)]
                draw.line(points, fill=(170, 180, 190), width=1)
            for _ in range(90):
                draw.point((secrets.randbelow(360), secrets.randbelow(110)), fill=(145, 155, 165))
            font_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                     "assets", "fonts", "DejaVuSans-Bold.ttf")
            font = ImageFont.truetype(font_path, 58)
            try:
                for index, char in enumerate(code):
                    with Image.new("RGBA", (66, 90), (0, 0, 0, 0)) as tile:
                        ImageDraw.Draw(tile).text((7, 4), char, font=font, fill=(20, 35, 55, 255))
                        with tile.rotate(secrets.randbelow(17) - 8,
                                         resample=Image.Resampling.BICUBIC) as rotated:
                            image.paste(rotated, (18 + index * 66, 10), rotated)
            finally:
                close_font = getattr(font, "close", None)
                if close_font is not None:
                    close_font()
            out = io.BytesIO()
            try:
                image.save(out, format="PNG")
                out.seek(0)
                return out
            except BaseException:
                out.close()
                raise


    async def _captcha_send(interaction):
        now = time.monotonic()
        status, challenge_id = _captcha_issue(interaction.user.id, interaction.guild.id, now)
        if status != "ok":
            if status == "cooldown":
                text = "⏳ استنى 5 ثواني | Wait 5 seconds."
            elif status == "capacity":
                text = "⚠️ بوابة التحقق مشغولة؛ حاول بعد لحظات | Verification is busy; try shortly."
            else:
                text = "🔒 حاول بعد 10 دقايق | Try again after 10 minutes."
            return await interaction.response.send_message(text, ephemeral=True)
        code = _CAPTCHA_STATES[(interaction.guild.id, interaction.user.id)]["code"]
        asyncio.get_running_loop().call_later(
            _CAPTCHA_LIFETIME, _captcha_expire, interaction.user.id,
            interaction.guild.id, challenge_id)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            image = await asyncio.to_thread(_render_captcha, code)
        except (OSError, ValueError):
            log.exception("Unable to render CAPTCHA image")
            return await interaction.followup.send(
                "⚠️ الصورة مش جاهزة، حاول تاني | Image unavailable, try again.", ephemeral=True)
        e = discord.Embed(title="🔑 كود التحقق | Verification code",
                          description="اكتب اللي في الصورة | Enter the code in the image.",
                          color=0x3498DB)
        e.set_image(url="attachment://captcha.png")
        file = None
        try:
            file = discord.File(image, filename="captcha.png")
            await interaction.followup.send(embed=e, file=file,
                                            view=AskCodeView(interaction.user.id, challenge_id),
                                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        finally:
            if file is not None:
                file.close()
            image.close()


    async def _captcha_timeout(interaction):
        member = interaction.user
        result = "تم تطبيق العقوبة | Timeout applied"
        timeout_failed = False
        try:
            until = discord.utils.utcnow() + timedelta(minutes=10)
            if member.timed_out_until is None or member.timed_out_until < until:
                await member.timeout(until, reason="Three incorrect verification attempts")
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Could not apply CAPTCHA timeout for member %s", member.id)
            result = "تعذر تطبيق العقوبة | Timeout failed"
            timeout_failed = True
        try:
            channel = await runtime.log_channel(interaction.guild, C.CH_SERVER_LOG)
            if channel is None:
                log.warning("CAPTCHA server log channel unavailable")
            else:
                embed = discord.Embed(title="🔒 محاولات تحقق | Verification attempts",
                                      description=f"<@{member.id}>\n{result}", color=0xE74C3C)
                await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Could not send CAPTCHA server log")
        await interaction.followup.send(
            "🔒 محاولات كتير. كلم الإدارة | Too many attempts; contact staff."
            if timeout_failed else
            "🔒 حاول بعد 10 دقايق | Try again after 10 minutes.", ephemeral=True)


    class CaptchaModal(_SafeModal):
        def __init__(self, user_id: int, challenge_id: str):
            super().__init__(title="🔒 التحقق ضد البوتات | Captcha")
            self.user_id = user_id
            self.challenge_id = challenge_id
            self.code_input = discord.ui.Label(text="اكتب الكود اللي في الصورة | Enter the code", component=discord.ui.TextInput(
                placeholder="ABCDE", min_length=5, max_length=5))
            self.add_item(self.code_input)

        async def on_submit(self, interaction: discord.Interaction):
            if (interaction.guild is None or not isinstance(interaction.user, discord.Member)
                    or interaction.user.id != self.user_id):
                return await interaction.response.send_message(
                    "⚠️ الكود مش ليك | This code isn't yours.", ephemeral=True)
            result = _captcha_check(self.user_id, interaction.guild.id, self.challenge_id,
                                    str(self.code_input.component.value).strip(), time.monotonic())
            if result == "timeout":
                await interaction.response.defer(ephemeral=True, thinking=True)
                # [إصلاح البند 18] الحصار يُسجّل بزمن حقيقي في guild_cfg عبر thread
                # منفصل — يفضل شغال حتى بعد restart (حدود الذاكرة كانت بتتصفر).
                def _persist_lockout(d):
                    locks = d.setdefault("captcha_lockouts", {})
                    now_wall = time.time()
                    for k in [k for k, ts in list(locks.items())
                              if not isinstance(ts, (int, float)) or ts <= now_wall]:
                        locks.pop(k, None)
                    locks[str(self.user_id)] = now_wall + _CAPTCHA_LOCKOUT
                try:
                    await asyncio.to_thread(runtime.cfg_update, interaction.guild.id, _persist_lockout)
                except Exception:
                    log.warning("Could not persist CAPTCHA lockout", exc_info=True)
                return await _captcha_timeout(interaction)
            if result != "ok":
                text = {"wrong": "❌ كود غلط | Wrong code.",
                        "expired": "⌛ الكود انتهى، اطلب واحد جديد | Code expired; get a new one.",
                        "locked": "🔒 حاول بعد 10 دقايق | Try again after 10 minutes."}[result]
                return await interaction.response.send_message(text, ephemeral=True)
            guild = interaction.guild
            member = interaction.user if isinstance(interaction.user, discord.Member) else None
            if guild is None or member is None:
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            role = runtime.get_role(guild, C.VERIFIED_ROLE)
            if role is None:
                return await interaction.response.send_message(
                    "⚠️ السيرفر متجهزش — شغّل `/setup`", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            if role not in member.roles:
                try:
                    await member.add_roles(role, reason="كابتشا ناجح")
                except Exception:
                    log.exception("Unable to grant verified role")
                    return await interaction.followup.send(
                        f"⚠️ تعذّر منح رتبة التفعيل — تأكد إن رتبة البوت أعلى من `{C.VERIFIED_ROLE}`.",
                        ephemeral=True)
            try:
                await asyncio.to_thread(
                    operations.record_verification, C.DB_FILE, guild.id, member.id,
                    verified_at=time.time())
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.warning("Verification metric unavailable; the successful verification continues")
            # منح رتبة البداية 🎮 Gamer تلقائيًا (أو أعلى رتبة مستحقة في السلّم لو كان عضوًا عائدًا!)
            try:
                def _xp_row(db):
                    return db.execute("SELECT xp FROM xp WHERE guild_id=? AND user_id=?",
                                      (guild.id, member.id)).fetchone()

                xrow = await runtime.connection.run_serialized_async(runtime._db, _xp_row)
                cur_lvl = runtime.level_of(int(xrow[0])) if xrow else 0
                await runtime.grant_level_roles(member, cur_lvl)
            except Exception:
                log.exception("Unable to grant verification level roles")
            # إخفاء روم التفعيل بيتم برتبة VERIFIED_ROLE على مستوى الروم نفسه
            # (بدون per-member overwrites عشان ما نوصلش لحد ديسكورد ولا نمنع إعادة التفعيل)
            verify_ch = runtime.find_text_channel(guild, C.CH_VERIFY)
            if verify_ch and member in verify_ch.overwrites:
                try:
                    await verify_ch.set_permissions(member, overwrite=None,
                                                    reason="تنظيف صلاحية فردية قديمة")
                except Exception:
                    log.exception("Unable to clear legacy verification overwrite")
            await runtime.reply_with_asset(interaction, C.verify_success_embed(), "verify")
            # رسالة تفاعلية بعد التفعيل: ترتيب العضو + خطوات البداية (عربي + إنجليزي كامل للأجانب)
            try:
                n = guild.member_count or len(guild.members)
                steps = discord.Embed(
                    title=f"🎉 أهلاً بيك في البيت — العضو #{n} | Welcome Member #{n}!",
                    description=(
                        "### 🇸🇦 خطواتك السريعة\n"
                        f"1️⃣ {C.CH_ROLES} — اختار دولتك وإشعاراتك (رتبة البداية **{C.GAMER_ROLE}** اتضافت لك تلقائيًا!).\n"
                        f"2️⃣ {C.CH_INTRO} — عرّف نفسك وخد **+{C.INTRO_XP_BONUS} XP** هدية.\n"
                        f"3️⃣ {C.CH_CHAT} — انزل سلام على الإخوة — وتفاعلك واستمراريتك هيرقّوك تلقائيًا حتى **{C.LEGEND_ROLE}**!\n"
                        f"4️⃣ {C.CH_GAME_PLAY} — اعمل روم لعبة صوتية بشاتها بضغطة!\n\n"
                        "### 🇬🇧 Quick Start (English)\n"
                        f"1️⃣ {C.CH_ROLES} — Pick your country from the **Non-Arab / International** menu (you already got **{C.GAMER_ROLE}**!).\n"
                        f"2️⃣ {C.CH_INTRO} — Introduce yourself for **+{C.INTRO_XP_BONUS} XP**.\n"
                        f"3️⃣ {C.CH_CHAT} — Say hi! Stay active to rank up automatically from **Gamer** up to **Legend**.\n"
                        f"4️⃣ {C.CH_GAME_PLAY} — Create your own smart voice & game room in one click!"),
                    color=0x2ECC71)
                post_view = discord.ui.View(timeout=180)
                for lbl, ch_nm in (
                    ("🎭 الرتب والدول | Roles", C.CH_ROLES),
                    ("✨ عرّف بنفسك | Intro (+XP)", C.CH_INTRO),
                    ("🎮 رومات اللعب | Gaming", C.CH_GAME_PLAY),
                ):
                    tch = runtime.find_text_channel(guild, ch_nm)
                    if tch is not None:
                        post_view.add_item(discord.ui.Button(label=lbl, url=tch.jump_url))
                await interaction.followup.send(
                    embed=steps,
                    view=post_view if post_view.children else None,
                    ephemeral=True)
            except Exception:
                log.exception("Unable to send verification follow-up")


    class AskCodeView(_SafeView):
        def __init__(self, user_id: int, challenge_id: str):
            super().__init__(timeout=120)
            self.user_id = user_id
            self.challenge_id = challenge_id

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            if not await super().interaction_check(interaction):
                return False
            if interaction.user.id != self.user_id or interaction.guild is None:
                await interaction.response.send_message(
                    "⚠️ الكود مش ليك | This code isn't yours.", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="🚀 أنا جاهز — افتح الكابتشا | Continue",
                           style=discord.ButtonStyle.success)
        async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
            state = _captcha_state(self.user_id, interaction.guild.id, time.monotonic())
            if (not state or state["guild_id"] != interaction.guild.id
                    or state["challenge_id"] != self.challenge_id
                    or time.monotonic() >= state["expires_at"]):
                return await interaction.response.send_message(
                    "⌛ الكود انتهى، اطلب واحد جديد | Code expired; get a new one.", ephemeral=True)
            await interaction.response.send_modal(CaptchaModal(self.user_id, self.challenge_id))

        @discord.ui.button(label="🔄 كود جديد | New code", style=discord.ButtonStyle.secondary)
        async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
            await _captcha_send(interaction)


    class GateView(_SafeView):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="✅ تفعيل عضويتي | Verify",
                           style=discord.ButtonStyle.success, custom_id="gate_verify")
        async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
            if not interaction.guild or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط | Server only.", ephemeral=True)
            role = runtime.get_role(interaction.guild, C.VERIFIED_ROLE)
            if role is None:
                return await interaction.response.send_message(
                    "⚠️ السيرفر متجهزش — شغّل `/setup` | Run `/setup` first.", ephemeral=True)
            if role in interaction.user.roles:
                return await interaction.response.send_message(
                    "✅ عضويتك مفعّلة بالفعل | Already verified.", ephemeral=True)
            await _captcha_send(interaction)


    async def _verified_slash_guard(interaction: discord.Interaction) -> bool:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return True
        member = interaction.user
        if member.bot or runtime._is_exempt(interaction.guild, member) or runtime.staff_level(member) >= 2:
            return True
        cmd_name = getattr(getattr(interaction, "command", None), "name", "") or ""
        if cmd_name in ("about", "help"):
            return True
        vr = runtime.get_role(interaction.guild, C.VERIFIED_ROLE)
        # إصلاح H4: لو رتبة Verified ناقصة أو مش قابلة للحل — fail closed:
        # فتح الأوامر للكل كان بيسمح لأي حد غير موثّق يستخدم السيرفر كله.
        # هنا بنمنع الأوامر كلها ونصرّخ في اللوج عشان الإدارة تصلّح السيرفر (/setup).
        if vr is None:
            log.warning("Verified role is missing or unresolvable in guild %s — "
                        "slash-command guard refuses all commands (fail-closed)",
                        interaction.guild.id)
            # [إصلاح M27] الإرجاع الصامت كان يبدو للمستخدم كأن البوت تجاهله تمامًا —
            # رسالة ephemeral صريحة تشرح أن السيرفر غير مهيّأ وأن الإدارة تعلم بالخلل.
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        "⚠️ **رتبة التفعيل غير موجودة في السيرفر — شغّل `/setup` لإصلاح الهيكل.**\n"
                        "> الأوامر معطّلة مؤقتًا حتى تهيئة السيرفر؛ بلّغ الإدارة.\n"
                        "───────────────\n"
                        "> ⚠️ **The verification role is missing — ask staff to run `/setup`.**",
                        ephemeral=True)
            except Exception:
                log.exception("Unable to send missing-verification-role guard response")
            return False
        if vr in member.roles:
            return True
        vch = runtime.find_text_channel(interaction.guild, C.CH_VERIFY)
        vref = vch.mention if vch else f"`{C.CH_VERIFY}`"
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    f"🔒 **لازم تفعّل حسابك الأول عشان تستخدم أوامر السيرفر!**\n"
                    f"> توجّه إلى {vref} واضغط زر تفعيل عضويتي.\n"
                    f"───────────────\n"
                    f"🔒 **Please verify your account first to use server commands!**\n"
                    f"> Head to {vref} and click **Verify**.",
                    ephemeral=True)
        except Exception:
            log.exception("Unable to send verification guard response")
        return False

    return SimpleNamespace(
        _CAPTCHA_ALPHABET=_CAPTCHA_ALPHABET,
        _CAPTCHA_STATES=_CAPTCHA_STATES,
        _CAPTCHA_LIFETIME=_CAPTCHA_LIFETIME,
        _CAPTCHA_COOLDOWN=_CAPTCHA_COOLDOWN,
        _CAPTCHA_LOCKOUT=_CAPTCHA_LOCKOUT,
        _CAPTCHA_MAX_STATES=_CAPTCHA_MAX_STATES,
        _captcha_state=_captcha_state,
        _captcha_issue=_captcha_issue,
        _captcha_expire=_captcha_expire,
        _captcha_check=_captcha_check,
        _render_captcha=_render_captcha,
        _captcha_send=_captcha_send,
        _captcha_timeout=_captcha_timeout,
        CaptchaModal=CaptchaModal,
        AskCodeView=AskCodeView,
        GateView=GateView,
        _verified_slash_guard=_verified_slash_guard,
    )


class Verification(commands.Cog):
    """Verification gate, ephemeral CAPTCHA and global slash interaction guard."""

    def __init__(self, bindings, safe_view, safe_modal):
        self.components = _make_components(_Runtime(bindings), safe_view, safe_modal)

    def register_persistent_views(self, bot):
        bot.add_view(self.components.GateView())
