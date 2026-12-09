"""Synthetic databases only; no Discord or external network."""
import re
import sqlite3
import tempfile
from pathlib import Path

import content_outbox
import content_validation
import game_room_reservations

ROOT = Path(__file__).resolve().parents[1]


def migrated_db(tmp):
    path = tmp / 'synthetic.sqlite'
    with sqlite3.connect(path) as conn:
        for migration in sorted((ROOT / 'migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text(encoding='utf-8'))
        # The proposals do not define the existing application game_rooms table.
        conn.execute('CREATE TABLE game_rooms (channel_id INTEGER PRIMARY KEY, guild_id INTEGER, '
                     'owner_id INTEGER, game TEXT, emoji TEXT, mode TEXT, limit_n INTEGER, '
                     'locked INTEGER, name_pinned INTEGER, status_text TEXT, panel_msg_id INTEGER, '
                     'lfg_msg_id INTEGER, lfg_channel_id INTEGER, permitted_ids TEXT, blocked_ids TEXT, '
                     'peak INTEGER, joined_ever INTEGER, empty_since REAL, created_at REAL)')
    return str(path)


def test_all_proposals_support_room_lifecycle():
    with tempfile.TemporaryDirectory(prefix='cb-followup-') as tmp:
        path = migrated_db(Path(tmp))
        identities, digest = game_room_reservations.preview_backfill(path, 1)
        assert identities == []
        assert game_room_reservations.backfill_reviewed(path, 1, digest) == 0
        nonce = game_room_reservations.reserve_reviewed(path, 1, 'valorant', 2, 2, 10)
        room = {'channel_id': 10, 'guild_id': 1, 'owner_id': 2, 'game': 'Valorant', 'emoji': 'x',
                'mode': 'general', 'limit_n': 4, 'locked': False, 'name_pinned': False,
                'status_text': '', 'panel_msg_id': 0, 'lfg_msg_id': 0, 'lfg_channel_id': 0,
                'permitted_ids': [], 'blocked_ids': [], 'peak': 0, 'joined_ever': False,
                'empty_since': 0.0, 'created_at': 1.0}
        game_room_reservations.record_created(path, 1, 'valorant', nonce, room)
        counts, truncated = game_room_reservations.audit_ledger(path, 1)
        assert counts['recorded'] == 1 and counts['owner_locks'] == 0 and not truncated


def test_outbox_release_only_with_matching_reserved_nonce():
    with tempfile.TemporaryDirectory(prefix='cb-followup-') as tmp:
        path = migrated_db(Path(tmp))
        nonce = content_outbox.reserve(path, 1, 'games', 'a', 2)
        try:
            content_outbox.release_known_unsent(path, 1, 'games', 'a', '0' * 32)
            raise AssertionError('wrong nonce released')
        except content_outbox.OutboxConflict:
            pass
        content_outbox.release_known_unsent(path, 1, 'games', 'a', nonce)
        nonce = content_outbox.reserve(path, 1, 'games', 'a', 2)
        content_outbox.mark_unknown(path, 1, 'games', 'a', nonce)
        try:
            content_outbox.release_known_unsent(path, 1, 'games', 'a', nonce)
            raise AssertionError('unknown intent released')
        except content_outbox.OutboxConflict:
            pass


def test_outbox_audit_finds_conflicts_outside_sample():
    with tempfile.TemporaryDirectory(prefix='cb-followup-') as tmp:
        path = migrated_db(Path(tmp))
        with sqlite3.connect(path) as conn:
            conn.execute('DROP INDEX content_outbox_message_unique')
            conn.executemany("INSERT INTO content_outbox VALUES (1,'games',?,2,'sent',?, ?,1)",
                             [(f'{i:04}', 'a' * 32, i + 1) for i in range(2001)]
                             + [('last', 'b' * 32, 2001)])
        counts, truncated = content_outbox.audit(path, 1)
        assert truncated and counts['shared_message'] == 1 and counts['sent'] == 2000


def test_bidi_marks_stripped_overrides_rejected():
    from datetime import UTC, datetime

    offer = {'source': 'gamerpower', 'external_id': 'x', 'title': '\u200fلعبة \u2066Game\u2069',
             'kind': 'game_giveaway', 'status': 'active', 'ends_at': '2030-01-02T00:00:00Z',
             'source_url': 'https://www.gamerpower.com/giveaway/x',
             'store_url': 'https://store.steampowered.com/app/123/'}
    now = datetime(2030, 1, 1, tzinfo=UTC)
    assert content_validation.validate_offer(offer, now=now)['title'] == 'لعبة Game'
    for mark in ('\u202e', '\u202a', '\u200b', '\n'):
        assert content_validation.validate_offer({**offer, 'title': f'لعبة{mark}Game'}, now=now) is None


def test_outbox_release_failure_is_atomic():
    with tempfile.TemporaryDirectory(prefix='cb-followup-') as tmp:
        path = migrated_db(Path(tmp))
        nonce = content_outbox.reserve(path, 1, 'games', 'a', 2)
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TRIGGER block_release BEFORE DELETE ON content_outbox "
                         "BEGIN SELECT RAISE(ABORT, 'fixture failure'); END")
        try:
            content_outbox.release_known_unsent(path, 1, 'games', 'a', nonce)
            raise AssertionError('expected database failure')
        except sqlite3.IntegrityError:
            pass
        assert content_outbox.get(path, 1, 'games', 'a') == (2, 'reserved', nonce, None)
