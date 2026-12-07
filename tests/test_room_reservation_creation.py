"""Offline, isolated synthetic tests of proposed room creation transactions."""
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import game_room_reservations as r


class RoomReservationCreationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-create-ledger-')
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'synthetic.db')
        migration = Path(__file__).resolve().parents[1] / 'migrations/phase2_room_reservations.sql'
        with sqlite3.connect(self.path) as conn:
            conn.executescript(migration.read_text(encoding='utf-8'))
            conn.execute('CREATE TABLE game_rooms (channel_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, '
                         'owner_id INTEGER NOT NULL, game TEXT NOT NULL, emoji TEXT NOT NULL, mode TEXT NOT NULL, '
                         'limit_n INTEGER NOT NULL, locked INTEGER NOT NULL, name_pinned INTEGER NOT NULL, '
                         'status_text TEXT NOT NULL, panel_msg_id INTEGER NOT NULL, lfg_msg_id INTEGER NOT NULL, '
                         'lfg_channel_id INTEGER NOT NULL, permitted_ids TEXT NOT NULL, blocked_ids TEXT NOT NULL, '
                         'peak INTEGER NOT NULL, joined_ever INTEGER NOT NULL, empty_since REAL NOT NULL, created_at REAL NOT NULL)')

    @staticmethod
    def room(channel=10, game='Valorant'):
        return {'channel_id': channel, 'guild_id': 1, 'owner_id': 2, 'game': game, 'emoji': 'x',
                'mode': 'general', 'limit_n': 4, 'locked': False, 'name_pinned': False, 'status_text': '',
                'panel_msg_id': 0, 'lfg_msg_id': 0, 'lfg_channel_id': 0, 'permitted_ids': [],
                'blocked_ids': [], 'peak': 0, 'joined_ever': False, 'empty_since': 0.0, 'created_at': 1.0}

    def test_one_reservation_winner_and_atomic_initial_record(self):
        def attempt():
            try:
                return r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 25)
            except r.RoomReservationConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            tokens = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(sum(token is not None for token in tokens), 1)
        nonce = next(token for token in tokens if token)
        r.record_created(self.path, 1, 'valorant', nonce, self.room())
        self.assertEqual(r.lookup(self.path, 1, 'valorant'), ('recorded', nonce, 10))
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT game,channel_id FROM game_rooms').fetchall(), [('Valorant', 10)])
        with self.assertRaises(r.RoomReservationConflict):
            r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 25)

    def test_unreviewed_or_stale_history_blocks_creation(self):
        nonce = r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 25)
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO game_rooms VALUES (11,1,2,'Minecraft','x','general',4,0,0,'',0,0,0,'[]','[]',0,0,0,1)")
        with self.assertRaises(r.RoomReservationConflict):
            r.record_created(self.path, 1, 'valorant', nonce, self.room())
        self.assertEqual(r.lookup(self.path, 1, 'valorant'), ('reserved', nonce, None))
        with self.assertRaises(r.RoomReservationConflict):
            r.reserve_reviewed(self.path, 1, 'fortnite', 2, 1, 25)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_rooms').fetchone()[0], 1)

    def test_injected_database_failure_rolls_back_room_and_preserves_intent(self):
        nonce = r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 25)
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TRIGGER deny_finish BEFORE UPDATE ON game_room_reservations "
                         "WHEN NEW.state='recorded' BEGIN SELECT RAISE(ABORT, 'failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            r.record_created(self.path, 1, 'valorant', nonce, self.room())
        self.assertEqual(r.lookup(self.path, 1, 'valorant'), ('reserved', nonce, None))
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_rooms').fetchone()[0], 0)
        with self.assertRaises(r.RoomReservationConflict):
            r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 25)

    def test_invalid_nonce_or_game_never_record_room(self):
        nonce = r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 25)
        with self.assertRaises(r.RoomReservationConflict):
            r.record_created(self.path, 1, 'valorant', '0'*32, self.room())
        with self.assertRaises(ValueError):
            r.record_created(self.path, 1, 'valorant', nonce, self.room(game='Minecraft'))
        self.assertEqual(r.lookup(self.path, 1, 'valorant'), ('reserved', nonce, None))

    def test_parallel_different_games_same_owner_has_one_winner(self):
        def attempt(game):
            try:
                return r.reserve_reviewed(self.path, 1, game, 2, 1, 25)
            except r.RoomReservationConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            tokens = list(pool.map(attempt, ('valorant', 'minecraft')))
        self.assertEqual(sum(token is not None for token in tokens), 1)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone()[0], 1)
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_owner_reservations').fetchone()[0], 1)

    def test_capacity_includes_pending_other_owner(self):
        r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 1)
        with self.assertRaises(r.RoomReservationConflict):
            r.reserve_reviewed(self.path, 1, 'minecraft', 3, 1, 1)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone()[0], 1)

    def test_completed_room_releases_pending_owner_lock_but_still_counts_owner_limit(self):
        nonce = r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 25)
        r.record_created(self.path, 1, 'valorant', nonce, self.room())
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_owner_reservations').fetchone()[0], 0)
        with self.assertRaises(r.RoomReservationConflict):
            r.reserve_reviewed(self.path, 1, 'minecraft', 2, 1, 25)
        self.assertIsNotNone(r.reserve_reviewed(self.path, 1, 'minecraft', 3, 1, 25))

    def test_missing_owner_lock_or_wrong_owner_fails_closed(self):
        nonce = r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 25)
        changed = self.room()
        changed['owner_id'] = 3
        with self.assertRaises(r.RoomReservationConflict):
            r.record_created(self.path, 1, 'valorant', nonce, changed)
        with sqlite3.connect(self.path) as conn:
            conn.execute('DELETE FROM game_room_owner_reservations')
        with self.assertRaises(r.RoomReservationConflict):
            r.record_created(self.path, 1, 'valorant', nonce, self.room())
        with self.assertRaises(r.RoomReservationConflict):
            r.reserve_reviewed(self.path, 1, 'minecraft', 3, 1, 25)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_rooms').fetchone()[0], 0)

    def test_missing_owner_schema_prevents_new_intent(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('DROP TABLE game_room_owner_reservations')
        with self.assertRaises(sqlite3.OperationalError):
            r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 25)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone()[0], 0)

    def test_audit_matches_owner_lock_and_reports_orphans(self):
        r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 25)
        counts, truncated = r.audit_ledger(self.path, 1)
        self.assertFalse(truncated)
        self.assertEqual(counts['owner_locks'], 1)
        self.assertEqual(counts['unpaired_pending'], 0)
        self.assertEqual(counts['orphan_owner_locks'], 0)
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE game_room_owner_reservations SET attempt_nonce=?', ('f'*32,))
        counts, _ = r.audit_ledger(self.path, 1)
        self.assertEqual(counts['unpaired_pending'], 1)
        self.assertEqual(counts['orphan_owner_locks'], 1)
        with self.assertRaises(r.RoomReservationConflict):
            r.reserve_reviewed(self.path, 1, 'minecraft', 3, 1, 25)

    def test_corrupt_owner_or_nonce_blocks_other_reservations(self):
        r.reserve_reviewed(self.path, 1, 'valorant', 2, 1, 25)
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE game_room_owner_reservations SET owner_id=0')
        with self.assertRaises(r.RoomReservationConflict):
            r.reserve_reviewed(self.path, 1, 'minecraft', 3, 1, 25)
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE game_room_owner_reservations SET owner_id=2,attempt_nonce=?', ('z'*32,))
            conn.execute('UPDATE game_room_reservations SET attempt_nonce=?', ('z'*32,))
        with self.assertRaises(r.RoomReservationConflict):
            r.reserve_reviewed(self.path, 1, 'minecraft', 3, 1, 25)
