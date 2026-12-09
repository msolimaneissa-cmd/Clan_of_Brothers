"""Bounded encrypted SQLite snapshot primitive for offline and opt-in runtime use.

The scheduled bot path reaches this helper only when ``BACKUP_ENABLED=1`` and
an explicit 32-byte key is configured. Offline CLI callers also supply a
separate key and explicit paths. Restore writes a NEW plaintext SQLite file; do
not restore onto an active database. This implementation is tested with
synthetic data only and is not approved for production. Snapshots are held in
memory; Python cannot guarantee key/plaintext erasure from memory, swap or
filesystem caches.
"""
import os
import sqlite3
import stat
import time
from contextlib import closing
from urllib.parse import quote

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_MAGIC = b'CLAN-SQLITE-AESGCM\x01'
_NONCE_SIZE = 12
_MAX_DB_SIZE = 64 * 1024 * 1024
_BACKUP_DEADLINE_SECONDS = 15.0
_MAX_ENVELOPE = len(_MAGIC) + _NONCE_SIZE + _MAX_DB_SIZE + 16


class BackupError(RuntimeError):
    """A snapshot or restore could not be safely verified."""


def _validate_path(path):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('Explicit file path required')
    return os.path.abspath(path)


def _validate_key(key):
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError('A separate 32-byte key is required')


def load_key_file(path):
    """Load a separately stored binary key from an owner-only regular file.

    This is a POSIX-oriented prototype, not a key vault. Caller must protect
    the parent directory, copies, backups and recovery of the key separately.
    """
    path = _validate_path(path)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & 0o077 or not info.st_mode & stat.S_IRUSR):
            raise BackupError('Key file must be private, owned and unlinked elsewhere')
        key = source.read(33)
    _validate_key(key)
    return key


def create_key_file(path):
    """Generate one new random key file, never replacing an existing file.

    A failure may leave a partial file; do not automatically remove it. The
    caller must choose secure storage independent of the encrypted backup.
    """
    key = os.urandom(32)
    _new_file(path, key)
    if load_key_file(path) != key:
        raise BackupError('Written key differs from generated key')


def _validate_max_db_size(max_db_size=None):
    limit = _MAX_DB_SIZE if max_db_size is None else max_db_size
    if type(limit) is not int or not 0 < limit <= _MAX_DB_SIZE:
        raise ValueError('Snapshot size limit is outside the allowed range')
    return limit


def _verify_sqlite(data, max_db_size=None):
    limit = _validate_max_db_size(max_db_size)
    if not isinstance(data, bytes) or not 0 < len(data) <= limit:
        raise BackupError('Invalid snapshot size')
    try:
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.deserialize(data)
            conn.execute('PRAGMA query_only=ON')
            result = conn.execute('PRAGMA integrity_check').fetchall()
            if result != [('ok',)]:
                raise BackupError('Snapshot integrity check failed')
    except sqlite3.Error as ex:
        raise BackupError('Invalid SQLite snapshot') from ex


def _new_file(path, contents):
    """Create only a new file; on I/O failure a partial new file may remain."""
    path = _validate_path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, 'wb') as output:
        output.write(contents)
        output.flush()
        os.fsync(output.fileno())


def _fsync_directory(path):
    """Persist the directory entry itself after a final restore write (إصلاح M25)."""
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    fd = os.open(_validate_path(path), flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_envelope(path):
    path = _validate_path(path)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, 'rb') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise BackupError('Backup must be a regular file')
        data = source.read(_MAX_ENVELOPE + 1)
    if not len(_MAGIC) + _NONCE_SIZE + 16 < len(data) <= _MAX_ENVELOPE or not data.startswith(_MAGIC):
        raise BackupError('Invalid encrypted backup envelope')
    return data


def _read_restored_snapshot(path):
    """Read back the newly written plaintext snapshot with a strict bound."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(_validate_path(path), flags)
    with os.fdopen(fd, 'rb') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise BackupError('Restored file must be regular')
        return source.read(_MAX_DB_SIZE + 1)


def _decrypt(envelope, key):
    _validate_key(key)
    if not isinstance(envelope, bytes) or not len(_MAGIC) + _NONCE_SIZE + 16 < len(envelope) <= _MAX_ENVELOPE:
        raise BackupError('Invalid encrypted backup envelope')
    if not envelope.startswith(_MAGIC):
        raise BackupError('Unknown backup format')
    start = len(_MAGIC)
    nonce = envelope[start:start + _NONCE_SIZE]
    try:
        return AESGCM(key).decrypt(nonce, envelope[start + _NONCE_SIZE:], _MAGIC)
    except InvalidTag as ex:
        # Authentication failure must not reveal key, plaintext or ciphertext.
        raise BackupError('Backup authentication failed') from ex


def create_backup(database_path, backup_path, key, *, max_db_size=None):
    """Create a verified encrypted snapshot without a plaintext backup file.

    SQLite or the operating system may still write sensitive temporary data.
    Source is opened read-only, SQLite's backup API takes a consistent snapshot
    including committed WAL content. Neither existing destination nor source is
    overwritten. This is not a replacement for operational backup verification.
    """
    _validate_key(key)
    max_db_size = _validate_max_db_size(max_db_size)
    source_path = _validate_path(database_path)
    _validate_path(backup_path)
    uri = 'file:' + quote(source_path, safe='/') + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as source:
        page_count = source.execute('PRAGMA page_count').fetchone()[0]
        page_size = source.execute('PRAGMA page_size').fetchone()[0]
        if not 0 < page_count * page_size <= max_db_size:
            raise BackupError('Source size outside snapshot limit')
        deadline = time.monotonic() + _BACKUP_DEADLINE_SECONDS

        def check_progress(_status, _remaining, total):
            if time.monotonic() >= deadline:
                raise BackupError('Snapshot exceeded time limit')
            if total * page_size > max_db_size:
                raise BackupError('Source grew beyond snapshot limit')

        with closing(sqlite3.connect(':memory:')) as snapshot:
            source.backup(snapshot, pages=128, progress=check_progress, sleep=0.05)
            data = snapshot.serialize()
    # A memory-backed SQLite backup from a WAL source may retain WAL header
    # version bytes despite containing the fully copied snapshot and no WAL.
    # Convert only that header pair to rollback-journal format, then verify the
    # whole image using SQLite before encryption and again after decryption.
    if data.startswith(b'SQLite format 3\x00') and data[18:20] == b'\x02\x02':
        data = data[:18] + b'\x01\x01' + data[20:]
    _verify_sqlite(data, max_db_size)
    nonce = os.urandom(_NONCE_SIZE)
    envelope = _MAGIC + nonce + AESGCM(key).encrypt(nonce, data, _MAGIC)
    _verify_sqlite(_decrypt(envelope, key), max_db_size)
    _new_file(backup_path, envelope)
    # Verify the actual newly written file, not only the in-memory envelope.
    restored = _decrypt(_read_envelope(backup_path), key)
    _verify_sqlite(restored, max_db_size)
    if restored != data:
        raise BackupError('Written backup differs from snapshot')


def verify_backup(backup_path, key):
    """Authenticate and integrity-check an encrypted backup without restoring it.

    This proves only that this envelope can be decrypted and SQLite can read its
    contents; it does not validate business data, key custody, or recovery plans.
    """
    data = _decrypt(_read_envelope(backup_path), key)
    _verify_sqlite(data)


def restore_backup(backup_path, restore_path, key):
    """Verify and restore to a NEW plaintext file; never replace an existing file."""
    _validate_key(key)
    restore_path = _validate_path(restore_path)
    data = _decrypt(_read_envelope(backup_path), key)
    _verify_sqlite(data)
    # Do not interfere with remnants of a different SQLite database. This
    # check is not race-proof: restore requires a private, quiescent directory.
    if any(os.path.lexists(restore_path + suffix) for suffix in ('-wal', '-shm', '-journal')):
        raise BackupError('SQLite sidecars already exist at restore destination')
    _new_file(restore_path, data)
    restored = _read_restored_snapshot(restore_path)
    _verify_sqlite(restored)
    if restored != data:
        raise BackupError('Restored file differs from authenticated snapshot')
    # إصلاح M25: تأكيد إدخال المجلد نفسه بعد اكتمال الاستعادة الناجحة
    _fsync_directory(os.path.dirname(restore_path))
