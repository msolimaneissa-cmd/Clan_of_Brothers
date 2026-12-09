"""Offline operational drill on temporary synthetic data, never the configured DB.

Run the full suite inside the isolated test root; subprocesses inherit that root
and network namespace. This is not an exercise against Discord or production.
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import encrypted_backup  # used for skip when optional dependency absent
except ModuleNotFoundError as ex:
    if ex.name != 'cryptography':
        raise
    encrypted_backup = None

import migration_rehearsal


@unittest.skipIf(encrypted_backup is None, 'optional requirements-backup.txt not installed')
class OperationalDrillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-operational-drill-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'only-synthetic.sqlite'
        self.backup = self.root / 'snapshot.enc'
        self.key = self.root / 'separate.key'
        self.restored = self.root / 'isolated-restore.sqlite'

    def run_python(self, *args):
        result = subprocess.run([sys.executable, *map(str, args)], check=False, timeout=30,
                                capture_output=True, text=True, env=os.environ.copy())
        return result

    def cli(self, *args):
        result = self.run_python('-m', 'backup_cli', *args)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_wal_backup_restore_rehearsal_and_interrupted_outbox(self):
        with sqlite3.connect(self.db) as writer:
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute('PRAGMA wal_autocheckpoint=0')
            writer.executescript('''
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
                CREATE TABLE app_data (value TEXT);
            ''')
            writer.execute("INSERT INTO app_data VALUES ('before-snapshot')")
            writer.commit()
            self.assertTrue(Path(str(self.db) + '-wal').exists())
            self.cli('keygen', '--key', self.key)
            self.cli('backup', '--database', self.db, '--output', self.backup, '--key', self.key)
            writer.execute("INSERT INTO app_data VALUES ('after-snapshot')")
            writer.commit()
            self.cli('verify', '--backup', self.backup, '--key', self.key)
            self.cli('restore', '--backup', self.backup, '--output', self.restored, '--key', self.key)
            with sqlite3.connect(self.restored) as restored:
                self.assertEqual(restored.execute('PRAGMA integrity_check').fetchone(), ('ok',))
                self.assertEqual(restored.execute('SELECT count(*) FROM app_data').fetchone(), (1,))
            self.assertEqual(migration_rehearsal.rehearse(str(self.restored)), {'migrations': 18, 'objects': 51})
            with sqlite3.connect(self.restored) as restored:
                self.assertIsNone(restored.execute("SELECT name FROM sqlite_master WHERE name='content_outbox'").fetchone())
                migration = Path(__file__).resolve().parents[1] / 'migrations/phase3_content_outbox.sql'
                restored.executescript('BEGIN IMMEDIATE;\n' + migration.read_text() + '\nCOMMIT;')
            # A synthetic receipt stands in for a successful external send. The
            # process stops before marking it sent; restart must not send again.
            receipt = self.root / 'synthetic-receipt'
            reserve = ("import content_outbox,os,sys; "
                       "content_outbox.reserve(sys.argv[1],1,'gamerpower','fixture',2); "
                       "open(sys.argv[2],'w').write('one synthetic send'); os._exit(0)")
            self.assertEqual(self.run_python('-c', reserve, self.restored, receipt).returncode, 0)
            self.assertEqual(receipt.read_text(), 'one synthetic send')
            retry = ("import content_outbox,sys\n"
                     "try: content_outbox.reserve(sys.argv[1],1,'gamerpower','fixture',2)\n"
                     "except content_outbox.OutboxConflict: sys.exit(0)\n"
                     "open(sys.argv[2],'a').write(' duplicate')\n"
                     "sys.exit(1)\n")
            self.assertEqual(self.run_python('-c', retry, self.restored, receipt).returncode, 0)
            self.assertEqual(receipt.read_text(), 'one synthetic send')
            with sqlite3.connect(self.restored) as restored:
                self.assertEqual(restored.execute('SELECT state,count(*) FROM content_outbox GROUP BY state').fetchall(),
                                 [('reserved', 1)])
            self.assertEqual(writer.execute('SELECT count(*) FROM app_data').fetchone(), (2,))
            self.assertIsNone(writer.execute("SELECT name FROM sqlite_master WHERE name='content_outbox'").fetchone())

    def test_bad_key_and_corruption_are_stopped_before_restore(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE example (id INTEGER)')
        wrong = self.root / 'wrong.key'
        self.cli('keygen', '--key', self.key)
        self.cli('keygen', '--key', wrong)
        self.cli('backup', '--database', self.db, '--output', self.backup, '--key', self.key)
        result = self.run_python('-m', 'backup_cli', 'restore', '--backup', self.backup,
                                 '--output', self.restored, '--key', wrong)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.restored.exists())
        encrypted = bytearray(self.backup.read_bytes())
        encrypted[-1] ^= 1
        self.backup.write_bytes(encrypted)
        result = self.run_python('-m', 'backup_cli', 'restore', '--backup', self.backup,
                                 '--output', self.restored, '--key', self.key)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.restored.exists())
