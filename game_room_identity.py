"""Conservative game identities and duplicate reports, without I/O or mutation.

Only exact, reviewed aliases are mapped. Unknown and ambiguous names require an
administrator decision; approximate matching must never merge unrelated rooms.
The caller must not treat a report as permission to modify or delete anything.
"""
import os
import sqlite3
import unicodedata
from collections import defaultdict
from contextlib import closing
from urllib.parse import quote

# Stable values are internal identifiers, not Discord channel or role names.
_ALIAS_GROUPS = {
    'valorant': ('valorant',),
    'pubg-mobile': ('pubg mobile',),
    'pubg-battlegrounds': ('pubg: battlegrounds',),
    'call-of-duty': ('call of duty', 'warzone'),
    'gta-v': ('gta v', 'grand theft auto v', 'fivem'),
    'ea-sports-fc': ('ea sports fc', 'fc 24', 'fc 25', 'fc 26', 'fifa'),
    'fortnite': ('fortnite',),
    'free-fire': ('free fire',),
    'minecraft': ('minecraft',),
    'rocket-league': ('rocket league',),
    'league-of-legends': ('league of legends',),
    'cs2': ('cs2', 'counter-strike', 'counter-strike 2'),
    'apex-legends': ('apex legends',),
    'overwatch-2': ('overwatch 2',),
    'roblox': ('roblox',),
}


def known_ids():
    """Return immutable stable IDs; this does not approve aliases or migration."""
    return frozenset(_ALIAS_GROUPS)


def aliases_for(game_id):
    """Return conservative exact aliases for a known canonical identity."""
    if game_id not in _ALIAS_GROUPS:
        raise ValueError('Unknown game identity')
    return _ALIAS_GROUPS[game_id]


def normalize_name(name):
    if not isinstance(name, str):
        raise TypeError('Game name must be text')
    return ' '.join(unicodedata.normalize('NFKC', name).casefold().split())


def identify(name):
    """Return a known ID or None; reject any alias mapped to multiple IDs."""
    norm = normalize_name(name)
    matches = {game_id for game_id, aliases in _ALIAS_GROUPS.items()
               if norm in aliases}
    return next(iter(matches)) if len(matches) == 1 else None


def report(rows):
    """Return duplicate groups and unresolved rows from (guild, channel, name).

    This is an offline proposal, not an authoritative Discord room listing.
    Malformed data is not dropped or mutated; it is included as unresolved.
    """
    groups = defaultdict(list)
    unresolved = []
    for row in rows:
        try:
            guild, channel, name = row
            if (not isinstance(guild, int) or isinstance(guild, bool) or guild <= 0
                    or not isinstance(channel, int) or isinstance(channel, bool) or channel <= 0):
                raise ValueError('Invalid room identity')
            game_id = identify(name)
            if game_id is None:
                raise ValueError('Unknown game')
            groups[(guild, game_id)].append((channel, name))
        except (ValueError, TypeError):
            unresolved.append(row)
    return {key: values for key, values in groups.items() if len(values) > 1}, unresolved


def read_report(path, guild_id, *, limit=2000, include_shared_channels=False):
    """Read a bounded snapshot of recorded rooms; never initializes a DB.

    This reports only records, not actual channel visibility or occupancy. A
    truncated result cannot support a uniqueness claim or an automatic action.
    """
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    if (not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0
            or not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 2000):
        raise ValueError('Invalid guild or limit')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        rows = conn.execute(
            'SELECT guild_id, channel_id, game FROM game_rooms WHERE guild_id=? '
            'ORDER BY channel_id LIMIT ?', (guild_id, limit + 1)).fetchall()
    scanned = rows[:limit]
    duplicates, unresolved = report(scanned)
    if include_shared_channels:
        channels = defaultdict(list)
        for guild, channel, name in scanned:
            if isinstance(channel, int) and not isinstance(channel, bool) and channel > 0:
                channels[channel].append(name)
        shared = {channel: names for channel, names in channels.items() if len(names) > 1}
        return duplicates, unresolved, len(rows) > limit, shared
    return duplicates, unresolved, len(rows) > limit
