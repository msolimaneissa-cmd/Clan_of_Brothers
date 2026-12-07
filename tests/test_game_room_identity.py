"""Pure synthetic game identity tests; no Discord or SQLite."""
import unittest

import game_room_identity as games


class GameRoomIdentityTests(unittest.TestCase):
    def test_exact_aliases_case_whitespace_and_unknown(self):
        self.assertEqual(games.identify('  PUBG Mobile  '), 'pubg-mobile')
        self.assertIsNone(games.identify('ＰＵＢＧ'))
        self.assertEqual(games.identify('PUBG: Battlegrounds'), 'pubg-battlegrounds')
        self.assertIsNone(games.identify('other pubg clone'))
        self.assertIsNone(games.identify('unknown'))

    def test_reports_duplicates_per_guild_and_unknown_without_mutation(self):
        rows = [(1, 10, 'pubg mobile'), (1, 11, 'PUBG Mobile'), (2, 12, 'pubg mobile'),
                (1, 13, 'other pubg clone')]
        before = list(rows)
        groups, unresolved = games.report(rows)
        self.assertEqual(groups, {(1, 'pubg-mobile'): [(10, 'pubg mobile'), (11, 'PUBG Mobile')]})
        self.assertEqual(unresolved, [(1, 13, 'other pubg clone')])
        self.assertEqual(rows, before)

    def test_malformed_rows_are_unresolved(self):
        groups, unresolved = games.report([(1, 1, None), (0, 2, 'pubg'), ('bad',)])
        self.assertFalse(groups)
        self.assertEqual(len(unresolved), 3)


class GameRoomReadReportTests(unittest.TestCase):
    def setUp(self):
        import os
        import sqlite3
        import tempfile
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-game-room-audit-')
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'fixture.db')
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE game_rooms (guild_id INTEGER, channel_id INTEGER, game TEXT)')
            conn.executemany('INSERT INTO game_rooms VALUES (?, ?, ?)', [
                (1, 10, 'PUBG Mobile'), (1, 11, 'pubg mobile'),
                (1, 12, 'PUBG'), (2, 13, 'PUBG Mobile')])

    def test_read_only_guild_filtered_and_truncated(self):
        import sqlite3
        with sqlite3.connect(self.path) as conn:
            before = conn.execute('SELECT * FROM game_rooms').fetchall()
        groups, unresolved, truncated = games.read_report(self.path, 1)
        self.assertEqual(groups, {(1, 'pubg-mobile'): [(10, 'PUBG Mobile'), (11, 'pubg mobile')]})
        self.assertEqual(unresolved, [(1, 12, 'PUBG')])
        self.assertFalse(truncated)
        self.assertTrue(games.read_report(self.path, 1, limit=2)[2])
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT * FROM game_rooms').fetchall(), before)

    def test_missing_database_is_not_created(self):
        import os
        import sqlite3
        path = os.path.join(self.tmp.name, 'missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            games.read_report(path, 1)
        self.assertFalse(os.path.exists(path))

    def test_audit_identifies_shared_channel_even_with_unknown_game(self):
        import sqlite3
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO game_rooms VALUES (1, 10, 'unrecognized')")
        _groups, unresolved, truncated, shared = games.read_report(self.path, 1, include_shared_channels=True)
        self.assertEqual(shared, {10: ['PUBG Mobile', 'unrecognized']})
        self.assertIn((1, 10, 'unrecognized'), unresolved)
        self.assertFalse(truncated)
        self.assertTrue(games.read_report(self.path, 1, limit=1, include_shared_channels=True)[2])
