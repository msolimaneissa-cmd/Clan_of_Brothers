"""Guarded content pass: no implicit migrations or automatic ambiguous retry."""
import asyncio
import logging
import sqlite3

import discord
import aiohttp

import epic_offers

import content_game_preferences
import content_outbox
import content_sync
import content_validation
import dynamic_news_games
import guild_content_settings
import safe_source_fetch
import store_offers

log = logging.getLogger(__name__)
_MAX_POSTS = 3


def _validator(kind):
    return {'offer': epic_offers.parse_offer, 'gamerpower': content_validation.validate_offer,
            'steam-offer': store_offers.steam_offer, 'gog-offer': store_offers.gog_offer,
            'dynamic-news': content_validation.validate_dynamic_news,
            'news': content_validation.validate_news}[kind]


async def _destination(path, guild, source):
    if source.startswith('steamapp-'):
        suffix = source.removeprefix('steamapp-')
        if not suffix.isascii() or not suffix.isdigit() or len(suffix) > 10 or str(int(suffix)) != suffix:
            return None
        setting = await asyncio.to_thread(dynamic_news_games.read, path, guild.id, int(suffix))
        if setting is None:
            return None
        _, channel_id, enabled = setting
    else:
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
    validate = _validator(kind)
    build = (content_sync.gamerpower_embed if kind == 'gamerpower' else
             content_sync.offer_embed if kind in ('offer', 'steam-offer', 'gog-offer') else content_sync.news_embed)
    update = (content_sync.update_recorded_gamerpower if kind == 'gamerpower' else
              content_sync.update_recorded_offer if kind == 'offer' else
              content_sync.update_recorded_dynamic_news if kind == 'dynamic-news' else content_sync.update_recorded_news)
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
        if kind in ('steam-offer', 'gog-offer'):
            await content_sync.update_recorded_store_offer(path, guild, raw, bot_id, validate, expected_channel=channel.id)
        else:
            await update(path, guild, raw, bot_id, expected_channel=channel.id)
        return 'updated'
    if kind == 'dynamic-news':
        aliases = safe_source_fetch.news_aliases_for_app(raw['dynamic_app_id'])
    elif kind == 'news':
        aliases = (f"steamapp-{safe_source_fetch._news_app(raw['game_id'])}",)
    else:
        aliases = ()
    nonce = await asyncio.to_thread(content_outbox.reserve, path, guild.id, source, external_id, channel.id,
                                    alternate_sources=aliases)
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
    sources = ['gamerpower', 'epic-free', 'steam-free', 'gog-free'] + [f'steamnews-{game}' for game in games
                                if game in safe_source_fetch.supported_news_games()]
    try:
        dynamic = await asyncio.to_thread(dynamic_news_games.list_games, path, guild.id)
        sources += [f'steamapp-{app_id}' for app_id, _, _, active in dynamic if active == 1]
    except (sqlite3.Error, OSError, ValueError, TypeError):
        # A missing optional proposal must not stop existing news/offer sources.
        log.warning('Dynamic news settings unavailable; skipping those feeds')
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
                raw_items = await safe_source_fetch.gamerpower_candidates(payload)
                kind = 'gamerpower'
            elif source == 'epic-free':
                payload = await safe_source_fetch.fetch_epic_promotions()
                raw_items, _ = epic_offers.candidates(payload)
                kind = 'offer'
            elif source == 'gog-free':
                payload = await safe_source_fetch.fetch_gog_free_catalog()
                raw_items = store_offers.gog_candidates(payload)
                kind = 'gog-offer'
            elif source == 'steam-free':
                payload = await safe_source_fetch.fetch_steam_free_search()
                ids = store_offers.steam_search_ids(payload)
                raw_items = []
                for app_id in ids:
                    if not enabled() or await _destination(path, guild, source) is not channel:
                        break
                    try:
                        details = await safe_source_fetch.fetch_steam_store_app(app_id)
                        entry = details.get(str(app_id)) if isinstance(details, dict) else None
                        if isinstance(entry, dict) and entry.get('success') is True:
                            raw_items.append({'app_id': app_id, 'data': entry.get('data')})
                    except (safe_source_fetch.SourceFetchError, aiohttp.ClientError, TimeoutError, OSError):
                        log.warning('Steam offer detail unavailable')
                kind = 'steam-offer'
            elif source.startswith('steamapp-'):
                app_id = int(source.removeprefix('steamapp-'))
                setting = await asyncio.to_thread(dynamic_news_games.read, path, guild.id, app_id)
                if setting is None or not setting[2] or setting[1] != channel.id:
                    continue
                payload = await safe_source_fetch.fetch_steam_news_app(app_id)
                raw_items, _ = safe_source_fetch.dynamic_news_candidates(payload, app_id=app_id, name=setting[0])
                kind = 'dynamic-news'
            else:
                game = source.removeprefix('steamnews-')
                payload = await safe_source_fetch.fetch_steam_news(game)
                raw_items, _ = safe_source_fetch.news_candidates(payload, game_id=game)
                kind = 'news'
            seen = set()
            for raw in raw_items:
                validate = _validator(kind)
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
        except (safe_source_fetch.SourceFetchError, aiohttp.ClientError, sqlite3.Error, OSError, ValueError, TypeError,
                content_outbox.OutboxConflict, TimeoutError):
            log.warning('Content source unavailable or requires review')
