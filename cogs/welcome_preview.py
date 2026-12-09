"""Welcome-card preview command; rendering and views are supplied by the bot."""
import logging

import discord
from discord import app_commands
from discord.ext import commands

log = logging.getLogger(__name__)


class WelcomePreview(commands.Cog):
    """Administrative welcome preview; no persistent components are defined here."""

    def __init__(self, *, staff_level, make_card, view_factory, server_name):
        self._staff_level = staff_level
        self._make_card = make_card
        self._view_factory = view_factory
        self._server_name = server_name

    @app_commands.command(name='testwelcome', description='معاينة بطاقة الترحيب السينمائية بكل ثيماتها (للإدارة)')
    @app_commands.describe(
        member='اختار عضو لمعاينة بطاقته (اختياري — الافتراضي أنت)',
        style='اختار ثيم البطاقة للمعاينة (عادي / دعوة المؤسس / دعوة ستريمر / عضو عائد)',
    )
    @app_commands.choices(style=[
        app_commands.Choice(name='🔥 عادي | Normal', value='normal'),
        app_commands.Choice(name='👑 دعوة المؤسس VIP | Founder Invite', value='founder'),
        app_commands.Choice(name='🎬 دعوة ستريمر VIP | Streamer Invite', value='streamer'),
        app_commands.Choice(name='🔄 عضو عائد | Welcome Back', value='returning'),
    ])
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    async def testwelcome(self, interaction: discord.Interaction, member: discord.Member | None = None,
                          style: app_commands.Choice[str] | None = None):
        if not isinstance(interaction.user, discord.Member) or interaction.guild is None:
            return await interaction.response.send_message('للسيرفرات فقط.', ephemeral=True,
                                                           allowed_mentions=discord.AllowedMentions.none())
        if self._staff_level(interaction.user) < 4:
            return await interaction.response.send_message('❌ صلاحيتك مش كفاية للأمر ده.', ephemeral=True,
                                                           allowed_mentions=discord.AllowedMentions.none())
        target = member or interaction.user
        st_val = style.value if style else 'normal'
        theme = st_val if st_val in ('normal', 'founder', 'streamer') else 'normal'
        returning = st_val == 'returning'
        inviter = interaction.user.display_name if st_val in ('founder', 'streamer') else None
        await interaction.response.defer(ephemeral=True, thinking=True)
        # L15: رسم الكارت ممكن يفشل — بنلفه بـ try/except ونرد بخطأ واضح بدل ما التفاعل يعلّق من غير رد
        try:
            buffer = await self._make_card(target, inviter_name=inviter, returning=returning, theme=theme)
        except Exception:
            log.exception('Welcome preview card render failed')
            return await interaction.followup.send(
                '❌ تعذّر رسم بطاقة الترحيب — جرب تاني بعد شوية.',
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if buffer is None:
            return await interaction.followup.send('❌ قالب `welcome_card_bg.png` غير موجود في `assets/`.',
                                                   ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        embed = discord.Embed(
            title='🎉 معاينة بطاقة الترحيب | Welcome Card Preview',
            description=f'كده بالظبط هيظهر الترحيب للعضو {target.mention} (ثيم: **{st_val}**) '
                        f'في **{self._server_name}**!',
            color=0xFFD700 if theme == 'founder' else (0xA855F7 if theme == 'streamer' else 0xFF8C2A),
        )
        embed.set_image(url='attachment://welcome_card.png')
        file = None
        try:
            file = discord.File(buffer, 'welcome_card.png')
            await interaction.followup.send(embed=embed, file=file,
                                            view=self._view_factory(guild=interaction.guild, greet_count=0),
                                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            # L15: فشل الإرسال نفسه ما يسيبش التفاعل معلّق — رد خطأ ephemeral يوصِل للإدارة
            log.exception('Welcome preview send failed')
            await interaction.followup.send(
                '❌ تعذّر إرسال معاينة بطاقة الترحيب — جرب تاني بعد شوية.',
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        finally:
            if file is not None:
                file.close()
            buffer.close()
