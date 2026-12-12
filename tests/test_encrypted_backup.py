"""Synthetic offline backup prototype tests; never touch default DB paths."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

try:
    import encrypted_backup as backup
except ModuleNotFoundError as ex:
    if ex.name != 'cryptography':
        raise
    backup = None


@unittest.skipIf(backup is None, 'optional requirements-backup.txt not installed')
class EncryptedBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-encrypted-fixture-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.database = self.root / 'synthetic.db'
        self.encrypted = self.root / 'snapshot.enc'
        self.restored = self.root / 'restored.db'
        self.key = bytes(range(32))
        with sqlite3.connect(self.database) as conn:
            conn.execute('CREATE TABLE example (value TEXT)')
            conn.execute("INSERT INTO example VALUES ('unique synthetic secret')")

    def test_encrypted_snapshot_round_trip_and_no_overwrite(self):
        backup.create_backup(str(self.database), str(self.encrypted), self.key)
        envelope = self.encrypted.read_bytes()
        self.assertNotIn(b'unique synthetic secret', envelope)
        self.assertNotIn(b'SQLite format 3', envelope)
        self.assertEqual(self.encrypted.stat().st_mode & 0o777, 0o600)
        backup.restore_backup(str(self.encrypted), str(self.restored), self.key)
        with sqlite3.connect(self.restored) as conn:
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(conn.execute('SELECT value FROM example').fetchone(), ('unique synthetic secret',))
        with self.assertRaises(FileExistsError):
            backup.restore_backup(str(self.encrypted), str(self.restored), self.key)
        with self.assertRaises(FileExistsError):
            backup.create_backup(str(self.database), str(self.encrypted), self.key)
        self.assertEqual(self.encrypted.read_bytes(), envelope)

    def test_wrong_key_and_tamper_never_create_restore(self):
        backup.create_backup(str(self.database), str(self.encrypted), self.key)
        with self.assertRaises(backup.BackupError):
            backup.restore_backup(str(self.encrypted), str(self.restored), b'x' * 32)
        self.assertFalse(self.restored.exists())
        data = bytearray(self.encrypted.read_bytes())
        data[-1] ^= 1
        self.encrypted.write_bytes(data)
        with self.assertRaises(backup.BackupError):
            backup.restore_backup(str(self.encrypted), str(self.restored), self.key)
        self.assertFalse(self.restored.exists())

    def test_missing_source_and_invalid_key_do_not_create_files(self):
        with self.assertRaises(sqlite3.OperationalError):
            backup.create_backup(str(self.root / 'missing.db'), str(self.encrypted), self.key)
        self.assertFalse((self.root / 'missing.db').exists())
        with self.assertRaises(ValueError):
            backup.create_backup(str(self.database), str(self.encrypted), b'short')
        self.assertFalse(self.encrypted.exists())

    def test_live_wal_commits_included_in_memory_snapshot(self):
        with sqlite3.connect(self.database) as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute("INSERT INTO example VALUES ('wal-synthetic')")
            conn.commit()
            backup.create_backup(str(self.database), str(self.encrypted), self.key)
            backup.restore_backup(str(self.encrypted), str(self.restored), self.key)
        with sqlite3.connect(self.restored) as restored:
            self.assertEqual(restored.execute('SELECT count(*) FROM example').fetchone()[0], 2)

    def test_truncated_and_unknown_format_are_rejected(self):
        for data in (b'', b'random', backup._MAGIC + b'\0' * 15):
            self.encrypted.write_bytes(data)
            with self.assertRaises(backup.BackupError):
                backup.restore_backup(str(self.encrypted), str(self.restored), self.key)
            self.assertFalse(self.restored.exists())

    def test_restore_will_not_follow_destination_symlink(self):
        backup.create_backup(str(self.database), str(self.encrypted), self.key)
        original = self.database.read_bytes()
        self.restored.symlink_to(self.database)
        with self.assertRaises(FileExistsError):
            backup.restore_backup(str(self.encrypted), str(self.restored), self.key)
        self.assertEqual(self.database.read_bytes(), original)

    def test_two_snapshots_use_distinct_nonces_and_both_restore(self):
        second = self.root / 'second.enc'
        backup.create_backup(str(self.database), str(self.encrypted), self.key)
        backup.create_backup(str(self.database), str(second), self.key)
        first, other = self.encrypted.read_bytes(), second.read_bytes()
        begin = len(backup._MAGIC)
        self.assertNotEqual(first[begin:begin + backup._NONCE_SIZE], other[begin:begin + backup._NONCE_SIZE])
        backup.restore_backup(str(second), str(self.restored), self.key)
        with sqlite3.connect(self.restored) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM example').fetchone()[0], 1)

    def test_authenticated_invalid_database_does_not_create_restore(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = b'\0' * backup._NONCE_SIZE
        self.encrypted.write_bytes(backup._MAGIC + nonce + AESGCM(self.key).encrypt(nonce, b'invalid sqlite', backup._MAGIC))
        with self.assertRaises(backup.BackupError):
            backup.restore_backup(str(self.encrypted), str(self.restored), self.key)
        self.assertFalse(self.restored.exists())

    def test_backup_read_rejects_symlinks_and_fifos(self):
        backup.create_backup(str(self.database), str(self.encrypted), self.key)
        link = self.root / 'link.enc'
        link.symlink_to(self.encrypted)
        with self.assertRaises(OSError):
            backup.restore_backup(str(link), str(self.restored), self.key)
        fifo = self.root / 'pipe.enc'
        os.mkfifo(fifo)
        with self.assertRaises(backup.BackupError):
            backup.restore_backup(str(fifo), str(self.restored), self.key)
        self.assertFalse(self.restored.exists())

    def test_postwrite_corruption_is_detected_without_removing_artifact(self):
        from unittest.mock import patch
        real_write = backup._new_file
        def corrupt(path, data):
            damaged = bytearray(data)
            damaged[-1] ^= 1
            real_write(path, bytes(damaged))
        with (patch.object(backup, '_new_file', side_effect=corrupt),
              self.assertRaises(backup.BackupError)):
            backup.create_backup(str(self.database), str(self.encrypted), self.key)
        self.assertTrue(self.encrypted.exists())
        self.assertFalse(self.restored.exists())

    def test_existing_destination_sidecars_prevent_restore(self):
        backup.create_backup(str(self.database), str(self.encrypted), self.key)
        for suffix in ('-wal', '-shm', '-journal'):
            with self.subTest(suffix=suffix):
                sidecar = Path(str(self.restored) + suffix)
                sidecar.write_bytes(b'synthetic sidecar remains unchanged')
                with self.assertRaises(backup.BackupError):
                    backup.restore_backup(str(self.encrypted), str(self.restored), self.key)
                self.assertFalse(self.restored.exists())
                self.assertEqual(sidecar.read_bytes(), b'synthetic sidecar remains unchanged')
                sidecar.unlink()

    def test_independent_key_file_round_trip_without_overwrite(self):
        key_path = self.root / 'separate.key'
        backup.create_key_file(str(key_path))
        self.assertEqual(key_path.stat().st_mode & 0o077, 0)
        key = backup.load_key_file(str(key_path))
        self.assertEqual(len(key), 32)
        backup.create_backup(str(self.database), str(self.encrypted), key)
        self.assertNotIn(key, self.encrypted.read_bytes())
        backup.restore_backup(str(self.encrypted), str(self.restored), backup.load_key_file(str(key_path)))
        with sqlite3.connect(self.restored) as conn:
            self.assertEqual(conn.execute('SELECT value FROM example').fetchone(), ('unique synthetic secret',))
        with self.assertRaises(FileExistsError):
            backup.create_key_file(str(key_path))
        self.assertEqual(backup.load_key_file(str(key_path)), key)

    def test_unsafe_key_permissions_and_wrong_length_are_rejected(self):
        key_path = self.root / 'separate.key'
        key_path.write_bytes(b'x' * 32)
        key_path.chmod(0o644)
        with self.assertRaises(backup.BackupError):
            backup.load_key_file(str(key_path))
        key_path.chmod(0o600)
        for value in (b'', b'x' * 31, b'x' * 33):
            key_path.write_bytes(value)
            with self.subTest(length=len(value)), self.assertRaises(ValueError):
                backup.load_key_file(str(key_path))

    def test_key_file_rejects_symlinks_hardlinks_and_fifos(self):
        key_path = self.root / 'separate.key'
        backup.create_key_file(str(key_path))
        symlink = self.root / 'symlink.key'
        symlink.symlink_to(key_path)
        with self.assertRaises(OSError):
            backup.load_key_file(str(symlink))
        hardlink = self.root / 'hardlink.key'
        os.link(key_path, hardlink)
        with self.assertRaises(backup.BackupError):
            backup.load_key_file(str(key_path))
        self.assertTrue(hardlink.exists())
        fifo = self.root / 'pipe.key'
        os.mkfifo(fifo)
        with self.assertRaises(backup.BackupError):
            backup.load_key_file(str(fifo))

    def test_key_creation_does_not_follow_existing_symlink(self):
        target = self.root / 'synthetic-target'
        target.write_bytes(b'unchanged')
        link = self.root / 'link.key'
        link.symlink_to(target)
        with self.assertRaises(FileExistsError):
            backup.create_key_file(str(link))
        self.assertEqual(target.read_bytes(), b'unchanged')

    def test_restore_detects_corruption_during_write_and_leaves_artifact(self):
        from unittest.mock import patch
        backup.create_backup(str(self.database), str(self.encrypted), self.key)
        real_write = backup._new_file
        def corrupt(path, data):
            real_write(path, data[:-1])
        with (patch.object(backup, '_new_file', side_effect=corrupt),
              self.assertRaises(backup.BackupError)):
            backup.restore_backup(str(self.encrypted), str(self.restored), self.key)
        self.assertTrue(self.restored.exists())
        self.assertTrue(self.encrypted.exists())
        self.assertTrue(self.database.exists())

    def test_snapshot_deadline_stops_before_writing_backup(self):
        from unittest.mock import patch
        with (patch.object(backup.time, 'monotonic', side_effect=[0.0, 100.0]),
              self.assertRaises(backup.BackupError)):
            backup.create_backup(str(self.database), str(self.encrypted), self.key)
        self.assertFalse(self.encrypted.exists())
        self.assertTrue(self.database.exists())

    def test_source_size_guard_stops_before_writing_backup(self):
        from unittest.mock import patch
        with (patch.object(backup, '_MAX_DB_SIZE', 100), self.assertRaises(backup.BackupError)):
            backup.create_backup(str(self.database), str(self.encrypted), self.key)
        self.assertFalse(self.encrypted.exists())
        self.assertTrue(self.database.exists())
