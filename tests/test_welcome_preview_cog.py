"""Tests use Discord doubles only; no bot login or live server."""
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from cogs.welcome_preview import WelcomePreview


def interaction():
    member = MagicMock(spec=discord.Member)
    member.display_name = 'Synthetic user'
    member.mention = '<@1>'
    return SimpleNamespace(user=member, guild=SimpleNamespace(),
                           response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


@pytest.mark.parametrize(('style', 'theme', 'returning', 'inviter'), [
    ('normal', 'normal', False, None),
    ('founder', 'founder', False, 'Synthetic user'),
    ('streamer', 'streamer', False, 'Synthetic user'),
    ('returning', 'normal', True, None),
])
def test_preview_styles_and_preserved_view(style, theme, returning, inviter):
    import asyncio

    async def run():
        member_interaction = interaction()
        card = AsyncMock(return_value=io.BytesIO(b'synthetic'))
        view = object()
        factory = MagicMock(return_value=view)
        cog = WelcomePreview(staff_level=lambda _: 4, make_card=card,
                             view_factory=factory, server_name='Synthetic')
        choice = app_commands.Choice(name=style, value=style)
        await cog.testwelcome.callback(cog, member_interaction, None, choice)
        card.assert_awaited_once_with(member_interaction.user, inviter_name=inviter,
                                     returning=returning, theme=theme)
        factory.assert_called_once_with(guild=member_interaction.guild, greet_count=0)
        sent = member_interaction.followup.send.await_args.kwargs
        assert sent['view'] is view and sent['ephemeral']
        assert not sent['allowed_mentions'].everyone and not sent['allowed_mentions'].users
        assert sent['embed'].image.url == 'attachment://welcome_card.png'
    asyncio.run(run())


def test_runtime_authorization_and_missing_card():
    import asyncio

    async def run():
        target = interaction()
        card = AsyncMock(return_value=None)
        cog = WelcomePreview(staff_level=lambda _: 1, make_card=card, view_factory=MagicMock(), server_name='X')
        await cog.testwelcome.callback(cog, target)
        card.assert_not_awaited()
        target.response.send_message.assert_awaited_once()
        target2 = interaction()
        cog = WelcomePreview(staff_level=lambda _: 4, make_card=card, view_factory=MagicMock(), server_name='X')
        await cog.testwelcome.callback(cog, target2)
        assert 'welcome_card_bg.png' in target2.followup.send.await_args.args[0]
    asyncio.run(run())


def test_cog_registers_single_guild_only_command():
    import asyncio

    async def run():
        bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        cog = WelcomePreview(staff_level=lambda _: 4, make_card=AsyncMock(),
                             view_factory=MagicMock(), server_name='X')
        await bot.add_cog(cog)
        command = bot.tree.get_command('testwelcome')
        assert command is not None and command.guild_only
        assert command.default_permissions.ban_members
        assert len([item for item in bot.tree.get_commands() if item.name == 'testwelcome']) == 1
        await bot.close()
    asyncio.run(run())


def test_real_persistent_greeting_button_id_unchanged():
    import asyncio

    import bot

    async def run():
        view = bot.WelcomeGreetView()
        assert any(item.custom_id == 'welcome_greet_btn' for item in view.children)
        assert view.is_persistent()
    asyncio.run(run())
