"""Private message reports must not claim delivery before the log channel accepts them."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import discord


def _make_report():
    target = SimpleNamespace(
        author=SimpleNamespace(mention="<@22>"),
        channel=SimpleNamespace(mention="<#33>"),
        content="hello `@everyone` **world**",
        jump_url="https://discord.test/message/44",
    )
    modal = bot.ReportModal(target)
    modal.reason.component._value = "please review `@here`"
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=11),
        user=SimpleNamespace(id=55, __str__=lambda self: "reporter"),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    return modal, interaction


def test_private_report_reports_delivery_failure_truthfully():
    async def run():
        modal, interaction = _make_report()
        channel = SimpleNamespace(send=AsyncMock(side_effect=discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "missing permission")))
        with patch.object(bot, "log_channel", new=AsyncMock(return_value=channel)):
            await modal.on_submit(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        channel.send.assert_awaited_once()
        assert "تعذّر تسليم" in interaction.followup.send.await_args.args[0]
        assert "لم نؤكد استلامه" in interaction.followup.send.await_args.args[0]
        assert "وصل البلاغ للإدارة" not in interaction.followup.send.await_args.args[0]
        assert interaction.followup.send.await_args.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()

    asyncio.run(run())


def test_private_report_with_no_configured_log_channel_does_not_claim_success():
    async def run():
        modal, interaction = _make_report()
        with patch.object(bot, "log_channel", new=AsyncMock(return_value=None)):
            await modal.on_submit(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        message = interaction.followup.send.await_args.args[0]
        assert "تعذّر تسليم" in message
        assert "وصل البلاغ للإدارة" not in message

    asyncio.run(run())


def test_private_report_escapes_untrusted_markdown_and_confirms_only_after_send():
    async def run():
        modal, interaction = _make_report()
        channel = SimpleNamespace(send=AsyncMock())
        with patch.object(bot, "log_channel", new=AsyncMock(return_value=channel)):
            await modal.on_submit(interaction)
        sent_embed = channel.send.await_args.kwargs["embed"]
        assert "\\`@everyone\\`" in sent_embed.description
        assert "\\`@here\\`" in sent_embed.description
        assert channel.send.await_args.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
        assert "وصل البلاغ للإدارة" in interaction.followup.send.await_args.args[0]

    asyncio.run(run())
