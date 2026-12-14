"""Shop, deal tickets and ratings with injected application services.

This module never imports the bot or initializes a database; shared services,
locks and the Safe UI bases are bound when the bot constructs the Cog.
"""
import asyncio
import logging
import re
import sqlite3
import time
from types import SimpleNamespace

import discord
from discord.ext import commands

import config as C
import runtime_cache
import ticket_feedback
import transcript_archive
from cogs.tickets import freeze_ticket_writes, restore_ticket_writes
from db import shop_control, ticket_lifecycle

log = logging.getLogger(__name__)

# [M23] سجل الصفقات يجلب أحدث الرسائل فقط (وليست الأقدم) كي لا يضيع أحدث دليل،
# ثم يُعاد ترتيبها زمنيًا قبل الحفظ. الحد قابل للاستبدال في الاختبارات.
TRANSCRIPT_MESSAGE_LIMIT = 500
# [إصلاح البند 13] السقف الإجمالي للأرشفة التلقائية = رسائل الجزء × عدد الأجزاء؛
# ما فوقه يبقى فشلًا آمنًا يُبقي القناة للمراجعة اليدوية.
TRANSCRIPT_MAX_PARTS = transcript_archive.MAX_ARCHIVE_PARTS
TRANSCRIPT_TOTAL_MESSAGES = TRANSCRIPT_MESSAGE_LIMIT * TRANSCRIPT_MAX_PARTS


async def confirm_missing_channels(guild, channel_ids):
    """تأكيد الغياب الفعلي للقنوات عبر fetch_channel قبل أي مسح للحالة (معيار H6).

    دقة الكاش ليست دليلًا — القناة الغائبة من الكاش قد تكون موجودة فعلًا أثناء
    إعادة الاتصال. تُرجع (معرّفات محذوفة مؤكدة بـdiscord.NotFound، معرّفات غير
    مؤكدة)؛ غير المؤكدة تُترك كما هي ولا تُغلق حالتها، والمجهول يُحسب مفتوحًا
    تحسبًا لتجاوز حد الصفقات المفتوحة.
    """
    confirmed_missing = []
    uncertain = []
    for channel_id in channel_ids:
        try:
            await guild.fetch_channel(channel_id)
        except discord.NotFound:
            confirmed_missing.append(channel_id)
        except Exception:
            uncertain.append(channel_id)
    return confirmed_missing, uncertain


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

    [إصلاح البند 13] السقف الإجمالي = الأجزاء المسموح بها × رسائل الجزء؛
    ما فوقه فشل آمن يُبقي القناة للمراجعة، وأقل منه يُؤرشف أجزاءً محدودة.
    """
    total_limit = TRANSCRIPT_TOTAL_MESSAGES
    messages = await _latest_transcript_messages(channel, limit=total_limit + 1)
    if len(messages) > total_limit:
        raise ValueError("Transcript exceeds safe message limit; manual archival required")
    return messages


def shop_panel_embed():
    e = discord.Embed(
        title="🛒 واجهة السوق ｜ Shop Interface",
        description=C.bilingual_text(
            f"{C.panel_rule()}\n"
            "اضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.\n"
            "سوق الإخوة الآمن: بيع وشراء بإشراف الإدارة وسجل محفوظ.\n\n"
            f"{C.panel_section('خدمات السوق')}\n"
            + C.panel_steps([
                f"**اعرض خدمتك** — للأعضاء من المستوى {C.SHOP_MIN_LEVEL} فأعلى، "
                f"حتى {C.MAX_SERVICES_PER_SELLER} خدمات لكل بائع.",
                "**خدمة بالمعرّف** — استعلم عن خدمة برقمها (خاص لك).",
                "**خدماتي** — قائمة خدماتك المنشورة مع الأسعار.",
                "**تذكرة صفقة** — لكل عملية بيع/شراء بإشراف الإدارة وسجل محفوظ.",
            ])
            + f"\n{C.panel_badge('off', 'الاحتيال يؤدي إلى حظر دائم — التذاكر مساحة أمان وليست للعب')}",
            "Private results that auto-vanish: Add service (L" + str(C.SHOP_MIN_LEVEL) + "+), Service lookup, My services, Deal ticket. Scams mean a permanent ban.",
        ),
        color=C.PANEL_COLORS["success"])
    e.set_footer(text=C.panel_footer(
        "اضغط الأزرار تحت لاستخدام الواجهة • Press the buttons below to use the interface"))
    return C.bidi_fix_embed(e)


class _Runtime:
    def __init__(self, bindings):
        self._bindings = bindings

    def __getattr__(self, name):
        try:
            return self._bindings[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _make_components(runtime, _SafeView, _SafeModal):
    """Build UI types bound to existing Safe bases and shared services."""
    def _shop_level_ok(guild_id: int, member: discord.Member) -> tuple[bool, int, int]:
        """فحص الطبقة الأولى من حماية المتجر: مستوى 5 فأعلى (أو مشرف فما فوق)."""
        lvl, xp = runtime.member_level(guild_id, member.id)
        if lvl >= C.SHOP_MIN_LEVEL or runtime.staff_level(member) >= 3:
            return True, lvl, xp
        return False, lvl, xp


    def _shop_level_denied_embed(lvl: int, xp: int) -> discord.Embed:
        # إصلاح L4: عتبة المستوى من الدالة المركزية بدل إعادة كتابة المنحنى يدويًا
        need_xp = runtime.next_level_xp(C.SHOP_MIN_LEVEL - 1)
        remain = max(need_xp - xp, 0)
        return discord.Embed(
            title=f"🔒 حماية المتجر — مطلوب المستوى {C.SHOP_MIN_LEVEL}+ | Level {C.SHOP_MIN_LEVEL}+ Required",
            description=(
                f"🛡️ **حماية المتجر المزدوجة:** عرض الخدمات متاح لأعضاء **لفل {C.SHOP_MIN_LEVEL}** فأعلى فقط "
                "عشان نحمي الأعضاء من الحسابات الوهمية والنصب.\n\n"
                f"📊 **مستواك الحالي:** `{lvl}` (`{xp:,}` XP)\n"
                f"🎯 **المطلوب للفل {C.SHOP_MIN_LEVEL}:** `{need_xp:,}` XP (فاضل `{remain:,}` XP)\n\n"
                "💡 ازاي ترفع لفلك بسرعة؟\n"
                "• استخدم `/daily` يوميًا • عرّف نفسك في روم التعارف • شارك في الشات والفويس.\n"
                "───────────────\n"
                f"Dual Shop Protection: you need **Level {C.SHOP_MIN_LEVEL}** (`{need_xp:,}` XP) "
                f"to list services. You are Level **{lvl}** (`{remain:,}` XP left)."),
            color=0xE67E22)




    class ShopCreateModal(_SafeModal, title="➕ اعرض خدمتك | Add Service"):
        title_f = discord.ui.Label(text="اسم الخدمة | Title", component=discord.ui.TextInput(max_length=80))
        desc_f = discord.ui.Label(text="الوصف | Description", component=discord.ui.TextInput(
                                      style=discord.TextStyle.paragraph, max_length=500))
        price_f = discord.ui.Label(text="السعر | Price", component=discord.ui.TextInput(max_length=40))
        contact_f = discord.ui.Label(text="طريقة التواصل | Contact", component=discord.ui.TextInput(max_length=80))

        async def on_submit(self, interaction: discord.Interaction):
            guild = interaction.guild
            member = interaction.user
            if guild is None or not isinstance(member, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            ok, lvl, xp = runtime._shop_level_ok(guild.id, member)
            if not ok:
                return await interaction.response.send_message(
                    embed=runtime._shop_level_denied_embed(lvl, xp), ephemeral=True)
            combined = f"{self.title_f.component.value} {self.desc_f.component.value} {self.price_f.component.value} {self.contact_f.component.value}"
            if runtime.staff_level(member) < 3:
                if runtime.profanity_hit(combined) is not None:
                    return await interaction.response.send_message(
                        "❌ ممنوع استخدام ألفاظ بذيئة داخل إعلان الخدمة.", ephemeral=True)
                if runtime._has_blocked_link(combined):
                    return await interaction.response.send_message(
                        "❌ ممنوع وضع روابط دعوات أو روابط احتيالية في المتجر.", ephemeral=True)
            count_limit = C.MAX_SERVICES_PER_SELLER
            title, desc = str(self.title_f.component.value), str(self.desc_f.component.value)
            price, contact = str(self.price_f.component.value), str(self.contact_f.component.value)
            # [إصلاح M-1] نصوص المستخدم تُنقّى من المصدر قبل الحفظ والنشر كي لا تكسر
            # بنية الإيمبد أو تنتحل تنسيق النظام في أي مسار عرض لاحق.
            title = C.safe_external_text(title, limit=80)
            desc = C.safe_external_text(desc, limit=500)
            price = C.safe_external_text(price, limit=40)
            contact = C.safe_external_text(contact, limit=80)
            if not title or not desc:
                return await interaction.response.send_message(
                    "❌ اسم الخدمة والوصف مطلوبان بعد التنظيف — أعد المحاولة بنص صالح.", ephemeral=True)

            # [M22] إنشاء الخدمة في معاملة واحدة (فحص الحد + الإدراج) على اتصال المشترك
            # حتى لا يتجاوز حد الخدمات في سباق متزامن. الرسالة تُنشر فقط بعد نجاح
            # الإدراج، ومسار التحكم المركزي (صف shop_service_controls المفعّل مثل
            # db/shop_control.create) يُكتب داخل نفس المعاملة عند توفّر مخطط phase12.
            def create_service(db):
                db.execute("BEGIN IMMEDIATE")
                try:
                    count = db.execute(
                        "SELECT COUNT(*) FROM services WHERE guild_id=? AND seller_id=?",
                        (guild.id, member.id),
                    ).fetchone()[0]
                    if count >= count_limit:
                        db.rollback()
                        return None
                    cursor = db.execute(
                        "INSERT INTO services (guild_id, seller_id, title, description, price, "
                        "contact, created_at) VALUES (?,?,?,?,?,?,?)",
                        (guild.id, member.id, title, desc, price, contact, time.time()))
                    service_id = cursor.lastrowid
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                  "AND name='shop_service_controls'").fetchone():
                        db.execute(
                            "INSERT INTO shop_service_controls (guild_id,service_id,enabled,revision) "
                            "VALUES (?,?,1,1)", (guild.id, service_id))
                    db.commit()
                    return service_id
                except BaseException:
                    db.rollback()
                    raise

            service_id = await runtime.connection.run_serialized_async(runtime._db, create_service)
            if service_id is None:
                return await interaction.response.send_message(
                    f"⚠️ عندك {C.MAX_SERVICES_PER_SELLER} خدمات بالفعل — احذف واحدة الأول.",
                    ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            ch = discord.utils.get(guild.text_channels, name=C.CH_SHOP) or interaction.channel
            e = discord.Embed(title=f"🛒 {title}",
                              description=desc, color=0x2ECC71,
                              timestamp=discord.utils.utcnow())
            e.add_field(name="💰 السعر", value=price, inline=True)
            e.add_field(name="📞 التواصل", value=contact, inline=True)
            e.add_field(name="👤 البائع", value=f"{member.mention} (⭐ لفل {lvl})", inline=True)
            e.add_field(name="🛡️ أمان الصفقة",
                        value="اضغط **🤝 تذكرة صفقة** لفتح روم محمية بإشراف الإدارة", inline=False)
            e.set_footer(text=f"حماية مزدوجة: بائع لفل {C.SHOP_MIN_LEVEL}+ • افتح تذكرة صفقة قبل الدفع")
            try:
                m = await ch.send(embed=e, view=ServiceActionsView())
            except Exception:
                # Discord may have accepted the message despite a lost response.
                # Keep the service and its control fence for manual reconciliation;
                # deleting them would leave a potentially published card orphaned.
                log.exception("Service publication outcome uncertain; retaining unlinked record")
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد نشر الخدمة؛ لم تُحذف بياناتها. راجع الإدارة قبل إعادة المحاولة.",
                    ephemeral=True)

            def attach_listing(db):
                db.execute("UPDATE services SET message_id=?, channel_id=? WHERE id=?",
                           (m.id, ch.id, service_id))
                db.commit()

            try:
                await runtime.connection.run_serialized_async(runtime._db, attach_listing)
            except Exception:
                log.exception("Service record could not be linked to its published card")
                return await interaction.followup.send(
                    "⚠️ خدمتك مسجلة لكن تعذّر ربط كارتها؛ راجع الإدارة.", ephemeral=True)
            runtime.push_presence_alert(
                "shop",
                f"🛒 عرض جديد في المتجر: {title[:40]}",
                ttl_seconds=2 * 3600,
            )
            await interaction.followup.send(
                f"✅ خدمتك اتنشرت في {ch.mention}", ephemeral=True)


    class ServiceActionsView(_SafeView):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="🤝 تذكرة صفقة | Deal Ticket",
                           style=discord.ButtonStyle.success, custom_id="svc_deal")
        async def deal_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
            def _db_read_row_275(db):
                return db.execute("SELECT id, seller_id, title, price FROM services WHERE message_id=?",
                                  (interaction.message.id,)).fetchone()
            row = await runtime.connection.run_serialized_async(runtime._db, _db_read_row_275)
            if not row:
                return await interaction.response.send_message("❌ الخدمة مش موجودة.",
                                                               ephemeral=True)
            service_id, seller_id, title, price = row
            if interaction.user.id == seller_id:
                return await interaction.response.send_message(
                    "😂 مينفعش تفتح تذكرة صفقة مع نفسك!", ephemeral=True)
            try:
                snapshot = await asyncio.to_thread(shop_control.read, C.DB_FILE, interaction.guild.id, service_id)
            except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError):
                snapshot = None
            if snapshot is None or snapshot[7] != 1 or snapshot[:2] != (seller_id, title) or snapshot[3] != price:
                return await interaction.response.send_message("⚠️ الخدمة غير متاحة | Service unavailable.", ephemeral=True)
            safe_title = discord.utils.escape_markdown(discord.utils.escape_mentions(str(snapshot[1])))[:100]
            safe_price = discord.utils.escape_markdown(discord.utils.escape_mentions(str(snapshot[3])))[:100]
            safe_description = discord.utils.escape_markdown(discord.utils.escape_mentions(str(snapshot[2])))[:700]
            await interaction.response.send_message(
                f"🛒 **{safe_title}**\n{safe_description}\n💰 السعر الحالي: {safe_price}\n"
                "راجع البيانات الحالية؛ قد لا تطابق البطاقة القديمة | Review current details.",
                view=ServiceLookupView(interaction.guild.id, interaction.user.id, service_id, snapshot),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="📩 تواصل مع البائع | Contact",
                           style=discord.ButtonStyle.primary, custom_id="svc_contact")
        async def contact(self, interaction: discord.Interaction, button: discord.ui.Button):
            def _db_read_row_302(db):
                return db.execute("SELECT seller_id, title FROM services WHERE message_id=?",
                                  (interaction.message.id,)).fetchone()
            row = await runtime.connection.run_serialized_async(runtime._db, _db_read_row_302)
            if not row:
                return await interaction.response.send_message("❌ الخدمة مش موجودة.",
                                                               ephemeral=True)
            seller_id, title = row
            try:
                await interaction.user.send(
                    f"🤝 **{title}** — البائع: <@{seller_id}>\n"
                    "🛡️ لحمايتك: افتح **🤝 تذكرة صفقة** من كارت الخدمة قبل أي تحويل فلوس!\n"
                    "For your safety, open a **Deal Ticket** from the listing before paying.",
                    delete_after=300)  # [إصلاح F-18] بيانات البائع في الخاص مؤقتة
                await interaction.response.send_message("📩 بعتتلك بيانات البائع في الخاص!",
                                                        ephemeral=True)
            except Exception:
                log.exception("Unable to send seller contact information")
                # M-fix: الرد الأول ممكن يكون نجح والخطأ حصل بعده — نمنع الرد المزدوج
                try:
                    if interaction.response.is_done():
                        await interaction.followup.send(
                            f"❌ خاصك مقفول — كلّم <@{seller_id}> أو افتح **🤝 تذكرة صفقة** مباشرة.",
                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                    else:
                        await interaction.response.send_message(
                            f"❌ خاصك مقفول — كلّم <@{seller_id}> أو افتح **🤝 تذكرة صفقة** مباشرة.",
                            ephemeral=True)
                except Exception:  # noqa: BLE001 — الرسالة الأصلية اتبعتت أصلًا
                    pass

        @discord.ui.button(label="⭐ قيّم البائع | Vouch", style=discord.ButtonStyle.secondary,
                           custom_id="svc_vouch")
        async def vouch(self, interaction: discord.Interaction, button: discord.ui.Button):
            def _db_read_row_334(db):
                return db.execute("SELECT id, seller_id FROM services WHERE message_id=?",
                                  (interaction.message.id,)).fetchone()
            row = await runtime.connection.run_serialized_async(runtime._db, _db_read_row_334)
            if not row:
                return await interaction.response.send_message("❌ الخدمة مش موجودة.",
                                                               ephemeral=True)
            service_id, seller_id = row
            if interaction.user.id == seller_id:
                return await interaction.response.send_message(
                    "😂 مينفعش تقييم خدمتك بنفسك!", ephemeral=True)
            await interaction.response.send_message(
                "⭐ تقييمك بيتحفظ باسم تقييم بس — اختار عدد النجوم:",
                ephemeral=True, view=VouchStarsView(service_id, seller_id))

        @discord.ui.button(label="🗑️ حذف | Delete", style=discord.ButtonStyle.danger,
                           custom_id="svc_delete")
        async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
            def _db_read_row_350(db):
                return db.execute("SELECT id, seller_id FROM services WHERE message_id=?",
                                  (interaction.message.id,)).fetchone()
            row = await runtime.connection.run_serialized_async(runtime._db, _db_read_row_350)
            if not row:
                return await interaction.response.send_message("❌ غير موجودة.", ephemeral=True)
            service_id, seller_id = row
            is_seller = seller_id == interaction.user.id
            if not is_seller and runtime.staff_level(interaction.user) < 2:
                return await interaction.response.send_message("❌ دي مش خدمتك.",
                                                               ephemeral=True)

            # [M22+R4] الحذف يرفض أي خدمة عليها صفقات مفتوحة أو في نزاع، أو حجز
            # صفقة قيد الإنشاء (shop_service_attempts — نفس حراسة مسار التعديل)،
            # والفحص والحذف في معاملة واحدة (BEGIN IMMEDIATE) حتى لا تتسرب صفقة
            # بين الفحص والحذف.
            def delete_service(db):
                db.execute("BEGIN IMMEDIATE")
                try:
                    open_count = db.execute(
                        "SELECT COUNT(*) FROM shop_deals WHERE service_id=? "
                        "AND status IN ('open', 'disputed')",
                        (service_id,),
                    ).fetchone()[0]
                    if open_count:
                        db.rollback()
                        return open_count, 0
                    inflight_count = 0
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                  "AND name='shop_service_attempts'").fetchone():
                        inflight_count = db.execute(
                            "SELECT COUNT(*) FROM shop_service_attempts "
                            "WHERE guild_id=? AND service_id=?",
                            (interaction.guild.id, service_id),
                        ).fetchone()[0]
                    if inflight_count:
                        db.rollback()
                        return open_count, inflight_count
                    db.execute("DELETE FROM services WHERE id=?", (service_id,))
                    db.commit()
                    return 0, 0
                except BaseException:
                    db.rollback()
                    raise

            open_count, inflight_count = await runtime.connection.run_serialized_async(
                runtime._db, delete_service)
            if inflight_count:
                return await interaction.response.send_message(
                    "⏳ في طلب صفقة قيد الإنشاء على الخدمة دي دلوقتي — استنى ثواني وجرب "
                    "الحذف تاني (أو راجع الإدارة لو استمر).", ephemeral=True)
            if open_count:
                return await interaction.response.send_message(
                    f"⚠️ مينفعش تحذف الخدمة دي — عليها {open_count} صفقة مفتوحة أو في نزاع "
                    "لسه شغالة. اقفل الصفقات الأول وبعدين احذف.", ephemeral=True)
            await interaction.response.send_message("🗑️ اتحذفت.", ephemeral=True)
            try:
                await interaction.message.delete()
            except Exception:
                # [R5] فشل حذف رسالة البطاقة: نجرد أزرارها بدل ترك بطاقة ميتة
                # الأزرار فيها بتقول "غير موجودة" لكل من يضغطها.
                log.exception("Unable to delete service listing message")
                try:
                    await interaction.message.edit(view=None)
                except Exception:
                    log.exception("Unable to strip the stale service card buttons")


    class ServiceLookupView(_SafeView):
        """Short-lived service quote; the final reservation rechecks its fields."""
        def __init__(self, guild_id, buyer_id, service_id, snapshot):
            super().__init__(timeout=120)
            self.guild_id, self.buyer_id, self.service_id, self.snapshot = guild_id, buyer_id, service_id, snapshot

        @discord.ui.button(label="🤝 طلب صفقة | Request deal", style=discord.ButtonStyle.primary)
        async def request(self, interaction, button):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or getattr(interaction.user, 'id', None) != self.buyer_id or self.is_finished()):
                return await interaction.response.send_message("⚠️ الطلب غير متاح | Request unavailable.", ephemeral=True)
            self.stop()
            await interaction.response.send_modal(ServiceDealModal(self.service_id, self.snapshot[0],
                                                                    self.snapshot[1], self.snapshot[3],
                                                                    snapshot=self.snapshot))


    class ServiceLookupModal(_SafeModal, title="🔎 خدمة بالمعرّف | Service by ID"):
        service = discord.ui.Label(text="معرف الخدمة | Service ID", component=discord.ui.TextInput(min_length=1, max_length=19))

        async def on_submit(self, interaction):
            guild = interaction.guild
            raw = str(self.service.component.value)
            if (guild is None or not isinstance(interaction.user, discord.Member) or not raw.isascii()
                    or not raw.isdigit() or not 1 <= int(raw) <= 2**63 - 1):
                return await interaction.response.send_message("❌ معرف غير صالح | Invalid ID.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                snapshot = await asyncio.to_thread(shop_control.read, C.DB_FILE, guild.id, int(raw))
            except (sqlite3.Error, OSError, ValueError, TypeError):
                snapshot = None
            if snapshot is None or snapshot[7] != 1 or snapshot[0] == interaction.user.id:
                return await interaction.followup.send("⚠️ الخدمة غير متاحة | Service unavailable.", ephemeral=True,
                                                       allowed_mentions=discord.AllowedMentions.none())
            title = discord.utils.escape_markdown(discord.utils.escape_mentions(str(snapshot[1])))[:100]
            price = discord.utils.escape_markdown(discord.utils.escape_mentions(str(snapshot[3])))[:100]
            description = discord.utils.escape_markdown(discord.utils.escape_mentions(str(snapshot[2])))[:700]
            await interaction.followup.send(
                f"🛒 **{title}**\n{description}\n💰 السعر: {price}\nالبائع: `{snapshot[0]}`. "
                "قد تتغير البيانات قبل إرسال الطلب | Details may change.",
                view=ServiceLookupView(guild.id, interaction.user.id, int(raw), snapshot), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())


    async def send_my_services_ephemeral(interaction: discord.Interaction):
        """قائمة خدمات العضو المنشورة — ephemeral وتختفي تلقائيًا."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        def _db_read_rows_464(db):
            return db.execute(
                "SELECT id, title, price FROM services WHERE guild_id=? AND seller_id=? "
                "ORDER BY id DESC LIMIT 10",
                (interaction.guild.id, interaction.user.id)).fetchall()
        rows = await runtime.connection.run_serialized_async(runtime._db, _db_read_rows_464)
        if not rows:
            return await interaction.response.send_message(
                "📭 معندكش خدمات منشورة — اعرض خدمتك من الزر الأول (مستوى "
                f"{C.SHOP_MIN_LEVEL}+).", ephemeral=True)
        lines = [f"• **#{sid}** — {title} — 💰 {price}"
                 for sid, title, price in rows]
        e = discord.Embed(
            title="🛒 خدماتي | My services",
            description="\n".join(lines),
            color=0x2ECC71, timestamp=discord.utils.utcnow())
        e.set_footer(text=f"{len(rows)} خدمة منشورة • ظاهر لك وحدك ويختفي تلقائيًا")
        await interaction.response.send_message(embed=e, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


    class ShopPanelView(_SafeView):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="➕ اعرض خدمتك (لفل 5+) | Add service",
                           style=discord.ButtonStyle.success, custom_id="shop_create")
        async def add(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            ok, lvl, xp = runtime._shop_level_ok(interaction.guild.id, interaction.user)
            if not ok:
                return await interaction.response.send_message(
                    embed=runtime._shop_level_denied_embed(lvl, xp), ephemeral=True)
            await interaction.response.send_modal(ShopCreateModal())

        @discord.ui.button(label="🔎 خدمة بالمعرّف | Service ID", style=discord.ButtonStyle.secondary,
                           custom_id="shop_service_lookup")
        async def lookup(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            await interaction.response.send_modal(ServiceLookupModal())

        @discord.ui.button(label="🤝 فتح تذكرة صفقة | Deal Ticket",
                           style=discord.ButtonStyle.primary, custom_id="shop_deal")
        async def open_deal(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            await interaction.response.send_modal(TicketDealModal())

        @discord.ui.button(label="🛒 خدماتي | My services",
                           style=discord.ButtonStyle.secondary, custom_id="shop_mine", row=1)
        async def my_services(self, interaction: discord.Interaction, button: discord.ui.Button):
            await send_my_services_ephemeral(interaction)


    class VouchStarsView(_SafeView):
        """اختيار عدد النجوم لتقييم البائع — ephemeral قصير."""
        def __init__(self, service_id: int, seller_id: int):
            super().__init__(timeout=120)
            self.service_id = service_id
            self.seller_id = seller_id

        @discord.ui.select(placeholder="⭐ اختار تقييمك للبائع", custom_id="vouch_stars",
                           options=[discord.SelectOption(label=f"{n} نجوم", value=str(n),
                                                         emoji="⭐", description="★" * n)
                                    for n in range(1, 6)])
        async def pick(self, interaction: discord.Interaction,
                       select: discord.ui.Select):
            if interaction.guild is None:
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            # [H13] التقييم موثّق فقط بعد صفقة فعلية مكتملة على الخدمة دي (من shop_deals)؛
            # زر التقييم مفتوح للجميع لكن الحفظ محجوز لأطراف صفقة حقيقية مكتملة.
            def _db_read_completed_deal_535(db):
                return db.execute(
                    "SELECT 1 FROM shop_deals WHERE guild_id=? AND service_id=? AND buyer_id=? "
                    "AND status='completed' LIMIT 1",
                    (interaction.guild_id, self.service_id, interaction.user.id),
                ).fetchone()
            completed_deal = await runtime.connection.run_serialized_async(runtime._db, _db_read_completed_deal_535)
            if completed_deal is None:
                return await interaction.response.send_message(
                    "🔒 التقييم متاح فقط للي خلّص صفقة فعلية على الخدمة دي من تذكرة صفقة موثقة.",
                    ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            try:
                stars = int(select.values[0])
            except (IndexError, TypeError, ValueError):
                return await interaction.followup.send("❌ التقييم غير صالح.", ephemeral=True)
            if stars not in range(1, 6):
                return await interaction.followup.send("❌ التقييم غير صالح.", ephemeral=True)

            def save_vouch(db):
                db.execute(
                    "INSERT INTO vouches (guild_id, service_id, seller_id, buyer_id, stars, "
                    "created_at) VALUES (?,?,?,?,?,?) ON CONFLICT(guild_id, service_id, "
                    "buyer_id) DO UPDATE SET stars=excluded.stars, "
                    "created_at=excluded.created_at",
                    (interaction.guild_id, self.service_id, self.seller_id,
                     interaction.user.id, stars, time.time()))
                db.commit()

            await runtime.connection.run_serialized_async(runtime._db, save_vouch)
            await runtime._update_vouch_footer(interaction.guild, self.service_id)
            await interaction.followup.send(
                f"⭐ سجلت تقييمك {stars}/5 — شكراً لحفظ أمان السوق!",
                ephemeral=True)
            self.stop()


    async def _update_vouch_footer(guild: discord.Guild, service_id: int):
        """يحدّث كارت الخدمة بمتوسط التقييم — بدون فشل صامت في الظهور."""
        def _db_read_r_572(db):
            return db.execute("SELECT channel_id, message_id FROM services WHERE id=?",
                            (service_id,)).fetchone()
        r = await runtime.connection.run_serialized_async(runtime._db, _db_read_r_572)
        if not r:
            return
        def _db_read_avg_row_576(db):
            return db.execute("SELECT AVG(stars), COUNT(*) FROM vouches "
                                  "WHERE guild_id=? AND service_id=?",
                                  (guild.id, service_id)).fetchone()
        avg_row = await runtime.connection.run_serialized_async(runtime._db, _db_read_avg_row_576)
        avg = avg_row[0] if avg_row and avg_row[0] else 0.0
        n = avg_row[1] if avg_row else 0
        ch = guild.get_channel(r[0])
        if ch is None:
            return
        try:
            m = await ch.fetch_message(r[1])
            e = m.embeds[0] if m.embeds else None
            if e:
                stars_txt = f"⭐ {avg:.1f}/5 من {n} تقييم • " if n else "لسه مفيش تقييمات • "
                e.set_footer(text=stars_txt + "الدفع خارج ديسكورد — خد بالك من النصب")
                await m.edit(embed=e)
        except Exception:
            log.exception("Unable to update service rating footer")


    class TicketDealModal(_SafeModal, title="🤝 تذكرة صفقة متجر | Deal Ticket"):
        seller_ref = discord.ui.Label(text="اسم أو ID البائع | Seller username / ID", component=discord.ui.TextInput(
            placeholder="مثال: username أو 123456789", max_length=80))
        details = discord.ui.Label(text="تفاصيل الخدمة والاتفاق | Deal details", component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=500))
        price_pay = discord.ui.Label(text="السعر وطريقة الدفع | Price & payment method", component=discord.ui.TextInput(
            placeholder="مثال: 200 جنيه — فودافون كاش / انستاباي", max_length=120))

        async def on_submit(self, interaction: discord.Interaction):
            guild = interaction.guild
            if guild is None or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            # [M22] حل البائع بالمعرّف الرقمي (ID أو منشن) فقط — مطابقة الأسماء المعروضة
            # بتوصل لعضو غلط، فصفقة العمر بتبقى موثقة بمعرّف لا يمكن تزويره بالتشابه.
            ref = str(self.seller_ref.component.value).strip()
            seller = None
            m_id = re.search(r"(\d{15,22})", ref)
            if m_id:
                seller = guild.get_member(int(m_id.group(1)))
            if seller is None:
                return await interaction.response.send_message(
                    "❌ اكتب **معرّف البائع الرقمي (ID)** أو اعمل له منشن — مطابقة الأسماء مش آمنة "
                    "وبتوصل لعضو غلط.", ephemeral=True)
            if seller.id == interaction.user.id:
                return await interaction.response.send_message(
                    "😂 مينفعش تفتح تذكرة صفقة مع نفسك!", ephemeral=True)
            if getattr(seller, "bot", False):
                return await interaction.response.send_message(
                    "🤖 مينفعش تفتح تذكرة صفقة مع بوت.", ephemeral=True)
            await runtime._create_deal_ticket(
                interaction,
                seller=seller,
                seller_label=seller.mention,
                service_id=0,
                service_title="صفقة مخصصة | Custom Deal",
                details=str(self.details.component.value),
                price=str(self.price_pay.component.value),
            )


    async def _create_deal_ticket(interaction: discord.Interaction, *,
                                  seller: discord.Member | None,
                                  seller_label: str,
                                  service_id: int,
                                  service_title: str,
                                  details: str,
                                  price: str,
                                  expected_service=None):
        """الطبقة الثانية من حماية المتجر: إنشاء تذكرة صفقة خاصة بين المشتري والبائع بإشراف الإدارة."""
        guild = interaction.guild
        buyer = interaction.user
        # [إصلاح M-1] نصوص المودال تُنقّى قبل الحفظ والنشر في كارت التذكرة والسجل.
        details = C.safe_external_text(details, limit=500)
        price = C.safe_external_text(price, limit=120)
        service_title = C.safe_external_text(service_title, limit=80)
        if guild is None or not isinstance(buyer, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        cat = discord.utils.get(guild.categories, name=C.CAT_SHOP)
        if cat is None:
            return await interaction.response.send_message(
                "⚠️ السيرفر متجهزش — شغّل `/setup` الأول.", ephemeral=True)
        inflight_key = ("deal", guild.id, buyer.id)
        if not runtime_cache.bounded_add(
                runtime._USER_CREATE_INFLIGHT, inflight_key, max_entries=4096):
            return await interaction.response.send_message(
                "⏳ جاري فتح تذكرة الصفقة بالفعل — انتظر ثانية.", ephemeral=True)
        attempt = None
        safe_to_finish = True
        try:
            await interaction.response.defer(ephemeral=True)
            if service_id:
                try:
                    attempt, current = await asyncio.to_thread(shop_control.reserve, C.DB_FILE, guild.id, service_id)
                except (sqlite3.Error, OSError, ValueError, TypeError):
                    return await interaction.followup.send(
                        "⚠️ الخدمة معطلة أو غير متاحة؛ لم تُنشأ صفقة | Service unavailable.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                if expected_service != current:
                    return await interaction.followup.send(
                        "⚠️ تغيّرت الخدمة؛ افتح نموذجًا جديدًا | Listing changed; reopen.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
            # منع تكرار تذكرة لنفس الخدمة أو فتح تذاكر صفقات أكتر من الحد.
            # [H6] دقة الكاش ليست دليلًا: القراءة تمرّ بمرحلتين — قراءة الحالة،
            # ثم تأكيد الغياب الفعلي بـfetch_channel، ثم إغلاق المؤكد المحذوف فقط.
            def read_open_deals(db):
                duplicate_channel = None
                duplicate_candidate = None
                if service_id:
                    duplicate = db.execute(
                        "SELECT channel_id FROM shop_deals WHERE guild_id=? AND buyer_id=? "
                        "AND service_id=? AND status IN ('open', 'disputed')",
                        (guild.id, buyer.id, service_id),
                    ).fetchone()
                    if duplicate:
                        if guild.get_channel(duplicate[0]):
                            duplicate_channel = duplicate[0]
                        else:
                            duplicate_candidate = duplicate[0]
                open_rows = db.execute(
                    "SELECT id, channel_id FROM shop_deals WHERE guild_id=? AND buyer_id=? "
                    "AND status IN ('open', 'disputed')",
                    (guild.id, buyer.id),
                ).fetchall()
                alive_open = []
                cache_missing = []
                for deal_id, channel_id in open_rows:
                    if guild.get_channel(channel_id):
                        alive_open.append(channel_id)
                    else:
                        cache_missing.append((deal_id, channel_id))
                return duplicate_channel, duplicate_candidate, alive_open, cache_missing

            (duplicate_channel, duplicate_candidate, alive_open,
             cache_missing) = await runtime.connection.run_serialized_async(runtime._db, read_open_deals)
            confirm_ids = {channel_id for _deal_id, channel_id in cache_missing}
            if duplicate_candidate is not None:
                confirm_ids.add(duplicate_candidate)
            confirmed_ids, _uncertain_ids = await confirm_missing_channels(
                guild, sorted(confirm_ids))
            confirmed_ids = set(confirmed_ids)
            if duplicate_candidate is not None and duplicate_candidate not in confirmed_ids:
                # موجودة فعلًا بالفيتش أو نتيجتها مجهولة → تُحسب مفتوحة ويمنع التكرار.
                duplicate_channel = duplicate_candidate

            def close_confirmed_missing(db):
                for deal_id, channel_id in cache_missing:
                    if channel_id in confirmed_ids:
                        db.execute("UPDATE shop_deals SET status='closed' WHERE id=?", (deal_id,))
                db.commit()
                return len(alive_open)

            if cache_missing:
                open_count = await runtime.connection.run_serialized_async(
                    runtime._db, close_confirmed_missing)
            else:
                open_count = len(alive_open)
            # الصفقات غير المؤكدة غيابها تبقى open وتُحسب ضمن الحد تحسبًا للكاش المتذبذب.
            open_count += sum(1 for _deal_id, channel_id in cache_missing
                              if channel_id not in confirmed_ids)
            if duplicate_channel is not None:
                return await interaction.followup.send(
                    f"📍 عندك تذكرة صفقة مفتوحة بالفعل للخدمة دي: <#{duplicate_channel}>",
                    ephemeral=True)
            if open_count >= C.SHOP_MAX_OPEN_DEALS:
                return await interaction.followup.send(
                    f"⚠️ عندك {open_count} تذاكر صفقات مفتوحة بالفعل — اقفل واحدة الأول.",
                    ephemeral=True)

            seller_id = seller.id if seller else 0
            overwrites = {
                guild.default_role: runtime.ov(view_channel=False, **runtime._ZERO_NOISE_MEMBER_LOCK),
                guild.me: runtime.ov(view_channel=True, send_messages=True, manage_channels=True),
                buyer: runtime.ov(view_channel=True, send_messages=True,
                          read_message_history=True, attach_files=True,
                          embed_links=True, **runtime._ZERO_NOISE_MEMBER_LOCK),
                **runtime.staff_ows(guild, manage=True, support_manage=True),
            }
            if seller is not None:
                overwrites[seller] = runtime.ov(view_channel=True, send_messages=True,
                                        read_message_history=True, attach_files=True,
                                        embed_links=True, **runtime._ZERO_NOISE_MEMBER_LOCK)
            ch_name = f"صفقة-{buyer.display_name}"[:100]
            try:
                safe_to_finish = False
                ch = await cat.create_text_channel(
                    ch_name, overwrites=overwrites,
                    topic=f"deal|{buyer.id}|{seller_id}|{service_id}",
                    reason=f"تذكرة صفقة — {buyer}")
            except Exception:
                log.exception("Deal ticket creation failed or outcome uncertain")
                return await interaction.followup.send(
                    "❌ تعذّر فتح تذكرة الصفقة؛ تحقّق من السجل قبل إعادة المحاولة.", ephemeral=True)

            now = time.time()
            def insert_deal(db):
                cursor = db.execute(
                    "INSERT INTO shop_deals (guild_id, channel_id, service_id, buyer_id, "
                    "seller_id, details, price, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (guild.id, ch.id, service_id, buyer.id, seller_id, details, price, "open", now))
                db.commit()
                return cursor.lastrowid

            try:
                deal_id = await runtime.connection.run_serialized_async(runtime._db, insert_deal)
            except Exception:
                log.exception("Deal record could not be saved; removing the record-less channel")
                channel_removed = False
                try:
                    await ch.delete(reason="تعذّر حفظ سجل الصفقة؛ حذف القناة بلا سجل")
                    channel_removed = True
                except discord.NotFound:
                    channel_removed = True
                except Exception:
                    log.exception("Unable to delete the record-less deal channel")
                if channel_removed:
                    safe_to_finish = True
                    return await interaction.followup.send(
                        "❌ تعذّر حفظ سجل الصفقة؛ حُذفت القناة بأمان — حاول مرة أخرى.",
                        ephemeral=True)
                return await interaction.followup.send(
                    "⚠️ تعذّر حفظ سجل الصفقة وتبقّت القناة بلا سجل؛ راجع الإدارة قبل أي إعادة.",
                    ephemeral=True)
            safe_to_finish = True
            try:
                if await asyncio.to_thread(ticket_lifecycle.schema_installed, C.DB_FILE):
                    await asyncio.to_thread(
                        ticket_lifecycle.record_open, C.DB_FILE, guild.id, ch.id, buyer.id,
                        "deal", source_id=deal_id, opened_at=now)
            except (sqlite3.Error, OSError, ValueError, TypeError,
                    ticket_lifecycle.TicketLifecycleConflict):
                log.warning("Deal opened but its lifecycle event could not be recorded")

            # بيانات أمان البائع (مستواه + متوسط تقييماته)
            seller_trust = ""
            if seller_id:
                s_lvl, _ = runtime.member_level(guild.id, seller_id)
                def _db_read_v_row_811(db):
                    return db.execute("SELECT AVG(stars), COUNT(*) FROM vouches "
                                        "WHERE guild_id=? AND seller_id=?",
                                        (guild.id, seller_id)).fetchone()
                v_row = await runtime.connection.run_serialized_async(runtime._db, _db_read_v_row_811)
                avg = v_row[0] if v_row and v_row[0] else 0.0
                cnt = v_row[1] if v_row else 0
                rating_txt = f"⭐ {avg:.1f}/5 ({cnt} تقييم)" if cnt else "لسه بدون تقييمات"
                seller_trust = f" (لفل **{s_lvl}** • {rating_txt})"

            e = discord.Embed(
                title=f"🤝 تذكرة صفقة #{deal_id} — {service_title}",
                description=(
                    "🛡️ **صفقة محمية بإشراف الإدارة | Staff-Monitored Deal Ticket**\n"
                    "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
                    f"👤 **المشتري | Buyer:** {buyer.mention}\n"
                    f"🏪 **البائع | Seller:** {seller_label}{seller_trust}\n"
                    f"💰 **السعر / الدفع:** {price}\n"
                    f"📋 **التفاصيل:**\n{details}\n"
                    f"🕒 **وقت فتح الصفقة:** {C.discord_ts_full(now)}\n\n"
                    "📌 **قواعد أمان الصفقة:**\n"
                    "• اكتبوا كل شروط الاتفاق وارفعوا إثباتات الدفع والتسليم هنا داخل التذكرة.\n"
                    "• بعد التسليم الناجح يضغط الطرفان **✅ تأكيد الإتمام**.\n"
                    "• في حالة أي خلاف أو شك في نصب اضغط **🚨 نزاع** لاستدعاء الإدارة فورًا."),
                color=0x2ECC71, timestamp=discord.utils.utcnow())
            e.set_footer(text=f"deal:{deal_id} • يتم حفظ السجل كاملًا عند الإغلاق")
            mentions = buyer.mention + (f" {seller.mention}" if seller else "")
            await ch.send(content=mentions, embed=e, view=DealTicketView())
            await runtime.log_action(
                guild, f"🤝 فتح تذكرة صفقة #{deal_id}",
                f"الروم: {ch.mention}\nالمشتري: {buyer.mention} • البائع: {seller_label}\n"
                f"الخدمة: **{service_title}** • السعر: `{price}`\n🕒 {C.discord_ts_full(now)}",
                0x2ECC71, C.CH_SERVER_LOG)
            await interaction.followup.send(
                f"✅ اتفتحت تذكرة الصفقة المحمية: {ch.mention}", ephemeral=True)
        finally:
            if attempt is not None and safe_to_finish:
                try:
                    await asyncio.to_thread(shop_control.finish, C.DB_FILE, guild.id, service_id, attempt)
                except (sqlite3.Error, OSError, ValueError, TypeError):
                    log.exception("Service deal reservation could not be released; review required")
            runtime._USER_CREATE_INFLIGHT.discard(inflight_key)


    class ServiceDealModal(_SafeModal, title="🤝 فتح تذكرة صفقة | Open Deal Ticket"):
        details_f = discord.ui.Label(text="تفاصيل طلبك للخدمة | Order details", component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=400))
        pay_f = discord.ui.Label(text="طريقة الدفع المفضلة | Payment method", component=discord.ui.TextInput(
            placeholder="مثال: فودافون كاش / انستاباي / PayPal", max_length=100))

        def __init__(self, service_id: int, seller_id: int, title: str, price: str, *, snapshot=None):
            super().__init__()
            self.snapshot = snapshot
            self.service_id = service_id
            self.seller_id = seller_id
            self.service_title = title
            self.service_price = price

        async def on_submit(self, interaction: discord.Interaction):
            guild = interaction.guild
            seller = guild.get_member(self.seller_id) if guild else None
            if (guild is None or seller is None or getattr(seller, 'bot', True)
                    or getattr(interaction.user, 'id', None) == self.seller_id):
                return await interaction.response.send_message(
                    "⚠️ البائع غير متاح أو يطابق المشتري | Seller unavailable.", ephemeral=True)
            await runtime._create_deal_ticket(
                interaction,
                seller=seller,
                seller_label=seller.mention if seller else f"<@{self.seller_id}>",
                service_id=self.service_id,
                service_title=self.service_title,
                expected_service=self.snapshot,
                details=str(self.details_f.component.value),
                price=f"{self.service_price} — {self.pay_f.component.value}",
            )


    class DealTicketView(_SafeView):
        """أزرار تذكرة الصفقة — stateless من جدول shop_deals وتشتغل بعد أي restart."""
        def __init__(self):
            super().__init__(timeout=None)

        def _deal(self, db, channel_id):
            return db.execute(
                "SELECT id, service_id, buyer_id, seller_id, status, buyer_ok, seller_ok "
                "FROM shop_deals WHERE channel_id=? ORDER BY id DESC LIMIT 1",
                (channel_id,)).fetchone()

        @discord.ui.button(label="✅ تأكيد الإتمام | Confirm Deal",
                           style=discord.ButtonStyle.success, custom_id="deal_confirm")
        async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
            row = await runtime.connection.run_serialized_async(
                runtime._db, self._deal, interaction.channel_id)
            if not row:
                return await interaction.response.send_message(
                    "❌ الصفقة غير مسجلة.", ephemeral=True)
            did, _svc_id, buyer_id, seller_id, status, b_ok, s_ok = row
            previous_b_ok, previous_s_ok = b_ok, s_ok
            if status == "completed":
                return await interaction.response.send_message(
                    "✅ الصفقة مؤكدة ومكتملة بالفعل.", ephemeral=True)
            uid = interaction.user.id
            staff_lvl = runtime.staff_level(interaction.user) if isinstance(interaction.user, discord.Member) else 0
            is_staff = staff_lvl >= 2
            if uid not in (buyer_id, seller_id) and not is_staff:
                return await interaction.response.send_message(
                    "❌ التأكيد للمشتري أو البائع أو الإدارة فقط.", ephemeral=True)
            # [H12] صفقة في نزاع: الإكمال محجوز لإدارة المستوى 4+ بعد مراجعة الأدلة؛
            # لا يمكن لأي طرف إتمام صفقة متنازع عليها (كانت تُكتمل بثنائي المشتري/البائع).
            if status == "disputed" and staff_lvl < 4:
                return await interaction.response.send_message(
                    "🚨 الصفقة في حالة نزاع — الإكمال متاح فقط لإدارة المستوى 4+ بعد مراجعة الأدلة.",
                    ephemeral=True)
            if uid == buyer_id:
                b_ok = 1
            elif uid == seller_id:
                s_ok = 1
            elif is_staff:
                b_ok, s_ok = 1, 1
            done = bool(b_ok and (s_ok or not seller_id))
            # [M22] صفقة بدون بائع محدد (seller_id=0): إتمامها المنفرد بواسطة المشتري
            # كان ثغرة — التأكيد يُسجَّل لكن الإكمال يتطلب إدارة بمستوى 3 فأعلى.
            if done and not seller_id and staff_lvl < 3:
                if uid == buyer_id:
                    done = False
                else:
                    return await interaction.response.send_message(
                        "🔒 الصفقات بدون بائع محدد بتُؤكد بإشراف إدارة المستوى 3+ فقط.",
                        ephemeral=True)
            new_status = "completed" if done else status

            def record_confirmation(db):
                changed = db.execute(
                    "UPDATE shop_deals SET buyer_ok=?, seller_ok=?, status=? "
                    "WHERE id=? AND status=? AND buyer_ok=? AND seller_ok=?",
                    (b_ok, s_ok, new_status, did, status, previous_b_ok, previous_s_ok)).rowcount
                db.commit()
                return changed

            if not await runtime.connection.run_serialized_async(runtime._db, record_confirmation):
                return await interaction.response.send_message(
                    "⚠️ تغيّرت حالة الصفقة أثناء التأكيد؛ راجعها وحاول مرة أخرى.", ephemeral=True)
            if done:
                seller_txt = f"<@{seller_id}>" if seller_id else "بدون بائع محدد"
                await interaction.response.send_message(
                    f"🎉 **تم تأكيد إتمام الصفقة #{did} بنجاح!**\n"
                    f"🕒 {C.discord_ts_full(time.time())}\n"
                    "⭐ المشتري يقدر يقيّم البائع من كارت الخدمة في المتجر، وتقدروا تقفلوا التذكرة دلوقتي.",
                    # [إصلاح F-17] تنسيق مشترك بين الطرفين — ظاهر مؤقتًا مع تنظيف تلقائي.
                    delete_after=120)
                await runtime.log_action(
                    interaction.guild, f"✅ اكتمال صفقة #{did}",
                    f"المشتري: <@{buyer_id}> • البائع: {seller_txt}\n"
                    f"بواسطة: {interaction.user.mention} • {C.discord_ts_full(time.time())}",
                    0x2ECC71, C.CH_SERVER_LOG)
                # [H12] توثيق تجاوز حماية النزاع في سجل السيرفر عند إتمام صفقة متنازع عليها.
                if status == "disputed":
                    await runtime.log_action(
                        interaction.guild, f"⚖️ إتمام صفقة في نزاع #{did} بإشراف المستوى 4+",
                        f"تم تجاوز حماية النزاع بواسطة {interaction.user.mention} "
                        f"(مستوى إداري {staff_lvl})\n"
                        f"المشتري: <@{buyer_id}> • البائع: {seller_txt}\n"
                        f"🕒 {C.discord_ts_full(time.time())}",
                        0xE67E22, C.CH_SERVER_LOG)
            elif not seller_id and uid == buyer_id:
                await interaction.response.send_message(
                    "✅ تم تسجيل تأكيدك يا مشتري — الصفقات بدون بائع محدد بتكتمل "
                    "بتأكيد إدارة المستوى 3+.", delete_after=120)
            else:
                who = "المشتري" if uid == buyer_id else "البائع"
                waiting = f"<@{seller_id}>" if uid == buyer_id else f"<@{buyer_id}>"
                await interaction.response.send_message(
                    f"✅ أكد **{who}** الإتمام — في انتظار تأكيد {waiting}.", delete_after=120)

        @discord.ui.button(label="🚨 نزاع / استدعاء الإدارة | Dispute",
                           style=discord.ButtonStyle.danger, custom_id="deal_dispute")
        async def dispute(self, interaction: discord.Interaction, button: discord.ui.Button):
            row = await runtime.connection.run_serialized_async(
                runtime._db, self._deal, interaction.channel_id)
            if not row:
                return await interaction.response.send_message(
                    "❌ الصفقة غير مسجلة.", ephemeral=True)
            did, _svc_id, buyer_id, seller_id, _status, _b, _s = row
            uid = interaction.user.id
            is_staff = isinstance(interaction.user, discord.Member) and runtime.staff_level(interaction.user) >= 2
            if uid not in (buyer_id, seller_id) and not is_staff:
                return await interaction.response.send_message(
                    "❌ لأطراف الصفقة فقط.", ephemeral=True)
            def mark_disputed(db):
                db.execute("UPDATE shop_deals SET status='disputed' WHERE id=?", (did,))
                db.commit()

            await runtime.connection.run_serialized_async(runtime._db, mark_disputed)
            ch = interaction.channel
            await interaction.response.send_message(
                f"🚨 **تم رفع حالة نزاع للصفقة #{did}** بواسطة {interaction.user.mention}!\n"
                "🔒 تم قفل الإغلاق على الإدارة فقط — يرجى ترك جميع الأدلة والصور هنا دون حذف.",
                delete_after=600)  # [إصلاح F-18] تعليمات النزاع مؤقتة (نافذة كافية لإرفاق الأدلة)
            await runtime.log_action(
                interaction.guild, f"🚨 نزاع صفقة متجر #{did}",
                f"التذكرة: {ch.mention}\nالمشتري: <@{buyer_id}> • البائع: <@{seller_id}>\n"
                f"رفع النزاع: {interaction.user.mention}\n🕒 {C.discord_ts_full(time.time())}",
                0xE74C3C, C.CH_PUNISH_LOG)

        @discord.ui.button(label="🔒 إغلاق + حفظ السجل | Close",
                           style=discord.ButtonStyle.secondary, custom_id="deal_close")
        async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
            ch = interaction.channel
            member = interaction.user
            row = await runtime.connection.run_serialized_async(
                runtime._db, self._deal, interaction.channel_id)
            did = row[0] if row else 0
            service_id = row[1] if row else 0
            buyer_id = row[2] if row else 0
            seller_id = row[3] if row else 0
            status = row[4] if row else "open"
            staff_lvl = runtime.staff_level(member) if isinstance(member, discord.Member) else 0
            is_staff = staff_lvl >= 2
            # [H12] صفقة في نزاع: الإغلاق محجوز لإدارة المستوى 4+ (كان يكفي مستوى 2)،
            # حتى لا يُمحى دليل النزاع قبل مراجعة إدارة عليا.
            if status == "disputed" and staff_lvl < 4:
                return await interaction.response.send_message(
                    "🚨 الصفقة في حالة نزاع — الإغلاق متاح فقط لإدارة المستوى 4+ بعد مراجعة الأدلة.",
                    ephemeral=True)
            if not is_staff and member.id not in (buyer_id, seller_id):
                return await interaction.response.send_message(
                    "❌ دي مش صفقة ليك.", ephemeral=True)
            if ch.id in runtime._CLOSING_CHANNELS:
                return await interaction.response.send_message(
                    "⏳ الصفقة بتتقفل دلوقتي بالفعل...", ephemeral=True)
            tracking_started = False
            if (did and buyer_id > 0 and interaction.guild is not None
                    and getattr(interaction.guild, "id", None) > 0):
                try:
                    installed = await asyncio.to_thread(ticket_lifecycle.schema_installed, C.DB_FILE)
                    if installed:
                        tracking_started = await asyncio.to_thread(
                            ticket_lifecycle.begin_close, C.DB_FILE, interaction.guild.id, ch.id,
                            buyer_id, "deal", source_id=did)
                        if not tracking_started:
                            return await interaction.response.send_message(
                                "⚠️ سجل الصفقة قيد الإغلاق أو المراجعة؛ لم نكرر الحذف. | Deal state requires review.",
                                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                except ticket_lifecycle.TicketLifecycleConflict:
                    return await interaction.response.send_message(
                        "⚠️ سجل الصفقة لا يطابق بياناتها؛ لم نغلقها. | Deal record mismatch.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                except (sqlite3.Error, OSError, ValueError, TypeError):
                    log.exception("Deal lifecycle state unavailable; close aborted")
                    return await interaction.response.send_message(
                        "⚠️ تعذّر تأكيد حالة الإغلاق؛ لم تُحذف القناة. راجع الإدارة.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if not runtime_cache.bounded_add(runtime._CLOSING_CHANNELS, ch.id, max_entries=2048):
                return await interaction.response.send_message(
                    "⏳ الصفقة بتتقفل دلوقتي بالفعل...", ephemeral=True)
            try:
                if status == "disputed":
                    # [H12] توثيق تجاوز حماية النزاع في سجل العقوبات قبل تنفيذ الإغلاق.
                    await runtime.log_action(
                        interaction.guild, f"⚖️ إغلاق صفقة في نزاع #{did} بإشراف المستوى 4+",
                        f"تم تجاوز حماية النزاع للإغلاق بواسطة {member.mention} "
                        f"(مستوى إداري {staff_lvl})\n"
                        f"المشتري: <@{buyer_id}> • البائع: "
                        f"{f'<@{seller_id}>' if seller_id else 'بدون بائع محدد'}\n"
                        f"🕒 {C.discord_ts_full(time.time())}",
                        0xE67E22, C.CH_PUNISH_LOG)
                await interaction.response.send_message("🔒 جاري حفظ سجل الصفقة وإغلاق التذكرة...", ephemeral=True)
                # [M22+R3] نسخ السجل (النسخة الاحتياطية للأدلة) يحدث قبل تسجيل إغلاق الصفقة —
                # كانت الحالة تتقفل في قاعدة البيانات قبل الحفظ فتضيع الأدلة عند فشله.
                # [إصلاح البند 12] تجميد الكتابة قبل اللقطة كي لا تضيع رسالة وصلت بعد النسخ.
                freeze_saved = None
                try:
                    buyer_member = interaction.guild.get_member(buyer_id) if buyer_id else None
                    freeze_saved = await freeze_ticket_writes(
                        ch, interaction.guild.default_role, buyer_member)
                except Exception:
                    freeze_saved = None
                    log.exception("Could not freeze deal ticket writes before archival snapshot")
                transcript_saved = False
                try:
                    messages = await _complete_transcript_messages(ch)
                    line_groups = [_format_transcript_lines([m]) for m in messages]
                    log_ch = await runtime.log_channel(interaction.guild, C.CH_PUNISH_LOG)
                    if log_ch:
                        bufs = await transcript_archive.build_transcript_archives(messages, line_groups)
                        files = []
                        try:
                            multi = len(bufs) > 1
                            for part_index, buf in enumerate(bufs, 1):
                                part_suffix = f"-part{part_index}" if multi else ""
                                f = discord.File(buf, filename=f"deal-{did or ch.id}{part_suffix}.zip")
                                files.append(f)
                                e = discord.Embed(
                                    title=f"📄 سجل صفقة #{did} — {ch.name}"
                                          + (f" (جزء {part_index}/{len(bufs)})" if multi else ""),
                                    description=(f"المشتري: <@{buyer_id}> • البائع: "
                                                 f"{f'<@{seller_id}>' if seller_id else 'بدون بائع محدد'}\n"
                                                 f"اتقفلت بواسطة {member.mention}\n"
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
                                ch, freeze_saved,
                                lambda tid: interaction.guild.get_member(tid)
                                or (interaction.guild.default_role
                                    if tid == interaction.guild.default_role.id else None))
                        except Exception:
                            log.exception("Could not restore deal ticket write permissions")
                    if tracking_started:
                        try:
                            await asyncio.to_thread(
                                ticket_lifecycle.finish_close, C.DB_FILE, interaction.guild.id, ch.id,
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
                await asyncio.sleep(3)
                deleted = False
                try:
                    await ch.delete(reason=f"إغلاق تذكرة صفقة #{did} بواسطة {member}")
                    deleted = True
                except Exception:
                    log.exception("Unable to delete closed deal ticket")
                if deleted and did:
                    def mark_deal_closed(db):
                        db.execute("UPDATE shop_deals SET status='closed' "
                                   "WHERE id=? AND status != 'completed'", (did,))
                        db.commit()
                    try:
                        await runtime.connection.run_serialized_async(runtime._db, mark_deal_closed)
                    except (sqlite3.Error, OSError, ValueError, TypeError):
                        log.exception("Deleted deal channel but could not update deal status")
                # Deletion failure is ambiguous: do not record the deal as closed.
                # [R3] فشل حذف القناة: الحالة تسجل closed والقناة لسه موجودة —
                # لازم الإدارة تشوف التحذير بدل سطر كونسول بس.
                if not deleted:
                    try:
                        await interaction.followup.send(
                            f"⚠️ تعذّر تأكيد حذف قناة الصفقة #{did} {ch.mention} — "
                            "امسحها يدويًا بعد مراجعة السجل.", ephemeral=True)
                    except Exception:
                        log.exception("Unable to warn about the undeleted deal channel")
                    await runtime.log_action(
                        interaction.guild, "⚠️ إغلاق صفقة — القناة لم تُحذف",
                        f"الصفقة #{did}: حُفظ السجل لكن حذف القناة {ch.mention} "
                        "غير مؤكد — مراجعة يدوية.",
                        0xE67E22, C.CH_SERVER_LOG)
                lifecycle_closed = False
                if tracking_started:
                    try:
                        await asyncio.to_thread(
                            ticket_lifecycle.finish_close, C.DB_FILE, interaction.guild.id, ch.id,
                            deleted=deleted, closed_at=time.time() if deleted else None)
                        lifecycle_closed = deleted
                    except (sqlite3.Error, OSError, ValueError, TypeError,
                            ticket_lifecycle.TicketLifecycleConflict):
                        log.warning("Deal close outcome could not be committed; keep it for manual review")
                if (deleted and lifecycle_closed and C.TICKET_FEEDBACK_ENABLED and did
                        and buyer_id > 0 and interaction.guild is not None):
                    await ticket_feedback.send_rating_request(
                        interaction.guild, path=C.DB_FILE, channel_id=ch.id, user_id=buyer_id,
                        service_id=service_id, seller_id=seller_id, kind="deal",
                        view=runtime.TicketRatingView())
            finally:
                runtime._CLOSING_CHANNELS.discard(ch.id)
    return SimpleNamespace(
        _shop_level_ok=_shop_level_ok,
        _shop_level_denied_embed=_shop_level_denied_embed,
        ShopCreateModal=ShopCreateModal,
        ServiceActionsView=ServiceActionsView,
        ShopPanelView=ShopPanelView,
        send_my_services_ephemeral=send_my_services_ephemeral,
        VouchStarsView=VouchStarsView,
        _update_vouch_footer=_update_vouch_footer,
        TicketDealModal=TicketDealModal,
        _create_deal_ticket=_create_deal_ticket,
        ServiceDealModal=ServiceDealModal,
        DealTicketView=DealTicketView,
    )


class Shop(commands.Cog):
    """Shop listings, vouches and supervised deal-ticket interactions."""

    def __init__(self, bindings, safe_view, safe_modal):
        self.components = _make_components(_Runtime(bindings), safe_view, safe_modal)

    def register_persistent_views(self, bot):
        ui = self.components
        for view_type in (ui.ShopPanelView, ui.ServiceActionsView, ui.DealTicketView):
            bot.add_view(view_type())
