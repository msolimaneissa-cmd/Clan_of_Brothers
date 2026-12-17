"""Panel presentation, role selection, audit and gated publishing.

Application services and the Safe view base are supplied at startup. Importing
this module never initializes a database or contacts Discord.
"""
import asyncio
import io
import logging
import secrets
import sqlite3
import time
from types import SimpleNamespace

import discord
from discord import app_commands
from discord.ext import commands

import config as C
import runtime_cache
import panel_publish_store

log = logging.getLogger(__name__)


# ════════════ إصلاح H27: ميزانية REST عامة لعمليات فحص اللوحات ════════════
# حدود القناة الواحدة (_PANEL_AUDIT_LIMIT / _PANEL_ARCHIVE_LIMIT) مش كفاية —
# سيرفر بألف+ قناة كان ممكن يتطلب آلاف طلبات REST في عملية واحدة. دلوقتي كل
# عملية فحص ليها سقف قنوات وسقف زمني موحّد، مع خروج مبكر وملخص صريح للمفحوص/المتخطى.
_PANEL_SCAN_MAX_CHANNELS = 300        # أقصى عدد قنوات يُفحص تاريخها في العملية الواحدة
_PANEL_SCAN_DEADLINE_SECONDS = 60.0   # سقف زمني للعملية الواحدة قبل الإيقاف المبكر

# إصلاح M33: مقياس "النسخ المكررة المنظّفة" في هذا الموديول صفر بنيويًا —
# لا يوجد أي مسار dedup هنا (حذف النسخ المكتشفة محظور تمامًا بدون اعتماد إداري
# صريح، والتنظيف الفعلي موجود في مسار الاستضافة فقط). عشان المقياس اللي بيوصل
# للمالك في /setup يفضل صادق، بترجع الدوال الثابت أدناه بدل متغيّر شكلي يوحي
# إنه بيتحدث.
_PANELS_DEDUP_ACTIONS = 0   # صفر دائمًا: لا يوجد dedup في هذا الموديول بالتصميم


class _PanelScanBudget:
    """ميزانية REST موحّدة لعملية فحص واحدة (إصلاح H27).

    تُستهلك "قناة" لكل قناة يُقرأ تاريخها، وتتوقف العملية مبكرًا عند بلوغ
    السقف العددي أو انتهاء المهلة الزمنية؛ الباقي يُحسب متخطى ويُبلّغ عنه بصدق.
    """

    __slots__ = ("max_channels", "deadline", "scanned", "skipped", "stopped")

    def __init__(self, *, max_channels=None, deadline_seconds=None):
        self.max_channels = (_PANEL_SCAN_MAX_CHANNELS if max_channels is None
                             else max(1, int(max_channels)))
        seconds = (_PANEL_SCAN_DEADLINE_SECONDS if deadline_seconds is None
                   else max(0.0, float(deadline_seconds)))
        self.deadline = time.monotonic() + seconds
        self.scanned = 0
        self.skipped = 0
        self.stopped = False

    @property
    def depleted(self):
        if self.scanned >= self.max_channels:
            return True
        if time.monotonic() >= self.deadline:
            return True
        return False

    def claim(self):
        """حجز قناة واحدة للفحص؛ False عند نفاد الميزانية (حد أو وقت)."""
        if self.depleted:
            self.stopped = True
            return False
        self.scanned += 1
        return True

    def skip(self, count=1):
        self.skipped += max(0, int(count))

    def summary_line(self):
        state = "انتهت ميزانية الفحص مبكرًا" if self.stopped else "اكتمل الفحص ضمن الميزانية"
        return (f"📊 ميزانية الفحص (حد {_PANEL_SCAN_MAX_CHANNELS} قناة / "
                f"{_PANEL_SCAN_DEADLINE_SECONDS:.0f}s): فحصنا {self.scanned} وتخطينا "
                f"{self.skipped} — {state}.")


class _Runtime:
    def __init__(self, bindings):
        self._bindings = bindings

    def __getattr__(self, name):
        try:
            return self._bindings[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _make_components(runtime, _SafeView):
    """Bind shared services without importing the bot or its database."""
    def roles_panel_embeds():
        rank_details = runtime._progression_thresholds_text()
        e1 = discord.Embed(
            title="🌍 الدول والجنسيات",
            description=(
                f"{C.panel_rule(20)}\n"
                f"{C.panel_section('اختر دولتك')}\n"
                + C.panel_bullets([
                    "اختر دولة عربية من القائمة الأولى.",
                    "اختر دولة أخرى من القائمة الثانية، أو حدّد «دولي» إذا لم تجدها.",
                ])
            ),
            color=C.PANEL_COLORS["roles"])
        e2 = discord.Embed(
            title="🎮 الرتب والتقديمات",
            description=(
                f"{C.panel_rule(20)}\n"
                f"{C.panel_section('الترقي التلقائي')}\n"
                + C.panel_bullets([
                    "تبدأ بعد التحقق برتبة اللاعب.",
                    f"{rank_details}",
                ])
                + f"\n{C.panel_section('التقديم على الرتب الخاصة')}\n"
                + C.panel_bullets([
                    "استخدم أزرار التقديم لصانع المحتوى أو الرتبة الخاصة.",
                    "تراجع الإدارة الطلبات يدويًا؛ رتب الإدارة يمنحها المؤسس فقط.",
                ])
            ),
            color=C.PANEL_COLORS["primary"])
        e3 = discord.Embed(
            title="📺 المتابعة والتنبيهات",
            description=(
                f"{C.panel_rule(20)}\n"
                f"{C.panel_section('خصّص التنبيهات')}\n"
                + C.panel_bullets([
                    "تابع صانع المحتوى المفضّل لتصلك إشعارات البث.",
                    "استخدم الأزرار لتشغيل تنبيهات الأخبار أو العامة، واضغط مرة أخرى لإيقافها.",
                ])
            ),
            color=C.PANEL_COLORS["danger"])
        # إصلاح M33: قائمة متابعة الصنّاع لقطة ثابتة تُبنى وقت تحديث اللوحة (من قاعدة
        # البيانات لحظة البناء) — الصانع المضاف/المحذوف بعدها لا يتغير في القائمة
        # حتى مزامنة اللوحات القادمة؛ نوثّق ذلك بصدق في فوتر اللوحة بدل الوهم.
        e3.set_footer(text="قائمة الصنّاع لقطة من آخر مزامنة للوحات؛ الجديد يظهر بعد التحديث القادم.")
        return [e1, e2, e3]


    async def _set_nation(interaction, chosen: str):
        member = interaction.user
        guild = interaction.guild
        if guild is None or not isinstance(member, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        added, to_remove = None, []
        for rname in C.ALL_NATION_NAMES + [C.INTERNATIONAL_ROLE]:
            r = runtime.get_role(guild, rname)
            if r is None:
                continue
            if rname == chosen:
                added = r
            elif r in member.roles:
                to_remove.append(r)
        if added is None:
            return await interaction.response.send_message(
                "⚠️ رتبة الجنسية مش موجودة — شغّل `/setup`", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        removed = []
        if to_remove:
            try:
                await member.remove_roles(*to_remove, reason="تحديث الجنسية")
                removed = [r.name for r in to_remove]
            except Exception:  # noqa: BLE001 - preserve Discord failure boundary
                for r in to_remove:
                    try:
                        await member.remove_roles(r, reason="تحديث الجنسية")
                        removed.append(r.name)
                    except Exception:
                        log.exception("Unable to update an individual role")
        to_add = []
        if added not in member.roles:
            to_add.append(added)
        is_foreign = (chosen == C.INTERNATIONAL_ROLE) or any(
            chosen == C.nation_role_name(e, c) for e, c in C.FOREIGN_NATIONS)
        if to_add:
            try:
                await member.add_roles(*to_add, reason="تحديث الجنسية")
            except Exception as e:  # noqa: BLE001 - preserve Discord failure boundary
                # إصلاح L21: نص استثناء Discord الخام لا يُعرض للمستخدم؛ التفاصيل في السجل فقط.
                log.warning("Nation role update failed (guild=%s, member=%s): %s",
                            getattr(interaction.guild, "id", "?"), getattr(member, "id", "?"), e)
                return await interaction.followup.send(
                    "❌ تعذّر تحديث الرتب — حاول تاني أو راجع السجل.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if is_foreign:
            msg = f"🌍 Your country role is now: **{added.name}**"
            if removed:
                msg += "\n🗑️ Removed previous: " + ", ".join(removed)
            msg += "\n" + C.NATION_TIP_EN
        else:
            msg = f"🌍 جنسيتك دلوقتي: **{added.name}**"
            if removed:
                msg += "\n🗑️ اتشالت: " + ", ".join(removed)
            msg += "\n" + C.NATION_TIP_AR
        await interaction.followup.send(msg, ephemeral=True)


    # [إصلاح I19] واجهة GamesSelect المعطلة حُذفت نهائيًا: كانت وعدًا كاذبًا
    # («اختر ألعابك… يفتح تشانلات اللعبة») في وقت لا توجد رتب ألعاب ولا قنوات لكل لعبة،
    # ولم تكن مرتبطة بأي View مسجّل — أي ضغطة عليها كانت لا تصل لأي معالج.
    # الألعاب تُكتشف من نشاط Discord داخل الروم، ولوحة الرتب الفعلية هي GamesPanelView.


    class ArabNationSelect(discord.ui.Select):
        def __init__(self):
            opts = [discord.SelectOption(label=c, emoji=e,
                                         value=runtime.nation_role_name_safe(e, c))
                    for e, c in C.ARAB_NATIONS]
            super().__init__(placeholder="🏴 اختر دولتك العربية",
                             options=opts, min_values=1, max_values=1,
                             custom_id="sel_nation_ar")

        async def callback(self, interaction: discord.Interaction):
            await runtime._set_nation(interaction, self.values[0])


    def nation_role_name_safe(e, c):
        return f"{e} {c}"


    class ForeignNationSelect(discord.ui.Select):
        def __init__(self):
            opts = [discord.SelectOption(label=c, emoji=e,
                                         value=runtime.nation_role_name_safe(e, c))
                    for e, c in C.FOREIGN_NATIONS]
            opts.append(discord.SelectOption(
                label="دولي — دولتي غير موجودة", emoji="🌐",
                value=C.INTERNATIONAL_ROLE,
                description="لو دولتك مش في القائمة اختار «دولي»"))
            super().__init__(placeholder="🌍 مش عربي؟ اختر دولتك",
                             options=opts, min_values=1, max_values=1,
                             custom_id="sel_nation_fr")

        async def callback(self, interaction: discord.Interaction):
            await runtime._set_nation(interaction, self.values[0])


    class StreamerFollowSelect(discord.ui.Select):
        """قائمة صنّاع المحتوى — تتحدث تلقائيًا مع /streamer-admin add|remove.

        إصلاح M33 توثيقًا للصدق: خيارات القائمة لقطة من قاعدة البيانات لحظة بناء
        اللوحة (أو تسجيل العرض الثابت عند الإقلاع) — العنصر المضاف بعدها يظهر
        في المزامنة القادمة للوحة، والضغطة نفسها تعيد التحقق من قاعدة البيانات.
        """

        def __init__(self, guild: discord.Guild = None):
            opts = []
            if guild is not None:
                rows = runtime._db.execute("SELECT user_id FROM streamers WHERE guild_id=?",
                                   (guild.id,)).fetchall()
                for (uid,) in rows[:25]:
                    member = guild.get_member(uid)
                    label = (member.display_name if member else f"streamer-{uid}")[:100]
                    opts.append(discord.SelectOption(label=label, value=str(uid),
                                                     emoji="📺",
                                                     description="اتبع وخد رتبة المتابعين"))
            if not opts:
                opts = [discord.SelectOption(label="مفيش ستريمرز لسه",
                                             value="__none__", emoji="💤")]
            super().__init__(placeholder="📺 اتبع ستريمر",
                             options=opts, custom_id="sel_follow_streamer")

        async def callback(self, interaction: discord.Interaction):
            if self.values[0] == "__none__":
                return await interaction.response.send_message(
                    "لسه مفيش ستريمرز — قدّم من 🎫 الدعم!", ephemeral=True)
            guild = interaction.guild
            if guild is None:
                return await interaction.response.send_message("للسيرفرات فقط.",
                                                               ephemeral=True)
            try:
                uid = int(self.values[0])
            except (ValueError, TypeError):
                # M-fix: خيار قديم من لوحة معدّلة — بدل ValueError في كل ضغطة
                return await interaction.response.send_message(
                    "❌ قسم الستريمر ده مش موجود — جرّب تحدّث اللوحة.", ephemeral=True)
            def _db_read_row_284(db):
                return db.execute("SELECT followers_role_id FROM streamers "
                                  "WHERE guild_id=? AND user_id=?",
                                  (guild.id, uid)).fetchone()
            row = await runtime.connection.run_serialized_async(runtime._db, _db_read_row_284)
            if not row or not row[0]:
                return await interaction.response.send_message(
                    "❌ قسم الستريمر ده مش موجود.", ephemeral=True)
            role = guild.get_role(row[0])
            if role is None:
                return await interaction.response.send_message(
                    "❌ رتبة المتابعين اتشالت — بلّغ الإدارة.", ephemeral=True)
            member = interaction.user
            if role in member.roles:
                await member.remove_roles(role, reason="unfollow streamer")
                await interaction.response.send_message(
                    f"➖ اتشيلت من متابعين **{role.name}**.", ephemeral=True)
            else:
                await member.add_roles(role, reason="follow streamer")
                await interaction.response.send_message(
                    f"✅ اتبعت **{role.name}** — روح شوف قنواته!", ephemeral=True)


    class RulesAckView(_SafeView):
        """زر «فهمت القوانين» على لوحة القواعد — رد ephemeral يوجّه للخطوة التالية."""
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="✅ فهمت القوانين",
                           style=discord.ButtonStyle.success, custom_id="rules_ack")
        async def ack(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None:
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            verify_ch = runtime.find_text_channel(interaction.guild, C.CH_VERIFY)
            cmds_ch = runtime.find_text_channel(interaction.guild, C.CH_COMMANDS)
            parts = ["✅ **تمام! قريت القوانين وفهمتها.**"]
            if verify_ch is not None:
                parts.append(f"👉 الخطوة الجاية: فعّل عضويتك من {verify_ch.mention}.")
            if cmds_ch is not None:
                parts.append(f"🧭 بعد التفعيل: كل أوامرك في {cmds_ch.mention} — والأزرار تنفّذ بدل الكتابة.")
            await interaction.response.send_message(
                "\n".join(parts), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())


    class NationPanelView(_SafeView):
        """لوحة الجنسيات — رسالة بتاعت قوائم الدول بس."""
        def __init__(self, guild: discord.Guild = None):
            super().__init__(timeout=None)
            self.add_item(runtime.ArabNationSelect())
            self.add_item(runtime.ForeignNationSelect())


    class GamesPanelView(_SafeView):
        """لوحة سلّم رتب اللاعبين والتقديمات: مزامنة رتبة المستوى (بداية Gamer ← حتى Legend) + تقديم يدوي للستريمرز والبنات."""
        def __init__(self, guild: discord.Guild = None):
            super().__init__(timeout=None)

        @discord.ui.button(label="🎮 تحديث رتبة مستواي", style=discord.ButtonStyle.primary,
                           custom_id="role_gamer_toggle", row=0)
        async def toggle_gamer(self, interaction: discord.Interaction,
                               button: discord.ui.Button):
            guild = interaction.guild
            member = interaction.user if isinstance(interaction.user, discord.Member) else None
            if guild is None or member is None:
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            def _db_read_xrow_349(db):
                return db.execute("SELECT xp FROM xp WHERE guild_id=? AND user_id=?",
                                   (guild.id, member.id)).fetchone()
            xrow = await runtime.connection.run_serialized_async(runtime._db, _db_read_xrow_349)
            cur_lvl = runtime.level_of(int(xrow[0])) if xrow else 0
            granted = await runtime.grant_level_roles(member, cur_lvl)
            tier_name, days_in, streak_n = runtime._compute_progression_rank(member, cur_lvl)
            msg = (
                f"🎮 **رتبتك الحالية في السلّم:** {tier_name}\n"
                f"> ⭐ مستواك: **المستوى {cur_lvl}** • 📅 استمراريتك: **`{days_in}` يوم** • 🔥 ستريك `/daily`: **`{streak_n}` يوم**\n"
                f"> {'✅ تم تحديث رتبتك بنجاح!' if granted else '✅ رتبتك محدّثة بالفعل بأعلى درجة مستحقة!'}\n"
                f"-# رتبتك في السلّم: {tier_name} (المستوى {cur_lvl} • {days_in} يوم • ستريك {streak_n} يوم)"
            )
            await interaction.followup.send(msg, ephemeral=True)

        @discord.ui.button(label="📺 تقديم ستريمر",
                           style=discord.ButtonStyle.secondary,
                           custom_id="role_apply_streamer", row=0)
        async def apply_streamer(self, interaction: discord.Interaction,
                                 button: discord.ui.Button):
            await interaction.response.send_modal(runtime.TicketStreamerModal())

        @discord.ui.button(label="🌸 تقديم رتبة بنات",
                           style=discord.ButtonStyle.secondary,
                           custom_id="role_apply_girls", row=0)
        async def apply_girls(self, interaction: discord.Interaction,
                              button: discord.ui.Button):
            await interaction.response.send_modal(runtime.TicketPrincessModal())


    async def _toggle_alert_role(interaction: discord.Interaction, role_name: str) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        role = runtime.get_role(guild, role_name)
        if role is None:
            return await interaction.response.send_message(
                "⚠️ الرتبة مش موجودة — شغّل `/setup`.", ephemeral=True)
        member = interaction.user
        if role in member.roles:
            await member.remove_roles(role, reason="إلغاء اشتراك التنبيهات")
            return await interaction.response.send_message(
                f"➖ اتشالت منك رتبة **{role.name}** — مش هتنبّهولك تاني.", ephemeral=True)
        await member.add_roles(role, reason="اشتراك التنبيهات")
        await interaction.response.send_message(
            f"✅ اتبعتلك رتبة **{role.name}** — هننبهك فورًا!", ephemeral=True)


    class StreamerPanelView(_SafeView):
        """لوحة الستريمرز — قايمة المتابعة + أزرار رتب التنبيهات."""
        def __init__(self, guild: discord.Guild = None):
            super().__init__(timeout=None)
            self.add_item(runtime.StreamerFollowSelect(guild))

        @discord.ui.button(label="📢 الأخبار", style=discord.ButtonStyle.secondary,
                           custom_id="alert_news")
        async def alert_news(self, interaction: discord.Interaction,
                             button: discord.ui.Button):
            await runtime._toggle_alert_role(interaction, C.NEWS_ROLE)

        @discord.ui.button(label="🔔 تنبيهات", style=discord.ButtonStyle.secondary,
                           custom_id="alert_pings")
        async def alert_pings(self, interaction: discord.Interaction,
                              button: discord.ui.Button):
            await runtime._toggle_alert_role(interaction, C.PING_ROLE)


    async def upsert_panel(guild, channel, key, sender, extra_titles=None, extra_files=None,
                           *, skip_if_unchanged: bool = True, allow_create: bool = False) -> int:
        # أقفال العملية الواحدة فقط؛ لا تُغني عن منع تشغيل أكثر من نسخة من البوت.
        lock = runtime_cache.get_or_create_lock(runtime._PANEL_UPSERT_LOCKS, guild.id, max_entries=256)
        async with lock:
            return await runtime._upsert_panel_locked(
                guild, channel, key, sender, extra_titles, extra_files,
                skip_if_unchanged=skip_if_unchanged, allow_create=allow_create)


    async def _upsert_panel_locked(guild, channel, key, sender, extra_titles=None, extra_files=None,
                                   *, skip_if_unchanged: bool = True, allow_create: bool = False) -> int:
        """
        يحتفظ باللوحة المطابقة، ويعدّل المتغيّرة في مكانها دون حذف النسخ المكتشفة.
        أخطاء الجلب لا تؤدي إلى نشر نسخة عمياء، ورسائل الأعضاء لا تُعدّل أو تُحذف.
        """
        sender._last_changed = False
        sender._cleanup_errors = []
        sender._upsert_errors = []
        if channel is None or getattr(channel, "archived", False):
            raise RuntimeError("القناة غير متاحة أو مؤرشفة؛ تعذّر تحديث اللوحة")
        meta = getattr(sender, "_meta", {}) or {}
        fp = meta.get("fingerprint", "")
        img_sha = meta.get("img_sha", "")

        cfg = runtime.get_cfg(guild.id)
        panels = cfg.setdefault("panels", {})
        entry = panels.get(key)
        # [إصلاح سباق مرجع اللوحة] قيمة المرجع الملتقطة قبل أي انتظار لديسكورد؛
        # الحفظ لاحقاً يتحقق منها داخل المعاملة قبل أي كتابة.
        expected_msg = entry.get("msg") if isinstance(entry, dict) else None
        tracked_msg = None
        # إصلاح M33: المقياس ثابت بنيويًا (لا dedup في هذا الموديول) — الشرح أعلاه عند التعريف.
        duplicates_cleaned = _PANELS_DEDUP_ACTIONS
        if entry and isinstance(entry, dict) and entry.get("msg"):
            if entry.get("ch") and entry["ch"] != channel.id:
                channel = runtime._recorded_panel_channel(guild, channel, entry["ch"])
                if channel is None:
                    raise RuntimeError(f"قناة اللوحة المسجّلة {key} غير متاحة؛ لم يُنشر بديل")
            try:
                channel = await runtime._verify_active_panel_thread(guild, channel)
                candidate = await channel.fetch_message(entry["msg"])
            except discord.NotFound:
                candidate = None
            except Exception as ex:
                # [إصلاح البند 16] التفاصيل الداخلية للخطأ في سجل الكونسول فقط؛
                # واجهة الإدارة ترى نوع الخطأ دون نص الاستثناء الخام.
                log.exception("Panel %s fetch failed before upsert", key)
                raise RuntimeError(
                    f"تعذّر جلب اللوحة المسجّلة {key}؛ لم يُنشر بديل لتجنّب التكرار "
                    f"({C.error_label(ex)} — التفاصيل في سجل الكونسول)"
                ) from ex

            if candidate is not None:
                own_id = getattr(getattr(runtime.bot, "user", None), "id", None)
                candidate_author_id = getattr(getattr(candidate, "author", None), "id", None)
                if own_id is None:
                    raise RuntimeError(f"تعذّر التحقق من مالك اللوحة المسجّلة {key}")
                if candidate_author_id == own_id:
                    tracked_msg = candidate
                else:
                    # قد يكون معرّف الإعداد تالفًا؛ اترك رسالة العضو كما هي واطلب مراجعة.
                    log.warning("معرّف اللوحة %s يشير إلى رسالة ليست للبوت؛ تُركت دون تعديل", key)

        if tracked_msg is None:
            # سجل تالف أو مفقود لا يُستبدل ولا يُعتمد بالتخمين، حتى أثناء /setup.
            if entry and isinstance(entry, dict) and entry.get("msg"):
                raise RuntimeError(f"مرجع اللوحة {key} غير متاح أو ليس للبوت؛ يحتاج مراجعة إدارية")
            if not allow_create:
                raise RuntimeError(f"اللوحة {key} غير مسجّلة؛ لم تُنشر أو تُعتمد نسخة")
            exact_matches, identity_matches = await runtime._find_panel_history_matches(guild, channel, key, meta)
            if exact_matches or identity_matches:
                raise RuntimeError(f"وجدت لوحة محتملة للمفتاح {key}؛ يلزم اعتماد إداري قبل النشر")

        # [إصلاح البند 1] كل الكتابات الآن عبر cfg_update الذرية — قراءة جديدة
        # داخل معاملة BEGIN IMMEDIATE تمنع استبدال أي تعديل متزامن آخر
        # (مثل سجل قفل يدوي) بنسخة قديمة من الإعدادات.
        def _persist_panel_entry(doc, ch_id, msg_id, expected_msg):
            # [إصلاح سباق مرجع اللوحة] القراءة داخل المعاملة تأكد أن مرجع المفتاح
            # لم يتغيّر أثناء انتظار ديسكورد؛ تغيّره = تراجع كامل دون سحق
            # تسجيل كاتب آخر (الرسالة المنشورة تصبح مرشحًا يكشفه الفحص).
            panels_doc = doc.setdefault("panels", {})
            current = panels_doc.get(key)
            current_msg = current.get("msg") if isinstance(current, dict) else None
            if (current_msg or None) != (expected_msg or None):
                raise runtime.PanelReferenceChanged(
                    f"مرجع اللوحة {key} تغيّر أثناء النشر "
                    f"(المتوقع={expected_msg}، الحالي={current_msg})؛ تُرك الأحدث دون استبدال")
            panels_doc[key] = {
                "ch": ch_id, "msg": msg_id, "hash": fp, "img_sha": img_sha,
            }

        if tracked_msg is not None:
            expected_image = meta.get("image_name") if img_sha else None
            image_is_present = (
                not expected_image
                or any(
                    getattr(attachment, "filename", "") == f"{expected_image}.gif"
                    for attachment in getattr(tracked_msg, "attachments", ())
                )
            )
            content_matches = runtime._message_matches_panel(
                tracked_msg, meta.get("content"), meta.get("embed"),
                expected_image, meta.get("view"),
            )
            image_is_current = image_is_present and (
                not expected_image or entry.get("img_sha", "") == img_sha
            )
            if skip_if_unchanged and fp and image_is_current and content_matches:
                # نقارن الرسالة الفعلية؛ بصمة الإعداد وحدها لا تكفي إذا عُدّلت الرسالة يدويًا.
                if entry.get("hash") != fp or entry.get("img_sha", "") != img_sha:
                    try:
                        await asyncio.to_thread(runtime.cfg_update,
                            guild.id, lambda doc: _persist_panel_entry(
                                doc, channel.id, tracked_msg.id, expected_msg))
                    except runtime.PanelReferenceChanged:
                        log.warning("Panel %s fingerprint refresh skipped: "
                                    "reference changed concurrently", key)
                return duplicates_cleaned

            # التعديل في مكان الرسالة يحافظ على التثبيت والمعرّف ولا ينشئ نسخة ثانية.
            updated = await sender(tracked_msg)
            if updated is None:
                detail = " | ".join(sender._upsert_errors[-4:]) or "تعذّر تعديل الرسالة"
                raise RuntimeError(f"فشل تعديل اللوحة {key}; أُبقيت القديمة: {detail}")
            sender._last_changed = True
            try:
                await asyncio.to_thread(runtime.cfg_update,
                    guild.id, lambda doc: _persist_panel_entry(
                        doc, channel.id, tracked_msg.id, expected_msg))
            except runtime.PanelReferenceChanged as ex:
                # تعديل ديسكورد تم فعلًا لكن مرجعًا أحدث سجّله مسار آخر أثناء
                # الانتظار؛ لا سحق له — فشل مغلق يعرض للمراجعة.
                log.warning("Panel %s reference changed during edit: %s", key, ex)
                sender._last_changed = False
                raise RuntimeError(
                    f"تعارض مرجع اللوحة {key} أثناء التعديل؛ التسجيل الأحدث "
                    f"بقي دون استبدال — راجع الأرشيف ({C.error_label(ex)})") from ex
            # لا نحذف نسخًا مكتشفة بالتخمين قبل اختبار وموافقة صريحة.
            return duplicates_cleaned

        # لوحة غير موجودة، أو أن الإعداد كان يشير إلى رسالة عضو؛ أنشئ/اعتمد لوحة البوت فقط.
        replacement = await sender(None)
        if replacement is None:
            detail = " | ".join(sender._upsert_errors[-4:]) or "لم تُرجع واجهة Discord رسالة"
            raise RuntimeError(f"فشل نشر اللوحة {key}: {detail}")
        sender._last_changed = True
        try:
            await asyncio.to_thread(runtime.cfg_update,
                guild.id, lambda doc: _persist_panel_entry(
                    doc, channel.id, replacement.id, None))
        except runtime.PanelReferenceChanged as ex:
            # مرجع أحدث تسجّل أثناء الإرسال؛ لا سحق — النسخة الجديدة
            # ستوجدها أدوات الفحص كمرشّح للمعالجة الدولية.
            log.warning("Panel %s reference changed during publish: %s", key, ex)
            sender._last_changed = False
            raise RuntimeError(
                f"تضارب مع تسجيل مرجع أحدث للوحة {key} أثناء النشر؛ الأحدث "
                f"بقي دون استبدال — راجع الأرشيف ({C.error_label(ex)})") from ex
        return duplicates_cleaned


    def _get_guide_panel_specs():
        """Stable registry for informational guide panels, resolved from shared runtime bindings."""
        return (
            (C.CH_COMMANDS, "commands_guide", runtime._commands_guide_embed,
             runtime.MemberQuickGuideView, "commands_guide"),
            (C.CH_LEVELUP, "levelup_guide", runtime._levelup_guide_embed,
             runtime.LevelUpQuickView, "levelup_guide"),
            (C.CH_ADMIN, "staff_ops_guide", runtime._staff_ops_guide_embed,
             runtime.StaffOpsGuideView, "staff_ops_guide"),
        )


    def _get_static_panel_specs():
        return (
            (C.CH_RULES, "rules", C.rules_text, runtime.RulesAckView, None),
            (C.CH_VERIFY, "gate", C.gate_embed, runtime.GateView, "verify"),
            (C.CH_INVITES, "invites_hub", runtime.invite_hub_panel_embed, runtime.InviteHubView, "invites"),
            (C.CH_TICKETS, "tickets", runtime.ticket_panel_embed, runtime.TicketPanelView, "tickets"),
            (C.CH_SHOP, "shop", runtime.shop_panel_embed, runtime.ShopPanelView, "shop"),
            (C.CH_GAME_PLAY, "game_hub", runtime.game_hub_panel_embed, runtime.GameHubPanelView, "gaming"),
            (C.CH_SMART_ROOM, "smart_hub", runtime.hangout_hub_panel_embed, runtime.HangoutHubView, "smart_hub"),
            (C.CH_ADMIN_ROOMS, "admin_rooms", runtime.admin_rooms_panel_embed, runtime.AdminRoomManagerView, "admin_rooms"),
            (C.CH_WELCOME, "welcome_card", runtime._welcome_static_panel_embed, None, "welcome"),
        )


    async def _sync_roles_panels(guild: discord.Guild, *, silent_fingerprint_only: bool = False,
                                 tracked_only: bool = True) -> tuple[int, int, list[str]]:
        lock = runtime_cache.get_or_create_lock(runtime._PANEL_UPSERT_LOCKS, guild.id, max_entries=256)
        async with lock:
            return await runtime._sync_roles_panels_locked(
                guild, silent_fingerprint_only=silent_fingerprint_only,
                tracked_only=tracked_only)


    async def _sync_roles_panels_locked(guild: discord.Guild, *, silent_fingerprint_only: bool = False,
                                       tracked_only: bool = True) -> tuple[int, int, list[str]]:
        """يعدّل لوحة الرتب المسجّلة في مكانها ويترك النسخ الملتبسة دون حذف.

        إصلاح M33: مسار إنشاء الخانات الناقص (tracked_only=False) أُزيل — كل
        المستدعين الفعليين في الاستضافة يستخدمون tracked_only=True، وإنشاء لوحة
        جديدة يمر عبر مسار الاعتماد الصريح (/panel_publish) وليس المزامنة.
        المعامل بقي مقبولًا للتوافق مع توقيع الاستدعاء القديم؛ أي قيمة False
        تُعامل كوضع متتبّع فقط مع تسجيل تحذير صادق في السجل.
        """
        if not tracked_only:
            log.warning("roles panels sync: إنشاء الخانات الناقص أُزيل؛ تم التنفيذ بوضع المتتبّع فقط")
        changed, cleaned, errs = 0, _PANELS_DEDUP_ACTIONS, []
        roles_ch = runtime.find_text_channel(guild, C.CH_ROLES)

        cfg = runtime.get_cfg(guild.id)
        panels_ids = cfg.setdefault("panels", {})
        raw_roles_msgs = panels_ids.get("roles_multi") or []
        roles_msgs = list(raw_roles_msgs) if isinstance(raw_roles_msgs, (list, tuple)) else []
        role_channels = panels_ids.get("roles_multi_channels", [])
        if not isinstance(role_channels, (list, tuple)):
            return 0, 0, ["سجل قنوات الرتب غير صالح"]
        prev_hashes = panels_ids.get("roles_multi_hashes") or []
        prev_hashes = list(prev_hashes) if isinstance(prev_hashes, (list, tuple)) else []
        prev_img_sha = panels_ids.get("roles_img_sha", "")
        prev_img_shas = panels_ids.get("roles_multi_img_shas", [])
        prev_img_shas = list(prev_img_shas) if isinstance(prev_img_shas, (list, tuple)) else []
        ems = runtime.roles_panel_embeds()
        for key, em in zip(("roles_countries", "roles_ranks", "roles_alerts"), ems, strict=False):
            C.bidi_fix_embed(em)
            runtime._apply_panel_marker(em, key)
        views = [runtime.NationPanelView(guild), runtime.GamesPanelView(guild), runtime.StreamerPanelView(guild)]
        for view in views:
            runtime._format_outgoing_view(view)
        roles_path = runtime.asset_path("roles")
        role_gifs = []
        role_img_shas = []
        if roles_path:
            for embed, view in zip(ems, views, strict=False):
                embed.set_image(url="attachment://roles.gif")
                gif_data, gif_sha = await asyncio.to_thread(
                    runtime.panel_image.render_panel_gif, embed, view)
                role_gifs.append(gif_data)
                role_img_shas.append(gif_sha)
        else:
            role_gifs = [None] * len(ems)
            role_img_shas = [""] * len(ems)
        new_hashes = [
            runtime._panel_fingerprint(None, emb, vw, role_img_shas[idx])
            for idx, (emb, vw) in enumerate(zip(ems, views, strict=False))
        ]

        if silent_fingerprint_only:
            if len(roles_msgs) == len(ems) and all(roles_msgs) and not prev_hashes:
                # [إصلاح البند 1] كتابة ذرية على نسخة جديدة داخل المعاملة.
                # [إصلاح سباق مرجع اللوحة] الباطّنة تأكد داخل المعاملة أن البصمات
                # لم تتولّد من مسار آخر أثناء الانتظار؛ وإلا تراجع الكامل.
                def _persist_hashes(d):
                    p = d.setdefault("panels", {})
                    if p.get("roles_multi_hashes"):
                        raise runtime.PanelReferenceChanged(
                            "بصمات لوحات الرتب وُلّدت أثناء الانتظار؛ تُرك الأحدث دون استبدال")
                    p["roles_multi_hashes"] = new_hashes
                    p["roles_multi_img_shas"] = role_img_shas
                    p["roles_img_sha"] = role_img_shas[0] if role_img_shas else ""
                try:
                    await asyncio.to_thread(runtime.cfg_update, guild.id, _persist_hashes)
                except runtime.PanelReferenceChanged:
                    log.info("roles panel hashes seed skipped: generated concurrently")
            return 0, 0, []

        # نحتفظ بمعرّف كل لوحة في موضعه، ولا نحذف النسخة القديمة قبل نجاح البديل وحفظه.
        kept_ids: list[int] = []
        final_hashes = [str(value or "") for value in prev_hashes[:3]]
        final_img_shas = [str(value or "") for value in prev_img_shas[:3]]
        for raw_id in roles_msgs[:3]:
            try:
                kept_ids.append(int(raw_id or 0))
            except (TypeError, ValueError):
                kept_ids.append(0)
        while len(final_hashes) < len(kept_ids):
            final_hashes.append("")
        while len(final_img_shas) < len(kept_ids):
            final_img_shas.append("")

        # وضع المتتبّع فقط: الخانة غير المسجّلة تُتجاوز دون نشر نسخة. إنشاء الخانات
        # الناقص أُزيل (إصلاح M33) — النشر الجديد يمر عبر /panel_publish والاعتماد
        # الصريح، وليس عبر المزامنة الصامتة.
        unregistered_slots: list[int] = []
        for idx, (emb, view, fingerprint) in enumerate(zip(ems, views, new_hashes, strict=False)):
            message_id = kept_ids[idx] if idx < len(kept_ids) else 0
            if not message_id:
                # الحالة المتوقعة على قاعدة جديدة قبل أول /panel_publish — ليست خطأ،
                # فلا تُرسل إلى errs (كانت تُسجّل كتحذير برتقالي متكرر عند كل إقلاع).
                unregistered_slots.append(idx + 1)
                continue
            recorded_channel = role_channels[idx] if idx < len(role_channels) else None
            slot_channel = runtime._recorded_panel_channel(guild, roles_ch, recorded_channel)
            if slot_channel is None:
                errs.append(f"قناة لوحة الرتب #{idx + 1} غير متاحة")
                continue

            try:
                slot_channel = await runtime._verify_active_panel_thread(guild, slot_channel)
                message = await slot_channel.fetch_message(message_id)
            except discord.NotFound:
                message = None
            except Exception as ex:  # noqa: BLE001 - preserve Discord failure boundary
                log.exception("Roles panel #%d fetch failed for message %s",
                              idx + 1, message_id)
                errs.append(
                    f"تعذر جلب لوحة الرتب #{idx + 1} ({message_id}): {C.error_label(ex)}")
                continue

            if message is not None:
                own_id = getattr(getattr(runtime.bot, "user", None), "id", None)
                author_id = getattr(getattr(message, "author", None), "id", None)
                if own_id is None:
                    errs.append(f"تعذّر التحقق من مالك لوحة الرتب #{idx + 1}")
                    continue
                if author_id != own_id:
                    log.warning("معرّف لوحة الرتب #%d يشير إلى رسالة عضو؛ تُركت دون تعديل", idx + 1)
                    message = None

            if message is None:
                errs.append(f"مرجع لوحة الرتب #{idx + 1} غير متاح أو ليس للبوت؛ يحتاج مراجعة")
                continue

            has_roles_image = any(
                getattr(attachment, "filename", "") == "roles.gif"
                for attachment in getattr(message, "attachments", ())
            )
            prev_slot_sha = prev_img_shas[idx] if idx < len(prev_img_shas) else ""
            need_file = bool(roles_path and (not has_roles_image or prev_slot_sha != role_img_shas[idx]))
            content_matches = runtime._message_matches_panel(
                message, None, emb, "roles" if roles_path else None, view,
            )
            if content_matches and not need_file:
                final_hashes[idx] = fingerprint
                final_img_shas[idx] = role_img_shas[idx]
                continue

            # نحافظ على المعرّف والتثبيت؛ لا ننشر بديلًا إذا فشل التعديل.
            # إصلاح M33: بدون ملف جديد نمرر discord.utils.MISSING بدل مصفوفة فاضية —
            # attachments=[] كانت تمسح صورة اللوحة القديمة عند تعديل النص/الإيمبد فقط.
            file_arg = None
            try:
                file_arg = discord.File(io.BytesIO(role_gifs[idx]), filename="roles.gif") \
                    if roles_path and role_gifs[idx] else None
                await message.edit(content=None, embed=emb, view=view,
                                   attachments=[file_arg] if file_arg else discord.utils.MISSING,
                                   allowed_mentions=discord.AllowedMentions.none())
            except Exception as ex:  # noqa: BLE001 - preserve Discord failure boundary
                log.exception("Roles panel #%d edit failed for message %s",
                              idx + 1, message_id)
                errs.append(
                    f"تعذر تعديل لوحة الرتب #{idx + 1} ({message_id}): {C.error_label(ex)}")
                continue
            finally:
                if file_arg is not None:
                    file_arg.close()
            final_hashes[idx] = fingerprint
            final_img_shas[idx] = role_img_shas[idx]
            changed += 1

        # حفظ كل ما نجح حتى لو فشل جزء آخر؛ المعرّفات والبصمات القديمة للفاشل تبقى قابلة لإعادة المحاولة.
        if kept_ids:
            # [إصلاح البند 1] كتابة ذرية: القراءة داخل المعاملة تمنع فقدان
            # تعديلات اللوحات/الأقفال المتزامنة بين القراءة والحفظ.
            # [إصلاح سباق مرجع اللوحة] المقارنة داخل المعاملة ترفض كتابة
            # قائمة معرفات أقدم على اعتماد أحدث تم أثناء انتظار ديسكورد.
            snapshot_roles = [int(v or 0) for v in roles_msgs[:3]] \
                if isinstance(raw_roles_msgs, (list, tuple)) else None

            def _persist_roles(d):
                p = d.setdefault("panels", {})
                current = p.get("roles_multi")
                current_norm = [int(v or 0) for v in current] \
                    if isinstance(current, (list, tuple)) else None
                if current_norm != snapshot_roles:
                    raise runtime.PanelReferenceChanged(
                        f"خانات لوحات الرتب تغيّرت أثناء المزامنة "
                        f"(المتوقع={snapshot_roles}، الحالي={current_norm})؛ تُرك الأحدث دون استبدال")
                p["roles_multi"] = kept_ids
                p["roles_multi_hashes"] = final_hashes[:len(kept_ids)]
                p["roles_multi_img_shas"] = final_img_shas[:len(kept_ids)]
                if final_img_shas and final_img_shas[0] == role_img_shas[0]:
                    p["roles_img_sha"] = role_img_shas[0]
                elif prev_img_sha:
                    p["roles_img_sha"] = prev_img_sha
            try:
                await asyncio.to_thread(runtime.cfg_update, guild.id, _persist_roles)
            except runtime.PanelReferenceChanged as ex:
                log.warning("Roles panels reference changed during save", exc_info=True)
                errs.append(
                    "لوحات الرتب: تعارض كتابة متزامنة؛ تُرك الأحدث دون استبدال "
                    f"({C.error_label(ex)})")

        if unregistered_slots:
            log.info(
                "خانات لوحات الرتب %s غير منشورة بعد في السيرفر %s — تُنشر عبر /panel_publish ثم تُتتبَّع تلقائيًا",
                unregistered_slots, guild.id)

        return changed, cleaned, errs


    async def _panel_scan_channels(guild, budget=None):
        """Bounded read-only enumeration of channels, active and archived threads.

        Private archived enumeration requires manage_threads. A failure or any
        bound hit must be propagated so approval/publication can fail closed.
        إصلاح H27: عند تمرير ميزانية عملية (_PanelScanBudget) يُوقف تعداد
        الثريدات المؤرشفة مبكرًا عند انتهاء المهلة الزمنية للعملية.
        """
        channels, visited = [], {}
        failed = truncated = 0

        def add(channel):
            nonlocal failed, truncated
            channel_id = getattr(channel, "id", None)
            if channel_id is None:
                raise ValueError("Channel identity unavailable")
            if channel_id in visited:
                if bool(getattr(channel, "archived", False)) != bool(getattr(visited[channel_id], "archived", False)):
                    failed += 1
                return True
            if len(channels) >= runtime._PANEL_SCAN_CHANNEL_LIMIT:
                truncated += 1
                return False
            visited[channel_id] = channel
            channels.append(channel)
            return True

        text_channels = tuple(getattr(guild, "text_channels", ()))
        forums = tuple(getattr(guild, "forums", ()))
        # Discord's active_threads endpoint sees accessible active threads beyond the
        # local cache. Keep cached entries too; disagreement makes the scan incomplete.
        try:
            active_threads = await guild.active_threads()
        except (discord.HTTPException, discord.InvalidData, OSError, AttributeError, TypeError, ValueError):
            active_threads = ()
            failed += 1
        for channel in (*text_channels, *getattr(guild, "threads", ()), *active_threads):
            if not add(channel):
                return channels, failed, truncated

        parents = [(parent, (False, True)) for parent in text_channels]
        parents.extend((parent, (None,)) for parent in forums)
        if len(parents) > runtime._PANEL_SCAN_CHANNEL_LIMIT:
            truncated += 1
            parents = parents[:runtime._PANEL_SCAN_CHANNEL_LIMIT]
        for parent, modes in parents:
            if isinstance(budget, _PanelScanBudget) and budget.depleted:
                # إصلاح H27: انتهت ميزانية العملية الزمنية — نوقف تعداد المؤرشف مبكرًا.
                budget.stopped = True
                break
            for mode in modes:
                try:
                    kwargs = {"limit": runtime._PANEL_ARCHIVE_LIMIT + 1}
                    if mode is not None:
                        kwargs["private"] = mode
                    seen = 0
                    async for thread in parent.archived_threads(**kwargs):
                        seen += 1
                        if seen > runtime._PANEL_ARCHIVE_LIMIT:
                            truncated += 1
                            break
                        if not add(thread):
                            return channels, failed, truncated
                except (discord.HTTPException, OSError, AttributeError, TypeError, ValueError):
                    failed += 1
        return channels, failed, truncated


    def _panel_audit_signatures(guild) -> dict[str, tuple[set[str], str]]:
        """بصمات استدلالية للمعاينة فقط؛ التطابق لا يثبت الملكية أو يسمح بالحذف."""
        specs = [(key, factory, view) for _ch, key, factory, view, _img in runtime._get_static_panel_specs()]
        specs.extend((key, factory, view) for _ch, key, factory, view, _img
                     in runtime._get_guide_panel_specs())
        signatures = {}
        for key, factory, view_factory in specs:
            payload = factory()
            view = view_factory() if view_factory else None
            title = "" if isinstance(payload, str) else C._BIDI_CLEAN_RX.sub(
                "", payload.title or "").strip().casefold()
            signatures[key] = (set(runtime._panel_view_custom_ids(view)), title)
        trap = C.trap_warning_embed()
        signatures["trap_warn"] = (set(), C._BIDI_CLEAN_RX.sub("", trap.title or "").strip().casefold())
        for key, embed, view in zip(
            ("roles_countries", "roles_ranks", "roles_alerts"), runtime.roles_panel_embeds(),
            (runtime.NationPanelView(guild), runtime.GamesPanelView(guild), runtime.StreamerPanelView(guild)), strict=True,
        ):
            signatures[key] = (set(runtime._panel_view_custom_ids(view)),
                               C._BIDI_CLEAN_RX.sub("", embed.title or "").strip().casefold())
        for kind in runtime.F._STICKY_DEFS:
            # Sticky content is ordinary text: identify audit candidates by the
            # persistent component IDs, never by a synthetic embed title.
            runtime.F._build_sticky_content(kind)  # validates the Discord content limit
            signatures[f"sticky_{kind}"] = (
                set(runtime._panel_view_custom_ids(runtime.F._build_sticky_view(kind))), "")
        return signatures


    async def _audit_managed_messages(guild, budget=None) -> tuple[list[tuple[str, int, int, bool]], int, int]:
        """فحص محدود للقراءة فقط؛ لا يتبنى الرسائل ولا يعدّلها أو يحذفها.

        إصلاح H27: budget (اختياري) هو ميزانية العملية العامة — كل قناة تستهلك
        وحدة واحدة قبل قراءة تاريخها، وعند النفاد يُوقف الفحص مبكرًا ويُحسب
        الباقي متخطى ويُبلّغ عنه صادقًا (بدون حساب كذبي في الملخص).
        """
        own_id = getattr(getattr(runtime.bot, "user", None), "id", None)
        if own_id is None:
            raise RuntimeError("تعذّر التحقق من هوية البوت")
        signatures = runtime._panel_audit_signatures(guild)
        results = []
        if not isinstance(budget, _PanelScanBudget):
            budget = _PanelScanBudget()
        channels, failed, archive_truncated = await runtime._panel_scan_channels(guild, budget=budget)
        for channel in channels:
            if not budget.claim():
                budget.skip()   # إصلاح H27: تخطٍ صريح بسبب نفاد الميزانية — يُبلّغ عنه.
                continue
            matches = ambiguous = seen = 0
            try:
                async for message in channel.history(limit=runtime._PANEL_AUDIT_LIMIT + 1):
                    seen += 1
                    if seen > runtime._PANEL_AUDIT_LIMIT:
                        break
                    if getattr(getattr(message, "author", None), "id", None) != own_id:
                        continue
                    ids = {str(child.custom_id) for row in (getattr(message, "components", ()) or ())
                           for child in (getattr(row, "children", ()) or ())
                           if getattr(child, "custom_id", None)}
                    titles = {C._BIDI_CLEAN_RX.sub("", getattr(embed, "title", "") or "").strip().casefold()
                              for embed in getattr(message, "embeds", ())}
                    keys = {key for key, (expected_ids, title) in signatures.items()
                            if (ids & expected_ids) or (title and title in titles)}
                    marker = runtime._panel_message_marker(message)
                    if marker in signatures:
                        keys.add(marker)
                    if keys:
                        matches += 1
                        ambiguous += len(keys) > 1
                if matches or seen > runtime._PANEL_AUDIT_LIMIT:
                    results.append((str(getattr(channel, "name", "channel")), matches, ambiguous,
                                    seen > runtime._PANEL_AUDIT_LIMIT))
            except (discord.HTTPException, OSError, AttributeError):
                failed += 1
        return results, failed, archive_truncated


    # Read-only catalogue belongs beside the panel builders and publication flow.
    _TEXT_CATALOG_CHOICES = (
        ("القوانين", "rules"), ("التفعيل", "gate"),
        ("الدعوات", "invites_hub"), ("التذاكر", "tickets"),
        ("السوق", "shop"), ("الألعاب", "game_hub"),
        ("رومات الإدارة", "admin_rooms"), ("الترحيب", "welcome_card"),
        ("دليل الأوامر", "commands_guide"), ("دليل الترقيات", "levelup_guide"),
        ("دليل الإدارة", "staff_ops_guide"), ("تحذير المصيدة", "trap_warn"),
        ("الدول", "roles_countries"), ("الرتب", "roles_ranks"),
        ("التنبيهات", "roles_alerts"),
        ("شريط الشات", "sticky_chat"), ("شريط التعارف", "sticky_intro"),
        ("شريط الاقتراحات", "sticky_suggestions"),
        ("شريط الوسائط", "sticky_media"),
        ("شريط الألعاب", "sticky_gaming"), ("شريط البث", "sticky_streams"),
    )


    def _text_catalog_content(key: str) -> str | None:
        """Return canonical plain-text sources without changing stored state."""
        if key == "rules":
            return C.rules_text()
        if key.startswith("sticky_") and key[7:] in runtime.F._STICKY_DEFS:
            return runtime.F._build_sticky_content(key[7:])
        return None


    def _text_catalog_embed(key: str) -> discord.Embed | None:
        """Build current local panel text without mutating stored state."""
        factories = {key: factory for _channel, key, factory, _view, _image in runtime._get_static_panel_specs()}
        factories.update({key: factory for _channel, key, factory, _view, _image
                          in runtime._get_guide_panel_specs()})
        factories["trap_warn"] = C.trap_warning_embed
        if key in factories:
            payload = factories[key]()
            return None if isinstance(payload, str) else C.bidi_fix_embed(payload)
        role_keys = ("roles_countries", "roles_ranks", "roles_alerts")
        if key in role_keys:
            return C.bidi_fix_embed(runtime.roles_panel_embeds()[role_keys.index(key)])
        return None


    @app_commands.command(name="text_catalog", description="📖 عرض النصوص الحالية للّوحات والأشرطة — قراءة فقط")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(item="النص المطلوب")
    @app_commands.choices(item=[app_commands.Choice(name=name, value=value)
                               for name, value in _TEXT_CATALOG_CHOICES])
    @runtime.need_level(4)
    async def text_catalog_cmd(interaction: discord.Interaction, item: str):
        text = _text_catalog_content(item)
        if text is not None:
            return await interaction.response.send_message(
                content=text, ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        embed = _text_catalog_embed(item)
        if embed is None:
            return await interaction.response.send_message(
                "❌ النص مش موجود.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        return await interaction.response.send_message(
            content="📖 معاينة النص الحالي فقط؛ لا تتضمن الأزرار أو الصور.",
            embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="panel_audit", description="🔎 معاينة مرشّحات اللوحات بدون أي تعديل أو حذف")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def panel_audit_cmd(interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None:
            return await interaction.response.send_message("❌ للسيرفرات فقط.", ephemeral=True)
        lock = runtime_cache.get_or_create_lock(runtime._PANEL_AUDIT_LOCKS, guild.id, max_entries=128)
        if lock.locked():
            return await interaction.response.send_message(
                "⏳ الفحص شغّال.", ephemeral=True)
        async with lock:
            await interaction.response.defer(ephemeral=True, thinking=True)
            budget = _PanelScanBudget()
            try:
                results, failed, archive_truncated = await runtime._audit_managed_messages(guild, budget=budget)
            except Exception:
                log.exception("Panel audit failed")
                return await interaction.followup.send(
                    "❌ تعذّر الفحص.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            lines = ["🔎 **مرشّحات فقط — لم نعدّل أو نحذف شيئًا**",
                     f"حتى {runtime._PANEL_AUDIT_LIMIT} رسالة لكل قناة وثريد، وحتى {runtime._PANEL_ARCHIVE_LIMIT} مؤرشف لكل نوع وقناة.",
                     "الثريدات الخاصة تحتاج صلاحية إدارتها؛ النتائج محدودة وليست إثبات ملكية.",
                     # إصلاح H27: ملخص صادق بما فُحص وما تُخُطي بسبب الميزانية.
                     budget.summary_line()]
            for name, count, ambiguous, limited in results:
                safe_name = discord.utils.escape_markdown(discord.utils.escape_mentions(name))[:80]
                line = f"• {safe_name}: {count} مرشّح، {ambiguous} ملتبس" + (" ⚠️ سجل مقطوع" if limited else "")
                if len("\n".join(lines + [line])) > 1600:
                    lines.append("⚠️ باقي النتائج لم تُعرض لضيق المساحة.")
                    break
                lines.append(line)
            lines.append(f"⚠️ فحوص تعذّرت: {failed}، قوائم مؤرشفة مقطوعة: {archive_truncated}. لا حذف تلقائي.")
            await interaction.followup.send("\n".join(lines), ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())


    def _panel_recovery_target(guild, key):
        specs = [(C.CH_TRAP, "trap_warn"),
                 *((ch, name) for ch, name, *_ in runtime._get_static_panel_specs()),
                 *((ch, name) for ch, name, *_ in runtime._get_guide_panel_specs())]
        if key in runtime._PANEL_ROLE_KEYS:
            return runtime.find_text_channel(guild, C.CH_ROLES)
        return next((runtime.find_text_channel(guild, ch) for ch, name in specs if name == key), None)


    def _panel_recovery_reference(panels, key):
        if key in runtime._PANEL_ROLE_KEYS:
            values = panels.get("roles_multi") or []
            channels = panels.get("roles_multi_channels", [])
            if not isinstance(values, (list, tuple)) or not isinstance(channels, (list, tuple)):
                raise TypeError("سجل الرتب غير صالح")
            index = runtime._PANEL_ROLE_KEYS.index(key)
            message_id = values[index] if index < len(values) else None
            if not message_id:
                return None
            channel_id = channels[index] if index < len(channels) else None
            return (channel_id or None, message_id)
        entry = panels.get(key)
        if entry is not None and not isinstance(entry, dict):
            raise RuntimeError("سجل اللوحة غير صالح")
        return (entry.get("ch"), entry.get("msg")) if entry else None


    def _panel_candidate_identity(message, key, signatures):
        """Marker and legacy identity are hints; conflicting strong identities are ambiguous."""
        marker = runtime._panel_message_marker(message)
        other_strong = any(
            other_key != key and other_ids and runtime._panel_history_identity_match(message, other_key, signatures)
            for other_key, (other_ids, _title) in signatures.items()
        )
        if other_strong:
            return "ambiguous"
        if marker == key:
            return "marker"
        if marker is None and signatures[key][0] and runtime._panel_history_identity_match(message, key, signatures):
            return "legacy"
        return "ambiguous"


    async def _scan_panel_candidates(guild, key, budget=None, known=None):
        """Read-only bounded scan; incomplete or inaccessible history is explicitly reported.

        إصلاح H27: budget ميزانية العملية العامة للقنوات/الوقت، وknown يسمح
        بإعادة استخدام نتائج الفحص الأول (مثل معاينة /panel_recover) بدل مسح
        REST كامل ثانٍ في نفس العملية.
        """
        if known is not None:
            # إصلاح H27: نتائج الفحص الأول تُمرّر كما هي؛ إعادة التحقق الموجّه
            # للمرشّح المحدد تجري لاحقًا في _approve_panel_candidate.
            candidates, failures, truncated = known
            return candidates, failures, truncated
        signatures = runtime._panel_audit_signatures(guild)
        if key not in signatures or key.startswith("sticky_"):
            raise ValueError("مفتاح لوحة غير مدعوم")
        own_id = getattr(getattr(runtime.bot, "user", None), "id", None)
        if own_id is None:
            raise RuntimeError("هوية البوت غير متاحة")
        ids, title = signatures[key]
        results = []
        if not isinstance(budget, _PanelScanBudget):
            budget = _PanelScanBudget()
        channels, failures, truncated = await runtime._panel_scan_channels(guild, budget=budget)
        for channel in channels:
            if not budget.claim():
                budget.skip()   # إصلاح H27: تخطٍ صريح بسبب نفاد الميزانية.
                continue
            try:
                seen = 0
                async for message in channel.history(limit=runtime._PANEL_AUDIT_LIMIT + 1):
                    seen += 1
                    if seen > runtime._PANEL_AUDIT_LIMIT:
                        truncated += 1
                        break
                    if getattr(getattr(message, "author", None), "id", None) != own_id:
                        continue
                    actual_ids = {str(child.custom_id)
                                  for row in (getattr(message, "components", ()) or ())
                                  for child in (getattr(row, "children", ()) or ())
                                  if getattr(child, "custom_id", None)}
                    titles = {C._BIDI_CLEAN_RX.sub("", str(getattr(em, "title", "") or "")).strip().casefold()
                              for em in (getattr(message, "embeds", ()) or ())}
                    marker = runtime._panel_message_marker(message)
                    if not (marker == key or actual_ids & set(ids) or (title and title in titles)):
                        continue
                    identity = runtime._panel_candidate_identity(message, key, signatures)
                    results.append((channel.id, message.id, identity))
            except (discord.HTTPException, OSError, AttributeError):
                failures += 1
        return results, failures, truncated


    async def _panel_attempt_status(guild_id, key):
        try:
            return await asyncio.to_thread(panel_publish_store.get_attempt, C.DB_FILE, guild_id, key)
        except sqlite3.OperationalError as ex:
            if not runtime._PANEL_NEW_PUBLICATION_ENABLED and str(ex) == "no such table: panel_publish_attempts":
                return None
            raise


    async def _approve_panel_candidate(guild, key, channel_id, message_id, expected_reference,
                                       expected_attempt=None, *, scan_results=None):
        """Revalidate everything after confirmation; only the stored reference is changed.

        إصلاح H27: scan_results يسمح بإعادة استخدام فحص المعاينة بدل المسح
        الثاني الكامل؛ الإعادة الموجّهة تبقى كاملة: جلب رسالة المرشّح نفسه
        وإعادة التحقق من هويتها وعلامتها والمرجع المخزّن قبل أي اعتماد.
        """
        lock = runtime_cache.get_or_create_lock(runtime._PANEL_UPSERT_LOCKS, guild.id, max_entries=256)
        async with lock:
            default_channel = runtime._panel_recovery_target(guild, key)
            target = runtime._recorded_panel_channel(guild, default_channel, channel_id)
            if target is None:
                raise RuntimeError("قناة المرشح غير متاحة")
            target = await runtime._verify_active_panel_thread(guild, target)
            panels = runtime.get_cfg(guild.id).get("panels", {})
            if not isinstance(panels, dict) or runtime._panel_recovery_reference(panels, key) != expected_reference:
                raise RuntimeError("السجل تغيّر؛ ابدأ المعاينة من جديد")
            old_id = (expected_reference or (None, None))[1]
            old_channel_id = (expected_reference or (None, None))[0]
            if old_id:
                old_channel = runtime._recorded_panel_channel(guild, default_channel, old_channel_id)
                if old_channel is None:
                    raise RuntimeError("القناة القديمة غير متاحة")
                try:
                    old_message = await old_channel.fetch_message(int(old_id))
                except discord.NotFound:
                    old_message = None
                if old_message is not None:
                    raise RuntimeError("المرجع القديم موجود؛ لم نستبدله")
            if scan_results is not None:
                # إصلاح H27: نتائج فحص المعاينة مُعاد استخدامها — نتحقق موجّهًا من
                # المرشّح نفسه تحت (المالك والعلامة والهوية) بدل مسح REST كامل ثانٍ.
                candidates, failed, truncated = scan_results
            else:
                candidates, failed, truncated = await runtime._scan_panel_candidates(guild, key)
            if (failed or truncated or len(candidates) != 1
                    or candidates[0][:2] != (channel_id, message_id)
                    or candidates[0][2] not in ("marker", "legacy")):
                raise RuntimeError("الفحص غير مكتمل أو ملتبس؛ لم يُعتمد شيء")
            identity = candidates[0][2]
            target = await runtime._verify_active_panel_thread(guild, target)
            message = await target.fetch_message(message_id)
            signatures = runtime._panel_audit_signatures(guild)
            if (getattr(getattr(message, "author", None), "id", None) != getattr(getattr(runtime.bot, "user", None), "id", None)
                    or runtime._panel_candidate_identity(message, key, signatures) != identity):
                raise RuntimeError("المرشح تغيّر")
            if expected_attempt is not None:
                if identity != "marker" or runtime._panel_message_attempt_marker(message) != expected_attempt:
                    raise RuntimeError("علامة المحاولة تغيّرت")
                await asyncio.to_thread(panel_publish_store.record_sent, C.DB_FILE, guild.id, key,
                                        channel_id, message_id, expected_reference, expected_attempt)
                return
            # When the optional ledger is provisioned, reference adoption and send reservations
            # share one transaction across processes; never hold it while contacting Discord.
            try:
                await asyncio.to_thread(panel_publish_store.adopt, C.DB_FILE, guild.id, key,
                                        channel_id, message_id, expected_reference)
                return
            except sqlite3.OperationalError as ex:
                if runtime._PANEL_NEW_PUBLICATION_ENABLED or str(ex) != "no such table: panel_publish_attempts":
                    raise
            # Fail-closed compatibility path: the ledger must still be absent inside
            # the same write transaction, and any legacy pending send blocks adoption.
            await asyncio.to_thread(panel_publish_store.adopt_without_ledger, C.DB_FILE, guild.id,
                                    key, channel_id, message_id, expected_reference)


    class PanelRecoveryConfirmView(_SafeView):
        def __init__(self, guild_id, user_id, key, channel_id, message_id, reference, attempt_marker=None,
                     scan_results=None):
            super().__init__(timeout=120)
            self.guild_id, self.user_id, self.key = guild_id, user_id, key
            self.channel_id, self.message_id, self.reference = channel_id, message_id, reference
            self.attempt_marker = attempt_marker
            # إصلاح H27: نتائج فحص المعاينة تُمرّر للاعتماد بدل مسح REST ثانٍ كامل.
            self.scan_results = scan_results
            self.used = False

        @discord.ui.button(label="اعتماد المرجع", style=discord.ButtonStyle.danger)
        async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
            if (not interaction.guild or interaction.guild.id != self.guild_id
                    or interaction.user.id != self.user_id or not isinstance(interaction.user, discord.Member)
                    or runtime.staff_level(interaction.user) < 4):
                return await interaction.response.send_message("❌ صلاحيتك مش كفاية.",
                                                               ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if self.used:
                return await interaction.response.send_message("⚠️ التأكيد استُخدم.",
                                                               ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.used = True
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await runtime._approve_panel_candidate(interaction.guild, self.key, self.channel_id,
                                               self.message_id, self.reference, self.attempt_marker,
                                               scan_results=self.scan_results)
            except (RuntimeError, ValueError, TypeError, sqlite3.Error, discord.HTTPException, OSError):
                log.exception("Panel recovery failed")
                return await interaction.followup.send("❌ لم يُعتمد المرجع؛ أعد الفحص وراجع الالتباس.",
                                                       ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            return await interaction.followup.send("✅ تم تسجيل المرجع فقط؛ لم تُعدّل أو تُحذف رسالة.",
                                                   ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    def _panel_publish_keys():
        """مفاتيح النشر اليدوي؛ يستثني sticky والقوانين ذات upsert النصي المسجّل."""
        keys = ["trap_warn"]
        # القوانين نص عادي وتُحدّث عبر upsert المسجّل؛ نشر نسخة منفصلة
        # بعلامة Embed غير مدعوم عمدًا لمسار النشر اليدوي.
        keys.extend(name for _ch, name, *_rest in runtime._get_static_panel_specs()
                    if name != "rules")
        keys.extend(name for _ch, name, *_rest in runtime._get_guide_panel_specs())
        keys.extend(runtime._PANEL_ROLE_KEYS)
        seen: set[str] = set()
        ordered = []
        for k in keys:
            if k and k not in seen and not k.startswith("sticky_"):
                seen.add(k)
                ordered.append(k)
        return ordered


    async def _panel_key_autocomplete(interaction: discord.Interaction, current: str):
        current_l = (current or "").strip().lower()
        keys = _panel_publish_keys()
        matched = [k for k in keys if current_l in k.lower()] if current_l else keys
        return [app_commands.Choice(name=k, value=k) for k in matched[:25]]


    @app_commands.command(name="panel_recover", description="🔎 معاينة مرشّح لوحة مفقودة واعتماده يدويًا")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(key="مفتاح اللوحة — اضغط للقائمة")
    @app_commands.autocomplete(key=_panel_key_autocomplete)
    @runtime.need_level(4)
    async def panel_recover_cmd(interaction: discord.Interaction, key: str):
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        budget = _PanelScanBudget()
        try:
            default_channel = runtime._panel_recovery_target(guild, key)
            cfg = runtime.get_cfg(guild.id)
            panels = cfg.get("panels", {})
            reference = runtime._panel_recovery_reference(panels, key)
            legacy_pending = cfg.get("panel_publish_pending", {})
            attempt = await runtime._panel_attempt_status(guild.id, key)
            candidates, failed, truncated = await runtime._scan_panel_candidates(guild, key, budget=budget)
        except (ValueError, TypeError, RuntimeError, sqlite3.Error, discord.HTTPException, OSError):
            return await interaction.followup.send("❌ تعذّر الفحص أو المفتاح غير صالح.",
                                                   ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        lines = [f"🔎 `{key}`: مرشّحات فقط، بدون تعديل",
                 "علامة CB-PANEL قرينة وليست إثباتًا. المؤرشف للمعاينة فقط؛ الخاص يحتاج صلاحيات إضافية.",
                 # إصلاح H27: ملخص صادق بميزانية الفحص (ما فُحص وما تُخُطي).
                 budget.summary_line()]
        labels = {"marker": "علامة ثابتة", "legacy": "قديم بقرائن", "ambiguous": "ملتبس"}
        for ch_id, msg_id, identity in candidates[:15]:
            # إصلاح L21: الرابط بوسم صريح بدل URL خام ملتبس.
            url = f"https://discord.com/channels/{guild.id}/{ch_id}/{msg_id}"
            lines.append(f"• {labels[identity]}: [فتح الرسالة المرشّحة]({url}) — `{msg_id}`")
        if len(candidates) > 15:
            lines.append("⚠️ نتائج إضافية غير معروضة")
        lines.append(f"⚠️ فحوص تعذّرت: {failed}، حدود فحص تم بلوغها: {truncated}.")
        lines.append(f"حتى {runtime._PANEL_AUDIT_LIMIT} رسالة و{runtime._PANEL_ARCHIVE_LIMIT} مؤرشف لكل نوع؛ المرئي فقط، وقد تتغير النتائج.")
        view = None
        if len(candidates) == 1 and not failed and not truncated:
            ch_id, msg_id, identity = candidates[0]
            target = runtime._recorded_panel_channel(guild, default_channel, ch_id)
            ledger_allows = attempt is None or (attempt[1] in ("recorded", "adopted")
                                                and attempt[0] == ch_id and attempt[2] == msg_id)
            legacy_allows = isinstance(legacy_pending, dict) and key not in legacy_pending
            if identity in ("marker", "legacy") and target is not None and ledger_allows and legacy_allows:
                # إصلاح H27: نتائج الفحص الأول تُمرّر للاعتماد — مفيش مسح REST تاني كامل.
                view = runtime.PanelRecoveryConfirmView(guild.id, interaction.user.id, key, ch_id, msg_id, reference,
                                                        scan_results=(candidates, failed, truncated))
                lines.append("راجع الرابط قبل التأكيد؛ سنعيد التحقق الموجّه ولن نعدّل الرسالة..")
            elif (identity == "marker" and target is not None and legacy_allows and attempt
                  and attempt[1] == "pending" and attempt[0] == ch_id and attempt[3]
                  and not (reference and reference[1])):
                try:
                    message = await target.fetch_message(msg_id)
                    own_id = getattr(getattr(runtime.bot, "user", None), "id", None)
                    marker_matches = (own_id is not None and getattr(getattr(message, "author", None), "id", None) == own_id
                                      and runtime._panel_message_marker(message) == key
                                      and runtime._panel_message_attempt_marker(message) == attempt[3])
                except (discord.HTTPException, OSError, ValueError, TypeError, AttributeError):
                    marker_matches = False
                if marker_matches:
                    view = runtime.PanelRecoveryConfirmView(guild.id, interaction.user.id, key, ch_id, msg_id,
                                                    reference, attempt[3],
                                                    scan_results=(candidates, failed, truncated))
                    lines.append("⚠️ نتيجة نشر معلّقة: راجع الرابط والنسخ أولًا؛ التأكيد يسجّل المرجع فقط "
                                 "ولا يضمن عدم وجود نسخ أخرى.")
        if view is None:
            lines.append("لا اعتماد عند الالتباس أو نقص الفحص أو وجود محاولة معلّقة.")
        await interaction.followup.send("\n".join(lines), ephemeral=True, view=view,
                                        allowed_mentions=discord.AllowedMentions.none())


    async def _prepare_new_panel(guild, key, channel, attempt_marker):
        if key in runtime._PANEL_ROLE_KEYS:
            index = runtime._PANEL_ROLE_KEYS.index(key)
            embed = runtime.roles_panel_embeds()[index]
            view = (runtime.NationPanelView(guild), runtime.GamesPanelView(guild), runtime.StreamerPanelView(guild))[index]
            return await runtime._panel_sender(channel, embed, view, image_name="roles",
                                       panel_key=key, attempt_marker=attempt_marker)
        specs = [(C.CH_TRAP, "trap_warn", C.trap_warning_embed, None, "warning"),
                 *runtime._get_static_panel_specs(),
                 *runtime._get_guide_panel_specs()]
        for _ch, name, factory, view, image in specs:
            if name == key:
                return await runtime._panel_sender(channel, factory(), view() if view else None, image_name=image,
                                           panel_key=key, attempt_marker=attempt_marker)
        raise ValueError("مفتاح غير مدعوم")


    async def _publish_new_panel(guild, key):
        """Persist an unresolved intent before Discord; never retry an uncertain send automatically."""
        if not runtime._PANEL_NEW_PUBLICATION_ENABLED:
            raise RuntimeError("النشر الجديد معطّل حتى اختبار التزامن")
        lock = runtime_cache.get_or_create_lock(runtime._PANEL_UPSERT_LOCKS, guild.id, max_entries=256)
        async with lock:
            channel = runtime._panel_recovery_target(guild, key)
            if channel is None:
                raise RuntimeError("القناة غير موجودة")
            cfg = runtime.get_cfg(guild.id)
            panels = cfg.get("panels", {})
            if not isinstance(panels, dict):
                raise TypeError("سجل اللوحات غير صالح")
            ref = runtime._panel_recovery_reference(panels, key)
            if ref and ref[1]:
                raise RuntimeError("اللوحة مسجّلة؛ لا تنشر نسخة")
            pending = cfg.get("panel_publish_pending", {})
            if not isinstance(pending, dict) or key in pending:
                raise RuntimeError("محاولة نشر سابقة غير محسومة؛ راجعها يدويًا")
            candidates, failed, truncated = await runtime._scan_panel_candidates(guild, key)
            if candidates or failed or truncated:
                raise RuntimeError("الفحص غير مكتمل أو وجد مرشحًا؛ النشر متوقف")
            attempt_marker = secrets.token_hex(16)
            sender = await runtime._prepare_new_panel(guild, key, channel, attempt_marker)
            # Reservation and final reference are transactional across processes; the
            # pending row survives crashes and no database lock is held across Discord.
            await asyncio.to_thread(panel_publish_store.reserve, C.DB_FILE, guild.id, key, channel.id, ref, attempt_marker)
            sent = await sender(None)
            if sent is None:
                raise RuntimeError("نتيجة الإرسال غير معروفة؛ راجعها قبل إعادة المحاولة")
            await asyncio.to_thread(panel_publish_store.record_sent, C.DB_FILE, guild.id, key,
                                    channel.id, sent.id, ref, attempt_marker)


    class PanelPublishConfirmView(_SafeView):
        def __init__(self, guild_id, user_id, key):
            super().__init__(timeout=120)
            self.guild_id, self.user_id, self.key = guild_id, user_id, key
            self.used = False

        @discord.ui.button(label="نشر لوحة جديدة", style=discord.ButtonStyle.danger)
        async def publish(self, interaction: discord.Interaction, button: discord.ui.Button):
            if (not interaction.guild or interaction.guild.id != self.guild_id
                    or interaction.user.id != self.user_id or not isinstance(interaction.user, discord.Member)
                    or runtime.staff_level(interaction.user) < 4):
                return await interaction.response.send_message("❌ صلاحيتك مش كفاية.",
                                                               ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if self.used:
                return await interaction.response.send_message("⚠️ التأكيد استُخدم.",
                                                               ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.used = True
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await runtime._publish_new_panel(interaction.guild, self.key)
            except (RuntimeError, ValueError, TypeError, sqlite3.Error, discord.HTTPException, OSError):
                log.exception("Panel publish failed or outcome uncertain")
                return await interaction.followup.send(
                    "❌ لم يكتمل النشر أو نتيجته مجهولة؛ راجع السجل قبل أي إعادة.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            return await interaction.followup.send("✅ نُشرت اللوحة وسُجّل مرجعها.",
                                                   ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="panel_publish", description="➕ نشر لوحة جديدة بعد معاينة وتأكيد منفصل")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(key="مفتاح اللوحة — اضغط للقائمة")
    @app_commands.autocomplete(key=_panel_key_autocomplete)
    @runtime.need_level(4)
    async def panel_publish_cmd(interaction: discord.Interaction, key: str):
        if key not in _panel_publish_keys():
            return await interaction.response.send_message(
                "❌ هذا المفتاح لا يدعم النشر اليدوي؛ استخدم مسار التحديث المسجّل.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if not runtime._PANEL_NEW_PUBLICATION_ENABLED:
            return await interaction.response.send_message(
                "⚠️ نشر اللوحات الجديدة معطّل حتى اختبار الأمان.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        try:
            channel = runtime._panel_recovery_target(guild, key)
            cfg = runtime.get_cfg(guild.id)
            panels = cfg.get("panels", {})
            ref = runtime._panel_recovery_reference(panels, key)
            pending = cfg.get("panel_publish_pending", {})
            attempt = await runtime._panel_attempt_status(guild.id, key)
            candidates, failed, truncated = await runtime._scan_panel_candidates(guild, key)
            eligible = (channel is not None and not (ref and ref[1])
                        and isinstance(pending, dict) and key not in pending and attempt is None
                        and not candidates and not failed and not truncated)
        except (ValueError, TypeError, RuntimeError, sqlite3.Error, discord.HTTPException, OSError):
            return await interaction.followup.send("❌ تعذّرت المعاينة.", ephemeral=True,
                                                   allowed_mentions=discord.AllowedMentions.none())
        view = runtime.PanelPublishConfirmView(guild.id, interaction.user.id, key) if eligible else None
        text = (f"🔎 `{key}`: {len(candidates)} مرشح، {failed} قناة غير متاحة، {truncated} سجل مقطوع.\n"
                "الالفحص محدود والصلاحيات قد تحجب نتائج؛ الإرسال وSQLite ليسا معاملة واحدة.\n"
                + ("تأكيد منفصل ينشر لوحة جديدة؛ افحص القناة أولًا."
                   if eligible else "النشر متوقف؛ راجع المرجع أو المرشحين والمحاولات السابقة."))
        await interaction.followup.send(text, ephemeral=True, view=view,
                                        allowed_mentions=discord.AllowedMentions.none())

    return SimpleNamespace(
        # إصلاح H27/M33: الميزانية والمقياس الصادق مكشوفان للاختبارات والمسارات الأخرى.
        _PanelScanBudget=_PanelScanBudget,
        _PANELS_DEDUP_ACTIONS=_PANELS_DEDUP_ACTIONS,
        roles_panel_embeds=roles_panel_embeds,
        _set_nation=_set_nation,
        ArabNationSelect=ArabNationSelect,
        nation_role_name_safe=nation_role_name_safe,
        ForeignNationSelect=ForeignNationSelect,
        StreamerFollowSelect=StreamerFollowSelect,
        NationPanelView=NationPanelView,
        GamesPanelView=GamesPanelView,
        RulesAckView=RulesAckView,
        _toggle_alert_role=_toggle_alert_role,
        StreamerPanelView=StreamerPanelView,
        upsert_panel=upsert_panel,
        _upsert_panel_locked=_upsert_panel_locked,
        _get_static_panel_specs=_get_static_panel_specs,
        _get_guide_panel_specs=_get_guide_panel_specs,
        _sync_roles_panels=_sync_roles_panels,
        _sync_roles_panels_locked=_sync_roles_panels_locked,
        _panel_scan_channels=_panel_scan_channels,
        _panel_audit_signatures=_panel_audit_signatures,
        _audit_managed_messages=_audit_managed_messages,
        panel_audit_cmd=panel_audit_cmd,
        _TEXT_CATALOG_CHOICES=_TEXT_CATALOG_CHOICES,
        _text_catalog_content=_text_catalog_content,
        _text_catalog_embed=_text_catalog_embed,
        text_catalog_cmd=text_catalog_cmd,
        _panel_recovery_target=_panel_recovery_target,
        _panel_recovery_reference=_panel_recovery_reference,
        _panel_candidate_identity=_panel_candidate_identity,
        _scan_panel_candidates=_scan_panel_candidates,
        _panel_attempt_status=_panel_attempt_status,
        _approve_panel_candidate=_approve_panel_candidate,
        PanelRecoveryConfirmView=PanelRecoveryConfirmView,
        panel_recover_cmd=panel_recover_cmd,
        _panel_publish_keys=_panel_publish_keys,
        _panel_key_autocomplete=_panel_key_autocomplete,
        _prepare_new_panel=_prepare_new_panel,
        _publish_new_panel=_publish_new_panel,
        PanelPublishConfirmView=PanelPublishConfirmView,
        panel_publish_cmd=panel_publish_cmd,
    )


class Panels(commands.Cog):
    """Persistent role panels and the audited, gated panel publication workflow."""

    def __init__(self, bindings, safe_view):
        self.components = _make_components(_Runtime(bindings), safe_view)

    def register_persistent_views(self, bot):
        ui = self.components
        for view_type in (ui.NationPanelView, ui.GamesPanelView, ui.StreamerPanelView, ui.RulesAckView):
            bot.add_view(view_type())
