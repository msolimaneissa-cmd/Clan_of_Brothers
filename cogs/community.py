"""Community, welcome, invite and suggestion workflows.

Shared services are injected lazily; importing does not open a database or
contact Discord. XP changes continue through the host's transactional store.
"""
import asyncio
import logging
import sqlite3
from types import SimpleNamespace

import discord
from discord import app_commands
from discord.ext import commands

import config as C
import image_resources
import panel_style as P
import runtime_cache

log = logging.getLogger(__name__)

# ── H17: حدود آمنة للنصوص القادمة من مصادر خارجية قبل عرضها في الإيمبدات ──
SUGGESTION_DESC_MAX = 200     # أقصى طول لنص الاقتراح داخل كارت التصويت
SUGGESTION_THREAD_MAX = 90    # أقصى طول لاسم ثريد النقاش (L12)
INVITE_NAME_MAX = 32          # أقصى طول لاسم العضو داخل رسائل الدعوة العامة (I13)

# إصلاح L13: سجل الإسناد الأخير لكل سيرفر [(timestamp, code)] — يمنع نسبة انضمامين
# متزامنين لنفس الدعوة التي فارق استخدامها 1. بلا حد صارم: يُحذف تلقائيًا بعد 5 ثوانٍ.
_RECENT_INVITE_ATTRIBUTIONS: dict[int, list[tuple[float, str]]] = {}


def _safe_external_text(value, *, limit: int, collapse: bool = False) -> str:
    """تنظيف أي نص من مصدر خارجي قبل وضعه في إيمبد/رسالة/اسم ثريد (H17):
    تهريب الماركداون بـ discord.utils.escape_markdown، واختياريًا طي الأسطر الجديدة
    (عشان ما تكسرش بنية الرسالة أو اسم الثريد)، ثم قص الطول على الحد المطلوب."""
    text = str(value or "").strip()
    if collapse:
        text = " ".join(text.splitlines()).strip()
    text = discord.utils.escape_markdown(text)
    if limit and limit > 0:
        text = text[:limit]
    return text.strip()


class _Runtime:
    def __init__(self, bindings):
        self._bindings = bindings

    def __getattr__(self, name):
        try:
            return self._bindings[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _make_components(runtime, _SafeView, _SafeModal):
    """Bind shared services and the existing Safe UI bases."""
    def suggest_card_embed(message: discord.Message):
        # H17: نص الاقتراح جاي من عضو — تهريب الماركداون وقص الطول قبل وضعه في الكارت
        safe_text = _safe_external_text(message.content, limit=SUGGESTION_DESC_MAX)
        e = discord.Embed(
            title="💡 اقتراح",
            description=safe_text or "*(بدون نص)*",
            color=0xF1C40F, timestamp=discord.utils.utcnow())
        e.add_field(name="✍️ صاحب الاقتراح",
                    value=message.author.mention, inline=True)
        e.add_field(name="🗳️ التصويت",
                    value="👍 0  •  👎 0", inline=True)
        e.set_footer(text=f"user:{message.author.id}")
        return e


    class ReportModal(_SafeModal, title="🚨 إبلاغ سري للإدارة"):
        reason = discord.ui.Label(text="إيه اللي حصل؟", component=discord.ui.TextInput(
                                      style=discord.TextStyle.paragraph, max_length=500))

        def __init__(self, target: discord.Message):
            super().__init__()
            self.target = target

        async def on_submit(self, interaction: discord.Interaction):
            guild = interaction.guild
            if guild is None:
                return await interaction.response.send_message(
                    "للسيرفرات فقط.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            channel = await runtime.log_channel(guild, C.CH_PUNISH_LOG)
            if channel is None:
                log.warning("Private report could not be routed: no report channel for guild %s", guild.id)
                return await interaction.followup.send(
                    "⚠️ تعذّر تسليم البلاغ للإدارة الآن. حاول لاحقًا أو تواصل مع أحد المشرفين.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            embed = discord.Embed(
                title="🚨 بلاغ سري — رسالة",
                description=(f"**صاحب الرسالة:** {self.target.author.mention}\n"
                             f"**الروم:** {self.target.channel.mention}\n"
                             f"**النص:** `{discord.utils.escape_markdown((self.target.content or '<بدون نص>')[:300])}`\n"
                             f"**سبب البلاغ:** {discord.utils.escape_markdown(self.reason.component.value[:500])}\n"
                             f"[اقفز على الرسالة]({self.target.jump_url})"),
                color=0xE74C3C, timestamp=discord.utils.utcnow())
            embed.set_footer(text=f"بلاغ من: {interaction.user} • 🆔 {interaction.user.id}")
            try:
                await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                log.exception("Private report delivery failed for guild %s", guild.id)
                return await interaction.followup.send(
                    "⚠️ تعذّر تسليم البلاغ للإدارة الآن. لم نؤكد استلامه؛ حاول لاحقًا أو تواصل مع أحد المشرفين.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            await interaction.followup.send(
                "🚨 وصل البلاغ للإدارة — هيتعامل معاه بسرية. شكراً لحفظ أمان البيت!",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.context_menu(name="🚨 إبلاغ الإدارة")
    async def report_message(interaction: discord.Interaction, message: discord.Message):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        if message.author.bot:
            return await interaction.response.send_message(
                "الرسايل التلقائية بتاعة البوت مش محتاجة بلاغ.", ephemeral=True)
        await interaction.response.send_modal(ReportModal(message))


    class WelcomeGreetView(_SafeView):
        """أزرار ترحيب خفيفة بدون سبام: زر ترحيب (+10 XP مرة واحدة بحد يومي) + اختصارات البوابة فقط."""
        def __init__(self, guild: discord.Guild | None = None, greet_count: int = 0):
            super().__init__(timeout=None)
            if greet_count > 0:
                for item in self.children:
                    if getattr(item, "custom_id", None) == "welcome_greet_btn":
                        item.label = f"👋 رحّب بالعضو ({greet_count})"
            if guild is not None:
                # قنوات البوابة الظاهرة لغير الموثّقين فقط (لا نعرض أي قناة مخفية هنا)
                for lbl, ch_nm in (("📖 القوانين", C.CH_RULES), ("✅ التوثيق", C.CH_VERIFY)):
                    tch = runtime.find_text_channel(guild, ch_nm)
                    if tch is not None:
                        self.add_item(discord.ui.Button(label=lbl, url=tch.jump_url))

        @discord.ui.button(label="👋 رحّب بالعضو (+10 XP)",
                           style=discord.ButtonStyle.success,
                           custom_id="welcome_greet_btn")
        async def greet_member(self, interaction: discord.Interaction, button: discord.ui.Button):
            guild = interaction.guild
            msg = interaction.message
            if guild is None or msg is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            # B3: في معاينة /testwelcome (رسالة ephemeral) نعرض رسالة توضيحية فقط بدون تسجيل أو XP
            if getattr(msg.flags, "ephemeral", False):
                return await interaction.response.send_message(
                    "👀 **وضع المعاينة:** عند دخول عضو حقيقي في روم الترحيب، هذا الزر يحدّث العدّاد في نفس الرسالة ويمنح المرحّب **+10 XP** (مرة واحدة وبحد 5/يوم).",
                    ephemeral=True)
            # منع العضو الجديد من الترحيب بنفسه
            if msg.mentions and msg.mentions[0].id == interaction.user.id:
                return await interaction.response.send_message(
                    "😄 ما ينفعش ترحّب بنفسك — استنى الإخوة يرحّبوا بيك!", ephemeral=True)
            now = C.now_cairo()
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                status, daily_cnt, total_greets, old, new = await asyncio.to_thread(
                    runtime.xp_actions.welcome, C.DB_FILE, guild.id, msg.id, interaction.user.id,
                    now.strftime("%Y-%m-%d"), runtime.time.time(), runtime._WELCOME_GREET_DAILY_CAP, runtime._WELCOME_GREET_XP,
                    now.strftime("%Y-%m"), now.strftime("%G-W%V"), interaction.id)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.exception("Welcome reward outcome unknown")
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد المكافأة؛ راجع رصيدك.", ephemeral=True)
            if status == "duplicate":
                return await interaction.followup.send("✅ إنت بالفعل رحّبت بالعضو ده قبل كده!", ephemeral=True)
            if status == "awarded" and runtime.level_of(new) > runtime.level_of(old):
                try:
                    await runtime.grant_level_roles(interaction.user, runtime.level_of(new))
                except Exception:
                    log.exception("Welcome role update failed after commit")
            # تحديث العدّاد في نفس رسالة الترحيب بدون إرسال أي رسالة زيادة في الشات
            try:
                new_view = runtime.WelcomeGreetView(guild=guild, greet_count=total_greets)
                embeds = list(msg.embeds)
                if embeds:
                    emb = embeds[0]
                    ft = (emb.footer.text or "").split(" • 👋")[0]
                    emb.set_footer(text=f"{ft} • 👋 رحّب به {total_greets} إخوة")
                    await msg.edit(embed=emb, view=new_view)
                else:
                    await msg.edit(view=new_view)
            except Exception:
                log.exception("Community operation failed")
            # I2: احتساب الترحيب بالعضو الجديد ضمن المهمة اليومية #1
            try:
                runtime.F.mark_quest_done(guild.id, interaction.user.id, 1)
            except Exception:
                log.exception("Community operation failed")
            if status == "awarded":
                rem = runtime._WELCOME_GREET_DAILY_CAP - daily_cnt - 1
                await interaction.followup.send(
                    f"👋 تسلم! رحّبت بالعضو الجديد واخدت **+{runtime._WELCOME_GREET_XP} XP** "
                    f"(متبقي لك **{rem}** مكافآت ترحيب اليوم).",
                    ephemeral=True)
            else:
                await interaction.followup.send(
                    "👋 تسلم على الترحيب! (وصلت للحد اليومي لمكافأة XP الترحيب — 5/يوم لمنع التفريم).",
                    ephemeral=True)


    class SuggestionView(_SafeView):
        def __init__(self):
            super().__init__(timeout=None)

        def _row(self, message_id, guild_id):
            return runtime._db.execute("SELECT up_votes, down_votes FROM suggestions "
                               "WHERE guild_id=? AND message_id=?",
                               (guild_id, message_id)).fetchone()

        async def _toggle(self, interaction, key, other_key):
            row = self._row(interaction.message.id, interaction.guild_id)
            if row is None:
                return await interaction.followup.send("❌ غير موجود.", ephemeral=True)
            ups, downs = runtime.json.loads(row[0]), runtime.json.loads(row[1])
            uid = interaction.user.id
            bucket = ups if key == "up" else downs
            other = downs if key == "up" else ups
            if uid in bucket:
                bucket.remove(uid)
            else:
                bucket.append(uid)
                if uid in other:
                    other.remove(uid)

            def _save_votes(db):
                db.execute("UPDATE suggestions SET up_votes=?, down_votes=? "
                           "WHERE guild_id=? AND message_id=?",
                           (runtime.json.dumps(ups), runtime.json.dumps(downs),
                            interaction.guild_id, interaction.message.id))
                db.commit()

            # تحديث الأصوات خارج حلقة الأحداث — كتابة SQLite متزامنة لا تلمس الـ event loop
            await runtime.connection.run_serialized_async(runtime._db, _save_votes)
            e = interaction.message.embeds[0] if interaction.message.embeds else None
            if e:
                for f in e.fields:
                    if f.name.startswith("🗳️"):
                        f.value = f"👍 {len(ups)}  •  👎 {len(downs)}"
                try:
                    await interaction.message.edit(embed=e)
                except Exception:
                    log.exception("Community operation failed")
            await interaction.followup.send("✅ اتسجل صوتك!", ephemeral=True)

        @discord.ui.button(label="👍 موافق", style=discord.ButtonStyle.success,
                           custom_id="sug_up")
        async def up(self, interaction: discord.Interaction, button: discord.ui.Button):
            # L12: نعمل defer الأول — تعديل الرسالة قبل الرد كان بيووش نافذة الـ 3 ثواني
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self._toggle(interaction, "up", "down")

        @discord.ui.button(label="👎 معارض", style=discord.ButtonStyle.secondary,
                           custom_id="sug_down")
        async def down(self, interaction: discord.Interaction, button: discord.ui.Button):
            # L12: نفس ترتيب زر الموافقة — defer قبل أي تعديل على الرسالة
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self._toggle(interaction, "down", "up")

        @discord.ui.button(label="✅ موافقة", style=discord.ButtonStyle.primary,
                           custom_id="sug_accept")
        async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للمشرف فما فوق.",
                                                               ephemeral=True)
            # L12: defer (ظاهر للعامة عشان قرار الإدارة بينزل في الشات) قبل تعديل الرسالة
            await interaction.response.defer(ephemeral=False, thinking=True)
            await self._decide(interaction, "✅ اتوافق عليه", 0x2ECC71)

        @discord.ui.button(label="❌ رفض", style=discord.ButtonStyle.danger,
                           custom_id="sug_reject")
        async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 3:
                return await interaction.response.send_message("❌ للمشرف فما فوق.",
                                                               ephemeral=True)
            # L12: نفس ترتيب زر الموافقة — defer قبل أي تعديل على الرسالة
            await interaction.response.defer(ephemeral=False, thinking=True)
            await self._decide(interaction, "❌ اترفض", 0xE74C3C)

        async def _decide(self, interaction, label, color):
            def _db_read_row_231(db):
                return db.execute("SELECT status FROM suggestions WHERE guild_id=? AND message_id=?",
                                  (interaction.guild_id, interaction.message.id)).fetchone()
            row = await runtime.connection.run_serialized_async(runtime._db, _db_read_row_231)
            if row is None:
                return await interaction.followup.send("❌ غير موجود.", ephemeral=True)
            if row[0] == "done":
                return await interaction.followup.send(
                    "✅ الاقتراح ده اتحسم بالفعل — مفيش قرار تاني.", ephemeral=True)

            def _close_suggestion(db):
                db.execute("UPDATE suggestions SET status=? WHERE guild_id=? AND message_id=?",
                           ("done", interaction.guild_id, interaction.message.id))
                db.commit()

            await runtime.connection.run_serialized_async(runtime._db, _close_suggestion)
            e = interaction.message.embeds[0] if interaction.message.embeds else None
            if e:
                e.color = discord.Colour(color)
                e.title = f"{label} — {e.title}"[:256]
                try:
                    await interaction.message.edit(embed=e, view=None)
                except Exception:
                    log.exception("Community operation failed")
            await interaction.followup.send(f"{label} بواسطة {interaction.user.mention}",
                                            delete_after=120)  # [إصلاح F-18] إشعار القرار مؤقت — الكارت نفسه يعرض الحالة دائمًا
            # إغلاق ثريد النقاش — الثريد بيتبني من رسالة الكارت نفسها
            try:
                th = getattr(interaction.message, "thread", None)
                if isinstance(th, discord.Thread):
                    await th.edit(archived=True, locked=True)
            except Exception:
                log.exception("Community operation failed")


    def _render_welcome_card_sync(display_name: str, av_bytes: bytes | None, member_num: int,
                                  inviter_name: str | None = None,
                                  returning: bool = False,
                                  theme: str = "normal",
                                  fallback_name: str = "أخ جديد"):
        """يرسم بطاقة الترحيب السينمائية بـ لوجو CB الرسمي وصورة العضو الجديد + ثيمات VIP والعائدين."""
        from PIL import ImageDraw
        base = runtime._get_cached_image("welcome_bg")
        if base is None:
            return None
        img = base.copy()
        d = ImageDraw.Draw(img)

        theme_styles = {
            "normal":   ((255, 200, 105, 255), None, None),
            "member":   ((255, 165, 65, 255),  (255, 138, 43, 110),  "✦ دعوة شخصية"),
            "founder":  ((255, 215, 0, 255),   (255, 215, 0, 135),   "♛ دعوة المؤسس الملكي"),
            "staff":    ((239, 68, 68, 255),   (239, 68, 68, 130),   "✦ دعوة رسمية من الإدارة"),
            "streamer": ((192, 110, 255, 255), (168, 85, 247, 130),  "✦ دعوة ستريمر VIP"),
            "vip":      ((0, 229, 255, 255),   (0, 229, 255, 130),   "✦ دعوة VIP حصرية"),
            "ladies":   ((255, 105, 180, 255), (255, 105, 180, 135), "✦ دعوة الوردة الملكية"),
            "clan":     ((255, 77, 46, 255),   (255, 77, 46, 125),   "✦ دعوة محارب الكلان"),
            "legend":   ((245, 158, 11, 255),  (245, 158, 11, 130),  "✦ دعوة أسطورة السيرفر"),
            "brother":  ((56, 189, 248, 255),  (56, 189, 248, 120),  "✦ دعوة الأخوية"),
        }
        ring_col, glow_col, vip_badge = theme_styles.get(theme, theme_styles["normal"])

        acx, acy, diam = 842, 150, 216
        r_in = diam // 2
        if glow_col is not None:
            d.ellipse((acx - r_in - 16, acy - r_in - 16, acx + r_in + 16, acy + r_in + 16),
                      outline=glow_col, width=10)
            d.rectangle((230, 34, 718, 38), fill=ring_col)
            d.rectangle((230, 260, 718, 264), fill=ring_col)

        if av_bytes:
            try:
                image_resources.paste_circular_avatar(
                    img, av_bytes, (acx - diam // 2, acy - diam // 2), diam)
            except Exception:
                log.exception("Community operation failed")
        d = ImageDraw.Draw(img)
        d.ellipse((acx - r_in, acy - r_in, acx + r_in, acy + r_in), outline=ring_col, width=5)

        tx_c = 492
        top_badge = vip_badge or ("✦ أهلاً بعودتك ✦" if returning else None)
        if top_badge:
            pill_col = (145, 70, 220, 215) if theme == "streamer" else (185, 130, 15, 220)
            d.rounded_rectangle((tx_c - 125, 146, tx_c + 125, 170), radius=12,
                                fill=pill_col, outline=ring_col, width=1)
            runtime._draw_smart_text(d, top_badge, tx_c, 158, max_w=236, base_size=14, min_size=11,
                             fill=(255, 255, 255, 255), anchor="mm", shadow=False, bold=True)
            name_y, sub_y, inv_y = 198, 229, 251
        else:
            name_y, sub_y, inv_y = 184, 222, 248

        nm = (display_name or fallback_name or "أخ جديد").strip()[:30]
        runtime._draw_smart_text(d, nm, tx_c, name_y, max_w=410, base_size=34, min_size=18,
                         fill=(255, 255, 255, 255), anchor="mm", shadow=True, bold=True,
                         fallback_text=fallback_name)

        f_sub = runtime._rank_font(18 if top_badge else 20, True)
        sub_txt = f"العضو #{member_num}  •  {'أهلاً بعودتك' if (returning and vip_badge) else 'تأسّس 2027'}"
        for ox, oy in ((2, 2), (-1, -1)):
            d.text((tx_c + ox, sub_y + oy), sub_txt, font=f_sub, fill=(4, 2, 4, 230), anchor="mm")
        d.text((tx_c, sub_y), sub_txt, font=f_sub, fill=ring_col, anchor="mm")

        if inviter_name:
            runtime._draw_smart_text(d, f"بدعوة من {inviter_name[:22]}", tx_c, inv_y,
                             max_w=390, base_size=15, min_size=12,
                             fill=(225, 230, 245, 235), anchor="mm", shadow=True, bold=False)

        try:
            return image_resources.encode_rgb_png(img)
        finally:
            img.close()


    async def make_welcome_card(member: discord.Member,
                                inviter_name: str | None = None,
                                returning: bool = False,
                                theme: str = "normal") -> runtime.io.BytesIO | None:
        av_bytes = await runtime._fetch_avatar_safe(member, max_sec=3.5)
        mnum = member.guild.member_count or len(member.guild.members)
        return await runtime._render_card_in_worker(
            runtime._render_welcome_card_sync, member.display_name, av_bytes, mnum,
            inviter_name, returning, theme, member.name)


    def _render_invite_card_sync(display_name: str, av_bytes: bytes | None,
                                 tier_key: str, code: str,
                                 real_joins: int = 0, total_joins: int = 0,
                                 fallback_name: str = "عضو الكلان",
                                 duration_key: str = "permanent"):
        """يرسم بطاقة دعوة شخصية فخمة (920×320 PNG) مصممة خصيصًا حسب رتبة العضو الداعي."""
        from PIL import Image, ImageDraw
        meta = C.INVITE_TIERS.get(tier_key, C.INVITE_TIERS["member"])
        accent = meta["rgb"]
        accent2 = meta["accent2"]
        W, H = 920, 320

        # خلفية سينمائية ملونة بدرجة الرتبة
        img = runtime._make_fire_backdrop(W, H, tint=accent, darken=0.52, logo_watermark=False)
        d = ImageDraw.Draw(img)

        # شرائط نيون علوية وسفلية + إطار مزدوج فاخر بلون الرتبة
        d.rounded_rectangle([26, 6, W - 26, 12], radius=3, fill=(*accent, 250))
        d.rounded_rectangle([26, H - 12, W - 26, H - 6], radius=3, fill=(*accent2, 240))
        d.rounded_rectangle([8, 8, W - 8, H - 8], radius=24, outline=(*accent, 220), width=3)
        d.rounded_rectangle([16, 16, W - 16, H - 16], radius=18, outline=(*accent2, 85), width=1)

        # لوحة زجاجية داكنة للنصوص على اليسار/المنتصف
        d.rounded_rectangle([28, 28, 646, H - 28], radius=18,
                            fill=(10, 9, 18, 192), outline=(*accent, 130), width=2)

        # شعار CB الرسمي في الزاوية اليسرى العليا
        lg_src = runtime._get_cached_image("cb_logo")
        if lg_src is not None:
            try:
                lh = 76
                lw = int(lg_src.width * (lh / max(lg_src.height, 1)))
                with lg_src.resize((lw, lh), Image.Resampling.LANCZOS) as logo:
                    img.alpha_composite(logo, (44, 38))
            except Exception:
                log.exception("Community operation failed")

        # شارة الرتبة العلوية (مثل ROYAL FOUNDER / STREAMER VIP / ROYAL ROSE / EXCLUSIVE VIP)
        d.rounded_rectangle([136, 46, 624, 88], radius=21,
                            fill=(24, 20, 36, 238), outline=(*accent, 240), width=2)
        d.ellipse([152, 60, 166, 74], fill=(*accent, 255))
        runtime._draw_smart_text(d, meta.get("badge_ar", meta["badge_en"]), 390, 67, max_w=430, base_size=18, min_size=12,
                         fill=(*accent2, 255), anchor="mm", shadow=False, bold=True)

        # سطر "SPECIAL INVITATION FROM"
        runtime._draw_smart_text(d, "دعوة شخصية خاصة من", 338, 114, max_w=580,
                         base_size=14, min_size=11, fill=(210, 218, 236, 225),
                         anchor="mm", shadow=False, bold=True)

        # اسم العضو الداعي بخط عريض وواضح
        clean_name = (display_name or fallback_name or "عضو الكلان").strip()[:26]
        runtime._draw_smart_text(d, clean_name, 338, 162, max_w=570,
                         base_size=42, min_size=22, fill=(255, 255, 255, 255),
                         anchor="mm", shadow=True, bold=True)

        # شريط فاصل مضيء صغير
        d.rounded_rectangle([140, 196, 536, 200], radius=2, fill=(*accent, 220))

        # شارة كود الدعوة + عدّاد الدعوات أسفل اللوحة
        d.rounded_rectangle([46, 210, 412, 260], radius=14,
                            fill=(18, 16, 28, 235), outline=(*accent, 195), width=2)
        runtime._draw_smart_text(d, f"https://discord.gg/{code}", 229, 235, max_w=346,
                         base_size=19, min_size=13, fill=(*accent2, 255),
                         anchor="mm", shadow=False, bold=True)

        d.rounded_rectangle([424, 210, 624, 260], radius=14,
                            fill=(24, 18, 38, 238), outline=(*accent, 240), width=2)
        runtime._draw_smart_text(d, f"الدعوات: {real_joins}", 524, 235, max_w=180,
                         base_size=19, min_size=13, fill=(255, 255, 255, 255),
                         anchor="mm", shadow=True, bold=True)

        # صلاحية الرابط المحددة تظهر على الصورة نفسها؛ الافتراضي دائم بلا انتهاء.
        duration_badge = C.INVITE_DURATION_OPTIONS.get(
            duration_key, C.INVITE_DURATION_OPTIONS["permanent"])[5]
        runtime._draw_smart_text(d, duration_badge, 335, 277, max_w=570,
                         base_size=12, min_size=9, fill=(205, 218, 235, 210),
                         anchor="mm", shadow=False, bold=True)

        # أفاتار العضو داخل حلقتين مضيئتين على اليمين
        acx, acy, diam = 782, 146, 188
        r = diam // 2
        d.ellipse([acx - r - 18, acy - r - 18, acx + r + 18, acy + r + 18],
                  outline=(*accent, 80), width=6)
        d.ellipse([acx - r - 9, acy - r - 9, acx + r + 9, acy + r + 9],
                  outline=(*accent2, 240), width=4)
        pasted = False
        if av_bytes:
            try:
                image_resources.paste_circular_avatar(img, av_bytes, (acx - r, acy - r), diam)
                pasted = True
            except Exception:
                log.exception("Community operation failed")
        if not pasted and lg_src is not None:
            try:
                with lg_src.resize((diam - 14, diam - 14), Image.Resampling.LANCZOS) as logo:
                    img.alpha_composite(logo, (acx - (diam - 14) // 2, acy - (diam - 14) // 2))
            except Exception:
                log.exception("Community operation failed")

        # بادج الرتبة الإنجليزي أسفل الأفاتار
        d.rounded_rectangle([684, 254, 880, 290], radius=16,
                            fill=(14, 12, 24, 240), outline=(*accent, 230), width=2)
        runtime._draw_smart_text(d, meta.get("label_ar", meta["label_en"]), 782, 272, max_w=178,
                         base_size=14, min_size=10, fill=(*accent2, 255),
                         anchor="mm", shadow=False, bold=True)

        try:
            return image_resources.encode_rgb_png(img)
        finally:
            img.close()


    async def make_invite_card(member: discord.Member, tier_key: str, code: str,
                               real_joins: int = 0, total_joins: int = 0,
                               duration_key: str = "permanent") -> runtime.io.BytesIO | None:
        av_bytes = await runtime._fetch_avatar_safe(member, max_sec=3.5)
        return await runtime._render_card_in_worker(
            runtime._render_invite_card_sync, member.display_name, av_bytes,
            tier_key, code, real_joins, total_joins, member.name, duration_key)


    def _welcome_static_panel_embed() -> discord.Embed:
        embed = discord.Embed(
            title="🎉 أهلًا بك في بيت الإخوة",
            description=C.welcome_text("@everyone"),
            color=0xFF8C2A)
        return C.bidi_fix_embed(embed)


    async def send_rank_help_ephemeral(interaction: discord.Interaction):
        """يرسل دليل الأوامر الذكي حسب رتبة المستخدم في رسالة مخفية له لوحده."""
        emb = runtime._build_rank_help_embed(interaction.user, "all")
        await interaction.response.send_message(
            embed=emb, view=runtime.RankHelpView(interaction.user, "all"), ephemeral=True)


    def _command_mention(name: str) -> str:
        """مينشن أمر سلاش قابل للضغط (يفتح الأمر مباشرة) إن كان مُزامَنًا؛ وإلا الكود النصي.

        يُستخدم في الواجهات الثابتة لتوجيه الأعضاء للأوامر اللي تحتاج مدخلات
        (سهرات/تزكيات/هدايا) بنفس نمط واجهات TempVoice — بدون رسايل دائمة إضافية.
        """
        try:
            cmd = runtime.bot.tree.get_command(name)
            cid = getattr(cmd, "command_id", None)
            if cmd is not None and cid:
                return f"</{cmd.qualified_name}:{cid}>"
        except Exception:
            pass
        return f"`/{name}`"


    async def send_invite_card_ephemeral(interaction: discord.Interaction):
        """بطاقة دعوة العضو الخاصة — نفس مسار زر البوابة بالضبط (cooldown + ephemeral)."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        wait = runtime._invite_btn_cd(interaction.guild.id, interaction.user.id, 5.0, action="mine")
        if wait > 0:
            return await interaction.response.send_message(
                f"⏳ انتظر {wait}ث قبل المحاولة مرة أخرى.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        row, err = await runtime._ensure_personal_invite(interaction.guild, interaction.user)
        if err or row is None:
            return await interaction.followup.send(err or "❌ تعذر إنشاء رابط الدعوة.", ephemeral=True)
        tier = runtime._invite_tier_for_member(interaction.guild, interaction.user)
        meta = C.INVITE_TIERS.get(tier, C.INVITE_TIERS["member"])
        header = (
            f"🔒 **هذه بطاقتك الخاصة — لا تظهر لبقية الأعضاء.** ({meta['emoji']} {meta['label_ar']})\n"
            "♾️ رابط دائم بلا انتهاء واستخدامات غير محدودة؛ يمكنك تغيير اللغة أو المدة من الأزرار.\n"
            f"📊 إحصاءاتك: ✅ فعلي `{row['real_joins']}` • 📥 إجمالي `{row['total_joins']}` • 🚪 غادر `{row['left_joins']}`"
        )
        await runtime._send_private_invite_card(interaction, row, header_note=header)


    async def send_member_activities_card(interaction: discord.Interaction):
        """كارت الأنشطة السريعة: أوامر بمينشنات قابلة للضغط — ephemeral يختفي تلقائيًا."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        e = discord.Embed(
            title="🎯 نشاطات ولعب — أزرار أوامر جاهزة",
            description=(
                "**اضغط على اسم الأمر مباشرة** وسيُفتح لك جاهزًا — والنتيجة تظهر لك وحدك.\n"
                f"{_command_mention('squad')} — سجل لعبك الصوتي الخاص.\n"
                f"{_command_mention('when')} — انشر سهرة عامة (الأسماء مخفية).\n"
                f"{_command_mention('whenis')} — حوّل وقت مصر لتوقيتك المحلي.\n"
                f"{_command_mention('salute')} — تزكية شرف لزميل لعبت معه 15+ دقيقة.\n"
                f"{_command_mention('cosmetics')} — إطارات الملف والألقاب وحرس الستريك.\n"
                f"{_command_mention('creators')} — قنوات صنّاع المحتوى حسب المنصة.\n"
                f"{_command_mention('gift')} — إهداء نقاط XP لأخ في السيرفر (ضريبة 5%)."
            ),
            color=0x9B59B6)
        e.set_footer(text="ظاهر لك وحدك ويختفي تلقائيًا")
        await interaction.response.send_message(embed=e, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


    class MemberQuickGuideView(_SafeView):
        """واجهة الأعضاء الدائمة — أزرار تنفيذية بنتائج ephemeral (نمط واجهات التحكم الكاملة)."""
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="🧭 أوامري حسب رتبتي", style=discord.ButtonStyle.primary, custom_id="mqg_rank_help")
        async def btn_help(self, interaction: discord.Interaction, button: discord.ui.Button):
            await runtime.send_rank_help_ephemeral(interaction)

        @discord.ui.button(label="🪪 بطاقتي", style=discord.ButtonStyle.success, custom_id="mqg_profile")
        async def btn_profile(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            await runtime.profile_cmd.callback(interaction)

        @discord.ui.button(label="📈 مستواي الآن", style=discord.ButtonStyle.success, custom_id="mqg_my_level")
        async def btn_level(self, interaction: discord.Interaction, button: discord.ui.Button):
            await runtime.send_quick_level_ephemeral(interaction)

        @discord.ui.button(label="🎁 مهامي اليومية", style=discord.ButtonStyle.secondary, custom_id="mqg_quests")
        async def btn_quests(self, interaction: discord.Interaction, button: discord.ui.Button):
            await runtime.F.send_quests_ephemeral(interaction)

        @discord.ui.button(label="🏆 ترتيبي الخاص", style=discord.ButtonStyle.secondary, custom_id="mqg_top")
        async def btn_top(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None:
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            await interaction.response.send_message(
                embed=runtime._build_leaderboard_embed(interaction.guild_id, "all", interaction.user.id),
                view=runtime.LeaderboardView(interaction.guild_id, interaction.user.id, active="all"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🎁 المكافأة اليومية", style=discord.ButtonStyle.success, custom_id="mqg_daily", row=1)
        async def btn_daily(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            await runtime.daily_cmd.callback(interaction)

        @discord.ui.button(label="🎟️ دعوتي", style=discord.ButtonStyle.primary, custom_id="mqg_invites", row=1)
        async def btn_invites(self, interaction: discord.Interaction, button: discord.ui.Button):
            await send_invite_card_ephemeral(interaction)

        @discord.ui.button(label="🎯 نشاطات ولعب", style=discord.ButtonStyle.secondary, custom_id="mqg_activities", row=1)
        async def btn_activities(self, interaction: discord.Interaction, button: discord.ui.Button):
            await send_member_activities_card(interaction)


    class LevelUpQuickView(_SafeView):
        """أزرار واجهة الترقيات — تنفيذ مباشر بنتائج ephemeral لروم الترقيات."""
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="📈 مستواي الآن", style=discord.ButtonStyle.success, custom_id="lvl_my_level")
        async def btn_level(self, interaction: discord.Interaction, button: discord.ui.Button):
            await runtime.send_quick_level_ephemeral(interaction)

        @discord.ui.button(label="🏆 ترتيبي الخاص", style=discord.ButtonStyle.secondary, custom_id="lvl_top")
        async def btn_top(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None:
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            await interaction.response.send_message(
                embed=runtime._build_leaderboard_embed(interaction.guild_id, "all", interaction.user.id),
                view=runtime.LeaderboardView(interaction.guild_id, interaction.user.id, active="all"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🪪 بطاقتي", style=discord.ButtonStyle.primary, custom_id="lvl_profile", row=1)
        async def btn_profile(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            await runtime.profile_cmd.callback(interaction)

        @discord.ui.button(label="🎁 المكافأة اليومية", style=discord.ButtonStyle.success, custom_id="lvl_daily", row=1)
        async def btn_daily(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            await runtime.daily_cmd.callback(interaction)

        @discord.ui.button(label="🎯 مهامي اليومية", style=discord.ButtonStyle.secondary, custom_id="lvl_quests", row=1)
        async def btn_quests(self, interaction: discord.Interaction, button: discord.ui.Button):
            await runtime.F.send_quests_ephemeral(interaction)


    def _commands_guide_embed() -> discord.Embed:
        """واجهة الأعضاء الثابتة في قناة الأوامر — نمط لوحات التحكم الكاملة (عربي)."""
        e = discord.Embed(
            title="⌨️ واجهة الأعضاء",
            description=(
                f"{C.panel_rule()}\n"
                "اضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.\n"
                "مركز التحكم الشخصي: كل اختصاراتك في مكان واحد.\n\n"
                f"{C.panel_section('اختصاراتك اليومية')}\n"
                + C.panel_steps([
                    "**أوامري** — دليل ذكي يعرض المتاح لرتبتك فقط.",
                    "**بطاقتي** — بطاقة مستواك وبياناتك الشخصية.",
                    "**مستواي الآن** — خبرتك وسلسلة حضورك في لحظة.",
                    "**مهامي اليومية** — مهامك ومكافآتها.",
                    "**ترتيبي الخاص** — موقعك في السيرفر.",
                    "**المكافأة اليومية** — استلام متصاعد كل يوم.",
                    "**دعوتي** — رابط دعوتك وإحصاءاتها لك وحدك.",
                    "**نشاطات ولعب** — سجل اللعب والسهرات والتزكيات بأوامر جاهزة للضغط.",
                ])
            ),
            color=C.PANEL_COLORS["info"])
        e.set_footer(text=C.panel_footer("اضغط الأزرار تحت لاستخدام الواجهة"))
        return C.bidi_fix_embed(e)


    def _staff_security_matrix_embed() -> discord.Embed:
        """دليل موجز لصلاحيات الإدارة والحماية، مع فصل الشرح عن أسماء الأوامر (عربي)."""
        return discord.Embed(
            title="🛡️ صلاحيات الإدارة والحماية",
            description=(
                "**المؤسس — المستوى 5**\n"
                "صلاحيات المالك وأوامر الإعداد والصيانة الكاملة.\n"
                "`/setup` • `/wipe` • `/fixperms` (التحديث الذاتي معطّل للمراجعة)\n\n"
                "**الإدارة العليا — المستوى 4**\n"
                "أوامر الإدارة المسجّلة فقط؛ لا يمكن حذف السيرفر أو تعديل الرتب الأعلى.\n"
                "`/update` • `/announce` • `/ban` • `/raidmode` • `/mvp` • `/health`\n\n"
                "**المشرف — المستوى 3**\n"
                "إدارة يومية محدودة، مثل التحذير والكتم والطرد وإدارة رومات اللعب والستريمرز.\n"
                "`/kick` • `/mute` • `/warn` • `/clearwarn` • `/clear` • `/lock` • `/slowmode` • `/streamer-admin`\n\n"
                "**الدعم الفني — المستوى 2**\n"
                "مساعدة الأعضاء وإدارة التذاكر، دون صلاحية الحظر أو تعديل القنوات والرتب.\n\n"
                "**الحماية التلقائية**\n"
                f"• تغييرات البنية: تنبيه عند {C.ANTINUKE_OPS} عمليات خلال {C.ANTINUKE_WINDOW} ثانية.\n"
                f"• الطرد أو الحظر الجماعي: تنبيه عند {C.ANTINUKE_MOD_OPS} عمليات خلال {C.ANTINUKE_MOD_WINDOW} ثانية.\n"
                f"• عند تجاوز الحد، تُسحب رتب الفاعل ويُطبّق كتم {C.NUKE_TIMEOUT_DAYS} أيام ويُنبّه المالك."
            ),
            color=0xE74C3C)


    class _AnnounceQuickModal(runtime._SafeModal, title="📣 إعلان رسمي"):
        """مودال الإعلان السريع — يستدعي نفس دالة /announce الرسمية (مصدر واحد للحقيقة)."""

        announce_text = discord.ui.Label(text="نص الإعلان", component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph, required=True, max_length=3900))
        event_time = discord.ui.Label(text="وقت الإيفنت (اختياري): 2026-12-20 21:00 بتوقيت مصر", component=discord.ui.TextInput(
            style=discord.TextStyle.short, required=False, max_length=32))

        async def on_submit(self, interaction: discord.Interaction):
            await runtime.announce_cmd.callback(
                interaction, str(self.announce_text.component.value).strip(),
                str(self.event_time.component.value).strip() or None)


    class _MVPQuickView(_SafeView):
        """معاينة MVP الأسبوعي/الشهري — نفس دالة /mvp بنشر=False (معاينة ephemeral)."""
        def __init__(self):
            super().__init__(timeout=120)

        @discord.ui.button(label="⭐ نجم الأسبوع", style=discord.ButtonStyle.primary)
        async def weekly(self, interaction: discord.Interaction, button: discord.ui.Button):
            await runtime.mvp_cmd.callback(
                interaction, app_commands.Choice(name="⭐ نجم الأسبوع", value="weekly"), False)

        @discord.ui.button(label="♛ نجم الشهر", style=discord.ButtonStyle.secondary)
        async def monthly(self, interaction: discord.Interaction, button: discord.ui.Button):
            await runtime.mvp_cmd.callback(
                interaction, app_commands.Choice(name="♛ نجم الشهر", value="monthly"), False)


    class _RaidModeQuickView(_SafeView):
        """وضع الطوارئ من اللوحة: الحالة الحالية + تفعيل/إنهاء بتأكيد — نفس مسار /raidmode."""
        def __init__(self):
            super().__init__(timeout=180)

        @discord.ui.button(label="🚨 تفعيل الطوارئ", style=discord.ButtonStyle.danger)
        async def start_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.defer(ephemeral=True)
            status = await runtime.start_lockdown(
                interaction.guild, "manual",
                f"🚨 **طوارئ يدوي** — تفعيل بواسطة {interaction.user.mention}")
            if status == "ok":
                text = "🚨 تم تطبيق وضع الطوارئ على القنوات المحددة.."
            elif status == "already":
                text = "ℹ️ وضع الطوارئ مسجل بالفعل؛ راجع حالة القنوات.."
            else:
                text = "⚠️ تطبيق الطوارئ جزئي أو غير مؤكد؛ راجع القنوات والسجل.."
            await interaction.followup.send(text, ephemeral=True)

        @discord.ui.button(label="🔓 إنهاء الطوارئ", style=discord.ButtonStyle.success)
        async def end_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.defer(ephemeral=True)
            status = await runtime.end_lockdown(interaction.guild, str(interaction.user.mention))
            if status == "ok":
                text = "🔓 تم فك الطوارئ."
            elif status == "partial":
                text = ("⚠️ في رومات فشل استرجاع صلاحياتها — الطوارئ لسه مفعّلة؛ "
                        "راجع القنوات والسجل قبل إعادة المحاولة.")
            else:
                text = "مفيش طوارئ شغّال."
            await interaction.followup.send(text, ephemeral=True)


    class StaffOpsGuideView(_SafeView):
        """واجهة غرفة العمليات الدائمة — أزرار تنفيذية للإدارة + قسم المؤسس (كل النتائج ephemeral)."""
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="🧭 أوامري الإدارية", style=discord.ButtonStyle.primary, custom_id="ops_my_cmds")
        async def btn_ops_cmds(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 2:
                return await interaction.response.send_message("❌ اللوحة دي لفريق الإدارة فقط.", ephemeral=True)
            await runtime.send_rank_help_ephemeral(interaction)

        @discord.ui.button(label="🛡️ الصلاحيات والحماية", style=discord.ButtonStyle.danger, custom_id="ops_matrix")
        async def btn_ops_matrix(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 2:
                return await interaction.response.send_message("❌ اللوحة دي لفريق الإدارة فقط.", ephemeral=True)
            await interaction.response.send_message(embed=runtime._staff_security_matrix_embed(), ephemeral=True)

        @discord.ui.button(label="📋 دليل الرتب", style=discord.ButtonStyle.secondary, custom_id="ops_ranks")
        async def btn_ops_ranks(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 2:
                return await interaction.response.send_message("❌ اللوحة دي لفريق الإدارة فقط.", ephemeral=True)
            e = discord.Embed(
                title="📋 أوامر كل رتبة إدارية بالتفصيل",
                description=(
                    "**🎧 الدعم الفني (L2):**\n"
                    "`/warn` • `/warnings` • `/mute` • `/unmute` • `/lock` • `/unlock` • `/slowmode`\n\n"
                    "**🛡️ المشرف (L3):**\n"
                    "كل أوامر الدعم + `/clear` • `/clearwarn` • `/kick` • `/giverank` • `/takerank` • `/streamer-admin add/remove` • `/managerooms`\n\n"
                    "**⚔️ رئيس الإدارة والنائب (L4):**\n"
                    "كل أوامر المشرف + `/ban` • `/announce` • `/mvp` • `/raidmode` • `/update` • `/health` • `/testwelcome`\n\n"
                    "**👑 المؤسس / المالك (L5):**\n"
                    "كل الأوامر + `/setup` • `/wipe` • `/fixperms` (التحديث الذاتي معطّل للمراجعة)"
                ),
                color=0xF1C40F)
            await interaction.response.send_message(embed=e, ephemeral=True)

        @discord.ui.button(label="📊 فحص الصحة", style=discord.ButtonStyle.secondary, custom_id="ops_health", row=1)
        async def btn_health(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 4:
                return await interaction.response.send_message(
                    "❌ فحص الصحة للإدارة العليا (L4+).", ephemeral=True)
            await runtime.health_cmd.callback(interaction)

        @discord.ui.button(label="📣 إعلان", style=discord.ButtonStyle.primary, custom_id="ops_announce", row=1)
        async def btn_announce(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 4:
                return await interaction.response.send_message(
                    "❌ الإعلانات للإدارة العليا (L4+).", ephemeral=True)
            await interaction.response.send_modal(_AnnounceQuickModal())

        @discord.ui.button(label="⭐ نجم الفترة", style=discord.ButtonStyle.success, custom_id="ops_mvp", row=1)
        async def btn_mvp(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 4:
                return await interaction.response.send_message(
                    "❌ بطاقة MVP للإدارة العليا (L4+).", ephemeral=True)
            await interaction.response.send_message(
                "⭐ اختار الفترة — المعاينة تظهر لك وحدك قبل النشر:",
                view=_MVPQuickView(), ephemeral=True)

        @discord.ui.button(label="🚨 وضع الطوارئ", style=discord.ButtonStyle.danger, custom_id="ops_raidmode", row=2)
        async def btn_raidmode(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 4:
                return await interaction.response.send_message(
                    "❌ وضع الطوارئ للإدارة العليا (L4+).", ephemeral=True)
            ld = runtime.get_cfg(interaction.guild_id).get("lockdown", {})
            state = "🚨 **مفعّل**" if ld.get("active") else "🔓 غير مفعّل"
            e = discord.Embed(
                title="🚨 وضع الطوارئ",
                description=(
                    f"**الحالة الآن:** {state}\n\n"
                    "**التفعيل** يقفل إرسال الرسايل في القنوات العامة ويخلي الدخول مقفول أثناء الغزو.\n"
                    "**الإنهاء** يرجّع الصلاحيات كما كانت — لو في رومات فشل استرجاعها هتتنبه وتتصلح بإعادة المحاولة."
                ),
                color=0xE74C3C)
            await interaction.response.send_message(embed=e, view=_RaidModeQuickView(), ephemeral=True)

        @discord.ui.button(label="👑 أدوات المؤسس", style=discord.ButtonStyle.secondary, custom_id="ops_owner", row=2)
        async def btn_owner(self, interaction: discord.Interaction, button: discord.ui.Button):
            if runtime.staff_level(interaction.user) < 5:
                return await interaction.response.send_message(
                    "❌ الأدوات دي للمؤسس/المالك فقط (L5).", ephemeral=True)
            e = discord.Embed(
                title="👑 أدوات المؤسس",
                description=(
                    "**اضغط اسم الأمر مباشرة لفتحه جاهزًا** — كل النتائج تظهر لك وحدك.\n"
                    f"{_command_mention('setup')} — بناء/فحص بنية السيرفر الكاملة (معاينة ثم تأكيد).\n"
                    f"{_command_mention('update')} — تحديثات البوت (استخدم `full_repair` بعد الإعداد).\n"
                    f"{_command_mention('panel_publish')} — نشر/اعتماد اللوحات الثابتة بعد الإعداد.\n"
                    f"{_command_mention('panel_audit')} — فحص سلامة كل اللوحات المنشورة.\n"
                    f"{_command_mention('fixperms')} — إصلاح صلاحيات القنوات والرتب.\n"
                    f"{_command_mention('wipe')} — مسح كامل (يتطلب تأكيد مزدوج).\n\n"
                    "🔒 التحديث الذاتي معطّل للمراجعة • النسخ الاحتياطي على القرص معطّل (صفر قرص)."
                ),
                color=0xF1C40F)
            e.set_footer(text="المستوى 5 فقط — يظهر لك وحدك")
            await interaction.response.send_message(embed=e, ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())


    def _staff_ops_guide_embed() -> discord.Embed:
        """واجهة غرفة العمليات الثابتة: أزرار تنفيذية للإدارة والمؤسس (عربي)."""
        e = discord.Embed(
            title="🔐 واجهة الإدارة",
            description=(
                f"{C.panel_rule()}\n"
                "اضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.\n"
                "غرفة عمليات البيت: كل عملية حساسة تُسجّل تلقائيًا.\n\n"
                f"{C.panel_section('أدوات الإدارة')}\n"
                + C.panel_steps([
                    "**أوامري الإدارية** — دليل أوامر رتبتك بالضبط.",
                    "**الصلاحيات والحماية** — مصفوفة الحدود الأمنية والسلّم الإداري.",
                    "**دليل الرتب** — تفصيل أوامر كل مستوى (L2 ← L5).",
                    "**فحص الصحة** — الذاكرة والمهام وقاعدة البيانات والتحديث (L4+).",
                    "**إعلان** — إعلان رسمي + إيفنت اختياري عبر مودال (L4+).",
                    "**MVP** — معاينة نجم الأسبوع/الشهر قبل النشر (L4+).",
                    "**وضع الطوارئ** — حالة القفل وتفعيل/إنهاء فوري (L4+).",
                    "**أدوات المؤسس** — setup/panel_publish/fixperms/wipe (L5).",
                ])
            ),
            color=C.PANEL_COLORS["warning"])
        e.set_footer(text=C.panel_footer("كل عملية إدارية حساسة تُسجّل تلقائيًا"))
        return C.bidi_fix_embed(e)


    def _levelup_guide_embed() -> discord.Embed:
        """واجهة الترقيات الثابتة: أزرار تنفيذية لكل ما يخص الخبرة (عربي)."""
        e = discord.Embed(
            title="⭐ واجهة المستويات",
            description=(
                f"{C.panel_rule()}\n"
                "اضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.\n"
                "تدرّجك في البيت كله محسوب هنا.\n\n"
                f"{C.panel_section('اختصارات الخبرة')}\n"
                + C.panel_steps([
                    "**مستواي الآن** — خبرتك وسلسلة حضورك في لحظة.",
                    "**ترتيبي الخاص** — موقعك في السيرفر (كل الأوقات/الشهر/الأسبوع).",
                    "**بطاقتي** — بطاقة بياناتك الشخصية كاملة.",
                    "**المكافأة اليومية** — استلام متصاعد يكبر كل يوم.",
                    "**مهامي اليومية** — مهام سريعة بمكافآت XP.",
                ])
                + f"\n{C.panel_section('إزاي تكسب خبرة؟')}\n"
                + C.panel_bullets([
                    "تفاعل في القنوات، وشارك في الأنشطة، وكمّل مهامك اليومية.",
                    f"سلّم الترقية:\n{runtime._progression_thresholds_text()}",
                ])
            ),
            color=C.PANEL_COLORS["orange"])
        e.set_footer(text=C.panel_footer("اضغط الأزرار تحت لاستخدام الواجهة"))
        return C.bidi_fix_embed(e)


    @app_commands.command(name="help", description="🧭 دليل أوامرك الذكي — يعرض فقط الأوامر والاختصارات المتاحة لرتبتك")
    async def help_cmd(interaction: discord.Interaction):
        await runtime.send_rank_help_ephemeral(interaction)


    def _is_allowed_media_url(content: str) -> bool:
        """يتحقق عبر urlparse(url).hostname الفعلي أن كل الروابط في الرسالة تنتمي
        لدومينات الصور/الفيديو/اللقطات الموثوقة فقط (لا يمكن تمرير youtube.com داخل رابط مشبوه
        ولا تهريب رابط سبام بجانب رابط يوتيوب في نفس الرسالة)."""
        from urllib.parse import urlparse
        urls = runtime.MEDIA_RX.findall(content or "")
        if not urls:
            return False
        for raw in urls:
            try:
                u = urlparse(raw)
                if u.scheme.lower() not in ("http", "https"):
                    return False
                host = (u.hostname or "").lower().strip(".")
                if not host:
                    return False
                if not any(host == d or host.endswith("." + d) for d in C.MEDIA_ALLOWED_DOMAINS):
                    return False
            except Exception:  # noqa: BLE001 - preserve existing fallback
                return False
        return True


    async def handle_suggestions(message: discord.Message) -> bool:
        """أي رسالة في الاقتراحات → كارت تصويت + ثريد نقاش تلقائي."""
        if C.normalize_discord_name(message.channel.name) != C.normalize_discord_name(C.SUGGESTIONS_CHANNEL):
            return False
        if not message.content or message.author.bot:
            return True  # متجاهَلة
        card = runtime.suggest_card_embed(message)
        # H18: بننشر الكارت الأول — لو النشر فشل بنسيب رسالة العضو عشان الاقتراح ما يضيعش،
        # ومسح الرسالة الأصلية بيحصل بس بعد ما ينجح نشر الكارت.
        try:
            sent = await message.channel.send(embed=card, view=runtime.SuggestionView())
        except Exception:  # noqa: BLE001 - preserve existing fallback
            log.exception("Community operation failed")
            return True
        try:
            await message.delete()
        except Exception:
            log.exception("Community operation failed")
        # L12: upsert محافظ على الأصوات — INSERT OR REPLACE كان بيمسح أصوات الاقتراح لو اتسجل تاني،
        # فبنستخدم ON CONFLICT DO UPDATE ما بيلمسش أعمدة status/up_votes/down_votes/thread_id.

        def _save_suggestion(db):
            db.execute(
                "INSERT INTO suggestions (guild_id, message_id, author_id) VALUES (?,?,?) "
                "ON CONFLICT(guild_id, message_id) DO UPDATE SET author_id=excluded.author_id",
                (message.guild.id, sent.id, message.author.id))
            db.commit()

        await runtime.connection.run_serialized_async(runtime._db, _save_suggestion)
        # فتح ثريد نقاش أوتوماتيك (L12: الاسم من نص عضو — تهريب + طي الأسطر + قص ≤90 حرف)
        try:
            th_name = f"نقاش: {_safe_external_text(message.content, limit=SUGGESTION_THREAD_MAX, collapse=True)}"
            th = await sent.create_thread(name=th_name, auto_archive_duration=1440)
            # I9: حفظ معرّف الثريد في صف الاقتراح بعد نجاح الإنشاء
            try:
                def _save_thread_id(db):
                    db.execute(
                        "UPDATE suggestions SET thread_id=? WHERE guild_id=? AND message_id=?",
                        (th.id, message.guild.id, sent.id))
                    db.commit()

                await runtime.connection.run_serialized_async(runtime._db, _save_thread_id)
            except sqlite3.Error:
                log.exception("Community operation failed")
            # L12: النشر في الثريد بدون أي منشن مفتوح (users/roles/everyone كلها مغلقة)
            await th.send(f"💬 اتناقشوا في الاقتراح ده — صاحبه {message.author.mention}.",
                          allowed_mentions=discord.AllowedMentions(
                              users=False, roles=False, everyone=False))
        except Exception:
            log.exception("Community operation failed")
        return True


    def _invite_btn_cd(guild_id: int, user_id: int, sec: float = 5.0, action: str = "any") -> float:
        now = runtime.time.time()
        key = (guild_id, user_id, action)
        last = runtime._INV_BTN_CD.get(key, 0.0)
        if now - last < sec:
            return round(sec - (now - last), 1)
        runtime_cache.bounded_store(runtime._INV_BTN_CD, key, now, max_entries=512)
        return 0.0


    def _invite_tier_for_member(guild: discord.Guild, member: discord.Member | discord.abc.User | None) -> str:
        """يحدد فئة وتصميم بطاقة الدعوة حسب أعلى رتبة يملكها العضو في السيرفر."""
        if member is None or getattr(member, "bot", False):
            return "member"
        if member.id in C.OWNER_IDS or member.id == guild.owner_id:
            return "founder"
        m = member if isinstance(member, discord.Member) else guild.get_member(member.id)
        if m is None:
            return "member"
        fr = runtime._trusted_staff_role(guild, C.FOUNDER_ROLE)
        if fr and fr in m.roles:
            return "founder"
        if runtime.staff_level(m) >= 2:
            return "staff"
        is_st = runtime._db.execute(
            "SELECT 1 FROM streamers WHERE guild_id=? AND user_id=?",
            (guild.id, m.id)).fetchone()
        sr = runtime.get_role(guild, C.STREAMER_ROLE)
        if is_st or (sr and sr in m.roles):
            return "streamer"
        for r_const, t_key in (
            (C.VIP_ROLE, "vip"),
            (C.PRINCESS_ROLE, "ladies"),
            (C.CLAN_ROLE, "clan"),
            (C.LEGEND_ROLE, "legend"),
            (C.BROTHER_ROLE, "brother"),
            (C.VETERAN_ROLE, "brother"),
            (C.ACTIVE_ROLE, "brother"),
        ):
            r = runtime.get_role(guild, r_const)
            if r and r in m.roles:
                return t_key
        return "member"


    def _get_personal_invite_row(guild_id: int, user_id: int) -> dict | None:
        row = runtime._db.execute(
            "SELECT guild_id, user_id, code, message_id, channel_id, tier, "
            "total_joins, real_joins, left_joins, fake_joins, milestone_awarded, created_at, updated_at "
            "FROM personal_invites WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)).fetchone()
        if not row:
            return None
        keys = ("guild_id", "user_id", "code", "message_id", "channel_id", "tier",
                "total_joins", "real_joins", "left_joins", "fake_joins",
                "milestone_awarded", "created_at", "updated_at")
        return dict(zip(keys, row, strict=False))


    def _record_invite_card_pointer(guild_id: int, user_id: int, message_id: int, channel_id: int) -> None:
        """L14: كتابة معرّف رسالة بطاقة الدعوة الشخصية وقناتها في personal_invites
        بعد نجاح إرسال/تحديث البطاقة — الأعمدة دي كانت مش بتتكتب أبدًا."""
        try:
            runtime._db.execute(
                "UPDATE personal_invites SET message_id=?, channel_id=?, updated_at=? "
                "WHERE guild_id=? AND user_id=?",
                (int(message_id or 0), int(channel_id or 0), runtime.time.time(), guild_id, user_id))
            runtime._db.commit()
        except sqlite3.Error:
            log.exception("Community operation failed")


    def _invite_target_channel(guild: discord.Guild) -> discord.TextChannel | None:
        # توجيه الداخلين من رابط الدعوة مباشرة إلى القوانين/التفعيل (القناتين الوحيدتين الظاهرتين للغرباء!)
        for nm in (C.CH_RULES, C.CH_VERIFY, C.CH_WELCOME, C.CH_CHAT):
            ch = runtime.find_text_channel(guild, nm)
            if ch is not None and ch.permissions_for(guild.me).create_instant_invite:
                return ch
        for ch in guild.text_channels:
            if ch.permissions_for(guild.me).create_instant_invite:
                return ch
        return None


    async def _ensure_personal_invite(guild: discord.Guild, member: discord.Member) -> tuple[dict | None, str | None]:
        """يجلب أو ينشئ رابط دعوة دائم خاص بالعضو ويحفظه في SQLite و invite_cache."""
        tier = runtime._invite_tier_for_member(guild, member)
        existing = runtime._get_personal_invite_row(guild.id, member.id)
        now = runtime.time.time()

        # التحقق من صلاحية الرابط المحفوظ حاليًا في ديسكورد
        active_codes: dict[str, discord.Invite] = {}
        try:
            for inv in await guild.invites():
                active_codes[inv.code] = inv
        except Exception:
            # H19: لو فشلت قراءة الدعوات بنبطل مسار الإنشاء كله — إنشاء رابط جديد
            # وإحنا مش عارفين حالة الأكواد النشطة بيقود لروابط دائمة تتراكم وتبقى غير قابلة للاسترجاع.
            log.exception("Community operation failed")
            return None, "⚠️ تعذر قراءة الدعوات الحالية — جرب تاني بعد شوية"

        # H19: لو الرابط المحفوظ لسه شغال بس مش دائم (ترقية مدة) بنقلب القديم
        # بعد نجاح إنشاء الجديد؛ فشل السحب بيتسجل وما يمنعش الترقية.
        stale_invite: discord.Invite | None = None

        if existing and existing["code"] in active_codes:
            cur_inv = active_codes[existing["code"]]
            # نتحقق أن الرابط الشخصي المحفوظ دائم فعلًا (لا ينتهي وبلا حد استخدامات)؛
            # لو كان رابطًا قديمًا مؤقتًا أو محدودًا، نجدّده تلقائيًا برابط دائم لا ينتهي!
            is_permanent = (getattr(cur_inv, "max_age", 0) == 0 and getattr(cur_inv, "max_uses", 0) == 0)
            if is_permanent:
                if existing["tier"] != tier:
                    def _upgrade_tier(db):
                        db.execute(
                            "UPDATE personal_invites SET tier=?, updated_at=? WHERE guild_id=? AND user_id=?",
                            (tier, now, guild.id, member.id))
                        db.commit()

                    await runtime.connection.run_serialized_async(runtime._db, _upgrade_tier)
                    existing["tier"] = tier
                    existing["updated_at"] = now
                return existing, None
            stale_invite = cur_inv

        target = runtime._invite_target_channel(guild)
        if target is None:
            return None, "❌ لا توجد قناة متاحة لصلاحية إنشاء رابط الدعوة — تأكد من صلاحية «إنشاء دعوة» للبوت."
        try:
            inv = await target.create_invite(
                max_age=0, max_uses=0, temporary=False, unique=True,
                reason=f"Personal permanent invite for {member} ({member.id})")
        except Exception:
            log.exception("Unable to create personal invite")
            return None, "❌ تعذر إنشاء رابط الدعوة الشخصي؛ راجع الإدارة."

        old_total = existing["total_joins"] if existing else 0
        old_real = existing["real_joins"] if existing else 0
        old_left = existing["left_joins"] if existing else 0
        old_fake = existing["fake_joins"] if existing else 0
        old_msg = existing["message_id"] if existing else 0
        old_ch = existing["channel_id"] if existing else 0
        old_ms = existing["milestone_awarded"] if existing else 0
        old_cr = existing["created_at"] if (existing and existing["created_at"]) else now

        # استيراد أي دعوات سابقة مسجلة في invite_stats لأول مرة
        if existing is None:
            def _db_read_prev_1137(db):
                return db.execute(
                    "SELECT uses FROM invite_stats WHERE guild_id=? AND user_id=?",
                    (guild.id, member.id)).fetchone()
            prev = await runtime.connection.run_serialized_async(runtime._db, _db_read_prev_1137)
            if prev and prev[0] > 0:
                old_total = old_real = int(prev[0])

        # Keep the replacement and cache pointer in one rollback-safe transaction.
        # الكتابة كلها في ثريد عامل واحد — الصف والكاش يُحفظان أو يُتراجعان معًا
        # بدون أي حظر لحلقة الأحداث.
        def _replace_personal_invite(db):
            with db:
                saved = db.execute(
                    "INSERT INTO personal_invites "
                    "(guild_id, user_id, code, message_id, channel_id, tier, "
                    "total_joins, real_joins, left_joins, fake_joins, milestone_awarded, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(guild_id,user_id) DO UPDATE SET "
                    "code=excluded.code,tier=excluded.tier,updated_at=excluded.updated_at "
                    "WHERE personal_invites.code=?",
                    (guild.id, member.id, inv.code, old_msg, old_ch, tier,
                     old_total, old_real, old_left, old_fake, old_ms, old_cr, now,
                     existing["code"] if existing else None))
                if saved.rowcount != 1:
                    raise sqlite3.IntegrityError("Personal invite changed while creating replacement")
                db.execute(
                    "INSERT OR REPLACE INTO invite_cache (guild_id, code, uses, inviter_id) VALUES (?,?,?,?)",
                    (guild.id, inv.code, inv.uses or 0, member.id))

        await runtime.connection.run_serialized_async(runtime._db, _replace_personal_invite)
        # Revoke the old link only after the replacement is committed.
        if stale_invite is not None:
            try:
                await stale_invite.delete(
                    reason=f"ترقية رابط الدعوة الشخصي للعضو {member.id} إلى دائم")
            except Exception:
                log.warning("تعذر سحب رابط الدعوة القديم (%s) للعضو %s — سيُنسى تلقائيًا لما تنتهي صلاحيته",
                            getattr(stale_invite, "code", "?"), member.id)

        return runtime._get_personal_invite_row(guild.id, member.id), None


    async def _create_timed_personal_invite(
        guild: discord.Guild, member: discord.Member, duration_key: str = "permanent"
    ) -> tuple[str | None, str | None]:
        """ينشئ رابط دعوة بالمدة المختارة (والافتراضي دائمًا الرابط الشخصي الدائم لا ينتهي) ويسجّله باسم العضو في التتبع."""
        if duration_key == "permanent" or duration_key not in C.INVITE_DURATION_OPTIONS:
            row, err = await runtime._ensure_personal_invite(guild, member)
            return (row["code"], None) if (row and not err) else (None, err)
        max_age, max_uses = C.INVITE_DURATION_OPTIONS[duration_key][:2]
        target = runtime._invite_target_channel(guild)
        if target is None:
            return None, "❌ لا توجد قناة متاحة لصلاحية إنشاء رابط الدعوة."
        try:
            inv = await target.create_invite(
                max_age=max_age, max_uses=max_uses, temporary=False, unique=True,
                reason=f"Timed invite ({duration_key}) for {member} ({member.id})")
        except Exception:
            log.exception("Unable to create timed invite")
            return None, "❌ تعذر إنشاء رابط الدعوة المؤقت؛ راجع الإدارة."
        def _cache_timed_invite(db):
            db.execute(
                "INSERT OR REPLACE INTO invite_cache (guild_id, code, uses, inviter_id) VALUES (?,?,?,?)",
                (guild.id, inv.code, inv.uses or 0, member.id))
            db.commit()

        await runtime.connection.run_serialized_async(runtime._db, _cache_timed_invite)
        return inv.code, None


    def _invite_share_text(
        member: discord.Member, code: str, tier_key: str, *,
        lang: str = "ar", duration_key: str = "permanent"
    ) -> str:
        """رسالة دعوة احترافية جاهزة للنسخ والمشاركة تحترم اتجاه الكتابة بدقة 100%:
        - lang='ar'   : عربي خالص RTL (كل سطر مثبّت بـ RLM والمقاطع الإنجليزية معزولة بـ LRI..PDI)
        - lang='en'   : إنجليزي خالص LTR (كل سطر مثبّت بـ LRM وأي اسم عربي معزول بـ RLI..PDI)
        - lang='both' : قسمان منفصلان تمامًا (عربي RTL فوق + فاصل + إنجليزي LTR تحت)
        مع ذكر صلاحية الرابط بوضوح صريح (دائم لا ينتهي ♾️ افتراضيًا أو المدة المختارة)."""
        meta = C.INVITE_TIERS.get(tier_key, C.INVITE_TIERS["member"])
        dur = C.INVITE_DURATION_OPTIONS.get(duration_key, C.INVITE_DURATION_OPTIONS["permanent"])
        _, _, dur_ar, dur_en = dur[:4]
        # I13: اسم العضو نص خارجي — تهريب الماركداون وقصه لـ 32 حرف قبل حقنه في رسالة الدعوة العامة
        name = _safe_external_text(member.display_name, limit=INVITE_NAME_MAX)
        msg_ar = meta["msg_ar"].format(name=name)
        msg_en = meta["msg_en"].format(name=name)
        url = f"https://discord.gg/{code}"

        cta_ar = (
            "🔗 **انضم مباشرة من الرابط ده (مخصّص لدعوة شخص واحد فقط):**"
            if duration_key == "1use"
            else ("🔗 **انضم في أي وقت وابعته لأصحابك كمان:**"
                  if duration_key == "permanent"
                  else "🔗 **انضم مباشرة قبل انتهاء صلاحية الرابط:**")
        )
        cta_en = (
            "🔗 **Join directly (single-use personal link):**"
            if duration_key == "1use"
            else ("🔗 **Join anytime & share with your friends:**"
                  if duration_key == "permanent"
                  else "🔗 **Join directly before it expires:**")
        )

        ar_block = C.bidi_fix(
            f"{meta['emoji']} **━━━ دعوة خاصة إلى سيرفر {C.SERVER_NAME_PLAIN} ━━━** {meta['emoji']}\n"
            f"✦ **من:** {name}  •  **الفئة:** {meta['label_ar']}\n\n"
            f"💬 {msg_ar}\n\n"
            f"🎯 **إيه اللي مستنيك جوّه السيرفر؟**\n"
            f"◈ مجتمع عربي وعالمي مع أدوات إشراف وحماية\n"
            f"◈ رومات صوتية ذكية للألعاب والسكوادات بضغطة زر\n"
            f"◈ سلّم ترقيات تلقائي ومكافآت يومية وفعاليات مستمرة\n\n"
            f"⏳ **صلاحية الرابط:** {dur_ar}\n"
            f"{cta_ar}",
            force_dir="rtl",
        )

        en_block = C.bidi_fix(
            f"{meta['emoji']} **━━━ {meta['badge_en']} ━━━** {meta['emoji']}\n"
            f"✦ **From:** {name}  •  **Server:** {C.SERVER_NAME_PLAIN}\n\n"
            f"💬 {msg_en}\n\n"
            f"🎯 **What awaits you inside?**\n"
            f"• An Arabic and international community with moderation and safety tools\n"
            f"• One-click smart voice & gaming rooms for your squad\n"
            f"• Auto-leveling ladder (Gamer → Legend), daily rewards & events\n\n"
            f"⏳ **Link Validity:** {dur_en}\n"
            f"{cta_en}",
            force_dir="ltr",
        )

        # Keep the raw URL on its own line with no invisible bidi control, so it can be selected and copied cleanly.
        link_ar = f"🔗 **رابط الدعوة المباشر للنسخ:**\n{url}"
        link_en = f"🔗 **Direct invite link (copy this):**\n{url}"
        if lang == "en":
            return f"{en_block}\n\n{link_en}"
        if lang == "both":
            return f"{ar_block}\n\n━━━━━━━━━━━━━━━━━━━━\n\n{en_block}\n\n{link_ar}"
        return f"{ar_block}\n\n{link_ar}"


    def _invite_card_embed(member: discord.Member, row: dict, tier_key: str,
                            duration_key: str = "permanent") -> discord.Embed:
        """بطاقة الدعوة الشخصية بتقسيم واضح للرسالة والرابط والإحصاءات."""
        meta = C.INVITE_TIERS.get(tier_key, C.INVITE_TIERS["member"])
        duration = C.INVITE_DURATION_OPTIONS.get(
            duration_key, C.INVITE_DURATION_OPTIONS["permanent"])
        code = row["code"]
        url = f"https://discord.gg/{code}"
        # I13: تهريب اسم العضو وقصّه قبل دخوله في عنوان/وصف بطاقة الدعوة
        name = _safe_external_text(member.display_name, limit=INVITE_NAME_MAX)
        title = meta["title_tpl"].format(name=name)[:256]
        msg_ar = meta["msg_ar"].format(name=name)
        fake_part = f"\n⚠️ دعوات مشبوهة: **`{row['fake_joins']}`**" if row.get("fake_joins", 0) > 0 else ""

        e = discord.Embed(
            title=title,
            description=msg_ar,
            color=meta["color"],
            timestamp=discord.utils.utcnow(),
        )
        e.add_field(
            name="🔗 رابطك",
            value=(
                f"[افتح الرابط]({url})\n"
                f"نسخ مباشر: `{url}`\n"
                f"⏳ الصلاحية: {duration[2]}"
            ),
            inline=False,
        )
        e.add_field(
            name="📊 إحصاءاتك",
            value=(
                f"✅ دعوات حقيقية: **`{row['real_joins']}`**\n"
                f"📥 إجمالي الانضمامات: **`{row['total_joins']}`**\n"
                f"🚪 غادروا السيرفر: **`{row['left_joins']}`**{fake_part}"
            ),
            inline=False,
        )
        e.add_field(
            name="🎁 مكافأة فئتك",
            value=(
                f"{meta['perks_ar']}\n"
                f"*{meta['label_ar']} • +{meta['xp']} XP لكل دعوة مؤهلة.*"
            ),
            inline=False,
        )
        e.set_footer(text=f"{C.SERVER_NAME} • يتحدّث تلقائيًا مع كل دعوة أو ترقية رتبة")
        return C.bidi_fix_embed(e)


    def _sync_personal_invite_tier(
        guild: discord.Guild, member: discord.Member, row: dict,
    ) -> str:
        """يحدّث ثيم البطاقة في قاعدة البيانات فقط؛ لا ينشر أي بيانات شخصية في قناة عامة."""
        tier_key = runtime._invite_tier_for_member(guild, member)
        if tier_key != row.get("tier"):
            runtime._db.execute(
                "UPDATE personal_invites SET tier=?, updated_at=? WHERE guild_id=? AND user_id=?",
                (tier_key, runtime.time.time(), guild.id, member.id))
            runtime._db.commit()
            row["tier"] = tier_key
        return tier_key


    def invite_hub_panel_embed() -> discord.Embed:
        """لوحة مختصرة وواضحة: تعليمات، مكافآت، وقواعد العدّ في أقسام منفصلة (عربي)."""
        e = discord.Embed(
            title="🎟️ بوابة الدعوات",
            description=(
                f"{C.panel_rule()}\n"
                "أنشئ بطاقة دعوة مخصّصة لرتبتك. رابطك وصورتك وإحصاءاتك تظهر لك وحدك في رد خاص؛ "
                "الرابط الافتراضي دائم وبلا حد استخدامات."
            ),
            color=C.PANEL_COLORS["invite"],
        )
        e.add_field(
            name=C.panel_section("مكافآت الدعوات"),
            value=C.panel_bullets([
                f"**5 دعوات**  →  `+300 XP`",
                f"**15 دعوة** →  `+900 XP`",
                f"**30 دعوة** →  `+2,000 XP`",
            ]),
            inline=False,
        )
        e.add_field(
            name=C.panel_section("احتساب عادل"),
            value="الحسابات الأحدث من 3 أيام وإعادة الانضمام لا تُحتسب.",
            inline=False,
        )
        e.set_footer(text=C.panel_footer("🎟️ اضغط «بطاقتي» للبدء"))
        return C.bidi_fix_embed(e)


    class _InviteDurationSelect(discord.ui.Select):
        """قائمة اختيار مدة رابط الدعوة — الافتراضي والمرجّح دائمًا ♾️ دائم لا ينتهي."""
        def __init__(self, current_key: str = "permanent"):
            opts = []
            for k, (_age, _uses, lbl_ar, _lbl_en, _short_en, short_ar) in C.INVITE_DURATION_OPTIONS.items():
                opts.append(discord.SelectOption(
                    label=lbl_ar[:100],
                    value=k,
                    description=short_ar[:100],
                    default=(k == current_key),
                ))
            super().__init__(
                placeholder="♾️ اختر مدة الرابط (المرجّح: دائم لا ينتهي)",
                options=opts, min_values=1, max_values=1, row=1,
            )

        async def callback(self, interaction: discord.Interaction):
            view = self.view
            if not isinstance(view, runtime.InviteShareToolsView):
                return
            await view.switch_duration(interaction, self.values[0])


    class InviteShareToolsView(_SafeView):
        """أدوات تخصيص الرسالة الجاهزة للدعوة: تبديل اللغة/الاتجاه (عربي RTL / إنجليزي LTR / ثنائي) + اختيار المدة (الافتراضي دائم ∞)."""
        def __init__(self, owner_id: int, code: str, tier_key: str,
                     lang: str = "ar", duration_key: str = "permanent",
                     header_note: str = "", invite_stats: dict | None = None):
            super().__init__(timeout=300)
            self.owner_id = owner_id
            self.code = code
            self.tier_key = tier_key
            self.lang = lang
            self.duration_key = duration_key
            self.header_note = header_note
            self.invite_stats = dict(invite_stats or {})
            self._refresh_styles()
            self.add_item(runtime._InviteDurationSelect(current_key=duration_key))

        def _refresh_styles(self):
            for item in self.children:
                cid = getattr(item, "custom_id", "")
                if cid == "inv_lang_ar":
                    item.style = discord.ButtonStyle.success if self.lang == "ar" else discord.ButtonStyle.secondary
                elif cid == "inv_lang_en":
                    item.style = discord.ButtonStyle.success if self.lang == "en" else discord.ButtonStyle.secondary
                elif cid == "inv_lang_both":
                    item.style = discord.ButtonStyle.success if self.lang == "both" else discord.ButtonStyle.secondary

        def _build_content(self, member: discord.Member) -> str:
            share = runtime._invite_share_text(
                member, self.code, self.tier_key,
                lang=self.lang, duration_key=self.duration_key)
            lang_hint = {
                "ar": "🇸🇦 **نسخة عربية جاهزة للنسخ (اتجاه RTL من اليمين لليسار):**",
                "en": "🇬🇧 **Ready-to-Copy English Message (LTR Left-to-Right):**",
                "both": "🌍 **نسخة ثنائية مفصولة الاتجاه (عربي RTL + إنجليزي LTR):**",
            }.get(self.lang, "📋 **الرسالة الجاهزة للنسخ:**")
            top = (self.header_note + "\n\n") if self.header_note else ""
            return C.bidi_fix(f"{top}{lang_hint}") + "\n\n" + share

        async def _update_view(self, interaction: discord.Interaction):
            member = interaction.user
            if getattr(member, "id", None) != self.owner_id:
                return await interaction.response.send_message("❌ هذه الأداة خاصة بصاحب الطلب فقط.", ephemeral=True)
            new_view = runtime.InviteShareToolsView(
                self.owner_id, self.code, self.tier_key,
                lang=self.lang, duration_key=self.duration_key,
                header_note=self.header_note, invite_stats=self.invite_stats)
            await interaction.response.edit_message(content=new_view._build_content(member), view=new_view)

        async def switch_duration(self, interaction: discord.Interaction, new_dur: str):
            member = interaction.user
            if interaction.guild is None or getattr(member, "id", None) != self.owner_id:
                return await interaction.response.send_message("❌ هذه الأداة خاصة بصاحب الطلب فقط.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            code, err = await runtime._create_timed_personal_invite(interaction.guild, member, new_dur)
            if err or not code:
                return await interaction.followup.send(err or "❌ تعذر تحديث مدة الرابط.", ephemeral=True)

            # H19: تغيير المدة بيستبدل الرابط المشترك — بعد نجاح إنشاء الجديد بنسحب القديم،
            # وفشل السحب بيتسجل وما يمنعش الرابط الجديد.
            old_code = self.code
            self.code = code
            self.duration_key = new_dur
            if old_code and old_code != code:
                try:
                    old_invite = next(
                        (i for i in await interaction.guild.invites() if i.code == old_code), None)
                    if old_invite is not None:
                        await old_invite.delete(
                            reason=f"استبدال رابط دعوة العضو {member.id} بمدة ({new_dur})")
                except Exception:
                    log.warning("تعذر سحب رابط الدعوة القديم (%s) للعضو %s — الرابط الجديد شغال",
                                old_code, member.id)
            stats = {
                "code": code,
                "real_joins": int(self.invite_stats.get("real_joins", 0)),
                "total_joins": int(self.invite_stats.get("total_joins", 0)),
                "left_joins": int(self.invite_stats.get("left_joins", 0)),
                "fake_joins": int(self.invite_stats.get("fake_joins", 0)),
            }
            new_view = runtime.InviteShareToolsView(
                self.owner_id, code, self.tier_key,
                lang=self.lang, duration_key=new_dur,
                header_note=self.header_note, invite_stats=self.invite_stats)
            embed = runtime._invite_card_embed(member, stats, self.tier_key, duration_key=new_dur)
            filename = f"my_invite_{member.id}.png"
            image_bytes = None
            image = None
            try:
                image = await runtime.make_invite_card(
                    member, self.tier_key, code,
                    real_joins=stats["real_joins"], total_joins=stats["total_joins"],
                    duration_key=new_dur,
                )
                if image is not None:
                    image_bytes = image.getvalue()
            except Exception as ex:  # noqa: BLE001 - preserve existing fallback
                log.warning("تعذّر تحديث صورة الدعوة المؤقتة للعضو %s: %s", member.id, ex)
            finally:
                if image is not None:
                    image.close()
            if image_bytes is not None:
                embed.set_image(url=f"attachment://{filename}")
            attachment_buffer = runtime.io.BytesIO(image_bytes) if image_bytes else None
            attachments = []
            fallback_buffer = None
            fallback_file = None
            try:
                if attachment_buffer is not None:
                    attachments.append(discord.File(attachment_buffer, filename=filename))
                try:
                    await interaction.edit_original_response(
                        content=new_view._build_content(member), embed=embed,
                        attachments=attachments, view=new_view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except Exception as ex:  # noqa: BLE001 - preserve existing fallback
                    log.warning("تعذّر تحديث رسالة الدعوة الخاصة للعضو %s: %s", member.id, ex)
                    fallback_buffer = runtime.io.BytesIO(image_bytes) if image_bytes else None
                    fallback_file = (discord.File(fallback_buffer, filename=filename)
                                     if fallback_buffer is not None else None)
                    await interaction.followup.send(
                        content=new_view._build_content(member), embed=embed,
                        file=fallback_file, view=new_view, ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            finally:
                for attachment in attachments:
                    attachment.close()
                if attachment_buffer is not None:
                    attachment_buffer.close()
                if fallback_file is not None:
                    fallback_file.close()
                if fallback_buffer is not None:
                    fallback_buffer.close()

        @discord.ui.button(label="🇸🇦 عربي (RTL)", style=discord.ButtonStyle.success,
                           custom_id="inv_lang_ar", row=0)
        async def btn_ar(self, interaction: discord.Interaction, button: discord.ui.Button):
            self.lang = "ar"
            await self._update_view(interaction)

        @discord.ui.button(label="🇬🇧 English (LTR)", style=discord.ButtonStyle.secondary,
                           custom_id="inv_lang_en", row=0)
        async def btn_en(self, interaction: discord.Interaction, button: discord.ui.Button):
            self.lang = "en"
            await self._update_view(interaction)

        @discord.ui.button(label="🌍 ثنائي (AR + EN)", style=discord.ButtonStyle.secondary,
                           custom_id="inv_lang_both", row=0)
        async def btn_both(self, interaction: discord.Interaction, button: discord.ui.Button):
            self.lang = "both"
            await self._update_view(interaction)

        @discord.ui.button(label="🔗 الرابط فقط للنسخ", style=discord.ButtonStyle.primary,
                           custom_id="inv_copy_link", row=2)
        async def copy_link_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            member_id = getattr(interaction.user, "id", None)
            if member_id != self.owner_id:
                return await interaction.response.send_message(
                    "❌ رابط الدعوة خاص بصاحب البطاقة فقط.", ephemeral=True)
            url = f"https://discord.gg/{self.code}"
            await interaction.response.send_message(
                f"🔗 **رابط دعوتك فقط — اضغط مطولًا أو حدّده لنسخه:**\n```{url}```",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )


    async def _send_private_invite_card(
        interaction: discord.Interaction, row: dict, *, header_note: str = "",
        lang: str = "ar", duration_key: str = "permanent",
    ):
        """يرسل بطاقة الصورة والرابط والإحصاءات لصاحبها فقط عبر رد ephemeral."""
        member = interaction.user
        if interaction.guild is None or not isinstance(getattr(member, "id", None), int):
            return
        tier_key = runtime._sync_personal_invite_tier(interaction.guild, member, row)
        embed = runtime._invite_card_embed(member, row, tier_key, duration_key=duration_key)
        filename = f"my_invite_{member.id}.png"
        file = None
        image = None
        try:
            image = await runtime.make_invite_card(
                member, tier_key, row["code"],
                real_joins=row["real_joins"], total_joins=row["total_joins"],
                duration_key=duration_key,
            )
        except Exception as ex:  # noqa: BLE001 - preserve existing fallback
            log.warning("تعذر رسم بطاقة الدعوة الخاصة للعضو %s: %s", member.id, ex)
            image = None
        if image is not None:
            image.seek(0)
            embed.set_image(url=f"attachment://{filename}")

        tools = runtime.InviteShareToolsView(
            member.id, row["code"], tier_key,
            lang=lang, duration_key=duration_key, header_note=header_note,
            invite_stats=row,
        )
        try:
            if image is not None:
                file = discord.File(image, filename=filename)
            sent = await interaction.followup.send(
                content=tools._build_content(member),
                embed=embed,
                file=file,
                view=tools,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        finally:
            if file is not None:
                file.close()
            if image is not None:
                image.close()
        # L14: تسجيل معرّف البطاقة المرسلة وقناتها بعد نجاح الإرسال (بس لو رجع المعرّف فعليًا)
        sent_id = int(getattr(sent, "id", 0) or 0)
        if sent_id:
            ptr_gid, ptr_cid = _interaction_pointer_ids(interaction)
            def _record_pointer(_db):
                _record_invite_card_pointer(ptr_gid, member.id, sent_id, ptr_cid)
            await runtime.connection.run_serialized_async(runtime._db, _record_pointer)


    def _interaction_pointer_ids(interaction) -> tuple[int, int]:
        """L14: استخراج (guild_id, channel_id) من التفاعل بأمان للدوبل القديمة في الاختبارات."""
        gid = getattr(interaction, "guild_id", None) \
            or getattr(getattr(interaction, "guild", None), "id", 0)
        cid = getattr(interaction, "channel_id", None) \
            or getattr(getattr(interaction, "channel", None), "id", 0)
        return int(gid or 0), int(cid or 0)


    class InviteHubView(_SafeView):
        """لوحة أزرار بوابة الدعوات الدائمة (4 أزرار نظيفة)."""
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="🎟️ بطاقة دعوتي",
                           style=discord.ButtonStyle.success, custom_id="inv_hub_mine")
        async def my_card_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            await send_invite_card_ephemeral(interaction)

        @discord.ui.button(label="📋 انسخ بطاقتي",
                           style=discord.ButtonStyle.primary, custom_id="inv_hub_copy")
        async def share_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            wait = runtime._invite_btn_cd(interaction.guild.id, interaction.user.id, 4.0, action="copy")
            if wait > 0:
                return await interaction.response.send_message(
                    f"⏳ انتظر {wait}ث قبل المحاولة مرة أخرى.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            row, err = await runtime._ensure_personal_invite(interaction.guild, interaction.user)
            if err or row is None:
                return await interaction.followup.send(err or "❌ تعذر جلب رابط الدعوة.", ephemeral=True)
            header = (
                "🔒 **كل ما يلي ظاهر لك وحدك.** الرسالة الكاملة والرابط جاهزان للنسخ؛ "
                "استخدم زر «الرابط فقط» أو اضغط مطولًا على النص لنسخه."
            )
            await runtime._send_private_invite_card(interaction, row, header_note=header)

        @discord.ui.button(label="🔄 حدّث رتبتي وعدّادي",
                           style=discord.ButtonStyle.secondary, custom_id="inv_hub_refresh")
        async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            wait = runtime._invite_btn_cd(interaction.guild.id, interaction.user.id, 5.0, action="refresh")
            if wait > 0:
                return await interaction.response.send_message(
                    f"⏳ انتظر {wait}ث قبل التحديث مرة أخرى.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            row, err = await runtime._ensure_personal_invite(interaction.guild, interaction.user)
            if err or row is None:
                return await interaction.followup.send(err or "❌ تعذر تحديث البطاقة.", ephemeral=True)
            tier = runtime._invite_tier_for_member(interaction.guild, interaction.user)
            meta = C.INVITE_TIERS.get(tier, C.INVITE_TIERS["member"])
            header = (
                f"🔄 **بيانات بطاقتك الخاصة محدّثة.** الثيم: {meta['emoji']} {meta['label_ar']} "
                "الإحصاءات أدناه لك وحدك."
            )
            await runtime._send_private_invite_card(interaction, row, header_note=header)

        @discord.ui.button(label="🏆 ترتيبي",
                           style=discord.ButtonStyle.secondary, custom_id="inv_hub_top")
        async def top_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            gid, uid = interaction.guild.id, interaction.user.id
            def _db_read_own_1682(db):
                return db.execute(
                    "SELECT real_joins, total_joins, left_joins, fake_joins, tier "
                    "FROM personal_invites WHERE guild_id=? AND user_id=?",
                    (gid, uid),
                ).fetchone()
            own = await runtime.connection.run_serialized_async(runtime._db, _db_read_own_1682)
            if own is not None:
                real_n, total_n, left_n, fake_n, tier_key = own
                def _db_read_rank_1695(db):
                    return db.execute(
                        "SELECT COUNT(*) FROM personal_invites WHERE guild_id=? "
                        "AND (real_joins > 0 OR total_joins > 0) AND ("
                        "real_joins > ? OR (real_joins=? AND total_joins>?) OR "
                        "(real_joins=? AND total_joins=? AND user_id<?))",
                        (gid, real_n, real_n, total_n, real_n, total_n, uid),
                    ).fetchone()[0] + 1
                rank_n = await runtime.connection.run_serialized_async(runtime._db, _db_read_rank_1695)
            else:
                def _db_read_old_1697(db):
                    return db.execute(
                        "SELECT uses FROM invite_stats WHERE guild_id=? AND user_id=?",
                        (gid, uid),
                    ).fetchone()
                old = await runtime.connection.run_serialized_async(runtime._db, _db_read_old_1697)
                real_n = total_n = int(old[0]) if old else 0
                left_n = fake_n = 0
                tier_key = runtime._invite_tier_for_member(interaction.guild, interaction.user)
                if real_n:
                    def _db_read_rank_1713(db):
                        return db.execute(
                            "SELECT COUNT(*) FROM invite_stats WHERE guild_id=? AND "
                            "(uses>? OR (uses=? AND user_id<?))",
                            (gid, real_n, real_n, uid),
                        ).fetchone()[0] + 1
                    rank_n = await runtime.connection.run_serialized_async(runtime._db, _db_read_rank_1713)
                else:
                    rank_n = 0
            if not real_n and not total_n:
                return await interaction.response.send_message(
                    "🔒 لا توجد دعوات مسجلة لك حتى الآن. اضغط «بطاقتي» للحصول على رابطك الخاص.",
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            meta = C.INVITE_TIERS.get(tier_key, C.INVITE_TIERS["member"])
            embed = C.bidi_fix_embed(discord.Embed(
                title="🏆 ترتيب دعواتك الخاص",
                description=(
                    f"🔒 هذه النتيجة تخصك أنت فقط.\n"
                    f"**ترتيبك:** #{rank_n}\n"
                    f"**دعوات حقيقية:** `{real_n}` • **إجمالي:** `{total_n}`\n"
                    f"**غادروا:** `{left_n}` • **مشبوهة:** `{fake_n}`\n"
                    f"**ثيم بطاقتك:** {meta['emoji']} {meta['label_ar']}"
                ),
                color=meta["color"],
                timestamp=discord.utils.utcnow(),
            ))
            await interaction.response.send_message(
                embed=embed, ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )


    @app_commands.command(name="invites", description="🎟️ عرض رابطك وإحصاءات دعوتك الخاصة بك وحدك")
    @app_commands.guild_only()
    async def invites_cmd(interaction: discord.Interaction):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        target = interaction.user
        if not isinstance(target, discord.Member):
            return await interaction.response.send_message("العضو غير موجود.", ephemeral=True)
        row = runtime._get_personal_invite_row(interaction.guild.id, target.id)
        tier = (runtime._sync_personal_invite_tier(interaction.guild, target, row)
                if row is not None else runtime._invite_tier_for_member(interaction.guild, target))
        meta = C.INVITE_TIERS.get(tier, C.INVITE_TIERS["member"])

        if row is None:
            def _db_read_old_1751(db):
                return db.execute(
                    "SELECT uses FROM invite_stats WHERE guild_id=? AND user_id=?",
                    (interaction.guild.id, target.id)).fetchone()
            old = await runtime.connection.run_serialized_async(runtime._db, _db_read_old_1751)
            cnt = int(old[0]) if old else 0
            e = C.bidi_fix_embed(discord.Embed(
                title=f"🎟️ إحصائيات دعوات {target.display_name}",
                description=(
                    f"🎨 **فئة البطاقة:** {meta['emoji']} {meta['label_ar']}\n"
                    f"📊 **إجمالي الدعوات المسجّلة:** **`{cnt}`**\n"
                    f"💡 لم يتم إصدار بطاقة دعوة شخصية بعد — اذهب إلى روم **`{C.CH_INVITES}`** واضغط **«🎟️ بطاقة ورابط دعوتي»**!"
                ),
                color=meta["color"],
            ))
            return await interaction.response.send_message(
                embed=e, ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        await interaction.response.defer(ephemeral=True, thinking=True)
        def _db_read_invited_by_1770(db):
            return db.execute(
                "SELECT inviter_id FROM invite_members WHERE guild_id=? AND member_id=?",
                (interaction.guild.id, target.id)).fetchone()
        invited_by = await runtime.connection.run_serialized_async(runtime._db, _db_read_invited_by_1770)
        by_line = f"\n🤝 **دخل السيرفر بدعوة من:** <@{invited_by[0]}>" if invited_by else ""
        def _db_read_recent_1774(db):
            return db.execute(
                "SELECT member_id, is_left, is_fake FROM invite_members "
                "WHERE guild_id=? AND inviter_id=? ORDER BY joined_at DESC LIMIT 8",
                (interaction.guild.id, target.id)).fetchall()
        recent = await runtime.connection.run_serialized_async(runtime._db, _db_read_recent_1774)
        rec_txt = ""
        if recent:
            parts = []
            for mid, lf, fk in recent:
                st = "🚪" if lf else ("⚠️" if fk else "✅")
                parts.append(f"{st} <@{mid}>")
            rec_txt = "\n\n**آخر من انضموا عبر رابطه:**\n" + " • ".join(parts)

        invite_url = f"https://discord.gg/{row['code']}"
        e = C.bidi_fix_embed(discord.Embed(
            title="🎟️ سجل دعواتك الخاصة",
            description=(
                f"🔗 **افتح رابط دعوتك:** [discord.gg/{row['code']}]({invite_url})\n"
                f"📋 **الرابط الكامل للنسخ:** `{invite_url}`\n"
                f"♾️ **صلاحية الرابط:** دائم لا ينتهي • استخدامات بلا حدود\n"
                f"📊 **الدعوات:** ✅ فعلي **`{row['real_joins']}`** • 📥 إجمالي **`{row['total_joins']}`** • "
                f"🚪 غادر **`{row['left_joins']}`** • ⚠️ مشبوه **`{row['fake_joins']}`**\n"
                f"🎁 **مميزات رتبتك:** {meta['perks_ar']}"
                f"{by_line}{rec_txt}"
            ),
            color=meta["color"],
            timestamp=discord.utils.utcnow(),
        ))
        image_file = None
        image = None
        try:
            image = await runtime.make_invite_card(
                target, tier, row["code"],
                real_joins=row["real_joins"], total_joins=row["total_joins"],
            )
        except Exception as ex:  # noqa: BLE001 - preserve existing fallback
            log.warning("تعذّر رسم بطاقة الدعوة الخاصة للعضو %s: %s", target.id, ex)
            image = None
        if image is not None:
            filename = f"my_invite_{target.id}.png"
            image.seek(0)
            e.set_image(url=f"attachment://{filename}")
        tools = runtime.InviteShareToolsView(
            interaction.user.id, row["code"], tier,
            lang="ar", duration_key="permanent",
            header_note="🔒 **هذه بياناتك الخاصة.** الرسالة الكاملة والرابط جاهزان للنسخ من الأزرار.",
            invite_stats=row)
        try:
            if image is not None:
                image_file = discord.File(image, filename=filename)
            sent = await interaction.followup.send(
                content=tools._build_content(interaction.user),
                embed=e, file=image_file, view=tools, ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        finally:
            if image_file is not None:
                image_file.close()
            if image is not None:
                image.close()
        # L14: تسجيل معرّف البطاقة المرسلة وقناتها بعد نجاح الإرسال (بس لو رجع المعرّف فعليًا)
        sent_id = int(getattr(sent, "id", 0) or 0)
        if sent_id:
            ptr_gid, ptr_cid = _interaction_pointer_ids(interaction)
            def _record_pointer(_db):
                _record_invite_card_pointer(ptr_gid, target.id, sent_id, ptr_cid)
            await runtime.connection.run_serialized_async(runtime._db, _record_pointer)


    async def _refresh_invites(guild: discord.Guild):
        """يخزّن حالة كل الروابط (لحساب الدعوات عند الدخول) ويحفظ ملكية الروابط الشخصية والمؤقتة وينظّف المنتهي."""
        try:
            invites = await guild.invites()
        except Exception:  # noqa: BLE001 - preserve existing fallback
            return

        # قراءة الحالة + التحديث + التنظيف في تشغيل واحد خارج حلقة الأحداث —
        # الدفعة كلها (قراءات وكتابات وحذف) في ثريد عامل تحت القفل المشترك.
        def _sync_invite_cache(db):
            personal_map = dict(db.execute(
                "SELECT code, user_id FROM personal_invites WHERE guild_id=?", (guild.id,)))
            cached_owners = dict(db.execute(
                "SELECT code, inviter_id FROM invite_cache WHERE guild_id=?", (guild.id,)))
            active_set = {inv.code for inv in invites}
            bot_uid = runtime.bot.user.id if runtime.bot.user else 0
            for inv in invites:
                prev_owner = cached_owners.get(inv.code, 0)
                if prev_owner == bot_uid:
                    prev_owner = 0
                owner_uid = personal_map.get(inv.code) or prev_owner or (inv.inviter.id if inv.inviter else 0)
                db.execute("INSERT OR REPLACE INTO invite_cache "
                           "(guild_id, code, uses, inviter_id) VALUES (?,?,?,?)",
                           (guild.id, inv.code, inv.uses, owner_uid))
            # تنظيف الأكواد التي انتهت صلاحيتها أو تم حذفها من السيرفر
            for stale_c in list(cached_owners):
                if stale_c not in active_set:
                    db.execute("DELETE FROM invite_cache WHERE guild_id=? AND code=?", (guild.id, stale_c))
            db.commit()

        await runtime.connection.run_serialized_async(runtime._db, _sync_invite_cache)


    async def on_invite_create(invite: discord.Invite):
        """تحديث فوري لكاش الدعوات عند إنشاء أي رابط جديد (دائم أو مؤقت) لضمان دقة التتبع 100%."""
        if invite.guild is None:
            return
        try:
            # لا تستبدل صاحب الرابط لو كان محفوظًا بالفعل كرابط شخصي/مؤقت عبر البوت
            def _db_read_existing_1878(db):
                return db.execute(
                    "SELECT inviter_id FROM invite_cache WHERE guild_id=? AND code=?",
                    (invite.guild.id, invite.code)).fetchone()
            existing = await runtime.connection.run_serialized_async(runtime._db, _db_read_existing_1878)
            if existing and existing[0]:
                return
            owner_uid = invite.inviter.id if invite.inviter else 0

            def _cache_new_invite(db):
                db.execute(
                    "INSERT OR REPLACE INTO invite_cache (guild_id, code, uses, inviter_id) VALUES (?,?,?,?)",
                    (invite.guild.id, invite.code, invite.uses or 0, owner_uid))
                db.commit()

            await runtime.connection.run_serialized_async(runtime._db, _cache_new_invite)
        except Exception:
            log.exception("Community operation failed")


    async def on_invite_delete(invite: discord.Invite):
        """إزالة فورية للروابط المحذوفة أو المنتهية من كاش الدعوات."""
        if invite.guild is None:
            return
        try:
            def _drop_invite(db):
                db.execute("DELETE FROM invite_cache WHERE guild_id=? AND code=?",
                           (invite.guild.id, invite.code))
                db.commit()

            await runtime.connection.run_serialized_async(runtime._db, _drop_invite)
        except Exception:
            log.exception("Community operation failed")


    async def _track_invite(member: discord.Member) -> tuple[discord.abc.User | None, str | None]:
        """يحدد أي رابط دعوة اتستخدم في دخول العضو (بما فيها الروابط الشخصية المنشأة عبر البوت)،
        يحدّث عدّاد الداعي وبطاقته المحفوظة ويمنح مكافآت الـ XP والـ Milestones مع حماية ضد الغش."""
        guild = member.guild
        try:
            fresh = await guild.invites()
        except Exception:  # noqa: BLE001 - preserve existing fallback
            return None, None
        def _db_read_cached_rows_1919(db):
            return db.execute(
                "SELECT code, uses, inviter_id FROM invite_cache WHERE guild_id=?", (guild.id,)).fetchall()
        cached_rows = await runtime.connection.run_serialized_async(runtime._db, _db_read_cached_rows_1919)
        cached = {c: u for c, u, _ in cached_rows}
        cached_owners = {c: o for c, _, o in cached_rows}
        def _db_read_personal_map_1941(db):
            return dict(db.execute(
                "SELECT code, user_id FROM personal_invites WHERE guild_id=?", (guild.id,)))
        personal_map = await runtime.connection.run_serialized_async(runtime._db, _db_read_personal_map_1941)
        bot_uid = runtime.bot.user.id if runtime.bot.user else 0

        # إصلاح L13: نجمع كل المرشحين بدل أخذ أول دعوة زاد استخدامها —
        # فارق الاستخدام الأضيق أدل على الدعوة المستخدمة، وانضمامان متزامنان
        # كانا ينسبان للداعي نفسه من أول مرشح.
        candidates = []
        for inv in fresh:
            old = cached.get(inv.code)
            if old is not None and inv.uses > old:
                candidates.append((inv.uses - old, inv))
            elif old is None and inv.created_at and inv.uses > 0 and \
                    (runtime.time.time() - inv.created_at.timestamp()) < 3600:
                candidates.append((inv.uses, inv))
        candidates.sort(key=lambda pair: (pair[0], pair[1].code))
        best_inv = best_code = None
        best_delta = 0
        if candidates:
            best_delta, best_inv = candidates[0]
            best_code = best_inv.code

        fresh_codes = {inv.code for inv in fresh}
        # دعم الروابط ذات الاستخدام الواحد (1use) التي يحذفها ديسكورد فور دخول العضو
        if best_code is None:
            vanished = [c for c in cached if c not in fresh_codes and cached_owners.get(c, 0) not in (0, bot_uid)]
            if len(vanished) == 1:
                best_code = vanished[0]
                best_delta = 1

        fresh_snapshot = []
        for inv in fresh:
            prev_o = cached_owners.get(inv.code, 0)
            if prev_o == bot_uid:
                prev_o = 0
            owner_uid_c = personal_map.get(inv.code) or prev_o or (inv.inviter.id if inv.inviter else 0)
            fresh_snapshot.append((inv.code, inv.uses, owner_uid_c))

        if best_code is None:
            try:
                await asyncio.to_thread(runtime.xp_actions.refresh_invite_cache, C.DB_FILE, guild.id,
                                        cached_rows, fresh_snapshot)
            except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
                log.exception("Invite cache refresh failed or became stale")
            return None, None

        # إصلاح L13: حماية الانضمام المتزامن — لو استُهلكت حصة هذه الدعوة خلال آخر 5 ثوانٍ
        # (عدد الإسناد المسجل >= فارق استخدامها) فالانضمام الحالي انضمام آخر متزامن:
        # يُترك بلا إسناد بدل نسبته خطأً لنفس الداعي.
        _recent = _RECENT_INVITE_ATTRIBUTIONS.setdefault(guild.id, [])
        _cutoff = runtime.time.time() - 5.0
        _recent[:] = [entry for entry in _recent if entry[0] >= _cutoff]
        if sum(1 for _ts, _code in _recent if _code == best_code) >= max(best_delta, 1):
            log.info("Concurrent join left unattributed for invite code %s in guild %s",
                     best_code, guild.id)
            try:
                await asyncio.to_thread(runtime.xp_actions.refresh_invite_cache, C.DB_FILE, guild.id,
                                        cached_rows, fresh_snapshot)
            except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
                log.exception("Invite cache refresh failed or became stale")
            return None, None
        _recent.append((runtime.time.time(), best_code))
        # تحديد صاحب الرابط الحقيقي: أولوية لجدول الروابط الشخصية ← ثم كاش الروابط المؤقتة ← ثم المنشئ المباشر
        prev_best_o = cached_owners.get(best_code, 0)
        if prev_best_o == bot_uid:
            prev_best_o = 0
        owner_uid = personal_map.get(best_code) or prev_best_o
        if not owner_uid and best_inv is not None and best_inv.inviter and not getattr(best_inv.inviter, "bot", False):
            owner_uid = best_inv.inviter.id
        if not owner_uid or owner_uid == member.id:
            try:
                await asyncio.to_thread(runtime.xp_actions.refresh_invite_cache, C.DB_FILE, guild.id,
                                        cached_rows, fresh_snapshot)
            except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
                log.exception("Invite cache refresh failed or became stale")
            return None, None

        inviter_obj: discord.abc.User | None = guild.get_member(owner_uid) or (best_inv.inviter if best_inv else None)
        if inviter_obj is None or (getattr(inviter_obj, "bot", False) and owner_uid != getattr(inviter_obj, "id", 0)):
            try:
                inviter_obj = await runtime.bot.fetch_user(owner_uid)
            except Exception:  # noqa: BLE001 - preserve existing fallback
                inviter_obj = None

        # حماية Anti-Cheat (rejoin / حساب جديد جدًا < 3 أيام)
        now = runtime.time.time()
        age_days = (discord.utils.utcnow() - member.created_at).days if member.created_at else 999
        is_fake = 1 if age_days < C.INVITE_MIN_ACCOUNT_AGE_DAYS else 0
        inv_member = guild.get_member(owner_uid)
        tier_key = runtime._invite_tier_for_member(guild, inv_member or inviter_obj)
        meta = C.INVITE_TIERS.get(tier_key, C.INVITE_TIERS["member"])
        now_c = C.now_cairo()
        try:
            milestones, levels = await asyncio.to_thread(
                runtime.xp_actions.invite, C.DB_FILE, guild.id, member.id, owner_uid, best_code, now, bool(is_fake),
                int(meta.get("xp", 50)) if inv_member is not None else None,
                C.INVITE_MILESTONES, now_c.strftime("%Y-%m"), now_c.strftime("%G-W%V"),
                cached_rows, fresh_snapshot)
        except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
            log.exception("Invite tracking outcome unknown")
            return inviter_obj, tier_key
        if inv_member is not None and levels is not None:
            old, new = levels
            if runtime.level_of(new) > runtime.level_of(old):
                try:
                    await runtime.grant_level_roles(inv_member, runtime.level_of(new))
                except Exception:
                    log.exception("Invite role update failed after commit")
            for target_n, bonus_xp, title_lbl in milestones:
                try:
                    me_emb = C.bidi_fix_embed(discord.Embed(
                        title=f"🏆 إنجاز دعوات جديد — {title_lbl}",
                        description=("🔒 إشعار خاص بصاحب البطاقة.\n"
                                     f"وصلت إلى **`{target_n}` دعوة حقيقية** وحصلت على مكافأة **`+{bonus_xp} XP`**!"),
                        color=meta["color"]))
                    await inv_member.send(embed=me_emb, allowed_mentions=discord.AllowedMentions.none(),
                                          delete_after=300)  # [إصلاح F-18] إشعار خاص مؤقت
                except Exception:
                    log.exception("Invite milestone notification failed after commit")
        return inviter_obj, tier_key

    # ══════════════════════ دليل الأوامر حسب الرتبة + بطاقة المستوى ══════════════════════
    def _is_member_streamer(member: discord.Member | None) -> bool:
        """يتحقق هل العضو صانع محتوى معتمد (برتبة الستريمر أو مسجّل في جدول streamers)."""
        if member is None or member.guild is None:
            return False
        st_r = runtime.get_role(member.guild, C.STREAMER_ROLE)
        if st_r and st_r in member.roles:
            return True
        try:
            return runtime.streamer_store.is_registered(runtime._db, member.guild.id, member.id)
        except Exception:
            return False


    def _detect_member_rank_info(member: discord.abc.User | None) -> tuple[int, bool, str, int]:
        """يرجع (staff_level, is_streamer, اسم الرتبة الفعلي بالعربي, لون مميز للرتبة)."""
        if not isinstance(member, discord.Member):
            return 1, False, "✅ عضو موثّق", P.PANEL_COLORS["success"]
        lvl = runtime.staff_level(member)
        is_st = _is_member_streamer(member)
        if lvl >= 5:
            return lvl, is_st, "👑 المؤسس", P.PANEL_COLORS["warning"]
        if lvl == 4:
            # نفرّق بين النائب ورئيس الإدارة للعرض الدقيق
            co_r = runtime._trusted_staff_role(member.guild, C.CO_FOUNDER_ROLE)
            if co_r and co_r in member.roles:
                return lvl, is_st, "⚜️ النائب", 0xE67E22
            return lvl, is_st, "🛡️ رئيس الإدارة", P.PANEL_COLORS["danger"]
        if lvl == 3:
            return lvl, is_st, "⚔️ مشرف", P.PANEL_COLORS["roles"]
        if lvl == 2:
            return lvl, is_st, "🎧 الدعم الفني", P.PANEL_COLORS["hangout"]
        if is_st:
            return 1, True, "🎥 صانع محتوى", 0x9146FF
        ver_r = runtime.get_role(member.guild, C.VERIFIED_ROLE)
        if ver_r and ver_r in member.roles:
            return 1, False, "✅ عضو موثّق", P.PANEL_COLORS["success"]
        return 1, False, "🌱 عضو في السيرفر", P.PANEL_COLORS["info"]


    def _allowed_help_sections(member: discord.abc.User | None) -> list[tuple]:
        """يرجع فقط أقسام الأوامر التي تفتحها رتبة هذا العضو (لا يظهر أوامر الإدارة للأعضاء العاديين!)."""
        lvl, is_st, _, _ = runtime._detect_member_rank_info(member)
        if lvl == 1 and not is_st:
            verified = (isinstance(member, discord.Member) and member.guild is not None
                        and (role := runtime.get_role(member.guild, C.VERIFIED_ROLE)) is not None
                        and role in member.roles)
            if not verified:
                return [("start", "🌱 ابدأ هنا", [
                    ("القوانين", "اقرأ القوانين أولًا."),
                    ("التفعيل", "افتح قناة التفعيل واتبع خطوات اللوحة."),
                    ("الدعم", "لو احتجت مساعدة تواصل مع فريق الدعم."),
                ])]
        out = []
        for key, title, items in C.HELP_SECTIONS:
            if key == "streamer":
                if is_st or lvl >= 4:
                    out.append((str(key), title, items))
            elif isinstance(key, int) and lvl >= key:
                out.append((str(key), title, items))
        return out


    def _build_quick_level_embed(guild: discord.Guild, member: discord.Member, *, summary=None) -> discord.Embed:
        """يبني بطاقة مستواي السريعة (Ephemeral) لكل شخص لوحده — صفر سبام في الشات."""
        gid, uid = guild.id, member.id
        if summary is None:
            summary = runtime.profile_summary.quick_level(C.DB_FILE, gid, uid)
        xp, rank_num, streak = summary
        lvl = runtime.level_of(xp)
        prev_xp = C.LEVEL_XP_FACTOR * lvl * lvl
        need_xp = runtime.next_level_xp(lvl)
        span = max(1, need_xp - prev_xp)
        cur_in = max(0, xp - prev_xp)
        pct = min(100, int((cur_in / span) * 100))
        filled = round(pct / 10)
        bar = "🟧" * filled + "⬛" * (10 - filled)
        ex = runtime.F.get_user_profile_extras(gid, uid, member)

        next_role_txt = "👑 وصلت لأعلى رتبة تفاعل (**أسطورة**)!"
        for min_l, fast_l, min_d, min_st, rname in C.LEVEL_PROGRESSION:
            if min_l == 0:
                continue
            if lvl < min_l:
                next_role_txt = (
                    f"الرتبة التالية: {rname}.\n"
                    f"تتحقق عند المستوى **{min_l}** (باقٍ لك `{min_l - lvl}` مستويات).\n"
                    f"ومسار الاستمرارية: **`L{fast_l}`** مع `{min_d}` يومًا في السيرفر أو ستريك `{min_st}`."
                )
                break

        e = discord.Embed(
            title=f"📈 مستواك الآن يا {member.display_name}",
            description=(
                f"{bar} **`{pct}%`** نحو المستوى **{lvl + 1}**\n"
                f"> ✨ الخبرة: **`{xp:,} XP`** (متبقي `{max(0, need_xp - xp):,} XP`)\n"
                f"> 🏁 ترتيبك بالسيرفر: **`#{rank_num}`** • 🔥 ستريك `/daily`: **`{streak}` يوم**\n"
                f"> 🫡 الشرف: **`{ex['honor']}`** • ❤️ GG: **`{ex['gg_points']}`** • 🛡️ حرس الستريك: **`{ex['streak_shield']}`**\n"
                f"╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
                f"🎯 **الترقية القادمة:** {next_role_txt}\n"
                "-# 💡 للكارت البصري الكامل اكتب `/profile` • استلم مكافأتك اليومية بـ `/daily`"
            ),
            color=P.PANEL_COLORS["orange"],
            timestamp=discord.utils.utcnow())
        e.set_thumbnail(url=member.display_avatar.url)
        return e


    async def send_quick_level_ephemeral(interaction: discord.Interaction):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            summary = await asyncio.to_thread(runtime.profile_summary.quick_level, C.DB_FILE,
                                              interaction.guild.id, interaction.user.id)
            emb = runtime._build_quick_level_embed(interaction.guild, interaction.user, summary=summary)
        except (runtime.connection.DatabaseError, OSError, ValueError, TypeError):
            runtime.log.exception("Quick level snapshot unavailable")
            return await interaction.followup.send("⚠️ تعذّر عرض المستوى الآن.", ephemeral=True,
                                                   allowed_mentions=discord.AllowedMentions.none())
        await interaction.followup.send(embed=emb, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    def _build_rank_help_embed(member: discord.abc.User | None, selected_key: str = "all") -> discord.Embed:
        """يبني إيمبد دليل الأوامر الذكي المُخصّص لرتبة العضو فقط."""
        _lvl, _is_st, rank_label, rank_col = runtime._detect_member_rank_info(member)
        sections = runtime._allowed_help_sections(member)
        total_cmds = sum(len(items) for _, _, items in sections)
        e = discord.Embed(
            title=f"🧭 دليل أوامرك الذكي — {C.SERVER_NAME}",
            color=rank_col,
            timestamp=discord.utils.utcnow())
        e.description = (
            f"🏷️ **رتبتك الحالية:** {rank_label}\n"
            f"🔓 **الأقسام المفتوحة لرتبتك:** `{len(sections)}` أقسام (`{total_cmds}` مجموعة أوامر)\n"
            "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
            "-# ✦ دليل مختصر حسب رتبتك؛ بعض الأوامر لها شروط أو صلاحيات إضافية."
        )
        if selected_key == "all":
            for _k, title, items in sections:
                body = "\n".join(f"`{c}` — {d}" for c, d in items)
                e.add_field(name=title, value=body[:1024], inline=False)
        else:
            for k, title, items in sections:
                if k == selected_key:
                    body = "\n".join(f"◈ `{c}`\n> {d}" for c, d in items)
                    e.add_field(name=title, value=body[:1024], inline=False)
                    break
        e.set_footer(text="التحقق النهائي من الصلاحيات عند التنفيذ • ظاهر لك فقط")
        return C.bidi_fix_embed(e)


    class RankHelpView(_SafeView):
        """واجهة Pro تفاعلية لدليل الأوامر حسب الرتبة — تعرض للعضو أقسام رتبته فقط."""
        def __init__(self, member: discord.abc.User | None, selected_key: str = "all"):
            super().__init__(timeout=180)
            self.member = member
            sections = runtime._allowed_help_sections(member)
            if len(sections) > 1:
                opts = [
                    discord.SelectOption(
                        label="📋 عرض كل أوامري المتاحة",
                        value="all",
                        description="جميع الأوامر المفتوحة لرتبتك في شاشة واحدة",
                        default=(selected_key == "all"),
                    )
                ]
                for k, title, items in sections:
                    opts.append(discord.SelectOption(
                        label=title[:95],
                        value=k,
                        description=f"{len(items)} أوامر واختصارات متاحة لرتبتك",
                        default=(selected_key == k),
                    ))
                sel = discord.ui.Select(placeholder="🗂️ اختر قسم الأوامر...", options=opts)

                async def _on_sel(interaction: discord.Interaction):
                    val = sel.values[0]
                    await interaction.response.edit_message(
                        embed=runtime._build_rank_help_embed(interaction.user, val),
                        view=runtime.RankHelpView(interaction.user, val))

                sel.callback = _on_sel
                self.add_item(sel)

            if sections and sections[0][0] == "start":
                return

            lvl_btn = discord.ui.Button(label="📈 مستواي الآن", style=discord.ButtonStyle.success)

            async def _on_lvl(interaction: discord.Interaction):
                await runtime.send_quick_level_ephemeral(interaction)

            lvl_btn.callback = _on_lvl
            self.add_item(lvl_btn)

            q_btn = discord.ui.Button(label="🎁 مهامي اليومية", style=discord.ButtonStyle.primary)

            async def _on_q(interaction: discord.Interaction):
                await runtime.F.send_quests_ephemeral(interaction)

            q_btn.callback = _on_q
            self.add_item(q_btn)








    @app_commands.command(name="about", description="ℹ️ تعرّف على Sam Official وميزات البوت")
    async def about_cmd(interaction: discord.Interaction):
        """Public bot information; available in DMs and before server verification."""
        embed = discord.Embed(
            title=f"ℹ️ عن {C.SERVER_NAME}",
            description=(
                "Sam Official رفيق مجتمع الألعاب في Clan of Brothers.\n"
                "يوفّر أدوات للغرف الذكية، التفاعل، المستويات والفعاليات، بالعربية والإنجليزية.\n\n"
                "اكتب `/help` لمعرفة الأوامر المتاحة لك؛ لا تمنح هذه الصفحة صلاحيات إدارية."
            ),
            color=0xF1C40F,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(
            name="🎮 المجتمع",
            value="غرف لعب وصوت، مستويات ومهام، دعوات وأنشطة مجتمعية.",
            inline=False,
        )
        embed.add_field(
            name="🛡️ الاستخدام الآمن",
            value="الأوامر الحساسة تبقى مقيّدة حسب الرتبة؛ استخدم `/help` لمراجعة المتاح لك.",
            inline=False,
        )
        embed.set_footer(text=C.append_creator_signature())
        C.bidi_fix_embed(embed)
        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


    @app_commands.command(name="daily",
                      description="مكافأة يومية متصاعدة — كل يوم تشيك والخبرة بتكبر")
    async def daily_cmd(interaction: discord.Interaction):
        if not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        now = C.now_cairo()
        next_mid = runtime.datetime.combine(now.date() + runtime.timedelta(days=1),
                                    runtime.datetime.min.time(), tzinfo=C.BOT_TZ)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            status, streak, xp, shield_used, _old, new = await asyncio.to_thread(
                runtime.daily_claim.claim, C.DB_FILE, interaction.guild.id, interaction.user.id, now.date(),
                C.DAILY_BASE_XP, C.DAILY_STEP_XP, C.DAILY_MAX_XP, interaction.id)
        except (runtime.connection.DatabaseError, OSError, ValueError, TypeError) as ex:
            log.exception("Daily claim failed or outcome unknown")
            # إصلاح L35: رفض التاريخ المستقبلي (تراجع ساعة المضيف) له رسالة واضحة بدل رسالة
            # عامة مضللة — العضو يعرف السبب الحقيقي ومتى يعود.
            if isinstance(ex, ValueError) and "future" in str(ex):
                return await interaction.followup.send(
                    "🕒 ساعة المضيف تراجعت عن آخر استلام مخزّن — المكافأة متاحة لما يتعدى "
                    "التاريخ المخزّن. راجع مزوّد الاستضافة لتصحيح الساعة.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return await interaction.followup.send(
                "⚠️ تعذّر تأكيد المكافأة؛ راجع رصيدك قبل المحاولة.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if status == "already":
            e = discord.Embed(
                title="🎁 المكافأة اليومية — استلمتها النهارده!",
                description=(f"🔥 ستريكك الحالي: **{streak} يوم متواصل**\n"
                             f"📅 المكافأة الجاية: {C.discord_ts_full(next_mid)}\n"
                             "كمّل تشيك كل يوم عشان الخبرة تزيد!"),
                color=0xF1C40F)
            return await interaction.followup.send(embed=e, ephemeral=True,
                                                   allowed_mentions=discord.AllowedMentions.none())
        # فحص ترقية الاستمرارية بعد تحديث الستريك (قد يرقّي العضو فورًا في سلّم Gamer → Legend!)
        promo_line = ""
        try:
            promoted = await runtime.grant_level_roles(interaction.user, runtime.level_of(new))
            if promoted:
                promo_line = f"\n🎉 **ترقية استمرارية!** حصلت تلقائيًا على رتبة **{promoted[0]}**!"
        except Exception:
            log.exception("Daily streak role promotion failed after reward commit")
        keep = ("🛡️ **حرس الستريك أنقذ ستريكك تلقائيًا!** استمر!"
                if shield_used else
                (f"استمرت **{streak}** يوم ورا بعض — استمر!" if streak > 1 else "ابدأ ستريك — بكره تاني!"))
        e = discord.Embed(
            title=f"🎁 المكافأة اليومية — يوم {streak} متواصل!",
            description=(
                f"✅ واخد **+{xp} XP**\n"
                f"📈 كل يوم تشيك فيه = +{C.DAILY_STEP_XP} زيادة "
                f"(بحد أقصى {C.DAILY_MAX_XP})\n"
                f"📅 المكافأة الجاية: {C.discord_ts_full(next_mid)}\n"
                f"{keep}{promo_line}\n"
                "───────────────\n"
                "🔥 كمّل تشيك كل يوم — مستنيينك بكره!"),
            color=0x2ECC71)
        e.set_thumbnail(url=interaction.user.display_avatar.url)
        await interaction.followup.send(embed=e, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    return SimpleNamespace(
        about_cmd=about_cmd,
        daily_cmd=daily_cmd,
        ReportModal=ReportModal,
        report_message=report_message,
        suggest_card_embed=suggest_card_embed,
        WelcomeGreetView=WelcomeGreetView,
        SuggestionView=SuggestionView,
        _render_welcome_card_sync=_render_welcome_card_sync,
        make_welcome_card=make_welcome_card,
        _render_invite_card_sync=_render_invite_card_sync,
        make_invite_card=make_invite_card,
        _welcome_static_panel_embed=_welcome_static_panel_embed,
        send_rank_help_ephemeral=send_rank_help_ephemeral,
        _is_member_streamer=_is_member_streamer,
        _detect_member_rank_info=_detect_member_rank_info,
        _allowed_help_sections=_allowed_help_sections,
        _build_quick_level_embed=_build_quick_level_embed,
        send_quick_level_ephemeral=send_quick_level_ephemeral,
        _build_rank_help_embed=_build_rank_help_embed,
        RankHelpView=RankHelpView,
        _command_mention=_command_mention,
        send_invite_card_ephemeral=send_invite_card_ephemeral,
        send_member_activities_card=send_member_activities_card,
        _AnnounceQuickModal=_AnnounceQuickModal,
        _MVPQuickView=_MVPQuickView,
        _RaidModeQuickView=_RaidModeQuickView,
        MemberQuickGuideView=MemberQuickGuideView,
        LevelUpQuickView=LevelUpQuickView,
        _commands_guide_embed=_commands_guide_embed,
        _staff_security_matrix_embed=_staff_security_matrix_embed,
        StaffOpsGuideView=StaffOpsGuideView,
        _staff_ops_guide_embed=_staff_ops_guide_embed,
        _levelup_guide_embed=_levelup_guide_embed,
        help_cmd=help_cmd,
        _is_allowed_media_url=_is_allowed_media_url,
        handle_suggestions=handle_suggestions,
        _invite_btn_cd=_invite_btn_cd,
        _invite_tier_for_member=_invite_tier_for_member,
        _get_personal_invite_row=_get_personal_invite_row,
        _record_invite_card_pointer=_record_invite_card_pointer,
        _invite_target_channel=_invite_target_channel,
        _ensure_personal_invite=_ensure_personal_invite,
        _create_timed_personal_invite=_create_timed_personal_invite,
        _invite_share_text=_invite_share_text,
        _invite_card_embed=_invite_card_embed,
        _sync_personal_invite_tier=_sync_personal_invite_tier,
        invite_hub_panel_embed=invite_hub_panel_embed,
        _InviteDurationSelect=_InviteDurationSelect,
        InviteShareToolsView=InviteShareToolsView,
        _send_private_invite_card=_send_private_invite_card,
        InviteHubView=InviteHubView,
        invites_cmd=invites_cmd,
        _refresh_invites=_refresh_invites,
        on_invite_create=on_invite_create,
        on_invite_delete=on_invite_delete,
        _track_invite=_track_invite,
        # نفس قاموس الإسنادات الأخيرة (مرجع حي) — يستخدمه منظّف الذاكرة في bot.py (L13-fix)
        _recent_invite_attributions=_RECENT_INVITE_ATTRIBUTIONS,
    )


class Community(commands.Cog):
    """Community controls using the host's state and transactional services."""

    def __init__(self, bindings, safe_view, safe_modal):
        self.components = _make_components(_Runtime(bindings), safe_view, safe_modal)

    def register_welcome_view(self, bot):
        bot.add_view(self.components.WelcomeGreetView())

    def register_suggestion_view(self, bot):
        bot.add_view(self.components.SuggestionView())

    def register_guide_views(self, bot):
        ui = self.components
        for cls in (ui.MemberQuickGuideView, ui.LevelUpQuickView, ui.StaffOpsGuideView, ui.InviteHubView):
            bot.add_view(cls())
