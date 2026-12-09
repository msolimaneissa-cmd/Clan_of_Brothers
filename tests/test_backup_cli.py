"""End-to-end offline CLI exercises on synthetic files only."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import encrypted_backup
except ModuleNotFoundError as ex:
    if ex.name != 'cryptography':
        raise
    encrypted_backup = None


@unittest.skipIf(encrypted_backup is None, 'optional requirements-backup.txt not installed')
class BackupCLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-backup-cli-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'synthetic.db'
        self.enc = self.root / 'backup.enc'
        self.key = self.root / 'key.bin'
        self.restore = self.root / 'restore.db'
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE example (value TEXT)')
            conn.execute("INSERT INTO example VALUES ('synthetic-secret-123')")

    def cli(self, *args):
        return subprocess.run([sys.executable, '-m', 'backup_cli', *map(str, args)],
                              capture_output=True, text=True, timeout=20, env=os.environ.copy(), check=False)

    def test_key_backup_verify_restore_and_no_overwrite(self):
        self.assertEqual(self.cli('keygen', '--key', self.key).returncode, 0)
        self.assertEqual(self.cli('backup', '--key', self.key, '--database', self.db,
                                  '--output', self.enc).returncode, 0)
        self.assertNotIn(b'synthetic-secret-123', self.enc.read_bytes())
        self.assertEqual(self.cli('verify', '--key', self.key, '--backup', self.enc).returncode, 0)
        self.assertFalse(self.restore.exists())
        self.assertEqual(self.cli('restore', '--key', self.key, '--backup', self.enc,
                                  '--output', self.restore).returncode, 0)
        with sqlite3.connect(self.restore) as conn:
            self.assertEqual(conn.execute('SELECT value FROM example').fetchone(), ('synthetic-secret-123',))
        self.assertNotEqual(self.cli('restore', '--key', self.key, '--backup', self.enc,
                                     '--output', self.restore).returncode, 0)
        self.assertNotEqual(self.cli('keygen', '--key', self.key).returncode, 0)

    def test_wrong_key_and_tampering_fail_without_restore_or_leak(self):
        other = self.root / 'other-key.bin'
        self.assertEqual(self.cli('keygen', '--key', self.key).returncode, 0)
        self.assertEqual(self.cli('keygen', '--key', other).returncode, 0)
        self.assertEqual(self.cli('backup', '--key', self.key, '--database', self.db,
                                  '--output', self.enc).returncode, 0)
        result = self.cli('restore', '--key', other, '--backup', self.enc, '--output', self.restore)
        self.assertEqual(result.returncode, 2)  # إصلاح L38: BackupError → 2
        self.assertNotIn(str(self.root), result.stderr)
        self.assertNotIn('synthetic-secret-123', result.stderr)
        self.assertFalse(self.restore.exists())
        data = bytearray(self.enc.read_bytes())
        data[-1] ^= 1
        self.enc.write_bytes(data)
        self.assertEqual(self.cli('verify', '--key', self.key, '--backup', self.enc).returncode, 2)
        self.assertEqual(self.cli('restore', '--key', self.key, '--backup', self.enc,
                                  '--output', self.restore).returncode, 2)
        self.assertFalse(self.restore.exists())

    def test_missing_database_is_not_created(self):
        missing = self.root / 'missing.db'
        self.assertEqual(self.cli('keygen', '--key', self.key).returncode, 0)
        # إصلاح L38: فشل SQLite (قاعدة غير موجودة) → 4، وليس الرمز العام 1
        self.assertEqual(self.cli('backup', '--key', self.key, '--database', missing,
                                  '--output', self.enc).returncode, 4)
        self.assertFalse(missing.exists())
        self.assertFalse(self.enc.exists())
