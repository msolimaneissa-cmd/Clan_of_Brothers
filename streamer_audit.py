"""Bounded read-only snapshot of streamer metadata; never touches Discord.

No credentials, URLs, handles or IDs are emitted by the summary. A caller may
compare identifiers with a Discord cache, but absence is not proof of deletion.
"""
import json
import os
import sqlite3
from contextlib import closing
from urllib.parse import quote


def parse_platforms(raw, known_platforms):
    """Reject corrupt, ambiguous or unknown metadata instead of treating it as empty."""
    if not isinstance(raw, str) or len(raw) > 16384:
        raise ValueError('Invalid platform metadata')

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate platform key')
            result[key] = value
        return result

    try:
        value = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, TypeError, RecursionError) as ex:
        raise ValueError('Invalid platform metadata') from ex
    if (not isinstance(value, dict) or any(
            key not in known_platforms or not isinstance(handle, str) or not handle.strip()
            for key, handle in value.items())):
        raise ValueError('Invalid platform metadata')
    return value


def snapshot(path, guild_id, *, creator_limit=500, channel_limit=2000):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    if (not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0
            or not isinstance(creator_limit, int) or isinstance(creator_limit, bool)
            or not 1 <= creator_limit <= 500 or not isinstance(channel_limit, int)
            or isinstance(channel_limit, bool) or not 1 <= channel_limit <= 2000):
        raise ValueError('Invalid limits or guild')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as conn:
        conn.execute('BEGIN')
        try:
            creators = conn.execute(
                'SELECT user_id, category_id, platforms FROM streamers WHERE guild_id=? '
                'ORDER BY user_id LIMIT ?', (guild_id, creator_limit + 1)).fetchall()
            channels = conn.execute(
                'SELECT user_id, platform, kind, channel_id, active FROM streamer_channels '
                'WHERE guild_id=? ORDER BY user_id, platform, kind LIMIT ?',
                (guild_id, channel_limit + 1)).fetchall()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    truncated = len(creators) > creator_limit or len(channels) > channel_limit
    return creators[:creator_limit], channels[:channel_limit], truncated


def summarize(creators, channels, visible_categories, visible_text_channels, known_platforms,
              *, channel_parents=None):
    """Summarize only the bounded metadata/cache snapshot; never infer deletion.

    Missing expected mappings are meaningful only within a complete snapshot.
    Invalid platform data is excluded from expected/unexpected classification.
    """
    summary = {'creators': len(creators), 'category_unavailable': 0, 'invalid_platforms': 0,
               'active_channels': 0, 'channel_unavailable': 0, 'invalid_channels': 0,
               'duplicate_channels': 0, 'orphan_rows': 0, 'shared_categories': 0,
               'wrong_category': 0, 'missing_expected': 0, 'unexpected_active': 0}
    owner_ids = {row[0] for row in creators}
    categories = {}
    desired = {}
    seen_categories = set()
    seen = set()
    actual = set()
    for user_id, category_id, raw in creators:
        categories[user_id] = category_id
        if category_id not in visible_categories:
            summary['category_unavailable'] += 1
        if category_id is not None:
            if category_id in seen_categories:
                summary['shared_categories'] += 1
            seen_categories.add(category_id)
        try:
            platforms = parse_platforms(raw, known_platforms)
        except (ValueError, TypeError):
            summary['invalid_platforms'] += 1
            continue
        desired[user_id] = {(platform, kind) for platform in platforms
                            for kind in (('live', 'videos') if platform == 'youtube' else ('live',))}
    for user_id, platform, kind, channel_id, active in channels:
        if user_id not in owner_ids:
            summary['orphan_rows'] += 1
        if active not in (0, 1) or platform not in known_platforms or kind not in ('live', 'videos'):
            summary['invalid_channels'] += 1
        if active == 1:
            summary['active_channels'] += 1
            if channel_id not in visible_text_channels:
                summary['channel_unavailable'] += 1
            if channel_id in seen:
                summary['duplicate_channels'] += 1
            seen.add(channel_id)
            if user_id in desired:
                actual.add((user_id, platform, kind))
                if (platform, kind) not in desired[user_id]:
                    summary['unexpected_active'] += 1
            if (channel_parents is not None and channel_id in channel_parents
                    and categories.get(user_id) in visible_categories
                    and channel_parents[channel_id] != categories[user_id]):
                summary['wrong_category'] += 1
    summary['missing_expected'] = sum(
        (user_id, platform, kind) not in actual
        for user_id, entries in desired.items() for platform, kind in entries)
    return summary
