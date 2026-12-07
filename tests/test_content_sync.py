"""Mocked tracked-only content updates; no Discord or real data."""
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

import content_sync


class FakeChannel:
    def __init__(self, message):
        self.id = 2
        self.guild = SimpleNamespace(id=1)
        self.fetch_message = AsyncMock(return_value=message)
        self.send = AsyncMock()


class ContentSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.nonce = 'a' * 32
        self.embed = discord.Embed(title='Old')
        self.embed.set_footer(text=content_sync.marker('gamerpower', '123', self.nonce))
        self.message = SimpleNamespace(id=3, channel=SimpleNamespace(id=2), guild=SimpleNamespace(id=1),
                                       author=SimpleNamespace(id=7), embeds=[self.embed],
                                       edit=AsyncMock(), delete=AsyncMock())
        self.channel = FakeChannel(self.message)
        self.guild = SimpleNamespace(id=1, get_channel=lambda _id: self.channel)
        self.ref = (2, 'sent', self.nonce, 3)
        self.offer = {'source': 'gamerpower', 'external_id': '123', 'title': 'A game',
                      'kind': 'game_giveaway', 'status': 'active',
                      'ends_at': '2030-01-02T00:00:00Z',
                      'source_url': 'https://www.gamerpower.com/giveaway/123',
                      'store_url': 'https://store.steampowered.com/app/123/'}
        self.now = datetime(2030, 1, 1, tzinfo=UTC)

    async def test_edits_recorded_matching_message_only(self):
        with (patch.object(content_sync.discord, 'TextChannel', FakeChannel),
              patch.object(content_sync.content_outbox, 'get_unique', return_value=self.ref)):
            self.assertTrue(await content_sync.update_recorded_offer('synthetic', self.guild,
                                                                    self.offer, 7, now=self.now))
        self.message.edit.assert_awaited_once()
        self.channel.send.assert_not_awaited()
        self.message.delete.assert_not_awaited()
        self.assertFalse(self.message.edit.await_args.kwargs['allowed_mentions'].everyone)

    async def test_invalid_author_missing_marker_or_changed_reference_never_send(self):
        with patch.object(content_sync.discord, 'TextChannel', FakeChannel):
            self.message.author.id = 8
            with (patch.object(content_sync.content_outbox, 'get_unique', return_value=self.ref),
                  self.assertRaises(content_sync.ContentSyncError)):
                await content_sync.update_recorded_offer('synthetic', self.guild, self.offer, 7, now=self.now)
            self.message.author.id = 7
            self.embed.set_footer(text='different')
            with (patch.object(content_sync.content_outbox, 'get_unique', return_value=self.ref),
                  self.assertRaises(content_sync.ContentSyncError)):
                await content_sync.update_recorded_offer('synthetic', self.guild, self.offer, 7, now=self.now)
            self.embed.set_footer(text=content_sync.marker('gamerpower', '123', self.nonce))
            with (patch.object(content_sync.content_outbox, 'get_unique', side_effect=[self.ref, None]),
                  self.assertRaises(content_sync.ContentSyncError)):
                await content_sync.update_recorded_offer('synthetic', self.guild, self.offer, 7, now=self.now)
        self.channel.send.assert_not_awaited()
        self.message.edit.assert_not_awaited()
        self.message.delete.assert_not_awaited()

    async def test_expired_offer_or_missing_reference_never_touches_discord(self):
        with (patch.object(content_sync.content_outbox, 'get_unique', return_value=None),
              self.assertRaises(content_sync.ContentSyncError)):
            await content_sync.update_recorded_offer('synthetic', self.guild, self.offer, 7, now=self.now)
        with (patch.object(content_sync.content_outbox, 'get_unique') as read,
              self.assertRaises(content_sync.ContentSyncError)):
            await content_sync.update_recorded_offer('synthetic', self.guild, self.offer, 7,
                                                     now=datetime(2031, 1, 1, tzinfo=UTC))
        read.assert_not_called()
        self.channel.fetch_message.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_failed_edit_is_propagated_without_sending_replacement(self):
        self.message.edit.side_effect = OSError('simulated failure')
        with (patch.object(content_sync.discord, 'TextChannel', FakeChannel),
              patch.object(content_sync.content_outbox, 'get_unique', return_value=self.ref),
              self.assertRaises(OSError)):
            await content_sync.update_recorded_offer('synthetic', self.guild, self.offer, 7, now=self.now)
        self.channel.send.assert_not_awaited()
        self.message.delete.assert_not_awaited()

    async def test_offer_changed_during_reference_read_stops_edit(self):
        def lookup(*_args):
            self.offer['status'] = 'expired'
            return self.ref
        with (patch.object(content_sync.discord, 'TextChannel', FakeChannel),
              patch.object(content_sync.content_outbox, 'get_unique', side_effect=lookup),
              self.assertRaises(content_sync.ContentSyncError)):
            await content_sync.update_recorded_offer('synthetic', self.guild, self.offer, 7, now=self.now)
        self.message.edit.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_wrong_message_location_never_edits(self):
        self.message.channel.id = 99
        with (patch.object(content_sync.discord, 'TextChannel', FakeChannel),
              patch.object(content_sync.content_outbox, 'get_unique', return_value=self.ref),
              self.assertRaises(content_sync.ContentSyncError)):
            await content_sync.update_recorded_offer('synthetic', self.guild, self.offer, 7, now=self.now)
        self.message.edit.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_fetch_failure_never_posts_replacement(self):
        self.channel.fetch_message.side_effect = OSError('simulated disconnected Discord')
        with (patch.object(content_sync.discord, 'TextChannel', FakeChannel),
              patch.object(content_sync.content_outbox, 'get_unique', return_value=self.ref),
              self.assertRaises(OSError)):
            await content_sync.update_recorded_offer('synthetic', self.guild, self.offer, 7, now=self.now)
        self.message.edit.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        self.message.delete.assert_not_awaited()

    async def test_duplicate_reference_refuses_edit_even_if_detected_after_fetch(self):
        with (patch.object(content_sync.discord, 'TextChannel', FakeChannel),
              patch.object(content_sync.content_outbox, 'get_unique',
                           side_effect=[self.ref, content_sync.content_outbox.OutboxConflict('duplicate')]),
              self.assertRaises(content_sync.content_outbox.OutboxConflict)):
            await content_sync.update_recorded_offer('synthetic', self.guild, self.offer, 7, now=self.now)
        self.message.edit.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        self.message.delete.assert_not_awaited()

    async def test_controlled_title_is_rejected_before_read_or_network(self):
        with (patch.object(content_sync.content_outbox, 'get_unique') as read,
              self.assertRaises(content_sync.ContentSyncError)):
            await content_sync.update_recorded_offer('synthetic', self.guild,
                                                     {**self.offer, 'title': 'game\u202e'}, 7, now=self.now)
        read.assert_not_called()
        self.channel.fetch_message.assert_not_awaited()
        self.channel.send.assert_not_awaited()
