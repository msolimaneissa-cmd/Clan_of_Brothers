"""Tracked-only content update primitives; never create replacement messages.

Callers must enforce authorization and source verification. Only an existing
bot-authored message with this module's exact marker is edited; missing,
inaccessible or ambiguous references never cause a replacement send.
"""
import asyncio
import re
from datetime import datetime

import discord

import epic_offers
import store_offers

import bidi_utils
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
            and getattr(getattr(embeds[0], 'footer', None), 'text', None) in (expected, bidi_utils.bidi_fix(expected)))


def offer_embed(offer, marker_text):
    """Epic free promotion card; the launcher URI can be copied manually."""
    title = bidi_utils.bidi_fix(discord.utils.escape_markdown(offer['title']))
    if offer.get('store') in ('Steam', 'GOG'):
        description = bidi_utils.bidi_fix(
            f"🎁 خصم 100% مجاني حالياً على {offer['store']} | 100% off now\n"
            f"[🌐 افتح في المتصفح | Open in browser]({offer['store_url']})\n"
            "موعد الانتهاء غير معروف؛ راجع المتجر والمنطقة | End time unknown; verify the store.")
        embed = discord.Embed(title=title, url=offer['store_url'], description=description, color=0x242424)
        embed.set_thumbnail(url=offer['icon_url'])
        embed.set_image(url=offer['image_url'])
        embed.set_footer(text=marker_text)
        return embed
    description = bidi_utils.bidi_fix(
        f"🎁 عرض مجاني على Epic Games | Free Epic Games offer\n"
        f"⏰ ينتهي | Ends: <t:{offer['end_timestamp']}:F> (<t:{offer['end_timestamp']}:R>)\n"
        f"[🌐 افتح في المتصفح | Open in browser]({offer['store_url']})\n"
        f"🖥️ انسخ إلى العميل | Copy to client: `{offer['client_url']}`\n"
        "قد تختلف الإتاحة حسب المنطقة | Availability varies by region.")
    embed = discord.Embed(title=title, url=offer['store_url'], description=description, color=0x242424)
    embed.set_thumbnail(url=offer['icon_url'])
    embed.set_image(url=offer['image_url'])
    embed.set_footer(text=marker_text)
    return embed


def gamerpower_embed(offer, marker_text):
    """A marked giveaway card; a listing is not independent price verification."""
    title = discord.utils.escape_markdown(discord.utils.escape_mentions(offer['title']))
    ends_at = int(datetime.fromisoformat(offer['ends_at']).timestamp())
    description = bidi_utils.bidi_fix(
        "🎁 عرض لعبة معلَن من GamerPower؛ تحقّق من المتجر والمنطقة قبل المطالبة.\n"
        f"⏳ ينتهي | Ends: <t:{ends_at}:F> (<t:{ends_at}:R>)\n"
        f"[🛒 المتجر الرسمي | Official store]({offer['store_url']}) · "
        f"[🔎 GamerPower]({offer['source_url']})\n"
        "البيانات لا تثبت السعر أو الإتاحة الحالية | Availability is not independently verified.")
    embed = discord.Embed(title=title[:256], url=offer['store_url'], description=description,
                          color=0x35C98A)
    embed.set_footer(text=marker_text)
    return embed


def news_embed(news, marker_text):
    # The feed aggregates third-party stories and does not verify publisher or patch contents.
    # Preserve the exact footer marker for tracked-message reconciliation.
    description = bidi_utils.bidi_fix(
        f"📰 {discord.utils.escape_markdown(discord.utils.escape_mentions(news['game_id']))} | Steam News\n"
        f"تاريخ النشر | Published: <t:{news['date']}:R>\n"
        "المصدر يجمع أخبارًا خارجية؛ راجع الرابط | Unverified feed item.")
    embed = discord.Embed(title=news['title'], url=news['url'], description=description,
                          color=0x1B2838)
    embed.set_footer(text=marker_text)
    return embed


async def _update_recorded(path, guild, raw, bot_user_id, validate, make_embed, *, now=None, expected_channel=None):
    """Edit an owned and marked reference; never replace or delete it."""
    if not isinstance(bot_user_id, int) or isinstance(bot_user_id, bool) or bot_user_id <= 0:
        raise ContentSyncError('Bot identity unavailable')
    item = validate(raw, now=now)
    if item is None:
        raise ContentSyncError('Content expired or could not be validated')
    source, external_id = item['source'], item['external_id']
    reference = await asyncio.to_thread(content_outbox.get_unique, path, guild.id, source, external_id)
    if reference is None or reference[1] != 'sent' or reference[3] is None:
        raise ContentSyncError('Recorded message is unavailable')
    channel_id, _state, nonce, message_id = reference
    if expected_channel is not None and channel_id != expected_channel:
        raise ContentSyncError('Recorded channel does not match configured destination')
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
    if validate(raw, now=now) != item:
        raise ContentSyncError('Content expired or changed before edit')
    await message.edit(embed=make_embed(item, expected_marker), allowed_mentions=discord.AllowedMentions.none())
    return True


async def update_recorded_offer(path, guild, raw_offer, bot_user_id, *, now=None, expected_channel=None):
    """Edit only a verified, recorded offer; races across SQLite/Discord remain possible."""
    return await _update_recorded(path, guild, raw_offer, bot_user_id, epic_offers.parse_offer,
                                  offer_embed, now=now, expected_channel=expected_channel)


async def update_recorded_gamerpower(path, guild, raw_offer, bot_user_id, *, now=None, expected_channel=None):
    """Edit only a verified GamerPower reference; never publish a replacement."""
    return await _update_recorded(path, guild, raw_offer, bot_user_id, content_validation.validate_offer,
                                  gamerpower_embed, now=now, expected_channel=expected_channel)


async def update_recorded_news(path, guild, raw_news, bot_user_id, *, now=None, expected_channel=None):
    """Edit only a verified, recorded news item; never create a replacement."""
    return await _update_recorded(path, guild, raw_news, bot_user_id, content_validation.validate_news,
                                  news_embed, now=now, expected_channel=expected_channel)


async def update_recorded_dynamic_news(path, guild, raw_news, bot_user_id, *, now=None, expected_channel=None):
    return await _update_recorded(path, guild, raw_news, bot_user_id, content_validation.validate_dynamic_news,
                                  news_embed, now=now, expected_channel=expected_channel)


async def update_recorded_store_offer(path, guild, raw, bot_user_id, validate, *, now=None, expected_channel=None):
    if validate not in (store_offers.steam_offer, store_offers.gog_offer):
        raise ValueError('Unsupported store validator')
    return await _update_recorded(path, guild, raw, bot_user_id, validate, offer_embed, now=now,
                                  expected_channel=expected_channel)
