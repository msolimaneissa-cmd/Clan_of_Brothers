"""Guarded content pass: no implicit migrations or automatic ambiguous retry."""
import asyncio
import logging
import sqlite3

import discord

import content_game_preferences
import content_outbox
import content_sync
import content_validation
import guild_content_settings
import safe_source_fetch

log = logging.getLogger(__name__)
_MAX_POSTS = 3


def _offer(raw):
    if not isinstance(raw, dict):
        return None
    identity = raw.get('id')
    if type(identity) is int:
        identity = str(identity)
    return {'source': 'gamerpower', 'external_id': identity, 'title': raw.get('title'),
            'kind': 'game_giveaway' if str(raw.get('type', '')).strip().casefold() == 'game' else 'other',
            'status': str(raw.get('status', '')).strip().casefold(), 'ends_at': raw.get('end_date'),
            'source_url': raw.get('gamerpower_url'), 'store_url': raw.get('store_url')}


async def _destination(path, guild, source):
    channel_id, enabled = await asyncio.to_thread(guild_content_settings.read, path, guild.id, source)
    if source.startswith('steamnews-') and not await asyncio.to_thread(
            content_game_preferences.read, path, guild.id, source.removeprefix('steamnews-')):
        return None
    channel = guild.get_channel(channel_id) if channel_id else None
    if enabled != 1 or not isinstance(channel, discord.TextChannel):
        return None
    return channel if guild_content_settings.can_send_embeds(guild, channel) else None


async def _publish_item(path, guild, channel, raw, kind, bot_id, *, enabled):
    """Reserve before sending; unresolved outcomes never trigger an automatic retry."""
    validate = content_validation.validate_offer if kind == 'offer' else content_validation.validate_news
    build = content_sync.offer_embed if kind == 'offer' else content_sync.news_embed
    update = content_sync.update_recorded_offer if kind == 'offer' else content_sync.update_recorded_news
    item = validate(raw)
    if item is None or not enabled():
        return 'skipped'
    source, external_id = item['source'], item['external_id']
    current = await asyncio.to_thread(content_outbox.get_unique, path, guild.id, source, external_id)
    if current is not None:
        if current[1] != 'sent' or current[0] != channel.id:
            return 'unresolved'
        if not enabled() or await _destination(path, guild, source) is not channel:
            return 'skipped'
        await update(path, guild, raw, bot_id, expected_channel=channel.id)
        return 'updated'
    nonce = await asyncio.to_thread(content_outbox.reserve, path, guild.id, source, external_id, channel.id)
    # A stale configuration after reservation is left for human review; no release
    # can race a dispatched request, including cancellation or process failure.
    if (not enabled() or await _destination(path, guild, source) is not channel or validate(raw) != item):
        return 'unresolved'
    marker = content_sync.marker(source, external_id, nonce)
    try:
        message = await channel.send(embed=build(item, marker), allowed_mentions=discord.AllowedMentions.none())
        if (getattr(getattr(message, 'channel', None), 'id', None) != channel.id
                or getattr(getattr(message, 'guild', None), 'id', None) != guild.id
                or getattr(getattr(message, 'author', None), 'id', None) != bot_id
                or type(getattr(message, 'id', None)) is not int or message.id <= 0):
            raise ValueError('Send result could not be verified')
    except Exception:
        # If this update fails, the original reserved state is also non-retriable.
        try:
            await asyncio.to_thread(content_outbox.mark_unknown, path, guild.id, source, external_id, nonce)
        except (sqlite3.Error, OSError, ValueError, content_outbox.OutboxConflict):
            log.warning('Could not record uncertain content result; reservation remains locked')
        raise
    await asyncio.to_thread(content_outbox.mark_sent, path, guild.id, source, external_id,
                            nonce, channel.id, message.id)
    return 'posted'


async def publish_guild(path, guild, bot_id, *, enabled):
    """Run a bounded pass for an explicitly opted-in guild; caller handles scheduling."""
    if not enabled() or type(bot_id) is not int or bot_id <= 0:
        return
    games = await asyncio.to_thread(content_game_preferences.list_selected, path, guild.id)
    sources = ['gamerpower'] + [f'steamnews-{game}' for game in games
                                if game in safe_source_fetch.supported_news_games()]
    posted = 0
    for source in sources:
        if not enabled():
            return
        channel = await _destination(path, guild, source)
        if channel is None:
            continue
        try:
            if source == 'gamerpower':
                payload = await safe_source_fetch.fetch_gamerpower()
                raw_items = [_offer(raw) for raw in payload]
                kind = 'offer'
            else:
                game = source.removeprefix('steamnews-')
                payload = await safe_source_fetch.fetch_steam_news(game)
                raw_items, _ = safe_source_fetch.news_candidates(payload, game_id=game)
                kind = 'news'
            seen = set()
            for raw in raw_items:
                validate = content_validation.validate_offer if kind == 'offer' else content_validation.validate_news
                item = validate(raw)
                if item is None or item['external_id'] in seen:
                    continue
                seen.add(item['external_id'])
                reference = await asyncio.to_thread(content_outbox.get_unique, path, guild.id,
                                                    source, item['external_id'])
                if reference is None and posted >= _MAX_POSTS:
                    continue
                try:
                    outcome = await _publish_item(path, guild, channel, raw, kind, bot_id, enabled=enabled)
                    posted += outcome == 'posted'
                except (sqlite3.Error, OSError, ValueError, TypeError, content_outbox.OutboxConflict,
                        content_sync.ContentSyncError, discord.HTTPException):
                    log.warning('Content item failed or needs review; no automatic retry of uncertain sends')
        except (safe_source_fetch.SourceFetchError, sqlite3.Error, OSError, ValueError, TypeError,
                content_outbox.OutboxConflict, TimeoutError):
            log.warning('Content source unavailable or requires review')
