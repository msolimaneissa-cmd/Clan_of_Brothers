"""Only temporary synthetic databases; no configured database is opened."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import migration_rehearsal as rehearsal
import migration_readiness


def apply_scripts(conn, scripts):
    """Apply a caller-selected sequence atomically to a disposable SQLite fixture."""
    text = "\n".join(Path(script).read_text(encoding='utf-8') for script in scripts)
    try:
        conn.executescript('BEGIN IMMEDIATE;\n' + text + '\nCOMMIT;')
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-stage-')
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        with sqlite3.connect(self.path) as conn:
            conn.executescript('''
                CREATE TABLE streamers (
                    guild_id INTEGER, user_id INTEGER, followers_role_id INTEGER, category_id INTEGER,
                    ch_live INTEGER, ch_yt INTEGER, ch_fans INTEGER,
                    PRIMARY KEY (guild_id,user_id));
                CREATE TABLE streamer_channels (
                    guild_id INTEGER, user_id INTEGER, platform TEXT, kind TEXT,
                    channel_id INTEGER, active INTEGER,
                    PRIMARY KEY (guild_id,user_id,platform,kind));
                CREATE TABLE streamer_platform_state (
                    guild_id INTEGER, user_id INTEGER, platform TEXT,
                    PRIMARY KEY (guild_id,user_id,platform));
                CREATE TABLE example (text TEXT);
            ''')
            conn.execute("INSERT INTO example VALUES ('fixture')")

    def test_all_migrations_run_in_memory_and_source_is_unchanged(self):
        before = self.path.read_bytes()
        self.assertEqual(rehearsal.rehearse(str(self.path)), {'migrations': 18, 'objects': 51})
        self.assertEqual(self.path.read_bytes(), before)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT * FROM example').fetchall(), [('fixture',)])
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='content_outbox'").fetchone())

    def test_all_migrations_apply_from_fresh_synthetic_application_schema(self):
        migration_dir = Path(migration_readiness.__file__).resolve().parent / 'migrations'
        names = migration_readiness.validate_migration_inventory()
        scripts = [migration_dir / name for name in names]
        with sqlite3.connect(self.path) as conn:
            apply_scripts(conn, scripts)
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(
                {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE sql IS NOT NULL"
                )} & set(migration_readiness._OBJECTS),
                set(migration_readiness._OBJECTS),
            )
        self.assertEqual(set(dict(migration_readiness.inspect(str(self.path))).values()), {'matching'})

    def test_incremental_upgrade_from_phase9_through_latest(self):
        migration_dir = Path(migration_readiness.__file__).resolve().parent / 'migrations'
        names = migration_readiness.validate_migration_inventory()
        def phase(name):
            return int(name.split('_', 1)[0][5:])

        through_phase9 = [migration_dir / name for name in names if phase(name) <= 9]
        later = [migration_dir / name for name in names if phase(name) > 9]
        self.assertEqual([phase(path.name) for path in later], [11, 12, 13, 14, 15, 16, 18, 19, 20])
        with sqlite3.connect(self.path) as conn:
            for script in through_phase9:
                apply_scripts(conn, [script])
                self.assertEqual(conn.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
        before_rehearsal = self.path.read_bytes()
        self.assertEqual(
            rehearsal.rehearse(str(self.path)),
            {'migrations': len(names) - 1, 'objects': len(migration_readiness._OBJECTS)},
        )
        self.assertEqual(self.path.read_bytes(), before_rehearsal)
        with sqlite3.connect(self.path) as conn:
            for script in later:
                apply_scripts(conn, [script])
                self.assertEqual(conn.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
        self.assertEqual(set(dict(migration_readiness.inspect(str(self.path))).values()), {'matching'})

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

    def test_missing_streamer_base_tables_are_not_fabricated(self):
        incomplete = self.path.parent / 'missing-streamer-base.db'
        with sqlite3.connect(incomplete) as conn:
            conn.execute('CREATE TABLE example (value TEXT)')
        before = incomplete.read_bytes()
        with self.assertRaises(rehearsal.RehearsalError):
            rehearsal.rehearse(str(incomplete))
        self.assertEqual(incomplete.read_bytes(), before)
        with sqlite3.connect(incomplete) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='streamers'").fetchone())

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
            self.assertEqual(rehearsal.rehearse(str(self.path)), {'migrations': 18, 'objects': 51})
            self.assertEqual(conn.execute('SELECT count(*) FROM example').fetchone(), (2,))
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='content_outbox'").fetchone())

    def test_partial_matching_schema_is_rehearsed_without_changing_source(self):
        directory = Path(rehearsal.migration_readiness.__file__).parent / 'migrations'
        with sqlite3.connect(self.path) as conn:
            conn.executescript((directory / 'phase1_panel_publish_attempts.sql').read_text())
            conn.executescript((directory / 'phase2_room_reservations.sql').read_text())
            conn.execute('DROP INDEX game_room_reservations_channel_unique')
            conn.execute("INSERT INTO game_room_reservations VALUES (1,'cs2','recorded',?,5,0)", ('a'*32,))
            conn.commit()
        before = self.path.read_bytes()
        self.assertEqual(rehearsal.rehearse(str(self.path)), {'migrations': 17, 'objects': 51})
        self.assertEqual(before, self.path.read_bytes())
        with sqlite3.connect(self.path) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='content_outbox'").fetchone())
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone(), (1,))

    def test_partial_schema_conflicting_rows_prevent_unique_index(self):
        directory = Path(rehearsal.migration_readiness.__file__).parent / 'migrations'
        with sqlite3.connect(self.path) as conn:
            conn.executescript((directory / 'phase2_room_reservations.sql').read_text())
            conn.execute('DROP INDEX game_room_reservations_channel_unique')
            conn.executemany('INSERT INTO game_room_reservations VALUES (?,?,?,?,?,?)', [
                (1, 'cs2', 'recorded', 'a'*32, 5, 1), (1, 'valorant', 'recorded', 'b'*32, 5, 1)])
            conn.commit()
        before = self.path.read_bytes()
        with self.assertRaises(rehearsal.RehearsalError):
            rehearsal.rehearse(str(self.path))
        self.assertEqual(before, self.path.read_bytes())
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone(), (2,))
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='content_outbox'").fetchone())

    def test_fully_matching_proposal_can_be_rehearsed_without_changes(self):
        directory = Path(rehearsal.migration_readiness.__file__).parent / 'migrations'
        with sqlite3.connect(self.path) as conn:
            for name in rehearsal.migration_readiness._MIGRATIONS:
                conn.executescript((directory / name).read_text())
        before = self.path.read_bytes()
        self.assertEqual(rehearsal.rehearse(str(self.path)), {'migrations': 17, 'objects': 51})
        self.assertEqual(before, self.path.read_bytes())

    def test_partial_content_conflict_fails_without_changing_source(self):
        directory = Path(rehearsal.migration_readiness.__file__).parent / 'migrations'
        with sqlite3.connect(self.path) as conn:
            conn.executescript((directory / 'phase3_content_outbox.sql').read_text())
            conn.execute('DROP INDEX content_outbox_message_unique')
            conn.executemany('INSERT INTO content_outbox VALUES (?,?,?,?,?,?,?,?)', [
                (1, 'source', 'a', 2, 'sent', 'a'*32, 5, 1),
                (1, 'source', 'b', 2, 'sent', 'b'*32, 5, 1)])
            conn.commit()
        before = self.path.read_bytes()
        with self.assertRaises(rehearsal.RehearsalError):
            rehearsal.rehearse(str(self.path))
        self.assertEqual(before, self.path.read_bytes())
