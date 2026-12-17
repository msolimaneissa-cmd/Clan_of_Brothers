"""Private profile and personal leaderboard subsystem with injected dependencies."""
import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

import config as C
import image_resources

log = logging.getLogger(__name__)


class ProfileLeaderboard(commands.Cog):
    """Profile rendering and private leaderboard; no database initialization."""

    def __init__(self, *, db, level_of, next_level_xp, staff_level, make_rank_card,
                 get_top_wingman, profile_extras):
        self._db = db
        self._level_of = level_of
        self._next_level_xp = next_level_xp
        self._staff_level = staff_level
        self._make_rank_card = make_rank_card
        self._get_top_wingman = get_top_wingman
        self._profile_extras = profile_extras

    async def profile(self, interaction: discord.Interaction):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        target = interaction.user
        if target.bot:
            return await interaction.response.send_message("🤖 البوتات ليس لها بروفايل خبرة!", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        uid, gid = target.id, interaction.guild_id
        row = self._db().execute("SELECT xp FROM xp WHERE guild_id=? AND user_id=?",
                          (gid, uid)).fetchone()
        xp = row[0] if row else 0
        lvl = self._level_of(xp)
        # إصلاح L4: عتبة المستوى الحالي من الدالة المركزية (next_level_xp(lvl-1) = 100·lvl²)
        # بدل إعادة كتابة المنحنى يدويًا — أي تعديل مستقبلي للمنحنى لا يكسر البروفايل.
        need, prev = self._next_level_xp(lvl), self._next_level_xp(lvl - 1) if lvl > 0 else 0
        rank_num = self._db().execute("SELECT COUNT(*) FROM xp WHERE guild_id=? AND xp>?",
                               (gid, xp)).fetchone()[0] + 1
        warns = self._db().execute("SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
                            (gid, uid)).fetchone()[0]
        st_row = self._db().execute("SELECT last_claim, streak FROM daily_streak WHERE guild_id=? AND user_id=?",
                             (gid, uid)).fetchone()
        daily_streak = int(st_row[1]) if st_row else 0
        inv_row = self._db().execute("SELECT uses FROM invite_stats WHERE guild_id=? AND user_id=?",
                              (gid, uid)).fetchone()
        invites_cnt = int(inv_row[0]) if inv_row else 0
        wing = self._get_top_wingman(gid, uid)
        wing_txt = f"<@{wing[0]}> (`{wing[1]}` د)" if wing else "—"

        ex = self._profile_extras(gid, uid, target)
        ttl_line = f"🏷️ **اللقب:** {ex['title']}\n" if ex["title"] else ""
        bars_txt = ("🎖️ " + "▰" * ex["service_bars"]) if ex["service_bars"] > 0 else "🌱 عضو جديد"
        # S6: تذكير هادئ بالستريك لصاحب البروفايل فقط إن لم يستلم /daily اليوم
        today_k = C.now_cairo().strftime("%Y-%m-%d")
        streak_tip = ""
        if target.id == interaction.user.id and daily_streak >= 3 and (not st_row or st_row[0] != today_k):
            streak_tip = f"\n> 🔥 ستريكك **{daily_streak} أيام** — لا تنسَ `/daily` قبل منتصف الليل!"

        e = discord.Embed(
            title=f"📈 بروفايل {target.display_name}",
            description=(f"{ttl_line}-# شرائط الخدمة: {bars_txt} • درع الستريك: 🛡️ `{ex['streak_shield']}`"
                         f"{streak_tip}"),
            color=0xFF8C2A, timestamp=discord.utils.utcnow())
        e.set_thumbnail(url=target.display_avatar.url)
        e.add_field(name="🌟 المستوى", value=f"**{lvl}**", inline=True)
        e.add_field(name="✨ الخبرة", value=f"**{xp:,}**", inline=True)
        e.add_field(name="🏁 الترتيب", value=f"**#{rank_num}**", inline=True)
        e.add_field(name="🫡 الشرف", value=f"**{ex['honor']}**", inline=True)
        e.add_field(name="❤ سهرات", value=f"**{ex['gg_points']}**", inline=True)
        invites_private = (f"**`{invites_cnt}`** دعوة" if target.id == interaction.user.id
                           else "🔒 خاص بصاحب الحساب")
        e.add_field(name="🔥 الستريك • 🎟️ الدعوات", value=f"**{daily_streak}** يوم • {invites_private}", inline=True)
        e.add_field(name="🤝 رفيق اللعب الأول", value=wing_txt, inline=True)
        # إخفاء عدد الإنذارات عن الغرباء — يظهر لصاحب البروفايل أو الإدارة (Level 2+) فقط
        if target.id == interaction.user.id or self._staff_level(interaction.user) >= 2:
            e.add_field(name="⚠️ الإنذارات", value=str(warns), inline=True)
        e.set_footer(text="كمّل تتكلم وتلعب مع الإخوة • /cosmetics لتخصيص إطارك ولقبك")
        try:
            card = await self._make_rank_card(target, xp, lvl, rank_num,
                                        need, prev, extras=ex)

            try:
                buf = await asyncio.to_thread(image_resources.encode_rgb_png, card)
            finally:
                card.close()
            file = None
            try:
                file = discord.File(buf, filename="rank.png")
                e.set_image(url="attachment://rank.png")
                await interaction.followup.send(
                    embed=e, file=file, ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            finally:
                if file is not None:
                    file.close()
                buf.close()
        except Exception:
            log.exception("Profile card render or delivery failed")
            await interaction.followup.send(
                embed=e, ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

    def build_leaderboard(
        self, guild_id: int, period: str, user_id: int,
    ) -> discord.Embed:
        """يبني بطاقة ترتيب خاصة بصاحب الطلب فقط ولا يعرض أسماء الآخرين أو نقاطهم."""
        now = C.now_cairo()
        if period == "week":
            period_key = now.strftime("%G-W%V")
            row = self._db().execute(
                "SELECT xp FROM xp_week WHERE guild_id=? AND user_id=? AND week=?",
                (guild_id, user_id, period_key),
            ).fetchone()
            total_row = self._db().execute(
                "SELECT xp FROM xp WHERE guild_id=? AND user_id=?", (guild_id, user_id)
            ).fetchone()
            xp_amount = int(row[0]) if row else 0
            total_xp = int(total_row[0]) if total_row else 0
            higher_count = self._db().execute(
                "SELECT COUNT(*) FROM xp_week WHERE guild_id=? AND week=? AND xp>?",
                (guild_id, period_key, xp_amount),
            ).fetchone()[0]
            title, xp_tag, color = "⚡ ترتيبك الأسبوعي الخاص", "خبرة هذا الأسبوع", 0xFF8228
            period_label = f"الأسبوع {now.isocalendar().week}"
        elif period == "month":
            period_key = now.strftime("%Y-%m")
            row = self._db().execute(
                "SELECT xp FROM xp_month WHERE guild_id=? AND user_id=? AND month=?",
                (guild_id, user_id, period_key),
            ).fetchone()
            total_row = self._db().execute(
                "SELECT xp FROM xp WHERE guild_id=? AND user_id=?", (guild_id, user_id)
            ).fetchone()
            xp_amount = int(row[0]) if row else 0
            total_xp = int(total_row[0]) if total_row else 0
            higher_count = self._db().execute(
                "SELECT COUNT(*) FROM xp_month WHERE guild_id=? AND month=? AND xp>?",
                (guild_id, period_key, xp_amount),
            ).fetchone()[0]
            title, xp_tag, color = "🗓️ ترتيبك الشهري الخاص", "خبرة هذا الشهر", 0xF1C40F
            period_label = C.now_cairo().strftime("%B %Y")
        else:
            row = self._db().execute(
                "SELECT xp FROM xp WHERE guild_id=? AND user_id=?", (guild_id, user_id)
            ).fetchone()
            xp_amount = int(row[0]) if row else 0
            total_xp = xp_amount
            higher_count = self._db().execute(
                "SELECT COUNT(*) FROM xp WHERE guild_id=? AND xp>?",
                (guild_id, xp_amount),
            ).fetchone()[0]
            title, xp_tag, color = "🏆 ترتيبك الكلي الخاص", "إجمالي خبرتك", 0xFFC82D
            period_label = "كل الأوقات"

        rank = int(higher_count) + 1
        embed = discord.Embed(
            title=title,
            description=(
                "🔒 **هذه البيانات تخصك وحدك.** لا نعرض بيانات أو أسماء بقية الأعضاء.\n\n"
                f"**الفترة:** {period_label}\n"
                f"**ترتيبك:** `#{rank}`\n"
                f"**{xp_tag}:** `{xp_amount:,} XP`\n"
                f"**مستواك الحالي:** `{self._level_of(total_xp)}`"
            ),
            color=color,
            timestamp=discord.utils.utcnow(),
        )
        embed.set_footer(text="بدّل الفترة من الأزرار — تظهر النتيجة لصاحبها فقط")
        return C.bidi_fix_embed(embed)

    async def leaderboard(self, interaction: discord.Interaction, period, view_factory):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        selected = period.value if period else "all"
        await interaction.response.send_message(
            embed=self.build_leaderboard(interaction.guild_id, selected, interaction.user.id),
            view=view_factory(interaction.guild_id, interaction.user.id, active=selected),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


def make_leaderboard_view(safe_view, build_leaderboard):
    """Bind the existing safe UI base and the shared leaderboard renderer."""
    class LeaderboardView(safe_view):
        """تبديل الفترة في بطاقة ترتيب خاصة بصاحب الطلب فقط."""
        def __init__(self, guild_id: int, user_id: int, active: str = "all"):
            super().__init__(timeout=180)
            self.guild_id = guild_id
            self.user_id = user_id
            for key, label in (("all", "🏆 الكل"), ("month", "🗓️ الشهر"), ("week", "⚡ الأسبوع")):
                button = discord.ui.Button(
                    label=label,
                    style=discord.ButtonStyle.primary if key == active else discord.ButtonStyle.secondary,
                    disabled=(key == active),
                )

                async def _callback(interaction: discord.Interaction, _key=key):
                    if getattr(interaction.user, "id", None) != self.user_id:
                        return await interaction.response.send_message(
                            "🔒 هذه البطاقة خاصة بصاحب الطلب فقط.", ephemeral=True
                        )
                    await interaction.response.edit_message(
                        embed=build_leaderboard(self.guild_id, _key, self.user_id),
                        view=LeaderboardView(self.guild_id, self.user_id, active=_key),
                    )

                button.callback = _callback
                self.add_item(button)

    return LeaderboardView


def make_profile_commands(profile_service, view_factory):
    """Build the slash commands beside the profile domain implementation."""
    @app_commands.command(name="profile", description="عرض بطاقة الخبرة والبيانات الشخصية لك وحدك")
    @app_commands.guild_only()
    async def profile_cmd(interaction: discord.Interaction):
        return await profile_service.profile(interaction)

    @app_commands.command(name="leaderboard", description="عرض ترتيبك وخبرتك لك وحدك (كل الأوقات/الشهر/الأسبوع)")
    @app_commands.guild_only()
    @app_commands.describe(period="الفترة التي تريد مراجعة ترتيبك فيها")
    @app_commands.choices(period=[
        app_commands.Choice(name="🏆 كل الأوقات", value="all"),
        app_commands.Choice(name="🗓️ الشهر ده", value="month"),
        app_commands.Choice(name="⚡ الأسبوع ده", value="week"),
    ])
    async def leaderboard_cmd(interaction: discord.Interaction,
                              period: app_commands.Choice[str] = None):
        return await profile_service.leaderboard(interaction, period, view_factory)

    return profile_cmd, leaderboard_cmd
