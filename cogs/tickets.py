"""Ticket interactions; bot services are explicitly supplied at startup.

No database is opened by this module. The runtime bridge preserves the shared
locks and makes existing bot integrations resolve current dependencies.
"""
import asyncio
import io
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
from db import ticket_lifecycle, ticket_ratings, ticket_summary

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
        if not runtime_cache.bounded_add(
                runtime._STREAMER_REVIEW_INFLIGHT, review_key, max_entries=512):
            return await interaction.response.send_message(
                "⏳ الطلب ده بيتراجع بالفعل.", ephemeral=True)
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
        def __init__(self, with_accept: bool = False):
            super().__init__(timeout=None)
            if with_accept:
                self.add_item(_AcceptButton())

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
            parts = (getattr(channel, "topic", None) or "").split("|")
            if (getattr(channel, "guild", None) != guild or len(parts) != 3
                    or parts[0] != "ticket" or parts[2] not in {"support", "streamer", "princess", "appeal"}
                    or not parts[1].isascii() or not parts[1].isdigit() or int(parts[1]) <= 0):
                return await interaction.response.send_message(
                    "⚠️ تعذّر تحديد صاحب التذكرة | Ticket owner unavailable.", ephemeral=True)
            opener_id = int(parts[1])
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
            ch = interaction.channel
            member = interaction.user
            opener_id = None
            topic_parts = (getattr(ch, "topic", None) or "").split("|")
            ticket_kind = None
            if len(topic_parts) == 3 and topic_parts[0] == "ticket":
                try:
                    opener_id = int(topic_parts[1])
                    if topic_parts[2] in {"support", "streamer", "princess", "appeal"}:
                        ticket_kind = topic_parts[2]
                except (TypeError, ValueError):
                    log.warning("Ticket topic could not be parsed; rating will be skipped")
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
            tracking_started = False
            if ticket_kind is not None and opener_id is not None and interaction.guild is not None:
                try:
                    installed = await asyncio.to_thread(ticket_lifecycle.schema_installed, C.DB_FILE)
                    if installed:
                        tracking_started = await asyncio.to_thread(
                            ticket_lifecycle.begin_close, C.DB_FILE, interaction.guild.id, ch.id,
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
                    log.warning("Ticket lifecycle state unavailable; feedback will not be sent")
            if not runtime_cache.bounded_add(runtime._CLOSING_CHANNELS, ch.id, max_entries=2048):
                return await interaction.response.send_message(
                    "⏳ التذكرة بتتقفل دلوقتي بالفعل...", ephemeral=True)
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
                        f = None
                        try:
                            f = discord.File(buf, filename=f"transcript-{ch.name}.txt")
                            e = discord.Embed(
                                title=f"📄 Transcript — {ch.name}",
                                description=(f"التذكرة اتقفلت من {member.mention}\n"
                                             f"🕒 {C.discord_ts_full(time.time())}"),
                                color=0x95A5A6, timestamp=discord.utils.utcnow())
                            await log_ch.send(embed=e, file=f)
                        finally:
                            if f is not None:
                                f.close()
                            buf.close()
                except Exception:
                    log.exception("Unable to save ticket transcript")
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
                            ticket_lifecycle.finish_close, C.DB_FILE, interaction.guild.id, ch.id,
                            deleted=deleted, closed_at=time.time() if deleted else None)
                        lifecycle_closed = deleted
                    except (sqlite3.Error, OSError, ValueError, TypeError,
                            ticket_lifecycle.TicketLifecycleConflict):
                        log.warning("Ticket close outcome could not be committed; keep it for manual review")
                if (deleted and lifecycle_closed and C.TICKET_FEEDBACK_ENABLED and ticket_kind is not None
                        and opener_id is not None and interaction.guild is not None):
                    await ticket_feedback.send_rating_request(
                        interaction.guild, path=C.DB_FILE, channel_id=ch.id, user_id=opener_id,
                        service_id=-ch.id, seller_id=0, kind="ticket", view=TicketRatingView())
            finally:
                runtime._CLOSING_CHANNELS.discard(ch.id)


    class StreamerTicketCloseView(TicketCloseView):
        """تذكرة ستريمر: إغلاق، وقبول، ورفض صريح لطلب التقديم."""
        def __init__(self):
            super().__init__(with_accept=True)
            self.add_item(_RejectButton())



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
        TicketPanelView=TicketPanelView,
        _do_streamer_accept=_do_streamer_accept,
        _do_streamer_reject=_do_streamer_reject,
        StreamerTicketAcceptView=StreamerTicketAcceptView,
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
        for view_type in (ui.TicketPanelView, ui.TicketCloseView,
                          ui.TicketRatingView, ui.StreamerTicketAcceptView,
                          ui.StreamerTicketCloseView):
            bot.add_view(view_type())
