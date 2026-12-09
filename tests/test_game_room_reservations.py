"""Purely synthetic SQLite room-reservation scenarios."""
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import game_room_reservations as reservations


class GameRoomReservationsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-room-reservation-')
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'fixture.db')
        migrations = Path(__file__).resolve().parents[1] / 'migrations'
        with sqlite3.connect(self.path) as conn:
            # إصلاح M32: المخطط الفعلي يشمل إعادة بناء phase21 (مفتاح متعدد الفرق)
            for name in ('phase2_room_reservations.sql', 'phase21_room_reservations_multi_team.sql'):
                conn.executescript((migrations / name).read_text(encoding='utf-8'))
            conn.execute('CREATE TABLE game_rooms (guild_id INTEGER, channel_id INTEGER, game TEXT)')

    def test_parallel_one_intent_per_guild_and_game(self):
        def try_reserve():
            try:
                return reservations.reserve(self.path, 1, 'valorant')
            except reservations.RoomReservationConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            values = list(pool.map(lambda _: try_reserve(), range(2)))
        self.assertEqual(sum(item is not None for item in values), 1)
        self.assertIsNotNone(reservations.reserve(self.path, 2, 'valorant'))

    def test_interruption_requires_review_and_correct_nonce(self):
        nonce = reservations.reserve(self.path, 1, 'valorant')
        reservations.mark_unknown(self.path, 1, 'valorant', nonce)
        with self.assertRaises(reservations.RoomReservationConflict):
            reservations.reserve(self.path, 1, 'valorant')
        with self.assertRaises(reservations.RoomReservationConflict):
            reservations.record(self.path, 1, 'valorant', '0' * 32, 2)
        reservations.record(self.path, 1, 'valorant', nonce, 2)
        self.assertEqual(reservations.lookup(self.path, 1, 'valorant'), ('recorded', nonce, 2))

    def test_missing_database_does_not_get_created(self):
        path = os.path.join(self.tmp.name, 'missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            reservations.reserve(path, 1, 'valorant')
        self.assertFalse(os.path.exists(path))

    def test_backfill_refuses_duplicate_and_unknown_without_partial_writes(self):
        with sqlite3.connect(self.path) as conn:
            conn.executemany('INSERT INTO game_rooms VALUES (?, ?, ?)',
                             [(1, 10, 'Valorant'), (1, 11, 'valorant')])
        with self.assertRaises(reservations.RoomReservationConflict):
            reservations.preview_backfill(self.path, 1)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE game_rooms SET game='PUBG' WHERE channel_id=11")
        with self.assertRaises(reservations.RoomReservationConflict):
            reservations.preview_backfill(self.path, 1)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone()[0], 0)

    def test_stale_review_rolls_back_and_current_review_commits(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO game_rooms VALUES (1, 10, 'Valorant')")
        _, digest = reservations.preview_backfill(self.path, 1)
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO game_rooms VALUES (1, 11, 'Minecraft')")
        with self.assertRaises(reservations.RoomReservationConflict):
            reservations.backfill_reviewed(self.path, 1, digest)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone()[0], 0)
        _, current_digest = reservations.preview_backfill(self.path, 1)
        self.assertEqual(reservations.backfill_reviewed(self.path, 1, current_digest), 2)
        self.assertEqual(reservations.lookup(self.path, 1, 'valorant')[2], 10)

    def test_separate_processes_cannot_reserve_same_game(self):
        import subprocess
        import sys
        code = ("import sys; import game_room_reservations as r\n"
                "try: r.reserve(sys.argv[1], 1, 'fortnite')\n"
                "except r.RoomReservationConflict: sys.exit(2)\n")
        processes = [subprocess.Popen([sys.executable, '-c', code, self.path],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for _ in range(2)]
        for process in processes:
            process.communicate(timeout=10)
        self.assertEqual(sorted(process.returncode for process in processes), [0, 2])

    def test_synthetic_backup_and_restore_preserve_reservation(self):
        nonce = reservations.reserve(self.path, 1, 'minecraft')
        backup = os.path.join(self.tmp.name, 'backup.db')
        restored = os.path.join(self.tmp.name, 'restored.db')
        with sqlite3.connect(self.path) as source, sqlite3.connect(backup) as target:
            source.backup(target)
        with sqlite3.connect(backup) as source, sqlite3.connect(restored) as target:
            source.backup(target)
        self.assertEqual(reservations.lookup(restored, 1, 'minecraft'), ('reserved', nonce, None))

    def test_preview_requires_table_and_existing_reservations_block_it(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO game_rooms VALUES (1, 10, 'Valorant')")
        reservations.reserve(self.path, 1, 'minecraft')
        with self.assertRaises(reservations.RoomReservationConflict):
            reservations.preview_backfill(self.path, 1)
        with sqlite3.connect(self.path) as conn:
            conn.execute('DROP TABLE game_room_reservations')
        with self.assertRaises(sqlite3.OperationalError):
            reservations.preview_backfill(self.path, 1)

    def test_concurrent_review_commits_once_without_partial_writes(self):
        with sqlite3.connect(self.path) as conn:
            conn.executemany('INSERT INTO game_rooms VALUES (?, ?, ?)',
                             [(1, 10, 'Valorant'), (1, 11, 'Minecraft')])
        _, digest = reservations.preview_backfill(self.path, 1)
        def attempt():
            try:
                return reservations.backfill_reviewed(self.path, 1, digest)
            except reservations.RoomReservationConflict:
                return 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            counts = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(sorted(counts), [0, 2])
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone()[0], 2)

    def test_database_failure_rolls_back_whole_reviewed_backfill(self):
        with sqlite3.connect(self.path) as conn:
            conn.executemany('INSERT INTO game_rooms VALUES (?, ?, ?)',
                             [(1, 10, 'Valorant'), (1, 11, 'Minecraft')])
            conn.execute("CREATE TRIGGER deny_minecraft BEFORE INSERT ON game_room_reservations "
                         "WHEN NEW.game_id='minecraft' BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
        _, digest = reservations.preview_backfill(self.path, 1)
        with self.assertRaises(sqlite3.IntegrityError):
            reservations.backfill_reviewed(self.path, 1, digest)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT count(*) FROM game_rooms').fetchone()[0], 2)

    def test_backfill_rejects_same_channel_for_different_games(self):
        with sqlite3.connect(self.path) as conn:
            conn.executemany('INSERT INTO game_rooms VALUES (?, ?, ?)',
                             [(1, 10, 'Valorant'), (1, 10, 'Minecraft')])
        with self.assertRaises(reservations.RoomReservationConflict):
            reservations.preview_backfill(self.path, 1)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone()[0], 0)

    def test_two_intents_cannot_record_same_channel_even_without_optional_index(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('DROP INDEX game_room_reservations_channel_unique')
        tokens = [reservations.reserve(self.path, 1, game) for game in ('valorant', 'minecraft')]
        def attempt(args):
            game, nonce = args
            try:
                reservations.record(self.path, 1, game, nonce, 10)
                return True
            except reservations.RoomReservationConflict:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, zip(('valorant', 'minecraft'), tokens)))
        self.assertEqual(sorted(results), [False, True])
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM game_room_reservations WHERE state='recorded'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM game_room_reservations WHERE state='reserved'").fetchone()[0], 1)

    def test_proposed_index_rejects_direct_conflicting_insert_but_allows_other_guild(self):
        reservations.record(self.path, 1, 'valorant', reservations.reserve(self.path, 1, 'valorant'), 10)
        with sqlite3.connect(self.path) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO game_room_reservations VALUES (1, 'minecraft', 'recorded', ?, 10, 1)", ('a'*32,))
            conn.execute("INSERT INTO game_room_reservations VALUES (2, 'minecraft', 'recorded', ?, 10, 1)", ('a'*32,))

    def test_index_creation_refuses_preexisting_conflicts_without_changing_rows(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('DROP INDEX game_room_reservations_channel_unique')
            conn.executemany("INSERT INTO game_room_reservations VALUES (1, ?, 'recorded', ?, 10, 1)",
                             [('valorant', 'a'*32), ('minecraft', 'b'*32)])
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute('CREATE UNIQUE INDEX game_room_reservations_channel_unique '
                             'ON game_room_reservations (guild_id, channel_id) WHERE channel_id IS NOT NULL')
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone()[0], 2)

    def test_audit_compares_bounded_records_without_writes_or_identifiers(self):
        first = reservations.reserve(self.path, 1, 'valorant')
        reservations.record(self.path, 1, 'valorant', first, 10)
        reservations.reserve(self.path, 1, 'minecraft')
        uncertain = reservations.reserve(self.path, 1, 'fortnite')
        reservations.mark_unknown(self.path, 1, 'fortnite', uncertain)
        stale = reservations.reserve(self.path, 1, 'cs2')
        reservations.record(self.path, 1, 'cs2', stale, 14)
        reservations.reserve(self.path, 2, 'valorant')
        with sqlite3.connect(self.path) as conn:
            # إصلاح M32: فريقان مسجلان لنفس اللعبة أصبحا ممكنين بالمفتاح الجديد —
            # «المكرر» يُحتسب من نوايا recorded لا من تجميع الغرف (كان مكررًا وهميًا).
            conn.execute("INSERT INTO game_room_reservations VALUES (1,'valorant','recorded',?,11,1)",
                         ('c' * 32,))
            conn.executemany('INSERT INTO game_rooms VALUES (?, ?, ?)',
                             [(1, 10, 'Valorant'), (1, 11, 'valorant'), (1, 12, 'Unknown')])
            before_rooms = conn.execute('SELECT * FROM game_rooms').fetchall()
            before_intents = conn.execute('SELECT * FROM game_room_reservations').fetchall()
        counts, truncated = reservations.audit_ledger(self.path, 1)
        self.assertFalse(truncated)
        self.assertEqual(counts, {'rooms': 3, 'reserved': 1, 'unknown': 1, 'recorded': 3,
                                  'invalid_intents': 0, 'unresolved_rooms': 1, 'duplicate_games': 1,
                                  'untracked_rooms': 0, 'stale_recorded': 1, 'owner_locks': 0,
                                  'unpaired_pending': 2, 'orphan_owner_locks': 0, 'invalid_owner_locks': 0})
        self.assertNotIn(first, str(counts))
        self.assertNotIn('Unknown', str(counts))
        self.assertTrue(reservations.audit_ledger(self.path, 1, limit=2)[1])
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT * FROM game_rooms').fetchall(), before_rooms)
            self.assertEqual(conn.execute('SELECT * FROM game_room_reservations').fetchall(), before_intents)

    def test_audit_refuses_missing_schema_and_missing_database(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('DROP TABLE game_room_reservations')
        with self.assertRaises(sqlite3.OperationalError):
            reservations.audit_ledger(self.path, 1)
        missing = os.path.join(self.tmp.name, 'missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            reservations.audit_ledger(missing, 1)
        self.assertFalse(os.path.exists(missing))
        with self.assertRaises(ValueError):
            reservations.audit_ledger(self.path, 1, limit=0)

    def test_audit_flags_unknown_game_id_as_invalid_without_emitting_it(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO game_room_reservations VALUES (1,'not-a-known-game','reserved',?,NULL,1)",
                         ('a'*32,))
        counts, truncated = reservations.audit_ledger(self.path, 1)
        self.assertEqual(counts['invalid_intents'], 1)
        self.assertEqual(counts['reserved'], 0)
        self.assertNotIn('not-a-known-game', str(counts))
        self.assertFalse(truncated)

    def test_backfill_refuses_orphan_owner_intent_in_preview_and_commit(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO game_rooms VALUES (1, 10, 'Valorant')")
        _, digest = reservations.preview_backfill(self.path, 1)
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO game_room_owner_reservations VALUES (1,2,'minecraft',?)", ('a'*32,))
        with self.assertRaises(reservations.RoomReservationConflict):
            reservations.preview_backfill(self.path, 1)
        with self.assertRaises(reservations.RoomReservationConflict):
            reservations.backfill_reviewed(self.path, 1, digest)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_owner_reservations').fetchone()[0], 1)
