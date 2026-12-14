"""Panel Cog regressions; all Discord objects are synthetic."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

import bot


def test_registration_persistent_ids_and_legacy_aliases():
    async def run():
        instance = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        try:
            await instance.add_cog(bot._panels_subsystem)
            assert instance.get_cog('Panels') is bot._panels_subsystem
            bot._panels_subsystem.register_persistent_views(instance)
            ids = {item.custom_id for view in instance.persistent_views for item in view.children}
            assert ids == {'sel_nation_ar', 'sel_nation_fr', 'role_gamer_toggle',
                           'role_apply_streamer', 'role_apply_girls', 'alert_news', 'alert_pings', 'sel_follow_streamer',
                           'rules_ack'}
            assert all(isinstance(v, bot._SafeView) and v.is_persistent() for v in instance.persistent_views)
            assert bot.NationPanelView.__module__ == 'cogs.panels'
            assert bot._publish_new_panel is bot._panels_subsystem.components._publish_new_panel
            assert bot.panel_audit_cmd is bot._panels_subsystem.components.panel_audit_cmd
            # نشر اللوحات الجديدة مُعتمد للتشغيل: مسار الاعتماد الصريح (/panel_publish)
            # بمعاينة + تأكيد منفصل + حجز ledger قبل الإرسال (تفعيل إنتاجي بعد الاختبار التكاملي).
            assert bot._PANEL_NEW_PUBLICATION_ENABLED
            # المفاتيح المعروضة في الـ autocomplete تغطي كل ما يستطيع _panel_recovery_target حله
            keys = bot._panels_subsystem.components._panel_publish_keys()
            assert set(keys) == {'trap_warn', 'rules', 'gate', 'invites_hub', 'tickets',
                                 'shop', 'game_hub', 'smart_hub', 'admin_rooms', 'welcome_card',
                                 'commands_guide', 'levelup_guide', 'staff_ops_guide',
                                 'roles_countries', 'roles_ranks', 'roles_alerts'}
            assert len(keys) == len(set(keys))
        finally:
            await instance.close()
    asyncio.run(run())


def test_nation_role_swap_through_cog():
    async def run():
        old_name = bot.C.nation_role_name(*bot.C.ARAB_NATIONS[0])
        new_name = bot.C.nation_role_name(*bot.C.ARAB_NATIONS[1])
        old, new = SimpleNamespace(name=old_name), SimpleNamespace(name=new_name)
        member = MagicMock(spec=discord.Member)
        member.roles = [old]
        member.remove_roles, member.add_roles = AsyncMock(), AsyncMock()
        interaction = SimpleNamespace(guild=object(), user=member,
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with patch.object(bot, 'get_role', side_effect=lambda _guild, name: {old_name: old, new_name: new}.get(name)):
            await bot._panels_subsystem.components._set_nation(interaction, new_name)
        member.remove_roles.assert_awaited_once_with(old, reason='تحديث الجنسية')
        member.add_roles.assert_awaited_once_with(new, reason='تحديث الجنسية')
        interaction.followup.send.assert_awaited_once()
    asyncio.run(run())


def test_duplicate_audit_is_read_only_through_cog():
    async def run():
        messages = [SimpleNamespace(author=SimpleNamespace(id=42),
                                    components=[SimpleNamespace(children=[SimpleNamespace(custom_id='known')])],
                                    embeds=[], edit=AsyncMock(), delete=AsyncMock()) for _ in range(2)]
        class Channel:
            name = 'panels'
            id = 7
            async def history(self, *, limit):
                for message in messages[:limit]:
                    yield message
            async def archived_threads(self, *, private=False, limit=100):
                if False:
                    yield None
        guild = SimpleNamespace(text_channels=[Channel()], threads=[], active_threads=AsyncMock(return_value=[]))
        with (patch.object(bot, 'bot', SimpleNamespace(user=SimpleNamespace(id=42))),
              patch.object(bot, '_panel_audit_signatures', return_value={'gate': ({'known'}, 'gate')})):
            result, failed, truncated = await bot._panels_subsystem.components._audit_managed_messages(guild)
        assert result == [('panels', 2, 0, False)]
        assert (failed, truncated) == (0, 0)
        for message in messages:
            message.edit.assert_not_awaited()
            message.delete.assert_not_awaited()
    asyncio.run(run())
