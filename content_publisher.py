"""Guarded content pass: no implicit migrations or automatic ambiguous retry."""
import asyncio
import logging
import sqlite3

import discord
import aiohttp

import bidi_utils
import epic_offers

import content_game_preferences
import member_content_preferences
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


async def _recorded_message_matches(channel, reference, item, build, bot_id):
    """Return True when the recorded message already shows the exact desired embed.

    The message is still fetched (ownership and identity are checked); only the
    redundant .edit call is skipped when the fetched embed serializes exactly to
    the desired one. Any mismatch, failure or ambiguity returns False so the
    guarded update path runs and raises the same errors as before.
    """
    try:
        _channel_id, _state, nonce, message_id = reference
        desired = build(item, content_sync.marker(item['source'], item['external_id'], nonce))
        message = await channel.fetch_message(message_id)
    except (discord.HTTPException, OSError, TimeoutError, ValueError, TypeError, KeyError):
        return False
    if (getattr(message, 'id', None) != message_id
            or getattr(getattr(message, 'author', None), 'id', None) != bot_id):
        return False
    embeds = getattr(message, 'embeds', ()) or ()
    if len(embeds) != 1:
        return False
    try:
        return embeds[0].to_dict() == desired.to_dict()
    except Exception:  # noqa: BLE001 - serialization drift must not break the guarded path
        return False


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
        # Already-sent messages whose content matches exactly are verified by the
        # fetch below; only a real difference justifies the guarded edit.
        if await _recorded_message_matches(channel, current, item, build, bot_id):
            return 'updated'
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


_MEMBER_DM_FOOTER = "رسالة خاصة بناءً على اشتراكك. للإيقاف: /content_interest"
MAX_MEMBER_DMS_PER_GUILD_PASS = 20
MAX_MEMBER_DMS_GLOBAL_PER_PASS = 40
MAX_MEMBER_GUILDS_PER_PASS = 50
_MAX_MEMBER_RECIPIENTS_SCANNED_PER_ITEM = 500
_MEMBER_RECIPIENT_PAGE = 50


def _member_notification_embed(kind, item):
    title = discord.utils.escape_markdown(discord.utils.escape_mentions(item['title']))[:256]
    if kind == 'news':
        description = bidi_utils.bidi_fix(
            f"📰 {discord.utils.escape_markdown(item['game_id'])} | Steam News\n"
            f"تاريخ النشر | Published: <t:{item['date']}:R>\n"
            "موجز Steam قد يجمع مصادر خارجية؛ راجع الخبر والرابط بنفسك | Unverified feed item.")
        embed = discord.Embed(title=title, url=item['url'], description=description, color=0x1B2838)
    elif kind == 'steam-offer':
        description = bidi_utils.bidi_fix(
            "🎁 رصد Steam خصمًا حاليًا بنسبة 100%؛ هذا لا يثبت الاستحقاق الدائم أو الإتاحة لمنطقتك.\n"
            "راجع صفحة المتجر قبل المطالبة | Verify the current price and entitlement in the store.")
        embed = discord.Embed(title=title, url=item['store_url'], description=description, color=0x242424)
    else:
        raise ValueError('Unsupported member notification kind')
    embed.set_footer(text=_MEMBER_DM_FOOTER)
    return embed


def _verified_member_dm(message, member, bot_id):
    channel = getattr(message, 'channel', None)
    recipient = getattr(channel, 'recipient', None)
    return (
        type(getattr(message, 'id', None)) is int and message.id > 0
        and getattr(getattr(message, 'author', None), 'id', None) == bot_id
        and hasattr(message, 'guild') and message.guild is None
        and getattr(recipient, 'id', None) == getattr(member, 'id', None)
    )


async def _deliver_member_notification(path, guild, member, bot_id, game_id, kind, item, *, enabled):
    source, external_id = item['source'], item['external_id']
    published_at = item['date'] if kind == 'news' else None
    if not enabled():
        return False, False
    nonce = await asyncio.to_thread(
        member_content_preferences.claim_notification, path, guild.id, member.id, game_id,
        source, external_id, published_at=published_at)
    if nonce is None:
        return False, False

    # Re-check opt-in after the durable claim and before the first Discord call.
    # If the member just unsubscribed, only this provably undispatched claim is released.
    try:
        subscribed = await asyncio.to_thread(
            member_content_preferences.is_subscribed, path, guild.id, member.id, game_id)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        log.warning('Member preference could not be rechecked; notification stays locked')
        return True, False
    if not subscribed or not enabled():
        try:
            await asyncio.to_thread(
                member_content_preferences.release_unstarted, path, guild.id, member.id, game_id,
                source, external_id, nonce)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            log.warning('Unstarted member notification could not be released; claim stays locked')
        return False, False

    try:
        message = await member.send(
            embed=_member_notification_embed(kind, item),
            allowed_mentions=discord.AllowedMentions.none(),
            delete_after=300)  # [إصلاح F-18] إشعار المحتوى في الخاص مؤقت (الإيصال يُسجّل فورًا)
        if not _verified_member_dm(message, member, bot_id):
            raise ValueError('Private message result could not be verified')
    except Exception:
        # A timeout may follow a successful delivery. Keep a durable no-retry receipt.
        try:
            await asyncio.to_thread(
                member_content_preferences.mark_unknown, path, guild.id, member.id, game_id,
                source, external_id, nonce)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            log.warning('Uncertain member DM could not be finalized; reservation remains locked')
        else:
            log.warning('Member DM outcome is uncertain; the item will not be resent automatically')
        return True, False

    try:
        await asyncio.to_thread(
            member_content_preferences.mark_sent, path, guild.id, member.id, game_id,
            source, external_id, nonce, message.id)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        # The reserved receipt still prevents a duplicate if recording the result failed.
        log.warning('Member DM may have been sent but its receipt could not be finalized')
        return True, False
    return True, True


async def notify_guild_members(path, guild, bot_id, *, enabled,
                               max_notifications=MAX_MEMBER_DMS_PER_GUILD_PASS):
    """Send opted-in, bounded DMs for supported Steam news and exact-ID Steam offers."""
    if (type(max_notifications) is not int or not 1 <= max_notifications <= MAX_MEMBER_DMS_PER_GUILD_PASS):
        raise ValueError('Invalid member notification batch limit')
    if (not enabled() or type(bot_id) is not int or bot_id <= 0
            or getattr(guild, 'unavailable', False) is True):
        return {'attempted': 0, 'sent': 0}
    games = await asyncio.to_thread(member_content_preferences.list_active_games, path, guild.id)
    if not games:
        return {'attempted': 0, 'sent': 0}

    candidates = []
    for game_id in games:
        if not enabled():
            return {'attempted': 0, 'sent': 0}
        try:
            payload = await safe_source_fetch.fetch_steam_news(game_id)
            raw_items, _skipped = safe_source_fetch.news_candidates(payload, game_id=game_id)
        except (safe_source_fetch.SourceFetchError, aiohttp.ClientError, TimeoutError,
                OSError, ValueError, TypeError):
            log.warning('Member Steam news source unavailable; no DM sent for that game')
            continue
        for raw in raw_items:
            item = content_validation.validate_news(raw)
            if item is not None:
                candidates.append((item['date'], 'news', game_id, item))

    # Only exact, reviewed Steam App IDs are associated with a member's selected game.
    # Other Steam/Epic/GOG/GamerPower titles are not fuzzy-matched to subscriptions.
    app_to_game = {safe_source_fetch._news_app(game_id): game_id for game_id in games}
    try:
        payload = await safe_source_fetch.fetch_steam_free_search()
        app_ids = store_offers.steam_search_ids(payload)
    except (safe_source_fetch.SourceFetchError, aiohttp.ClientError, TimeoutError,
            OSError, ValueError, TypeError):
        log.warning('Member Steam offer source unavailable; no offer DM sent')
        app_ids = []
    seen_apps = set()
    for app_id in app_ids:
        game_id = app_to_game.get(app_id)
        if game_id is None or app_id in seen_apps:
            continue
        seen_apps.add(app_id)
        if not enabled():
            break
        try:
            details = await safe_source_fetch.fetch_steam_store_app(app_id)
            entry = details.get(str(app_id)) if isinstance(details, dict) else None
            raw = ({'app_id': app_id, 'data': entry.get('data')}
                   if isinstance(entry, dict) and entry.get('success') is True else None)
            item = store_offers.steam_offer(raw) if raw is not None else None
        except (safe_source_fetch.SourceFetchError, aiohttp.ClientError, TimeoutError,
                OSError, ValueError, TypeError):
            log.warning('Member Steam offer detail unavailable; no DM sent for that item')
            continue
        if item is not None:
            candidates.append((0, 'steam-offer', game_id, item))

    # Favor the newest validated news, then currently observed exact-ID offers.
    candidates.sort(key=lambda row: (row[0], row[1] == 'steam-offer'), reverse=True)
    attempted = sent = 0
    for _published_at, kind, game_id, item in candidates:
        if attempted >= max_notifications or not enabled():
            break
        cursor = 0
        scanned = 0
        while (attempted < max_notifications
               and scanned < _MAX_MEMBER_RECIPIENTS_SCANNED_PER_ITEM and enabled()):
            recipients = await asyncio.to_thread(
                member_content_preferences.list_recipients, path, guild.id, game_id,
                item['source'], item['external_id'],
                published_at=item['date'] if kind == 'news' else None,
                after_user_id=cursor, limit=_MEMBER_RECIPIENT_PAGE)
            if not recipients:
                break
            for user_id, _subscribed_at in recipients:
                cursor = user_id
                scanned += 1
                member = guild.get_member(user_id)
                if (member is None or getattr(member, 'id', None) != user_id
                        or getattr(member, 'bot', True) is not False
                        or not callable(getattr(member, 'send', None))):
                    continue
                claimed, delivered = await _deliver_member_notification(
                    path, guild, member, bot_id, game_id, kind, item, enabled=enabled)
                attempted += claimed
                sent += delivered
                if attempted >= max_notifications or scanned >= _MAX_MEMBER_RECIPIENTS_SCANNED_PER_ITEM:
                    break
            if len(recipients) < _MEMBER_RECIPIENT_PAGE:
                break
    return {'attempted': attempted, 'sent': sent}


async def publish_guild(path, guild, bot_id, *, enabled):
    """Run a bounded pass for an explicitly opted-in guild; caller handles scheduling."""
    if not enabled() or type(bot_id) is not int or bot_id <= 0:
        return
    # Release reservations that exceeded their bounded unsent lease before
    # claiming anything new. Unknown outcomes and manually reconciled attempts
    # are never released; a database failure keeps rows locked for review.
    try:
        await asyncio.to_thread(content_outbox.release_stale_reserved, path)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        log.warning('Stale reserved content intents could not be released; keeping them for review')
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
