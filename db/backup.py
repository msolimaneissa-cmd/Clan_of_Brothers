"""SQLite snapshot helpers with bounded, rotated local backups.

The scheduled path uses only caller-supplied database paths, writes a new
snapshot off the event loop, validates it before publication, and retains only
managed files.
"""
import logging
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime
from urllib.parse import quote

_DEFAULT_MAX_DB_BYTES = 256 * 1024 * 1024
_MAX_DB_BYTES = 512 * 1024 * 1024
_MAX_KEEP = 7
_MAX_DIRECTORY_BYTES = 1024 * 1024 * 1024
_BACKUP_LOCK = threading.RLock()
_ENCRYPTED_OVERHEAD = 128
_BACKUP_NAME = re.compile(
    r"^clan_brothers_(\d{8}T\d{6}Z)_([0-9a-f]{12})\.sqlite(?:\.enc)?$"
)


class BackupError(RuntimeError):
    """A bounded backup could not be created, verified, or rotated safely."""


def snapshot(source, dest):
    """Copy a SQLite snapshot, closing both connections even on failure."""
    with closing(sqlite3.connect(source, timeout=10)) as src, closing(sqlite3.connect(dest)) as out:
        src.backup(out)


def _validate_limits(keep, max_bytes):
    if type(keep) is not int or not 1 <= keep <= _MAX_KEEP:
        raise ValueError(f"BACKUP_KEEP must be between 1 and {_MAX_KEEP}")
    if type(max_bytes) is not int or not 1024 <= max_bytes <= _MAX_DB_BYTES:
        raise ValueError(f"BACKUP_MAX_BYTES must be between 1024 and {_MAX_DB_BYTES}")


def _ensure_backup_dir(directory):
    if not isinstance(directory, (str, os.PathLike)) or not os.fspath(directory):
        raise ValueError("Explicit backup directory required")
    path = os.path.abspath(os.fspath(directory))
    os.makedirs(path, mode=0o700, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise BackupError("Backup directory must be a real directory owned by this process")
    if stat.S_IMODE(info.st_mode) & 0o077:
        os.chmod(path, 0o700)
    return path


def _scan_backup_dir(directory):
    """Return regular directory entries and byte total without following links.

    إصلاح M25: العناصر الغريبة (رموز غير منتظمة/روابط/ملكية أخرى) التي لا تحمل
    اسم نسخة مُدارة تُتخطى مع logging.warning بدل تعطيل كل النسخ بسبب ملف غريب
    أنشأه المشغّل؛ لكن أي عنصر يحمل اسم نسخة مُدارة وغير آمن يظل فشلًا مغلقًا.
    """
    entries = []
    total = 0
    with os.scandir(directory) as listing:
        for entry in listing:
            managed_name = _BACKUP_NAME.fullmatch(entry.name) is not None
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                if managed_name:
                    raise BackupError(
                        f"Managed backup entry could not be inspected safely: {entry.name}")
                logging.getLogger(__name__).warning(
                    "Skipping unreadable backup-directory entry: %s", entry.name)
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid()):
                if managed_name:
                    raise BackupError(
                        f"Managed backup entry is unsafe or non-regular: {entry.name}")
                logging.getLogger(__name__).warning(
                    "Skipping unsafe or non-regular backup-directory entry: %s", entry.name)
                continue
            entries.append((entry.path, info.st_size))
            total += info.st_size
    return entries, total


def _managed_backups(directory, entries):
    managed = []
    for path, _size in entries:
        match = _BACKUP_NAME.fullmatch(os.path.basename(path))
        if match:
            managed.append((match.group(1), match.group(2), path))
    # إصلاح M25: الترتيب بالـ (stamp, path) لا (stamp, nonce) — الـ nonce عشوائي
    # فيفسد ترتيب الملفات في نفس الثانية؛ اسم الملف داخل المجلد ترتيب حتمي ثابت.
    return sorted(managed, key=lambda item: (item[0], item[2]))


def rotate_backups(directory, keep):
    """Keep the newest managed snapshots; unknown files are never deleted."""
    if type(keep) is not int or not 1 <= keep <= _MAX_KEEP:
        raise ValueError(f"BACKUP_KEEP must be between 1 and {_MAX_KEEP}")
    with _BACKUP_LOCK:
        directory = _ensure_backup_dir(directory)
        entries, _total = _scan_backup_dir(directory)
        backups = _managed_backups(directory, entries)
        removed = 0
        for _stamp, _nonce, path in backups[:-keep]:
            os.unlink(path)
            removed += 1
        if removed:
            _fsync_directory(directory)
        return removed


def _fsync_file(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise BackupError("Backup output is not a regular file")
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_directory(path):
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _create_plain_snapshot(source, dest, max_bytes):
    if not isinstance(source, (str, os.PathLike)) or not os.fspath(source) or os.fspath(source) == ":memory:":
        raise ValueError("Explicit SQLite file path required")
    source_path = os.path.abspath(os.fspath(source))
    info = os.lstat(source_path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise BackupError("SQLite source must be a regular, unlinked file")
    uri = "file:" + quote(source_path, safe="/") + "?mode=ro"
    deadline = time.monotonic() + 15.0
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as src, closing(
            sqlite3.connect(dest, timeout=5)) as out:
        page_count, page_size = src.execute("PRAGMA page_count").fetchone()[0], \
            src.execute("PRAGMA page_size").fetchone()[0]
        if not 0 < page_count * page_size <= max_bytes:
            raise BackupError("Source database exceeds BACKUP_MAX_BYTES")

        def check_progress(_status, _remaining, total_pages):
            if time.monotonic() >= deadline:
                raise BackupError("SQLite snapshot exceeded its time limit")
            if total_pages * page_size > max_bytes:
                raise BackupError("SQLite source grew beyond BACKUP_MAX_BYTES")

        src.backup(out, pages=128, progress=check_progress, sleep=0.05)
        out.commit()
        result = out.execute("PRAGMA integrity_check").fetchall()
        if result != [("ok",)]:
            raise BackupError("SQLite snapshot integrity check failed")
        page_count, page_size = out.execute("PRAGMA page_count").fetchone()[0], \
            out.execute("PRAGMA page_size").fetchone()[0]
        if not 0 < page_count * page_size <= max_bytes:
            raise BackupError("SQLite snapshot exceeds BACKUP_MAX_BYTES")
    if os.path.getsize(dest) > max_bytes:
        raise BackupError("SQLite snapshot file exceeds BACKUP_MAX_BYTES")
    _fsync_file(dest)


def create_rotating_backup(source, directory, *, keep=2, max_bytes=_DEFAULT_MAX_DB_BYTES,
                           total_max_bytes=_MAX_DIRECTORY_BYTES, encryption_key=None, when=None):
    """Create a verified SQLite snapshot within a bounded folder budget.

    إصلاح C5: الحصة الافتراضية 600MiB والسقف الأقصى 1GiB — السقوف القديمة (20MiB)
    كانت توقف النسخ اليومي بصمت بعد أي نمو طبيعي للقاعدة.

    ``encryption_key`` is an optional 32-byte AES-GCM key. Encrypted snapshots
    require the optional ``requirements-backup.txt`` dependencies and are
    produced without writing a plaintext staging DB. Plaintext mode is private
    local storage, not an off-site backup. The quota check accounts for managed
    backups that will be rotated before rejecting a new snapshot, while
    preserving unknown files.
    """
    with _BACKUP_LOCK:
        return _create_rotating_backup_locked(
            source, directory, keep=keep, max_bytes=max_bytes,
            total_max_bytes=total_max_bytes, encryption_key=encryption_key, when=when)


def _create_rotating_backup_locked(source, directory, *, keep, max_bytes, total_max_bytes,
                                   encryption_key, when):
    _validate_limits(keep, max_bytes)
    if (type(total_max_bytes) is not int
            or not 1024 * 1024 <= total_max_bytes <= _MAX_DIRECTORY_BYTES):
        raise ValueError(
            f"BACKUP_TOTAL_MAX_BYTES must be between 1 and "
            f"{_MAX_DIRECTORY_BYTES // (1024 * 1024)} MiB")
    if encryption_key is not None and (not isinstance(encryption_key, bytes) or len(encryption_key) != 32):
        raise ValueError("Backup encryption key must be 32 bytes")
    directory = _ensure_backup_dir(directory)
    entries, existing_bytes = _scan_backup_dir(directory)
    incoming_cap = max_bytes + (_ENCRYPTED_OVERHEAD if encryption_key is not None else 0)

    if when is None:
        timestamp = datetime.now(UTC)
    elif isinstance(when, datetime):
        timestamp = when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)
    else:
        raise TypeError("when must be a datetime or None")
    stamp = timestamp.strftime("%Y%m%dT%H%M%SZ")
    nonce = uuid.uuid4().hex[:12]
    suffix = ".sqlite.enc" if encryption_key is not None else ".sqlite"
    target = os.path.join(directory, f"clan_brothers_{stamp}_{nonce}{suffix}")
    stage = os.path.join(directory, f".cb-backup-{uuid.uuid4().hex}.tmp")
    if os.path.lexists(target) or os.path.lexists(stage):
        raise BackupError("Backup target already exists")

    # Calculate the space needed after this new snapshot is included in the
    # requested retention set. Older managed files are reclaimable; unknown
    # files are never deleted and remain part of the hard directory budget.
    managed = _managed_backups(directory, entries)
    # نفس مفتاح الترتيب الحتمي (stamp, path) المستخدم في _managed_backups
    all_candidates = sorted([*managed, (stamp, nonce, target)],
                            key=lambda item: (item[0], item[2]))
    retained = all_candidates[-keep:]
    if not any(path == target for _old_stamp, _old_nonce, path in retained):
        raise BackupError("Requested backup timestamp would be immediately rotated")
    retained_old_paths = {path for _old_stamp, _old_nonce, path in retained if path != target}
    managed_paths = {path for _old_stamp, _old_nonce, path in managed}
    planned_remove = managed_paths - retained_old_paths
    sizes = {path: size for path, size in entries}
    reclaimable = sum(sizes[path] for path in planned_remove)
    projected_total = existing_bytes - reclaimable + incoming_cap
    if projected_total > total_max_bytes:
        limit_mib = total_max_bytes / (1024 * 1024)
        raise BackupError(
            f"Backup directory would exceed the {limit_mib:g} MiB storage budget after rotation")

    try:
        if encryption_key is not None:
            try:
                import encrypted_backup
            except ImportError as exc:
                raise BackupError(
                    "Encrypted backups require the optional requirements-backup.txt dependencies") from exc

            # إصلاح الإنتاج: max_bytes سقف قرصي لملف النسخة، بينما _MAX_DB_SIZE سقف ذاكرة
            # لقطة داخل وحدة التشفير (64MiB) — تمرير الأكبر كان يرفض كل نسخة مشفّرة
            # عندما يتجاوز البوت سقف القرص الافتراضي (256MiB) سقف الذاكرة الصارم.
            encrypted_backup.create_backup(
                os.fspath(source), stage, encryption_key,
                max_db_size=min(max_bytes, encrypted_backup._MAX_DB_SIZE))
            if os.path.getsize(stage) > max_bytes + _ENCRYPTED_OVERHEAD:
                raise BackupError("Encrypted snapshot exceeds its configured size limit")
            _fsync_file(stage)
        else:
            fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            _create_plain_snapshot(source, stage, max_bytes)
        if os.path.lexists(target):
            raise BackupError("Backup target already exists")
        os.replace(stage, target)
        _fsync_directory(directory)
    finally:
        if os.path.lexists(stage):
            os.unlink(stage)

    try:
        rotate_backups(directory, keep)
    except (OSError, BackupError):
        logging.getLogger(__name__).exception("Backup created but retention rotation failed")
        raise BackupError("Backup was written, but retention rotation needs manual review")
    return target
