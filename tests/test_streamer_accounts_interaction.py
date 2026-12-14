"""Synthetic Discord interaction around platform disconnect; no real network."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot


def test_disconnect_select_rechecks_owner_and_uses_transactional_worker():
    async def run():
        select = bot._StreamerDisconnectSelect(2, {'youtube': 'yt'})
        select._values = ['youtube']
        response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), guild_id=1, user=SimpleNamespace(id=3),
                                      response=response, edit_original_response=AsyncMock())
        with patch.object(bot.streamer_accounts, 'disconnect', return_value=('ok', 'yt', ['youtube'])) as store:
            await select.callback(interaction)
            store.assert_not_called()
            response.send_message.assert_awaited_once()
            interaction.user.id = 2
            with patch.object(bot, '_sync_streamer_platform_channels', new=AsyncMock(return_value=[])):
                await select.callback(interaction)
            store.assert_called_once()
            response.defer.assert_awaited_once()
            interaction.edit_original_response.assert_awaited_once()
    asyncio.run(run())
