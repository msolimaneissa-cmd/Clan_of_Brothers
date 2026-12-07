"""Ticket and deal interactions; bot services are explicitly supplied at startup.

No database is opened by this module. The runtime bridge preserves the shared
locks and makes existing bot integrations resolve current dependencies.
"""
import asyncio
import io
import json
import logging
import re
import time
from types import SimpleNamespace

import discord
from discord.ext import commands

import config as C

log = logging.getLogger(__name__)


def ticket_panel_embed():
    return discord.Embed(
        title="🎫 الدعم والتذاكر",
        description=C.bilingual_text(
            "**اختر نوع التذكرة**\n"
            "• **دعم فني:** مشكلة أو استفسار.\n"
            "• **صانع محتوى / رتبة خاصة:** تقديم للمراجعة.\n"
            "• **صفقة:** وثّق البيع أو الشراء بإشراف الإدارة.\n"
            "• **استئناف:** اطلب مراجعة عقوبة.",
            "Open a support request, creator or special-role application, deal, or punishment appeal. Staff review applications and deal tickets.",
        ),
        color=0xE74C3C)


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
        runtime._db.execute(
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
        runtime._db.commit()


    def _cancel_pending_streamer_application(
        guild_id: int,
        user_id: int,
        ticket_channel_id: int,
        *,
        reviewer_id: int,
    ) -> bool:
        """يلغي الطلب المعلّق عند إغلاق التذكرة، ويسمح بإعادة التقديم لاحقًا."""
        cursor = runtime._db.execute(
            "UPDATE streamer_applications SET status='cancelled',reviewed_by=?,reviewed_at=? "
            "WHERE guild_id=? AND user_id=? AND ticket_channel_id=? AND status='pending'",
            (reviewer_id, time.time(), guild_id, user_id, ticket_channel_id),
        )
        runtime._db.commit()
        return cursor.rowcount == 1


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
            # محاولة العثور على البائع بالـ ID أو الاسم
            ref = str(self.seller_ref.component.value).strip()
            seller = None
            m_id = re.search(r"(\d{15,22})", ref)
            if m_id:
                seller = guild.get_member(int(m_id.group(1)))
            if seller is None:
                low = ref.lower().lstrip("@")
                seller = next((m for m in guild.members
                               if not m.bot and (m.name.lower() == low
                                                 or m.display_name.lower() == low)), None)
            if seller and seller.id == interaction.user.id:
                return await interaction.response.send_message(
                    "😂 مينفعش تفتح تذكرة صفقة مع نفسك!", ephemeral=True)
            await runtime._create_deal_ticket(
                interaction,
                seller=seller,
                seller_label=seller.mention if seller else f"`{ref}` (غير محدد بالـ ID)",
                service_id=0,
                service_title="صفقة مخصصة | Custom Deal",
                details=str(self.details.component.value),
                price=str(self.price_pay.component.value),
            )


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
            await interaction.response.send_modal(TicketDealModal())

        @discord.ui.button(label="⚖️ استئناف عقوبة | Appeal", style=discord.ButtonStyle.danger,
                           custom_id="ticket_appeal")
        async def appeal(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.send_modal(TicketAppealModal())


    async def _do_streamer_accept(interaction: discord.Interaction):
        """لا يعتمد صانعًا إلا من طلب معلّق مرتبط بنفس تذكرة الستريمر."""
        if not interaction.guild or runtime.staff_level(interaction.user) < 3:
            return await interaction.response.send_message(
                "❌ للمشرف فما فوق.", ephemeral=True)
        ch = interaction.channel
        topic = getattr(ch, "topic", None) if isinstance(ch, discord.TextChannel) else None
        parts = topic.split("|") if topic and topic.startswith("ticket|") else []
        if len(parts) != 3 or parts[2] != "streamer":
            return await interaction.response.send_message(
                "❌ زر المراجعة ده خاص بتذكرة تقديم ستريمر صحيحة.", ephemeral=True)
        try:
            opener_id = int(parts[1])
        except (TypeError, ValueError):
            return await interaction.response.send_message(
                "❌ معرفتش صاحب التذكرة.", ephemeral=True)
        application = runtime._db.execute(
            "SELECT id,platforms_json,status FROM streamer_applications "
            "WHERE guild_id=? AND user_id=? AND ticket_channel_id=?",
            (interaction.guild.id, opener_id, ch.id),
        ).fetchone()
        if not application or application[2] in ("approved", "rejected", "cancelled"):
            return await interaction.response.send_message(
                "❌ مفيش طلب معلّق مرتبط بالتذكرة دي؛ مش هاعتمد الحساب تلقائيًا.",
                ephemeral=True,
            )
        review_key = (interaction.guild.id, ch.id)
        if review_key in runtime._STREAMER_REVIEW_INFLIGHT:
            return await interaction.response.send_message(
                "⏳ الطلب ده بيتراجع بالفعل.", ephemeral=True)
        runtime._STREAMER_REVIEW_INFLIGHT.add(review_key)
        try:
            if application[2] == "pending":
                runtime._db.execute(
                    "UPDATE streamer_applications SET status='approving',reviewed_by=? "
                    "WHERE id=? AND status='pending'",
                    (interaction.user.id, application[0]),
                )
                runtime._db.commit()
            await interaction.response.defer(ephemeral=True)
            try:
                result = await runtime.create_streamer_hub(
                    interaction.guild, opener_id, refresh_select=False,
                )
            except Exception as ex:
                log.exception("فشل اعتماد طلب الستريمر %s", application[0])
                runtime._db.execute(
                    "UPDATE streamer_applications SET status='pending' "
                    "WHERE id=? AND status='approving'",
                    (application[0],),
                )
                runtime._db.commit()
                return await interaction.followup.send(
                    f"❌ حصل خطأ أثناء الاعتماد؛ الطلب ما زال للمراجعة ويمكن إعادة المحاولة. ({ex})",
                    ephemeral=True,
                )
            if result.startswith("❌"):
                runtime._db.execute(
                    "UPDATE streamer_applications SET status='pending' "
                    "WHERE id=? AND status='approving'",
                    (application[0],),
                )
                runtime._db.commit()
                return await interaction.followup.send(result, ephemeral=True)

            try:
                platforms = json.loads(application[1] or "{}")
            except (TypeError, json.JSONDecodeError):
                platforms = {}
            if not isinstance(platforms, dict):
                platforms = {}
            platforms = {
                platform: str(handle).strip()
                for platform, handle in platforms.items()
                if platform in C.PLATFORM_META and isinstance(handle, str) and handle.strip()
            }
            sync_errors = []
            if platforms:
                row = runtime._db.execute(
                    "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
                    (interaction.guild.id, opener_id),
                ).fetchone()
                try:
                    merged = json.loads(row[0] or "{}") if row else {}
                except (TypeError, json.JSONDecodeError):
                    merged = {}
                if not isinstance(merged, dict):
                    merged = {}
                merged.update(platforms)
                runtime._db.execute(
                    "INSERT INTO streamers(guild_id,user_id,platforms) VALUES(?,?,?) "
                    "ON CONFLICT(guild_id,user_id) DO UPDATE SET platforms=excluded.platforms",
                    (interaction.guild.id, opener_id, json.dumps(merged, ensure_ascii=False)),
                )
                runtime._db.commit()
                try:
                    member = interaction.guild.get_member(opener_id)
                    sync_errors = await runtime._sync_streamer_platform_channels(
                        interaction.guild, opener_id, member,
                    )
                except Exception as ex:
                    log.exception("تعذّرت مزامنة منصات طلب الستريمر %s", application[0])
                    sync_errors = [f"تعذّرت مزامنة قنوات المنصات: {ex}"]
            runtime._db.execute(
                "UPDATE streamer_applications SET status='approved',reviewed_by=?,reviewed_at=? "
                "WHERE id=? AND status='approving'",
                (interaction.user.id, time.time(), application[0]),
            )
            runtime._db.commit()
            try:
                await runtime.refresh_streamer_select(interaction.guild)
            except Exception:
                log.exception("تعذّر تحديث قائمة صناع المحتوى بعد قبول الطلب %s", application[0])
            if sync_errors:
                result += "\n⚠️ الاعتماد تم، لكن مزامنة بعض القنوات تحتاج مراجعة:\n" + "\n".join(
                    f"• {error}" for error in sync_errors[:5]
                )
            await interaction.followup.send(result, ephemeral=False)
        finally:
            runtime._STREAMER_REVIEW_INFLIGHT.discard(review_key)


    async def _do_streamer_reject(interaction: discord.Interaction):
        """يرفض طلبًا معلّقًا مرتبطًا بالتذكرة دون إنشاء سجل صانع أو منحه رتبة."""
        if not interaction.guild or runtime.staff_level(interaction.user) < 3:
            return await interaction.response.send_message(
                "❌ للمشرف فما فوق.", ephemeral=True)
        ch = interaction.channel
        topic = getattr(ch, "topic", None) if isinstance(ch, discord.TextChannel) else None
        parts = topic.split("|") if topic and topic.startswith("ticket|") else []
        if len(parts) != 3 or parts[2] != "streamer":
            return await interaction.response.send_message(
                "❌ زر المراجعة ده خاص بتذكرة تقديم ستريمر صحيحة.", ephemeral=True)
        try:
            opener_id = int(parts[1])
        except (TypeError, ValueError):
            return await interaction.response.send_message(
                "❌ معرفتش صاحب التذكرة.", ephemeral=True)
        cursor = runtime._db.execute(
            "UPDATE streamer_applications SET status='rejected',reviewed_by=?,reviewed_at=? "
            "WHERE guild_id=? AND user_id=? AND ticket_channel_id=? AND status='pending'",
            (interaction.user.id, time.time(), interaction.guild.id, opener_id, ch.id),
        )
        runtime._db.commit()
        if cursor.rowcount != 1:
            return await interaction.response.send_message(
                "❌ مفيش طلب معلّق مرتبط بالتذكرة دي لرفضه.", ephemeral=True)
        await interaction.response.send_message(
            f"⛔ تم رفض طلب صانع المحتوى لصاحب التذكرة <@{opener_id}>. "
            "ممكن تقفل التذكرة بعد إرسال أي توضيح مناسب.",
            allowed_mentions=discord.AllowedMentions.none(),
        )


    class StreamerTicketAcceptView(_SafeView):
        """زر قبول داخل تذكرة التقديم — بينشئ قسم الستريمر فورًا.
        ملاحظة: الـ custom_id "ticket_st_accept" مشترك مع _AcceptButton عمدًا
        (نمط توافق): رسايل التذاكر القديمة بعد restart بتلاقي الماندل هنا."""
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="✅ قبول وإنشاء قسم الستريمر | Approve",
                           style=discord.ButtonStyle.success, custom_id="ticket_st_accept")
        async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
            await runtime._do_streamer_accept(interaction)


    class _AcceptButton(discord.ui.Button):
        """زر القبول — Button subclass عشان يتسريالز صح في الرسائل.
        الـ custom_id المشترك مع StreamerTicketAcceptView مقصود (نمط توافق):
        بعد أي restart الضغط على الزر القديم بيوصل لنفس المنطق المشترك."""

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


    class TicketCloseView(_SafeView):
        def __init__(self, with_accept: bool = False):
            super().__init__(timeout=None)
            if with_accept:
                self.add_item(_AcceptButton())

        @discord.ui.button(label="🔒 إغلاق + حفظ Transcript | Close",
                           style=discord.ButtonStyle.danger, custom_id="ticket_close")
        async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
            ch = interaction.channel
            member = interaction.user
            opener_id = None
            if isinstance(ch, discord.abc.Messageable) and getattr(ch, "topic", None) \
                    and ch.topic.startswith("ticket|"):
                try:
                    opener_id = int(ch.topic.split("|")[1])
                except Exception:
                    log.exception("Unable to parse ticket topic")
            allowed = (isinstance(member, discord.Member) and runtime.staff_level(member) >= 2) \
                or member.id == opener_id
            if not allowed:
                return await interaction.response.send_message("❌ ده مش تذكرة ليك.",
                                                               ephemeral=True)
            if ch.id in runtime._CLOSING_CHANNELS:
                return await interaction.response.send_message(
                    "⏳ التذكرة بتتقفل دلوقتي بالفعل...", ephemeral=True)
            topic_parts = ch.topic.split("|") if getattr(ch, "topic", None) else []
            if len(topic_parts) == 3 and topic_parts[2] == "streamer" and opener_id is not None:
                application = runtime._db.execute(
                    "SELECT status FROM streamer_applications "
                    "WHERE guild_id=? AND user_id=? AND ticket_channel_id=?",
                    (interaction.guild.id, opener_id, ch.id),
                ).fetchone()
                if application and application[0] == "approving":
                    return await interaction.response.send_message(
                        "⏳ طلب الستريمر بيتعتمد دلوقتي؛ استنى ما يخلص قبل إغلاق التذكرة.",
                        ephemeral=True,
                    )
                try:
                    runtime._cancel_pending_streamer_application(
                        interaction.guild.id, opener_id, ch.id, reviewer_id=member.id,
                    )
                except Exception:
                    log.exception("تعذّر إلغاء طلب الستريمر قبل إغلاق التذكرة %s", ch.id)
                    return await interaction.response.send_message(
                        "❌ ماقدرتش أغيّر حالة الطلب بأمان؛ التذكرة ما اتقفلتش.",
                        ephemeral=True,
                    )
                latest = runtime._db.execute(
                    "SELECT status FROM streamer_applications "
                    "WHERE guild_id=? AND user_id=? AND ticket_channel_id=?",
                    (interaction.guild.id, opener_id, ch.id),
                ).fetchone()
                if latest and latest[0] == "approving":
                    return await interaction.response.send_message(
                        "⏳ طلب الستريمر بدأ اعتماده للتو؛ استنى ما يخلص قبل إغلاق التذكرة.",
                        ephemeral=True,
                    )
            runtime._CLOSING_CHANNELS.add(ch.id)
            try:
                await interaction.response.send_message("🔒 بتسجل وقفل التذكرة...")
                # Transcript كامل في سجل الإدارة قبل الحذف (UTF-8 BytesIO + توقيت مصر)
                try:
                    lines = []
                    async for m in ch.history(limit=500, oldest_first=True):
                        ts = m.created_at.astimezone(C.BOT_TZ).strftime("%Y-%m-%d %H:%M")
                        lines.append(f"[{ts} {C.TIMEZONE}] {m.author}: {m.content or '<embed/attachment>'}")
                    transcript = "\n".join(lines) or "(فارغة)"
                    log_ch = await runtime.log_channel(interaction.guild, C.CH_PUNISH_LOG)
                    if log_ch:
                        buf = io.BytesIO(transcript.encode("utf-8"))
                        f = discord.File(buf, filename=f"transcript-{ch.name}.txt")
                        e = discord.Embed(
                            title=f"📄 Transcript — {ch.name}",
                            description=(f"التذكرة اتقفلت من {member.mention}\n"
                                         f"🕒 {C.discord_ts_full(time.time())}"),
                            color=0x95A5A6, timestamp=discord.utils.utcnow())
                        await log_ch.send(embed=e, file=f)
                except Exception:
                    log.exception("Unable to save ticket transcript")
                await asyncio.sleep(3)
                try:
                    await ch.delete(reason=f"تذكرة مقفولة من {member}")
                except Exception:
                    log.exception("Unable to delete closed ticket")
            finally:
                runtime._CLOSING_CHANNELS.discard(ch.id)


    class StreamerTicketCloseView(TicketCloseView):
        """تذكرة ستريمر: إغلاق، وقبول، ورفض صريح لطلب التقديم."""
        def __init__(self):
            super().__init__(with_accept=True)
            self.add_item(_RejectButton())


    async def _create_deal_ticket(interaction: discord.Interaction, *,
                                  seller: discord.Member | None,
                                  seller_label: str,
                                  service_id: int,
                                  service_title: str,
                                  details: str,
                                  price: str):
        """الطبقة الثانية من حماية المتجر: إنشاء تذكرة صفقة خاصة بين المشتري والبائع بإشراف الإدارة."""
        guild = interaction.guild
        buyer = interaction.user
        if guild is None or not isinstance(buyer, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        cat = discord.utils.get(guild.categories, name=C.CAT_SHOP)
        if cat is None:
            return await interaction.response.send_message(
                "⚠️ السيرفر متجهزش — شغّل `/setup` الأول.", ephemeral=True)
        inflight_key = ("deal", guild.id, buyer.id)
        if inflight_key in runtime._USER_CREATE_INFLIGHT:
            return await interaction.response.send_message(
                "⏳ جاري فتح تذكرة الصفقة بالفعل — انتظر ثانية.", ephemeral=True)
        runtime._USER_CREATE_INFLIGHT.add(inflight_key)
        try:
            await interaction.response.defer(ephemeral=True)
            # منع تكرار تذكرة لنفس الخدمة أو فتح تذاكر صفقات أكتر من الحد
            if service_id:
                dup = runtime._db.execute(
                    "SELECT channel_id FROM shop_deals WHERE guild_id=? AND buyer_id=? "
                    "AND service_id=? AND status IN ('open', 'disputed')",
                    (guild.id, buyer.id, service_id)).fetchone()
                if dup and guild.get_channel(dup[0]):
                    return await interaction.followup.send(
                        f"📍 عندك تذكرة صفقة مفتوحة بالفعل للخدمة دي: <#{dup[0]}>",
                        ephemeral=True)
            open_rows = runtime._db.execute(
                "SELECT id, channel_id FROM shop_deals WHERE guild_id=? AND buyer_id=? "
                "AND status IN ('open', 'disputed')",
                (guild.id, buyer.id)).fetchall()
            alive_open = []
            for did, cid in open_rows:
                if guild.get_channel(cid):
                    alive_open.append(cid)
                else:
                    runtime._db.execute("UPDATE shop_deals SET status='closed' WHERE id=?", (did,))
            runtime._db.commit()
            if len(alive_open) >= C.SHOP_MAX_OPEN_DEALS:
                return await interaction.followup.send(
                    f"⚠️ عندك {len(alive_open)} تذاكر صفقات مفتوحة بالفعل — اقفل واحدة الأول.",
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
                ch = await cat.create_text_channel(
                    ch_name, overwrites=overwrites,
                    topic=f"deal|{buyer.id}|{seller_id}|{service_id}",
                    reason=f"تذكرة صفقة — {buyer}")
            except Exception as err:
                log.exception("Deal ticket creation failed or outcome uncertain")
                return await interaction.followup.send(
                    f"❌ مقدرتش أفتح تذكرة الصفقة: {err}", ephemeral=True)

            now = time.time()
            cur = runtime._db.execute(
                "INSERT INTO shop_deals (guild_id, channel_id, service_id, buyer_id, "
                "seller_id, details, price, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (guild.id, ch.id, service_id, buyer.id, seller_id, details, price, "open", now))
            deal_id = cur.lastrowid
            runtime._db.commit()

            # بيانات أمان البائع (مستواه + متوسط تقييماته)
            seller_trust = ""
            if seller_id:
                s_lvl, _ = runtime.member_level(guild.id, seller_id)
                v_row = runtime._db.execute("SELECT AVG(stars), COUNT(*) FROM vouches "
                                    "WHERE guild_id=? AND seller_id=?",
                                    (guild.id, seller_id)).fetchone()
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
            runtime._USER_CREATE_INFLIGHT.discard(inflight_key)


    class ServiceDealModal(_SafeModal, title="🤝 فتح تذكرة صفقة | Open Deal Ticket"):
        details_f = discord.ui.Label(text="تفاصيل طلبك للخدمة | Order details", component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=400))
        pay_f = discord.ui.Label(text="طريقة الدفع المفضلة | Payment method", component=discord.ui.TextInput(
            placeholder="مثال: فودافون كاش / انستاباي / PayPal", max_length=100))

        def __init__(self, service_id: int, seller_id: int, title: str, price: str):
            super().__init__()
            self.service_id = service_id
            self.seller_id = seller_id
            self.service_title = title
            self.service_price = price

        async def on_submit(self, interaction: discord.Interaction):
            guild = interaction.guild
            seller = guild.get_member(self.seller_id) if guild else None
            await runtime._create_deal_ticket(
                interaction,
                seller=seller,
                seller_label=seller.mention if seller else f"<@{self.seller_id}>",
                service_id=self.service_id,
                service_title=self.service_title,
                details=str(self.details_f.component.value),
                price=f"{self.service_price} — {self.pay_f.component.value}",
            )


    class DealTicketView(_SafeView):
        """أزرار تذكرة الصفقة — stateless من جدول shop_deals وتشتغل بعد أي restart."""
        def __init__(self):
            super().__init__(timeout=None)

        def _deal(self, channel_id: int):
            return runtime._db.execute(
                "SELECT id, service_id, buyer_id, seller_id, status, buyer_ok, seller_ok "
                "FROM shop_deals WHERE channel_id=? ORDER BY id DESC LIMIT 1",
                (channel_id,)).fetchone()

        @discord.ui.button(label="✅ تأكيد الإتمام | Confirm Deal",
                           style=discord.ButtonStyle.success, custom_id="deal_confirm")
        async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
            row = self._deal(interaction.channel_id)
            if not row:
                return await interaction.response.send_message(
                    "❌ الصفقة غير مسجلة.", ephemeral=True)
            did, _svc_id, buyer_id, seller_id, status, b_ok, s_ok = row
            if status == "completed":
                return await interaction.response.send_message(
                    "✅ الصفقة مؤكدة ومكتملة بالفعل.", ephemeral=True)
            uid = interaction.user.id
            is_staff = isinstance(interaction.user, discord.Member) and runtime.staff_level(interaction.user) >= 2
            if uid not in (buyer_id, seller_id) and not is_staff:
                return await interaction.response.send_message(
                    "❌ التأكيد للمشتري أو البائع أو الإدارة فقط.", ephemeral=True)
            if uid == buyer_id:
                b_ok = 1
            elif uid == seller_id:
                s_ok = 1
            elif is_staff:
                b_ok, s_ok = 1, 1
            done = bool(b_ok and (s_ok or not seller_id))
            new_status = "completed" if done else status
            runtime._db.execute(
                "UPDATE shop_deals SET buyer_ok=?, seller_ok=?, status=? WHERE id=?",
                (b_ok, s_ok, new_status, did))
            runtime._db.commit()
            if done:
                await interaction.response.send_message(
                    f"🎉 **تم تأكيد إتمام الصفقة #{did} بنجاح!**\n"
                    f"🕒 {C.discord_ts_full(time.time())}\n"
                    "⭐ المشتري يقدر يقيّم البائع من كارت الخدمة في المتجر، وتقدروا تقفلوا التذكرة دلوقتي.")
                await runtime.log_action(
                    interaction.guild, f"✅ اكتمال صفقة #{did}",
                    f"المشتري: <@{buyer_id}> • البائع: <@{seller_id}>\n"
                    f"بواسطة: {interaction.user.mention} • {C.discord_ts_full(time.time())}",
                    0x2ECC71, C.CH_SERVER_LOG)
            else:
                who = "المشتري" if uid == buyer_id else "البائع"
                waiting = f"<@{seller_id}>" if uid == buyer_id else f"<@{buyer_id}>"
                await interaction.response.send_message(
                    f"✅ أكد **{who}** الإتمام — في انتظار تأكيد {waiting}.")

        @discord.ui.button(label="🚨 نزاع / استدعاء الإدارة | Dispute",
                           style=discord.ButtonStyle.danger, custom_id="deal_dispute")
        async def dispute(self, interaction: discord.Interaction, button: discord.ui.Button):
            row = self._deal(interaction.channel_id)
            if not row:
                return await interaction.response.send_message(
                    "❌ الصفقة غير مسجلة.", ephemeral=True)
            did, _svc_id, buyer_id, seller_id, _status, _b, _s = row
            uid = interaction.user.id
            is_staff = isinstance(interaction.user, discord.Member) and runtime.staff_level(interaction.user) >= 2
            if uid not in (buyer_id, seller_id) and not is_staff:
                return await interaction.response.send_message(
                    "❌ لأطراف الصفقة فقط.", ephemeral=True)
            runtime._db.execute("UPDATE shop_deals SET status='disputed' WHERE id=?", (did,))
            runtime._db.commit()
            ch = interaction.channel
            await interaction.response.send_message(
                f"🚨 **تم رفع حالة نزاع للصفقة #{did}** بواسطة {interaction.user.mention}!\n"
                "🔒 تم قفل الإغلاق على الإدارة فقط — يرجى ترك جميع الأدلة والصور هنا دون حذف.")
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
            row = self._deal(interaction.channel_id)
            did = row[0] if row else 0
            buyer_id = row[2] if row else 0
            seller_id = row[3] if row else 0
            status = row[4] if row else "open"
            is_staff = isinstance(member, discord.Member) and runtime.staff_level(member) >= 2
            if status == "disputed" and not is_staff:
                return await interaction.response.send_message(
                    "🚨 الصفقة في حالة نزاع — الإدارة فقط تقدر تقفلها بعد المراجعة.",
                    ephemeral=True)
            if not is_staff and member.id not in (buyer_id, seller_id):
                return await interaction.response.send_message(
                    "❌ دي مش صفقة ليك.", ephemeral=True)
            if ch.id in runtime._CLOSING_CHANNELS:
                return await interaction.response.send_message(
                    "⏳ الصفقة بتتقفل دلوقتي بالفعل...", ephemeral=True)
            runtime._CLOSING_CHANNELS.add(ch.id)
            try:
                if did:
                    runtime._db.execute("UPDATE shop_deals SET status='closed' WHERE id=?", (did,))
                    runtime._db.commit()
                await interaction.response.send_message("🔒 جاري حفظ سجل الصفقة وإغلاق التذكرة...")
                try:
                    lines = []
                    async for m in ch.history(limit=500, oldest_first=True):
                        ts = m.created_at.astimezone(C.BOT_TZ).strftime("%Y-%m-%d %H:%M")
                        att = " " + " ".join(a.url for a in m.attachments) if m.attachments else ""
                        lines.append(f"[{ts} {C.TIMEZONE}] {m.author}: {m.content or '<embed>'}{att}")
                    transcript = "\n".join(lines) or "(فارغة)"
                    log_ch = await runtime.log_channel(interaction.guild, C.CH_PUNISH_LOG)
                    if log_ch:
                        buf = io.BytesIO(transcript.encode("utf-8"))
                        f = discord.File(buf, filename=f"deal-{did or ch.name}.txt")
                        e = discord.Embed(
                            title=f"📄 سجل صفقة #{did} — {ch.name}",
                            description=(f"المشتري: <@{buyer_id}> • البائع: <@{seller_id}>\n"
                                         f"اتقفلت بواسطة {member.mention}\n"
                                         f"🕒 {C.discord_ts_full(time.time())}"),
                            color=0x95A5A6, timestamp=discord.utils.utcnow())
                        await log_ch.send(embed=e, file=f)
                except Exception:
                    log.exception("Unable to save deal transcript")
                await asyncio.sleep(3)
                try:
                    await ch.delete(reason=f"إغلاق تذكرة صفقة #{did} بواسطة {member}")
                except Exception:
                    log.exception("Unable to delete closed deal ticket")
            finally:
                runtime._CLOSING_CHANNELS.discard(ch.id)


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
        if cat is None and hasattr(C, "CAT_TICKETS"):
            cat = discord.utils.get(guild.categories, name=C.CAT_TICKETS)
        if cat is None:
            return await interaction.response.send_message(
                "⚠️ متجهزش — شغّل `/setup`", ephemeral=True)
        inflight_key = ("ticket", guild.id, member.id)
        if inflight_key in runtime._USER_CREATE_INFLIGHT:
            return await interaction.response.send_message(
                "⏳ جاري فتح تذكرتك بالفعل — انتظر ثانية.", ephemeral=True)
        runtime._USER_CREATE_INFLIGHT.add(inflight_key)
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
            except Exception as e:
                log.exception("Ticket creation failed or outcome uncertain")
                return await interaction.followup.send(f"❌ {e}", ephemeral=True)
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
                    runtime._save_streamer_application(
                        guild.id, member.id, ch.id, application_data,
                    )
                except Exception as e:
                    log.exception("تعذّر حفظ طلب الستريمر للتذكرة %s", ch.id)
                    try:
                        await ch.delete(reason="تعذّر حفظ سجل طلب صانع المحتوى")
                    except Exception:
                        log.exception("تعذّر حذف تذكرة بلا سجل طلب: %s", ch.id)
                    return await interaction.followup.send(
                        f"❌ ماقدرتش أحفظ طلبك بأمان؛ حاول تاني أو تواصل مع الإدارة. ({e})",
                        ephemeral=True,
                    )
            intro_map = {
                "support": "اكتب مشكلتك بالتفصيل — فريق الدعم معاك قريبًا.\nDescribe your issue — support will reply soon.",
                "streamer": "الإدارة هتراجع طلبك من أزرار القبول أو الرفض.\nStaff: review the application, then approve or reject it.",
                "princess": "ابعتي رسالة قصيرة عن نفسك — والفريق هيراجع طلبك.\nSay a bit about yourself — staff will review.",
                "appeal": "فريق الإدارة هيراجع حالك بإنصاف — اكتب بصراحة والقرار هيوصلك هنا.\nStaff will review your case fairly — write honestly, the decision comes here.",
            }
            e = discord.Embed(title=f"{kind_label} | Ticket",
                              description=f"{member.mention}\n\n{intro_map.get(kind_key, '')}"
                                          + (f"\n\n📋 **طلبك:**\n{intro}" if intro else ""),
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
        TicketDealModal=TicketDealModal,
        TicketPanelView=TicketPanelView,
        _do_streamer_accept=_do_streamer_accept,
        _do_streamer_reject=_do_streamer_reject,
        StreamerTicketAcceptView=StreamerTicketAcceptView,
        _AcceptButton=_AcceptButton,
        _RejectButton=_RejectButton,
        TicketCloseView=TicketCloseView,
        StreamerTicketCloseView=StreamerTicketCloseView,
        _create_deal_ticket=_create_deal_ticket,
        ServiceDealModal=ServiceDealModal,
        DealTicketView=DealTicketView,
        _create_ticket=_create_ticket,
    )


class Tickets(commands.Cog):
    """Ticket UI and application/deal workflows; persistent views use unchanged IDs."""

    def __init__(self, bindings, safe_view, safe_modal):
        self.components = _make_components(_Runtime(bindings), safe_view, safe_modal)

    def register_persistent_views(self, bot):
        ui = self.components
        for view_type in (ui.TicketPanelView, ui.TicketCloseView,
                          ui.StreamerTicketAcceptView, ui.DealTicketView,
                          ui.StreamerTicketCloseView):
            bot.add_view(view_type())
