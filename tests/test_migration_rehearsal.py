"""Only temporary synthetic databases; no configured database is opened."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import migration_rehearsal as rehearsal


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-stage-')
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE example (text TEXT)')
            conn.execute("INSERT INTO example VALUES ('fixture')")

    def test_all_migrations_run_in_memory_and_source_is_unchanged(self):
        before = self.path.read_bytes()
        self.assertEqual(rehearsal.rehearse(str(self.path)), {'migrations': 5, 'objects': 8})
        self.assertEqual(self.path.read_bytes(), before)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT * FROM example').fetchall(), [('fixture',)])
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='content_outbox'").fetchone())

    def test_existing_incompatible_or_case_variant_object_is_rejected(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE CONTENT_OUTBOX (id INTEGER)')
        before = self.path.read_bytes()
        with self.assertRaises(rehearsal.RehearsalError):
            rehearsal.rehearse(str(self.path))
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_database_is_never_created(self):
        missing = self.path.parent / 'missing.db'
        with self.assertRaises(sqlite3.OperationalError):
            rehearsal.rehearse(str(missing))
        self.assertFalse(missing.exists())

    def test_size_and_time_limits_fail_closed(self):
        with (patch.object(rehearsal, '_MAX_BYTES', 1), self.assertRaises(rehearsal.RehearsalError)):
            rehearsal.rehearse(str(self.path))
        with (patch.object(rehearsal, '_TIMEOUT', 0), self.assertRaises(rehearsal.RehearsalError)):
            rehearsal.rehearse(str(self.path))

    def test_broken_migration_or_reference_fails_without_source_changes(self):
        before = self.path.read_bytes()
        with (patch.object(rehearsal.migration_readiness, '_proposed_schema', return_value={}),
              self.assertRaises(rehearsal.RehearsalError)):
            rehearsal.rehearse(str(self.path))
        with (patch.object(rehearsal.Path, 'read_text', return_value='THIS IS NOT SQL;'),
              self.assertRaises(sqlite3.Error)):
            rehearsal.rehearse(str(self.path))
        self.assertEqual(self.path.read_bytes(), before)

    def test_live_wal_is_in_snapshot_but_not_modified_by_migration(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute("INSERT INTO example VALUES ('wal fixture')")
            conn.commit()
            self.assertEqual(rehearsal.rehearse(str(self.path)), {'migrations': 5, 'objects': 8})
            self.assertEqual(conn.execute('SELECT count(*) FROM example').fetchone(), (2,))
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='content_outbox'").fetchone())
