"""Ticket interactions; bot services are explicitly supplied at startup.

No database is opened by this module. The runtime bridge preserves the shared
locks and makes existing bot integrations resolve current dependencies.
"""
import asyncio
import json
import logging
import sqlite3
import time
from types import SimpleNamespace

import discord
from discord.ext import commands

import config as C
import runtime_cache
import ticket_feedback
import transcript_archive
from db import ticket_lifecycle, ticket_ratings, ticket_summary

log = logging.getLogger(__name__)


_TICKET_KINDS = frozenset({"support", "streamer", "princess", "appeal"})


class TicketFreezeError(RuntimeError):
    """فشل تجميد الكتابة قبل الأرشفة؛ يحمل أزواج الصلاحيات المحفوظة للاستعادة.

    [إصلاح تجميد التذكرة] القديم كان يرفع استثناء عاديًا فيفقد قاموس saved
    المسجل قبل التعديلات — نجاح تعديل أول وفشل ثانٍ يترك الأول دون
    استعادة. الآن الاستثناء يحمل saved دائمًا، والداخل يستعيد ما نُفّذ فعلًا.
    """

    def __init__(self, message, saved):
        super().__init__(message)
        self.saved = dict(saved or {})

# [M23] سجل التذاكر يجلب أحدث الرسائل فقط (وليست الأقدم) كي لا يضيع أحدث دليل،
# ثم يُعاد ترتيبها زمنيًا قبل الحفظ. موحّد مع سجل الصفقات في cogs/shop.py.
TRANSCRIPT_MESSAGE_LIMIT = 500
# [إصلاح البند 13] السقف الإجمالي للأرشفة التلقائية = رسائل الجزء × عدد الأجزاء؛
# ما فوقه يبقى فشلًا آمنًا يُبقي القناة للمراجعة اليدوية.
TRANSCRIPT_MAX_PARTS = transcript_archive.MAX_ARCHIVE_PARTS
TRANSCRIPT_TOTAL_MESSAGES = TRANSCRIPT_MESSAGE_LIMIT * TRANSCRIPT_MAX_PARTS


def _format_transcript_lines(messages):
    """Format chronological message text, attachment links and embed metadata."""
    lines = []
    for m in messages:
        ts = m.created_at.astimezone(C.BOT_TZ).strftime("%Y-%m-%d %H:%M")
        urls = [a.url for a in (getattr(m, "attachments", None) or ())][:10]
        att = " " + " ".join(urls) if urls else ""
        lines.append(f"[{ts} {C.TIMEZONE}] {m.author}: {m.content or '<embed>'}{att}")
        lines.extend(transcript_archive.format_embed_lines(m))
    return lines


async def _latest_transcript_messages(channel, limit=None):
    """يجلب أحدث الرسائل من القناة ثم يعيدها بترتيب زمني تصاعدي."""
    if limit is None:
        limit = TRANSCRIPT_MESSAGE_LIMIT
    messages = [message async for message in channel.history(limit=limit, oldest_first=False)]
    messages.reverse()
    return messages


async def _complete_transcript_messages(channel):
    """Reject oversized histories rather than deleting a channel with a partial log.

    [إصلاح البند 13] السقف الإجمالي أصبح عدد الأجزاء المسموح بها × رسائل الجزء؛
    ما فوقه يبقى فشلًا آمنًا يُبقي القناة، وأقل منه يُؤرشف أجزاءً محدودة.
    """
    total_limit = TRANSCRIPT_TOTAL_MESSAGES
    messages = await _latest_transcript_messages(channel, limit=total_limit + 1)
    if len(messages) > total_limit:
        raise ValueError("Transcript exceeds safe message limit; manual archival required")
    return messages


async def freeze_ticket_writes(channel, default_role, opener=None):
    """[إصلاح البند 12] تجميد كتابة الأعضاء قبل أخذ لقطة السجل.

    يرفض الكتابة على @everyone وعلى مالك التذكرة صراحةً، ويُرجع قاموس
    (allow, deny) المحفوظ لكل هدف كي يستعاد عند أي فشل لاحق. التقاط
    الأزواج يتم قبل أي تعديل.

    [إصلاح تجميد التذكرة] فشل تعديل بعد نجاح آخر كان يُضيع saved ويترك
    التعديلات المنفذة قائمة. الآن: أي فشل يستعيد كل ما نُفّذ فعلًا
    (تراجع داخلي) ثم يرفع TicketFreezeError يحمل saved كاملًا — والطبقة
    الأعلى تستطيع إعادة المحاولة بأمان لأن الاستعادة تتخطى الأزواج الطابقة أصلًا.
    """
    targets = [target for target in (default_role, opener) if target is not None]
    saved = {}
    for target in targets:
        ow = channel.overwrites_for(target)
        allow, deny = ow.pair()
        saved[target.id] = (allow.value, deny.value)
    applied = []
    failure = None
    for target in targets:
        ow = channel.overwrites_for(target)
        if ow.send_messages is False:
            continue
        ow.send_messages = False
        try:
            await channel.set_permissions(
                target, overwrite=ow, reason="تجميد الكتابة قبل أرشفة سجل التذكرة")
            applied.append((target, saved[target.id]))
        except Exception as exc:
            failure = exc
            break
    if failure is not None:
        # تراجع داخلي لكل ما نُفّذ فعلًا بالأزواج المسجلة قبل أي تعديل.
        for target, pair in applied:
            try:
                allow_value, deny_value = pair
                await channel.set_permissions(
                    target,
                    overwrite=discord.PermissionOverwrite.from_pair(
                        discord.Permissions(allow_value), discord.Permissions(deny_value)),
                    reason="تراجع تجميد الكتابة بعد فشل متوسط")
            except Exception:
                log.exception("Could not roll back freeze edit for target %s",
                              getattr(target, "id", None))
        raise TicketFreezeError(
            "تجميد الكتابة فشل بعد تعديل جزئي؛ استُعيد ما نُفّذ",
            saved) from failure
    return saved


async def restore_ticket_writes(channel, saved, resolver):
    """استعادة أزواج الصلاحيات المحفوظة بعد فشل الأرشفة (resolver(id) → target).

    [إصلاح تجميد التذكرة] آمنة للإعادة بعد تراجع داخلي جزئي: الهدف الذي زوجُه الحالي
    يطابق المحفوظ يُتخطى، فلا تُكرّر أي تعديلات على ما تم استعادته أصلًا.
    """
    for target_id, (allow_value, deny_value) in saved.items():
        target = resolver(target_id)
        if target is None:
            continue
        ow = channel.overwrites_for(target)
        allow, deny = ow.pair()
        if allow.value == allow_value and deny.value == deny_value:
            continue
        await channel.set_permissions(
            target,
            overwrite=discord.PermissionOverwrite.from_pair(
                discord.Permissions(allow_value), discord.Permissions(deny_value)),
            reason="استعادة صلاحيات التذكرة بعد فشل الأرشفة")


def _parse_ticket_topic(topic):
    """Parse only the exact legacy topic format; malformed or ambiguous data fails closed."""
    if not isinstance(topic, str):
        return None
    parts = topic.split("|")
    if (len(parts) != 3 or parts[0] != "ticket" or parts[2] not in _TICKET_KINDS
            or not parts[1].isascii() or not parts[1].isdigit()):
        return None
    opener_id = int(parts[1])
    if opener_id <= 0:
        return None
    return opener_id, parts[2]


def _streamer_applications_for_channel(db, guild_id, channel_id):
    return db.execute(
        "SELECT id,user_id,platforms_json,status FROM streamer_applications "
        "WHERE guild_id=? AND ticket_channel_id=? ORDER BY id",
        (guild_id, channel_id),
    ).fetchall()


def _permission_ticket_owner(guild, channel):
    """Last-resort ownership fallback: infer a legacy owner from exactly one
    explicit private-member overwrite.

    [L30] الاستدلال من الـ overwrites هو آخر الحلول فقط، ولا يُستخدم أبدًا
    إذا وُجد مالك مسجّل (سجل lifecycle، طلب ستريمر، أو topic الفتح).
    """
    if not hasattr(channel, "overwrites"):
        return None, False
    try:
        entries = list(channel.overwrites.items())
    except Exception:
        log.exception("Unable to inspect ticket overwrites for channel %s", getattr(channel, "id", None))
        return None, True
    if not entries:
        return None, False
    bot_id = getattr(getattr(guild, "me", None), "id", None)
    owners = {
        target.id for target, overwrite in entries
        if isinstance(target, discord.Member)
        and not getattr(target, "bot", False)
        and target.id != bot_id
        and getattr(overwrite, "view_channel", None) is True
        and getattr(overwrite, "send_messages", None) is True
    }
    return (next(iter(owners)) if len(owners) == 1 else None), True


def ticket_panel_embed():
    e = discord.Embed(
        title="🎫 واجهة التذاكر ｜ Tickets Interface",
        description=C.bilingual_text(
            f"{C.panel_rule()}\n"
            "اضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.\n"
            "الخط المباشر بينك وبين الإدارة: كل تذكرة تفتح روم خاص يكتشفه فريق الإدارة فورًا.\n\n"
            f"{C.panel_section('اختر نوع التذكرة من الأزرار بالأسفل')}\n"
            + C.panel_steps([
                "**دعم فني** — مشكلة أو استفسار عام.",
                "**تقديم ستريمر** — تقديم صانع محتوى للمراجعة.",
                "**تقديم أميرات** — رتبة خاصة للمراجعة.",
                "**تذكرة صفقة** — وثّق البيع أو الشراء بإشراف الإدارة.",
                "**استئناف عقوبة** — اطلب مراجعة عقوبة عليك.",
                "**تذاكري** — حالة تذكرتك المفتوحة لك وحدك.",
            ]),
            "One room per ticket, visible to staff only: Support • Streamer app • Princess app • Deal ticket • Appeal • My tickets.",
        ),
        color=C.PANEL_COLORS["danger"])
    e.set_footer(text=C.panel_footer(
        "اضغط الأزرار تحت لاستخدام الواجهة • Press the buttons below to use the interface"))
    return C.bidi_fix_embed(e)


class _Runtime:
    """Resolve shared application services lazily, including the active DB."""

    def __init__(self, bindings):
        self._bindings = bindings

    def __getattr__(self, name):
        try:
            return self._bindings[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _make_components(runtime, _SafeView, _SafeModal):
    """Bind the existing Safe bases and integration services without importing bot."""

    async def send_my_tickets_ephemeral(interaction: discord.Interaction):
        """حالة تذاكر العضو المفتوحة (تذاكر عادية + صفقات) — ephemeral يختفي تلقائيًا."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        guild = interaction.guild
        lines: list[str] = []
        cat = discord.utils.get(guild.categories, name=C.CAT_SHOP)
        if cat is not None:
            kind_labels = {"support": "🛠️ دعم فني", "streamer": "📺 تقديم ستريمر",
                           "princess": "🌸 تقديم أميرات", "appeal": "⚖️ استئناف",
                           "deal": "🤝 صفقة"}
            for ch in cat.text_channels:
                if not (ch.topic and ch.topic.startswith("ticket|")):
                    continue
                parts = ch.topic.split("|")
                if len(parts) < 2 or parts[1] != str(interaction.user.id):
                    continue
                kind = parts[2] if len(parts) > 2 else "support"
                label = kind_labels.get(kind, "🎫 تذكرة")
                lines.append(f"{label} — {ch.mention}")
        try:
            def _deal_rows(db):
                return db.execute(
                    "SELECT channel_id, status FROM shop_deals WHERE guild_id=? AND buyer_id=? "
                    "AND status IN ('open', 'disputed') ORDER BY id DESC LIMIT 10",
                    (guild.id, interaction.user.id)).fetchall()

            deal_rows = await runtime.connection.run_serialized_async(runtime._db, _deal_rows)
        except Exception:
            deal_rows = []
        for chan_id, status in deal_rows:
            ch = guild.get_channel(chan_id)
            if ch is not None:
                mark = "⚠️ متنازع عليها" if status == "disputed" else "🟢 مفتوحة"
                lines.append(f"🤝 صفقة ({mark}) — {ch.mention}")
        if not lines:
            return await interaction.response.send_message(
                "📭 معندكش تذاكر مفتوحة — افتح واحدة من الأزرار فوق.", ephemeral=True)
        e = discord.Embed(
            title="🧾 تذاكري المفتوحة | My open tickets",
            description="\n".join(lines[:12]),
            color=0xE74C3C, timestamp=discord.utils.utcnow())
        e.set_footer(text="ظاهر لك وحدك ويختفي تلقائيًا • Private to you, auto-vanishes")
        await interaction.response.send_message(embed=e, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    class TicketPrincessModal(_SafeModal, title="🌸 تقديم رتبة بنات | Girls App"):
        about = discord.ui.Label(text="عرّفي بنفسك | About you", component=discord.ui.TextInput(
                                     style=discord.TextStyle.paragraph,
                                     max_length=500))

        async def on_submit(self, interaction: discord.Interaction):
            await runtime._create_ticket(interaction, "princess", "🌸 تقديم رتبة بنات (Girls)",
                                 intro=str(self.about.component.value))


    def _save_streamer_application(
        guild_id: int,
        user_id: int,
        ticket_channel_id: int,
        application_data: dict,
    ) -> None:
        """يحفظ بيانات الطلب في جدول منفصل؛ لا يمنح التسجيل أو الصلاحيات قبل القبول."""
        platforms = application_data.get("platforms", {})
        if not isinstance(platforms, dict):
            platforms = {}
        platforms = {
            str(platform): str(handle).strip()
            for platform, handle in platforms.items()
            if platform in C.PLATFORM_META and isinstance(handle, str) and handle.strip()
        }
        def insert_application(db):
            db.execute(
                "INSERT INTO streamer_applications "
                "(guild_id,user_id,ticket_channel_id,channel_url,followers,platforms_json,status,created_at) "
                "VALUES(?,?,?,?,?,?, 'pending', ?)",
                (
                    guild_id,
                    user_id,
                    ticket_channel_id,
                    str(application_data.get("channel_url", "")).strip(),
                    str(application_data.get("followers", "")).strip(),
                    json.dumps(platforms, ensure_ascii=False),
                    time.time(),
                ),
            )
            db.commit()

        runtime.connection.run_serialized(runtime._db, insert_application)


    def _cancel_pending_streamer_application(
        guild_id: int,
        user_id: int,
        ticket_channel_id: int,
        *,
        reviewer_id: int,
    ) -> bool:
        """يلغي الطلب المعلّق عند إغلاق التذكرة، ويسمح بإعادة التقديم لاحقًا."""
        def cancel_application(db):
            cursor = db.execute(
                "UPDATE streamer_applications SET status='cancelled',reviewed_by=?,reviewed_at=? "
                "WHERE guild_id=? AND user_id=? AND ticket_channel_id=? AND status='pending'",
                (reviewer_id, time.time(), guild_id, user_id, ticket_channel_id),
            )
            db.commit()
            return cursor.rowcount == 1

        return runtime.connection.run_serialized(runtime._db, cancel_application)


    async def _ticket_identity(guild, channel):
        """Resolve durable identity first, then safe DB/topic fallbacks for legacy tickets."""
        channel_id = getattr(channel, "id", None)
        guild_id = getattr(guild, "id", None)
        if type(channel_id) is not int or type(guild_id) is not int:
            return None
        topic_identity = _parse_ticket_topic(getattr(channel, "topic", None))
        durable = None
        try:
            if await asyncio.to_thread(ticket_lifecycle.schema_installed, C.DB_FILE):
                durable = await asyncio.to_thread(
                    ticket_lifecycle.read_ticket, C.DB_FILE, guild_id, channel_id)
        except (sqlite3.Error, OSError, ValueError, TypeError, ticket_lifecycle.TicketLifecycleConflict):
            log.exception("Unable to read durable ticket identity for channel %s", channel_id)
            raise

        applications = []
        if durable is None or durable[1] == "streamer":
            try:
                applications = await runtime.connection.run_serialized_async(
                    runtime._db, _streamer_applications_for_channel, guild_id, channel_id)
            except sqlite3.Error:
                log.exception("Unable to read streamer ticket identity for channel %s", channel_id)
                raise
        if len(applications) > 1:
            log.warning("Ambiguous streamer application records for ticket channel %s", channel_id)
            return None
        application = applications[0] if applications else None

        if durable is not None:
            opener_id, kind, _source_id, _opened_at, state = durable
            if topic_identity is not None and topic_identity != (opener_id, kind):
                log.warning("Ticket topic differs from durable identity for channel %s", channel_id)
            if kind == "streamer" and application is not None and application[1] != opener_id:
                log.warning("Streamer application identity differs from lifecycle for channel %s", channel_id)
                return None
            return opener_id, kind, state, application

        if application is not None:
            opener_id = application[1]
            if topic_identity is not None and topic_identity != (opener_id, "streamer"):
                log.warning("Ticket topic differs from streamer application for channel %s", channel_id)
            return opener_id, "streamer", None, application

        # [L30] المالك المسجّل هو المرجع الأعلى: topic الفتح (`ticket|owner|kind`)
        # مكتوب من البوت وقت الإنشاء ويسبق أي استدلال من الصلاحيات.
        if topic_identity is not None:
            return topic_identity[0], topic_identity[1], None, None
        # Fallback (last resort): no durable record, no streamer application and no
        # readable topic — a single explicit private-member overwrite is the only
        # ownership hint left, and it never overrules a recorded owner above.
        permission_owner, has_overwrites = _permission_ticket_owner(guild, channel)
        if has_overwrites:
            if permission_owner is None:
                return None
            return permission_owner, None, None, None
        return None


    class TicketStreamerModal(_SafeModal, title="📺 تقديم ستريمر | Streamer App"):
        channel_url = discord.ui.Label(text="رابط قناتك | Channel URL", component=discord.ui.TextInput(
                                           placeholder="https://youtube.com/@..."))
        followers = discord.ui.Label(text="عدد المتابعين | Followers", component=discord.ui.TextInput(
                                         placeholder="1000"))
        platforms_url = discord.ui.Label(text="روابط منصاتك (سطر لكل منصة)", component=discord.ui.TextInput(
            placeholder="twitch.tv/اسمك  •  kick.com/اسمك  •  tiktok.com/@اسمك",
            required=False, style=discord.TextStyle.paragraph, max_length=500))

        async def on_submit(self, interaction: discord.Interaction):
            channel_url = str(self.channel_url.component.value or "").strip()
            followers = str(self.followers.component.value or "").strip()
            text = f"{channel_url}\n{self.platforms_url.component.value or ''}"
            found = runtime.parse_platforms(text)
            if not found:
                return await interaction.response.send_message(
                    "❌ أضف رابطًا صحيحًا لقناة على منصة مدعومة قبل إرسال الطلب.",
                    ephemeral=True,
                )
            if runtime._is_registered_streamer(interaction.guild_id, interaction.user.id):
                return await interaction.response.send_message(
                    "✅ حسابك مسجل بالفعل؛ استخدم لوحة `/creator` لتعديل منصاتك.",
                    ephemeral=True,
                )
            intro = f"🔗 {channel_url}\n👥 Followers: {followers}"
            if self.platforms_url.component.value:
                intro += f"\n📡 منصات: {self.platforms_url.component.value}"
            await runtime._create_ticket(
                interaction,
                "streamer",
                "📺 تقديم ستريمر",
                intro=intro,
                application_data={
                    "channel_url": channel_url,
                    "followers": followers,
                    "platforms": found,
                },
            )


    class TicketAppealModal(_SafeModal, title="⚖️ استئناف عقوبة | Appeal"):
        punishment = discord.ui.Label(text="عقوبتك الحالية (كتم/طرد/حظر؟)", component=discord.ui.TextInput(
             max_length=200))
        story = discord.ui.Label(text="ليه تستاهل تفك العقوبة؟ احكِ حالك بصدق", component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=800))

        async def on_submit(self, interaction: discord.Interaction):
            await runtime._create_ticket(
                interaction, "appeal", "⚖️ استئناف عقوبة",
                intro=(f"**العقوبة الحالية:** {self.punishment.component.value}\n"
                       f"**كلمة صاحب الحالة:**\n{self.story.component.value}"))



    class TicketPanelView(_SafeView):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="🛠️ دعم فني | Support", style=discord.ButtonStyle.secondary,
                           custom_id="ticket_support")
        async def support(self, interaction: discord.Interaction, button: discord.ui.Button):
            await runtime._create_ticket(interaction, "support", "🛠️ دعم فني")

        @discord.ui.button(label="📺 تقديم ستريمر | Streamer", style=discord.ButtonStyle.primary,
                           custom_id="ticket_streamer")
        async def streamer(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.send_modal(TicketStreamerModal())

        @discord.ui.button(label="🌸 تقديم أميرات | Princess", style=discord.ButtonStyle.success,
                           custom_id="ticket_princess")
        async def princess(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.send_modal(TicketPrincessModal())

        @discord.ui.button(label="🤝 تذكرة صفقة | Deal Ticket", style=discord.ButtonStyle.primary,
                           custom_id="ticket_deal")
        async def deal(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.send_modal(runtime.TicketDealModal())

        @discord.ui.button(label="⚖️ استئناف عقوبة | Appeal", style=discord.ButtonStyle.danger,
                           custom_id="ticket_appeal")
        async def appeal(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.send_modal(TicketAppealModal())

        @discord.ui.button(label="🧾 تذاكري | My tickets", style=discord.ButtonStyle.secondary,
                           custom_id="ticket_mine", row=1)
        async def my_tickets(self, interaction: discord.Interaction, button: discord.ui.Button):
            await send_my_tickets_ephemeral(interaction)


    async def _do_streamer_accept(interaction: discord.Interaction):
        """لا يعتمد صانعًا إلا من طلب معلّق مرتبط بمعرف القناة المخزن."""
        guild = interaction.guild
        if guild is None or runtime.staff_level(interaction.user) < 3:
            return await interaction.response.send_message(
                "❌ للمشرف فما فوق.", ephemeral=True)
        channel_id = getattr(interaction.channel, "id", None)
        if type(channel_id) is not int:
            return await interaction.response.send_message(
                "❌ زر المراجعة ده خاص بتذكرة تقديم ستريمر صحيحة.", ephemeral=True)
        try:
            applications = await runtime.connection.run_serialized_async(
                runtime._db, _streamer_applications_for_channel, guild.id, channel_id)
        except sqlite3.Error:
            log.exception("Unable to load streamer application for channel %s", channel_id)
            return await interaction.response.send_message(
                "⚠️ تعذّر التحقق من الطلب بأمان؛ لم يتم اعتماده.", ephemeral=True)
        if len(applications) != 1:
            return await interaction.response.send_message(
                "❌ لا يوجد طلب وحيد مرتبط بهذه التذكرة؛ لم يتم اعتماد أي حساب.", ephemeral=True)
        application = applications[0]
        application_id, opener_id, _platforms_json, status = application
        topic_identity = _parse_ticket_topic(getattr(interaction.channel, "topic", None))
        if topic_identity is not None and topic_identity != (opener_id, "streamer"):
            log.warning("Ticket topic differs from streamer application for channel %s", channel_id)
        if status != "pending":
            message = "⏳ الطلب بيتراجع بالفعل؛ انتظر اكتمال المراجعة." if status == "approving" else \
                "❌ مفيش طلب معلّق مرتبط بالتذكرة دي."
            return await interaction.response.send_message(message, ephemeral=True)

        review_key = (guild.id, channel_id)
        if not runtime_cache.bounded_add(
                runtime._STREAMER_REVIEW_INFLIGHT, review_key, max_entries=512):
            return await interaction.response.send_message(
                "⏳ الطلب ده بيتراجع بالفعل.", ephemeral=True)

        def transition_to_approving(db):
            cursor = db.execute(
                "UPDATE streamer_applications SET status='approving',reviewed_by=? "
                "WHERE id=? AND status='pending'",
                (interaction.user.id, application_id),
            )
            db.commit()
            return cursor.rowcount == 1

        def restore_pending(db):
            db.execute(
                "UPDATE streamer_applications SET status='pending' "
                "WHERE id=? AND status='approving'",
                (application_id,),
            )
            db.commit()

        try:
            if not await runtime.connection.run_serialized_async(runtime._db, transition_to_approving):
                return await interaction.response.send_message(
                    "⏳ تغيّرت حالة الطلب؛ أعد فتح التذكرة للتحقق.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            try:
                result = await runtime.create_streamer_hub(
                    guild, opener_id, refresh_select=False,
                )
            except Exception:
                log.exception("Streamer application approval failed for application %s", application_id)
                try:
                    await runtime.connection.run_serialized_async(runtime._db, restore_pending)
                except Exception:
                    log.exception("Unable to restore streamer application %s to pending", application_id)
                    return await interaction.followup.send(
                        "⚠️ تعذّر تأكيد حالة الطلب؛ راجع الإدارة قبل أي إعادة محاولة.", ephemeral=True)
                return await interaction.followup.send(
                    "❌ حدث خطأ داخلي أثناء الاعتماد؛ الطلب لم يُعتمد ويمكن مراجعته مجددًا.",
                    ephemeral=True,
                )
            if result.startswith("❌"):
                log.warning("Streamer application service rejected approval for application %s", application_id)
                try:
                    await runtime.connection.run_serialized_async(runtime._db, restore_pending)
                except Exception:
                    log.exception("Unable to restore streamer application %s after rejected approval", application_id)
                    return await interaction.followup.send(
                        "⚠️ تعذّر تأكيد حالة الطلب؛ راجع الإدارة قبل أي إعادة محاولة.", ephemeral=True)
                return await interaction.followup.send(
                    "❌ تعذّر إكمال الاعتماد؛ الطلب ما زال متاحًا للمراجعة.", ephemeral=True)
            if result.startswith("⚠️"):
                log.warning("Streamer application outcome requires review for application %s", application_id)
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد نتيجة الاعتماد؛ راجع الحالة قبل إعادة المحاولة.", ephemeral=True)

            try:
                platforms = json.loads(application[2] or "{}")
            except (TypeError, json.JSONDecodeError):
                platforms = {}
            if not isinstance(platforms, dict):
                platforms = {}
            platforms = {
                platform: str(handle).strip()
                for platform, handle in platforms.items()
                if platform in C.PLATFORM_META and isinstance(handle, str) and handle.strip()
            }
            sync_warning = False
            if platforms:
                def merge_streamer_platforms(db):
                    row = db.execute(
                        "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
                        (guild.id, opener_id),
                    ).fetchone()
                    try:
                        merged = json.loads(row[0] or "{}") if row else {}
                    except (TypeError, json.JSONDecodeError):
                        merged = {}
                    if not isinstance(merged, dict):
                        merged = {}
                    merged.update(platforms)
                    db.execute(
                        "INSERT INTO streamers(guild_id,user_id,platforms) VALUES(?,?,?) "
                        "ON CONFLICT(guild_id,user_id) DO UPDATE SET platforms=excluded.platforms",
                        (guild.id, opener_id, json.dumps(merged, ensure_ascii=False)),
                    )
                    db.commit()

                await runtime.connection.run_serialized_async(runtime._db, merge_streamer_platforms)
                try:
                    member = guild.get_member(opener_id)
                    sync_errors = await runtime._sync_streamer_platform_channels(
                        guild, opener_id, member,
                    )
                    sync_warning = bool(sync_errors)
                except Exception:
                    log.exception("Streamer platform synchronization failed for application %s", application_id)
                    sync_warning = True

            def mark_approved(db):
                cursor = db.execute(
                    "UPDATE streamer_applications SET status='approved',reviewed_by=?,reviewed_at=? "
                    "WHERE id=? AND status='approving'",
                    (interaction.user.id, time.time(), application_id),
                )
                db.commit()
                return cursor.rowcount == 1

            if not await runtime.connection.run_serialized_async(runtime._db, mark_approved):
                log.error("Streamer application %s left approving state unexpectedly", application_id)
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد تسجيل الاعتماد؛ راجع الإدارة قبل أي إعادة محاولة.", ephemeral=True)
            try:
                await runtime.refresh_streamer_select(guild)
            except Exception:
                log.exception("Unable to refresh streamer select after application %s approval", application_id)
            message = "✅ تم اعتماد طلب صانع المحتوى بنجاح."
            if sync_warning:
                message += "\n⚠️ تعذّرت مزامنة بعض القنوات؛ راجع الإدارة."
            await interaction.followup.send(message, ephemeral=False)
        finally:
            runtime._STREAMER_REVIEW_INFLIGHT.discard(review_key)


    async def _do_streamer_reject(interaction: discord.Interaction):
        """يرفض الطلب المعلّق المرتبط بمعرف القناة، دون الاعتماد على topic وحده."""
        guild = interaction.guild
        if guild is None or runtime.staff_level(interaction.user) < 3:
            return await interaction.response.send_message(
                "❌ للمشرف فما فوق.", ephemeral=True)
        channel_id = getattr(interaction.channel, "id", None)
        if type(channel_id) is not int:
            return await interaction.response.send_message(
                "❌ زر المراجعة ده خاص بتذكرة تقديم ستريمر صحيحة.", ephemeral=True)
        try:
            applications = await runtime.connection.run_serialized_async(
                runtime._db, _streamer_applications_for_channel, guild.id, channel_id)
        except sqlite3.Error:
            log.exception("Unable to load streamer application for channel %s", channel_id)
            return await interaction.response.send_message(
                "⚠️ تعذّر التحقق من الطلب بأمان؛ لم يتم رفضه.", ephemeral=True)
        if len(applications) != 1:
            return await interaction.response.send_message(
                "❌ لا يوجد طلب وحيد مرتبط بهذه التذكرة لرفضه.", ephemeral=True)
        application_id, opener_id, _platforms, _status = applications[0]
        topic_identity = _parse_ticket_topic(getattr(interaction.channel, "topic", None))
        if topic_identity is not None and topic_identity != (opener_id, "streamer"):
            log.warning("Ticket topic differs from streamer application for channel %s", channel_id)

        def reject_application(db):
            cursor = db.execute(
                "UPDATE streamer_applications SET status='rejected',reviewed_by=?,reviewed_at=? "
                "WHERE id=? AND status='pending'",
                (interaction.user.id, time.time(), application_id),
            )
            db.commit()
            return cursor.rowcount == 1

        if not await runtime.connection.run_serialized_async(runtime._db, reject_application):
            return await interaction.response.send_message(
                "❌ مفيش طلب معلّق مرتبط بالتذكرة دي لرفضه.", ephemeral=True)
        await interaction.response.send_message(
            f"⛔ تم رفض طلب صانع المحتوى لصاحب التذكرة <@{opener_id}>. "
            "ممكن تقفل التذكرة بعد إرسال أي توضيح مناسب.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


    class _AcceptButton(discord.ui.Button):
        """زر القبول داخل الرسالة؛ معرفه القديم تعالجه شاشة الاستعادة الموحدة بعد restart."""

        def __init__(self):
            super().__init__(label="✅ قبول وإنشاء قسم الستريمر | Approve",
                             style=discord.ButtonStyle.success,
                             custom_id="ticket_st_accept")

        async def callback(self, interaction: discord.Interaction):
            await runtime._do_streamer_accept(interaction)


    class _RejectButton(discord.ui.Button):
        def __init__(self):
            super().__init__(label="⛔ رفض الطلب | Reject",
                             style=discord.ButtonStyle.danger,
                             custom_id="ticket_st_reject")

        async def callback(self, interaction: discord.Interaction):
            await runtime._do_streamer_reject(interaction)


    async def _submit_ticket_rating(interaction, stars):
        message_id = getattr(getattr(interaction, "message", None), "id", None)
        user = getattr(interaction, "user", None)
        if type(message_id) is not int or type(getattr(user, "id", None)) is not int:
            result = "unavailable"
        elif getattr(user, "bot", False):
            result = "forbidden"
        else:
            try:
                result = await asyncio.to_thread(
                    ticket_ratings.submit, C.DB_FILE, message_id, user.id, stars)
            except (sqlite3.Error, OSError, ValueError, TypeError, ticket_ratings.TicketRatingConflict):
                log.warning("Ticket rating submission could not be recorded")
                result = "unavailable"
        messages = {
            "submitted": "⭐ شكرًا لك؛ حُفظ تقييمك الموثّق. | Thank you; your rating was recorded.",
            "already": "✅ استلمنا تقييمك لهذه الدعوة بالفعل. | This request was already rated.",
            "forbidden": "🔒 دعوة التقييم تخص عضوًا آخر. | This rating request belongs to someone else.",
            "expired": "⌛ انتهت صلاحية دعوة التقييم. | This rating request has expired.",
            "conflict": "⚠️ تعذّر مطابقة بيانات التقييم؛ لم يُحفظ تغيير. | Rating details need review.",
            "unavailable": "⚠️ دعوة التقييم غير متاحة أو تحتاج مراجعة. | Rating unavailable.",
        }
        await interaction.response.send_message(
            messages.get(result, messages["unavailable"]),
            ephemeral=getattr(interaction, "guild", None) is not None,
            allowed_mentions=discord.AllowedMentions.none())


    class _TicketRatingButton(discord.ui.Button):
        def __init__(self, stars):
            super().__init__(label=f"{stars} ⭐", style=discord.ButtonStyle.secondary,
                             custom_id=f"ticket_rating:{stars}")
            self.stars = stars

        async def callback(self, interaction: discord.Interaction):
            await _submit_ticket_rating(interaction, self.stars)


    class TicketRatingView(_SafeView):
        """Persistent star-only ratings; identity is bound to the DM message in SQLite."""
        def __init__(self):
            super().__init__(timeout=None)
            for stars in range(1, 6):
                self.add_item(_TicketRatingButton(stars))


    class TicketCloseView(_SafeView):
        def __init__(self, with_accept: bool = False, with_reject: bool = False):
            super().__init__(timeout=None)
            if with_accept:
                self.add_item(_AcceptButton())
            if with_reject:
                self.add_item(_RejectButton())

        @discord.ui.button(label="ملخص العضو / Staff Summary",
                           style=discord.ButtonStyle.secondary, custom_id="ticket_staff_summary")
        async def staff_summary(self, interaction: discord.Interaction, button: discord.ui.Button):
            guild = interaction.guild
            actor = interaction.user
            # Level 1 is the ordinary-member baseline, not a staff role.
            if guild is None or not isinstance(actor, discord.Member) or runtime.staff_level(actor) < 2:
                return await interaction.response.send_message(
                    "❌ للطاقم فقط | Staff only.", ephemeral=True)
            channel = interaction.channel
            if getattr(channel, "guild", guild) not in (None, guild):
                return await interaction.response.send_message(
                    "⚠️ تعذّر تحديد صاحب التذكرة | Ticket owner unavailable.", ephemeral=True)
            try:
                identity = await _ticket_identity(guild, channel)
            except (sqlite3.Error, OSError, ValueError, TypeError,
                    ticket_lifecycle.TicketLifecycleConflict):
                return await interaction.response.send_message(
                    "⚠️ تعذّر التحقق من بيانات التذكرة بأمان | Ticket state unavailable.", ephemeral=True)
            if identity is None or identity[1] not in _TICKET_KINDS:
                return await interaction.response.send_message(
                    "⚠️ تعذّر تحديد صاحب التذكرة | Ticket owner unavailable.", ephemeral=True)
            opener_id = identity[0]
            await interaction.response.defer(ephemeral=True)
            try:
                xp, warnings, streamer = await asyncio.to_thread(ticket_summary.read, C.DB_FILE, guild.id, opener_id)
                member = guild.get_member(opener_id)
                role = runtime.get_role(guild, C.VERIFIED_ROLE)
                if member is None or role is None:
                    verified = "غير معروف | Unknown"
                else:
                    verified = "نعم | Yes" if role in member.roles else "لا | No"
                embed = discord.Embed(title="ملخص العضو | Staff Summary", color=0x5865F2)
                embed.add_field(name="المستوى | XP level", value=str(runtime.level_of(xp)), inline=True)
                embed.add_field(name="التفعيل | Verified", value=verified, inline=True)
                embed.add_field(name="التحذيرات | Warnings", value=str(warnings), inline=True)
                embed.add_field(name="ستريمر | Streamer", value="نعم | Yes" if streamer else "لا | No", inline=True)
                await interaction.followup.send(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                log.exception("Unable to retrieve ticket member summary")
                await interaction.followup.send("⚠️ الملخص غير متاح | Summary unavailable.", ephemeral=True)

        @discord.ui.button(label="🔒 إغلاق + حفظ Transcript | Close",
                           style=discord.ButtonStyle.danger, custom_id="ticket_close")
        async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
            guild = interaction.guild
            ch = interaction.channel
            member = interaction.user
            if guild is None:
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            is_staff = isinstance(member, discord.Member) and runtime.staff_level(member) >= 2
            try:
                identity = await _ticket_identity(guild, ch)
            except (sqlite3.Error, OSError, ValueError, TypeError,
                    ticket_lifecycle.TicketLifecycleConflict):
                log.exception("Unable to resolve ticket identity for channel %s", getattr(ch, "id", None))
                return await interaction.response.send_message(
                    "⚠️ تعذّر التحقق من بيانات التذكرة بأمان؛ لم نغلقها.", ephemeral=True)
            if identity is None:
                category_name = getattr(getattr(ch, "category", None), "name", None)
                ticket_categories = {
                    # إصلاح L5: كان فيها getattr(C, "CAT_TICKETS", None) — اسم غير موجود في الإعدادات
                    # إطلاقًا (دائمًا None)؛ كل التذاكر في قسم Market حتى تُضاف فئة مخصصة للإعدادات.
                    name for name in (getattr(C, "CAT_SHOP", None),)
                    if isinstance(name, str) and name
                }
                if not is_staff or category_name not in ticket_categories:
                    return await interaction.response.send_message(
                        "⚠️ تعذّر التحقق من هوية التذكرة؛ لم نغلقها.", ephemeral=True)
                opener_id, ticket_kind, lifecycle_state, application = None, None, None, None
            else:
                opener_id, ticket_kind, lifecycle_state, application = identity
                if ticket_kind is not None and ticket_kind not in _TICKET_KINDS:
                    return await interaction.response.send_message(
                        "⚠️ نوع التذكرة غير مدعوم للإغلاق من هذا الزر.", ephemeral=True)
                if lifecycle_state is not None and lifecycle_state != "open":
                    return await interaction.response.send_message(
                        "⚠️ التذكرة مسجلة في حالة إغلاق أو مراجعة؛ لم نكرر الحذف.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if not is_staff and member.id != opener_id:
                    return await interaction.response.send_message("❌ ده مش تذكرة ليك.", ephemeral=True)
            channel_id = getattr(ch, "id", None)
            if type(channel_id) is not int:
                return await interaction.response.send_message(
                    "⚠️ تعذّر التحقق من قناة التذكرة؛ لم نغلقها.", ephemeral=True)
            if channel_id in runtime._CLOSING_CHANNELS:
                return await interaction.response.send_message(
                    "⏳ التذكرة بتتقفل دلوقتي بالفعل...", ephemeral=True)
            if ticket_kind == "streamer" and opener_id is not None and application is not None:
                if application[3] == "approving":
                    return await interaction.response.send_message(
                        "⏳ طلب الستريمر بيتعتمد دلوقتي؛ استنى ما يخلص قبل إغلاق التذكرة.",
                        ephemeral=True,
                    )
            tracking_started = False
            if ticket_kind is not None and opener_id is not None and interaction.guild is not None:
                try:
                    installed = await asyncio.to_thread(ticket_lifecycle.schema_installed, C.DB_FILE)
                    if installed:
                        tracking_started = await asyncio.to_thread(
                            ticket_lifecycle.begin_close, C.DB_FILE, guild.id, ch.id,
                            opener_id, ticket_kind)
                        if not tracking_started:
                            return await interaction.response.send_message(
                                "⚠️ التذكرة مسجلة في حالة إغلاق أو مراجعة؛ لم نكرر الحذف. | Ticket state requires review.",
                                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                except ticket_lifecycle.TicketLifecycleConflict:
                    return await interaction.response.send_message(
                        "⚠️ سجل التذكرة لا يطابق بياناتها؛ لم نغلقها. | Ticket record mismatch.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                except (sqlite3.Error, OSError, ValueError, TypeError):
                    log.exception("Ticket lifecycle state unavailable; close aborted")
                    return await interaction.response.send_message(
                        "⚠️ تعذّر تأكيد حالة الإغلاق؛ لم تُحذف القناة. راجع الإدارة.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if not runtime_cache.bounded_add(runtime._CLOSING_CHANNELS, ch.id, max_entries=2048):
                return await interaction.response.send_message(
                    "⏳ التذكرة بتتقفل دلوقتي بالفعل...", ephemeral=True)
            try:
                await interaction.response.send_message("🔒 بتسجل وقفل التذكرة...", ephemeral=True)
                # [إصلاح البند 12] تجميد الكتابة قبل اللقطة: أي رسالة بعد اللقطة
                # المضمونة لن تضيع، لأن الأعضاء لا يستطيعون الكتابة أصلًا.
                freeze_saved = None
                freeze_failed = False
                try:
                    opener_member = guild.get_member(opener_id) if opener_id else None
                    freeze_saved = await freeze_ticket_writes(ch, guild.default_role, opener_member)
                except TicketFreezeError as exc:
                    # [إصلاح تجميد التذكرة] لا أرشفة ولا إغلاق بدون تجميد مثبت:
                    # ما بعد اللقطة قد يضيع من الدليل إذا استمرّ الكتاب.
                    freeze_failed = True
                    freeze_saved = exc.saved or None
                    log.warning("Ticket write freeze failed before archival; close aborted: %s", exc)
                except Exception:
                    freeze_failed = True
                    freeze_saved = None
                    log.exception("Could not freeze ticket writes before archival snapshot")
                if freeze_failed:
                    # استعادة كاملة (تتخطى الأزواج الطابقة أصلًا) ثم إيقاف الإغلاق
                    # واحتفاظ بالقناة للمراجعة الدولية — نفس مسار فشل الأرشفة.
                    if freeze_saved:
                        try:
                            await restore_ticket_writes(
                                ch, freeze_saved, lambda tid: guild.get_member(tid)
                                or (guild.default_role if tid == guild.default_role.id else None))
                        except Exception:
                            log.exception("Could not restore ticket write permissions after failed freeze")
                    if tracking_started:
                        try:
                            await asyncio.to_thread(
                                ticket_lifecycle.finish_close, C.DB_FILE, guild.id, ch.id,
                                deleted=False)
                        except (sqlite3.Error, OSError, ValueError, TypeError,
                                ticket_lifecycle.TicketLifecycleConflict):
                            log.exception("Could not record aborted close after freeze failure")
                    try:
                        await interaction.followup.send(
                            "⚠️ تعذّر تجميد الكتابة قبل حفظ السجل؛ أُلغي الإغلاق "
                            "واحتُفظ بالقناة. حاول لاحقًا أو راجع الإدارة.",
                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                    except Exception:
                        log.exception("Could not notify user about freeze failure")
                    return
                # Publish a bounded archive before deleting the channel.
                transcript_saved = False
                try:
                    messages = await _complete_transcript_messages(ch)
                    line_groups = [_format_transcript_lines([m]) for m in messages]
                    log_ch = await runtime.log_channel(guild, C.CH_PUNISH_LOG)
                    if log_ch:
                        bufs = await transcript_archive.build_transcript_archives(messages, line_groups)
                        files = []
                        try:
                            multi = len(bufs) > 1
                            for part_index, buf in enumerate(bufs, 1):
                                part_suffix = f"-part{part_index}" if multi else ""
                                f = discord.File(buf, filename=f"transcript-{ch.id}{part_suffix}.zip")
                                files.append(f)
                                e = discord.Embed(
                                    title=f"📄 Transcript — {ch.name}"
                                          + (f" (جزء {part_index}/{len(bufs)})" if multi else ""),
                                    description=(f"التذكرة اتقفلت من {member.mention}\n"
                                                 f"🕒 {C.discord_ts_full(time.time())}"),
                                    color=0x95A5A6, timestamp=discord.utils.utcnow())
                                await log_ch.send(embed=e, file=f)
                        finally:
                            for f in files:
                                f.close()
                            for buf in bufs:
                                buf.close()
                        transcript_saved = True
                    else:
                        log.warning("Transcript log channel unavailable; channel will be retained")
                except Exception:
                    # A timeout or HTTP error may follow a successful send.
                    # Never dispatch the same transcript a second time blindly.
                    log.exception("Transcript outcome uncertain; channel retained")
                if not transcript_saved:
                    # The send may have succeeded even when its response was lost.
                    # Keep both channel and durable attempt for manual review.
                    if freeze_saved is not None:
                        try:
                            await restore_ticket_writes(
                                ch, freeze_saved, lambda tid: guild.get_member(tid)
                                or (guild.default_role if tid == guild.default_role.id else None))
                        except Exception:
                            log.exception("Could not restore ticket write permissions")
                    if tracking_started:
                        try:
                            await asyncio.to_thread(
                                ticket_lifecycle.finish_close, C.DB_FILE, guild.id, ch.id,
                                deleted=False)
                        except (sqlite3.Error, OSError, ValueError, TypeError,
                                ticket_lifecycle.TicketLifecycleConflict):
                            log.exception("Could not record uncertain transcript outcome")
                    try:
                        await interaction.followup.send(
                            "⚠️ تعذّر تأكيد حفظ السجل؛ لم تُحذف القناة. راجع الإدارة قبل إعادة المحاولة.",
                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                    except Exception:
                        log.exception("Could not notify user about uncertain transcript")
                    return
                # Only cancel a pending application after the transcript is confirmed.
                # The conditional transition refuses a concurrent approval.
                if ticket_kind == "streamer" and opener_id is not None and application is not None:
                    if application[3] == "pending":
                        try:
                            cancelled = await asyncio.to_thread(
                                runtime._cancel_pending_streamer_application,
                                guild.id, opener_id, channel_id, reviewer_id=member.id)
                        except Exception:
                            log.exception("Could not cancel streamer application before deletion")
                            cancelled = False
                        if not cancelled:
                            if freeze_saved is not None:
                                try:
                                    await restore_ticket_writes(
                                        ch, freeze_saved, lambda tid: guild.get_member(tid)
                                        or (guild.default_role if tid == guild.default_role.id else None))
                                except Exception:
                                    log.exception("Could not restore ticket write permissions")
                            if tracking_started:
                                try:
                                    await asyncio.to_thread(
                                        ticket_lifecycle.finish_close, C.DB_FILE, guild.id, ch.id,
                                        deleted=False)
                                except (sqlite3.Error, OSError, ValueError, TypeError,
                                        ticket_lifecycle.TicketLifecycleConflict):
                                    log.exception("Could not record interrupted ticket close")
                            await interaction.followup.send(
                                "⚠️ تغيّرت حالة طلب الستريمر أو تعذّر تأكيدها؛ لم تُحذف التذكرة. راجع الإدارة.",
                                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                            return
                await asyncio.sleep(3)
                deleted = False
                try:
                    await ch.delete(reason=f"تذكرة مقفولة من {member}")
                    deleted = True
                except Exception:
                    log.exception("Unable to delete closed ticket")
                lifecycle_closed = False
                if tracking_started:
                    try:
                        await asyncio.to_thread(
                            ticket_lifecycle.finish_close, C.DB_FILE, guild.id, ch.id,
                            deleted=deleted, closed_at=time.time() if deleted else None)
                        lifecycle_closed = deleted
                    except (sqlite3.Error, OSError, ValueError, TypeError,
                            ticket_lifecycle.TicketLifecycleConflict):
                        log.warning("Ticket close outcome could not be committed; keep it for manual review")
                if (deleted and lifecycle_closed and C.TICKET_FEEDBACK_ENABLED and ticket_kind is not None
                        and opener_id is not None):
                    await ticket_feedback.send_rating_request(
                        guild, path=C.DB_FILE, channel_id=ch.id, user_id=opener_id,
                        service_id=-ch.id, seller_id=0, kind="ticket", view=TicketRatingView())
            finally:
                runtime._CLOSING_CHANNELS.discard(ch.id)


    class StreamerTicketCloseView(TicketCloseView):
        """تذكرة ستريمر: إغلاق، وقبول، ورفض صريح لطلب التقديم."""
        def __init__(self):
            super().__init__(with_accept=True, with_reject=True)



    async def _create_ticket(
        interaction,
        kind_key,
        kind_label,
        intro: str = "",
        application_data: dict | None = None,
    ):
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        cat = discord.utils.get(guild.categories, name=C.CAT_SHOP)
        # إصلاح L5: hasattr(C, "CAT_TICKETS") كان False دائمًا — الفرع ميت أُزيل.
        if cat is None:
            return await interaction.response.send_message(
                "⚠️ متجهزش — شغّل `/setup`", ephemeral=True)
        inflight_key = ("ticket", guild.id, member.id)
        if not runtime_cache.bounded_add(
                runtime._USER_CREATE_INFLIGHT, inflight_key, max_entries=4096):
            return await interaction.response.send_message(
                "⏳ جاري فتح تذكرتك بالفعل — انتظر ثانية.", ephemeral=True)
        try:
            # تذكرة مفتوحة بالفعل؟
            for ch in cat.text_channels:
                if ch.topic and ch.topic.startswith("ticket|") and \
                        ch.topic.split("|")[1] == str(member.id):
                    return await interaction.response.send_message(
                        f"📍 عندك تذكرة مفتوحة بالفعل: {ch.mention}", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            overwrites = {
                guild.default_role: runtime.ov(view_channel=False, **runtime._ZERO_NOISE_MEMBER_LOCK),
                guild.me: runtime.ov(view_channel=True, send_messages=True, manage_channels=True),
                member: runtime.ov(view_channel=True, send_messages=True,
                           read_message_history=True, attach_files=True,
                           embed_links=True, **runtime._ZERO_NOISE_MEMBER_LOCK),
                **runtime.staff_ows(guild, manage=True, support_manage=True),
            }
            prefix = {"support": "دعم", "streamer": "ستريمر", "princess": "أميرات",
                      "appeal": "استئناف"}[kind_key]
            try:
                ch = await cat.create_text_channel(
                    f"{prefix}-{member.display_name}"[:100],
                    overwrites=overwrites,
                    topic=f"ticket|{member.id}|{kind_key}",
                    reason=f"تذكرة {kind_key}")
            except Exception:
                log.exception("Ticket creation failed or outcome uncertain")
                return await interaction.followup.send(
                    "❌ تعذّر فتح التذكرة؛ تحقّق من السجل قبل إعادة المحاولة.", ephemeral=True)
            if application_data is not None:
                if kind_key != "streamer":
                    try:
                        await ch.delete(reason="رفض بيانات طلب ستريمر على نوع تذكرة غير مطابق")
                    except Exception:
                        log.exception("تعذّر حذف تذكرة بنوع بيانات غير مطابق: %s", ch.id)
                    return await interaction.followup.send(
                        "❌ نوع التذكرة لا يطابق بيانات طلب صانع المحتوى.", ephemeral=True
                    )
                try:
                    await asyncio.to_thread(
                        runtime._save_streamer_application,
                        guild.id, member.id, ch.id, application_data,
                    )
                except Exception:
                    log.exception("تعذّر حفظ طلب الستريمر للتذكرة %s", ch.id)
                    try:
                        await ch.delete(reason="تعذّر حفظ سجل طلب صانع المحتوى")
                    except Exception:
                        log.exception("تعذّر حذف تذكرة بلا سجل طلب: %s", ch.id)
                    return await interaction.followup.send(
                        "❌ ماقدرتش أحفظ طلبك بأمان؛ حاول تاني أو تواصل مع الإدارة.",
                        ephemeral=True,
                    )
            try:
                if await asyncio.to_thread(ticket_lifecycle.schema_installed, C.DB_FILE):
                    await asyncio.to_thread(
                        ticket_lifecycle.record_open, C.DB_FILE, guild.id, ch.id, member.id,
                        kind_key, opened_at=time.time())
            except (sqlite3.Error, OSError, ValueError, TypeError,
                    ticket_lifecycle.TicketLifecycleConflict):
                log.warning("Ticket opened but its lifecycle event could not be recorded")
            intro_map = {
                "support": "اكتب مشكلتك بالتفصيل — فريق الدعم معاك قريبًا.\nDescribe your issue — support will reply soon.",
                "streamer": "الإدارة هتراجع طلبك من أزرار القبول أو الرفض.\nStaff: review the application, then approve or reject it.",
                "princess": "ابعتي رسالة قصيرة عن نفسك — والفريق هيراجع طلبك.\nSay a bit about yourself — staff will review.",
                "appeal": "فريق الإدارة هيراجع حالك بإنصاف — اكتب بصراحة والقرار هيوصلك هنا.\nStaff will review your case fairly — write honestly, the decision comes here.",
            }
            e = discord.Embed(title=f"{kind_label} | Ticket",
                              description=f"{member.mention}\n\n{intro_map.get(kind_key, '')}"
                                          + (f"\n\n📋 **طلبك:**\n{C.safe_external_text(intro, limit=900)}"
                                             if intro else ""),
                              color=0x95A5A6, timestamp=discord.utils.utcnow())
            e.set_footer(text=f"ticket:{kind_key} • اضغط 🔒 للإغلاق + حفظ transcript")
            view = StreamerTicketCloseView() if kind_key == "streamer" else TicketCloseView()
            await ch.send(embed=e, view=view)
            await interaction.followup.send(f"✅ تذكرتك جاهزة: {ch.mention}",
                                            ephemeral=True)
        finally:
            runtime._USER_CREATE_INFLIGHT.discard(inflight_key)

    return SimpleNamespace(
        TicketPrincessModal=TicketPrincessModal,
        _save_streamer_application=_save_streamer_application,
        _cancel_pending_streamer_application=_cancel_pending_streamer_application,
        TicketStreamerModal=TicketStreamerModal,
        TicketAppealModal=TicketAppealModal,
        TicketPanelView=TicketPanelView,
        send_my_tickets_ephemeral=send_my_tickets_ephemeral,
        _do_streamer_accept=_do_streamer_accept,
        _do_streamer_reject=_do_streamer_reject,
        _AcceptButton=_AcceptButton,
        _RejectButton=_RejectButton,
        TicketRatingView=TicketRatingView,
        _submit_ticket_rating=_submit_ticket_rating,
        TicketCloseView=TicketCloseView,
        StreamerTicketCloseView=StreamerTicketCloseView,
        _create_ticket=_create_ticket,
    )


class Tickets(commands.Cog):
    """Ticket UI and application workflows; persistent views use unchanged IDs."""

    def __init__(self, bindings, safe_view, safe_modal):
        self.components = _make_components(_Runtime(bindings), safe_view, safe_modal)

    def register_persistent_views(self, bot):
        ui = self.components
        bot.add_view(ui.TicketPanelView())
        # One superset recovery view owns each legacy close/review ID exactly once.
        bot.add_view(ui.TicketCloseView(with_accept=True, with_reject=True))
        bot.add_view(ui.TicketRatingView())
