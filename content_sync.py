"""Tracked-only content update primitive, not wired to a bot command or task.

Callers must enforce authorization and source verification. Only an existing
bot-authored message with this module's exact marker is edited; missing,
inaccessible or ambiguous references never cause a replacement send.
"""
import asyncio
import re

import discord

import content_outbox
import content_validation


class ContentSyncError(RuntimeError):
    """A reference, identity, or offer could not be safely verified."""


def marker(source, external_id, nonce):
    if (not isinstance(source, str) or not re.fullmatch(r'[a-z0-9_-]{1,40}', source)
            or not isinstance(external_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', external_id)
            or not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce)):
        raise ValueError('Invalid content marker')
    return f'CB-CONTENT-V1|{source}|{external_id}|{nonce}'


def _owned_marker(message, expected, bot_user_id):
    embeds = getattr(message, 'embeds', ()) or ()
    return (getattr(getattr(message, 'author', None), 'id', None) == bot_user_id
            and len(embeds) == 1
            and getattr(getattr(embeds[0], 'footer', None), 'text', None) == expected)


async def update_recorded_offer(path, guild, raw_offer, bot_user_id, *, now=None):
    """Edit only a reviewed, recorded message; never post, delete or rebind.

    SQLite and Discord cannot form an atomic transaction. A second reference
    check reduces stale-reference risks but cannot eliminate concurrent races.
    """
    if not isinstance(bot_user_id, int) or isinstance(bot_user_id, bool) or bot_user_id <= 0:
        raise ContentSyncError('Bot identity unavailable')
    offer = content_validation.validate_offer(raw_offer, now=now)
    if offer is None:
        raise ContentSyncError('Offer expired or could not be validated')
    source, external_id = offer['source'], offer['external_id']
    reference = await asyncio.to_thread(content_outbox.get_unique, path, guild.id, source, external_id)
    if reference is None or reference[1] != 'sent' or reference[3] is None:
        raise ContentSyncError('Recorded message is unavailable')
    channel_id, _state, nonce, message_id = reference
    try:
        expected_marker = marker(source, external_id, nonce)
    except ValueError as ex:
        raise ContentSyncError('Recorded marker is invalid') from ex
    channel = guild.get_channel(channel_id)
    if (not isinstance(channel, discord.TextChannel)
            or getattr(getattr(channel, 'guild', None), 'id', None) != guild.id):
        raise ContentSyncError('Recorded channel is unavailable')
    message = await channel.fetch_message(message_id)
    if (getattr(message, 'id', None) != message_id
            or getattr(getattr(message, 'channel', None), 'id', None) != channel_id
            or getattr(getattr(message, 'guild', None), 'id', None) != guild.id
            or not _owned_marker(message, expected_marker, bot_user_id)):
        raise ContentSyncError('Message location, ownership or marker does not match')
    latest = await asyncio.to_thread(content_outbox.get_unique, path, guild.id, source, external_id)
    if latest != reference:
        raise ContentSyncError('Recorded reference changed')
    if content_validation.validate_offer(raw_offer, now=now) != offer:
        raise ContentSyncError('Offer expired or changed before edit')
    embed = discord.Embed(title=offer['title'], url=offer['store_url'],
                          description='عرض قابل للمراجعة | Offer for review')
    embed.add_field(name='المصدر | Source', value=offer['source_url'], inline=False)
    embed.add_field(name='ينتهي | Ends', value=offer['ends_at'], inline=False)
    embed.set_footer(text=expected_marker)
    await message.edit(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    return True
