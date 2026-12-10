"""Rotating backup tests use tiny synthetic SQLite files and temporary directories."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
import sys

import pytest

import db.backup as backup


_MAX_BYTES = 1024 * 1024


def _make_database(path):
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE synthetic (value TEXT NOT NULL)")
        connection.execute("INSERT INTO synthetic VALUES (?)", ("offline-test-value",))


def _create(source, directory, timestamp, *, keep=2):
    return Path(backup.create_rotating_backup(
        source, directory, keep=keep, max_bytes=_MAX_BYTES,
        when=datetime.fromisoformat(timestamp).replace(tzinfo=UTC),
    ))


def _managed_files(directory):
    return sorted(path for path in directory.iterdir()
                  if backup._BACKUP_NAME.fullmatch(path.name))


def test_retention_policy_rejects_more_than_seven_managed_backups():
    # إصلاح C5: سقف الاحتفاظ رُفع من 2 إلى 7 لتاريخ استرداد أطول
    with pytest.raises(ValueError, match="BACKUP_KEEP must be between 1 and 7"):
        backup._validate_limits(8, _MAX_BYTES)
    with pytest.raises(ValueError, match="BACKUP_KEEP must be between 1 and 7"):
        backup.rotate_backups("synthetic-backups", 8)


def test_directory_quota_rejects_limits_above_one_gib(tmp_path):
    source = tmp_path / "synthetic.sqlite"
    destination = tmp_path / "backups"
    _make_database(source)

    with pytest.raises(ValueError, match="BACKUP_TOTAL_MAX_BYTES must be between 1 and 1024 MiB"):
        backup.create_rotating_backup(
            source, destination, keep=1, max_bytes=_MAX_BYTES,
            total_max_bytes=1024 * 1024 * 1024 + 1)

    assert not destination.exists()


def test_plaintext_backup_does_not_require_optional_encryption_dependencies(tmp_path, monkeypatch):
    source = tmp_path / "synthetic.sqlite"
    destination = tmp_path / "backups"
    _make_database(source)
    monkeypatch.setitem(sys.modules, "encrypted_backup", None)

    created = backup.create_rotating_backup(
        source, destination, keep=1, max_bytes=_MAX_BYTES)

    assert Path(created).is_file()


def test_encrypted_backup_reports_missing_optional_dependencies(tmp_path, monkeypatch):
    source = tmp_path / "synthetic.sqlite"
    destination = tmp_path / "backups"
    _make_database(source)
    monkeypatch.setitem(sys.modules, "encrypted_backup", None)

    with pytest.raises(backup.BackupError, match="requirements-backup.txt"):
        backup.create_rotating_backup(
            source, destination, keep=1, max_bytes=_MAX_BYTES, encryption_key=b"k" * 32)


def test_encrypted_backup_accepts_disk_budget_above_memory_snapshot_cap(tmp_path):
    """إصلاح الإنتاج: سقف القرص (256MiB) أكبر من سقف الذاكرة الصارم للوحدة (64MiB)
    كان يرفض كل نسخة مشفّرة — يجب استخدام السقف الفعّال والنجاح بقاعدة صغيرة."""
    source = tmp_path / "synthetic.sqlite"
    destination = tmp_path / "backups"
    _make_database(source)
    disk_budget = 256 * 1024 * 1024  # نفس الافتراضي الإنتاجي BACKUP_MAX_BYTES

    created = Path(backup.create_rotating_backup(
        source, destination, keep=1, max_bytes=disk_budget, encryption_key=b"k" * 32))

    assert created.is_file()
    assert created.stat().st_size > 0


def test_create_rotating_backup_writes_verified_snapshot_and_preserves_unknown_files(tmp_path):
    source = tmp_path / "synthetic.sqlite"
    destination = tmp_path / "backups"
    _make_database(source)
    destination.mkdir(mode=0o700)
    unknown = destination / "operator-note.txt"
    unknown.write_text("preserve me", encoding="utf-8")

    created = _create(source, destination, "2026-02-03T04:05:06")

    assert created.exists()
    assert created.parent == destination
    assert unknown.read_text(encoding="utf-8") == "preserve me"
    with sqlite3.connect(created) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("SELECT value FROM synthetic").fetchone() == (
            "offline-test-value",
        )
    assert not list(destination.glob(".cb-backup-*.tmp"))


def test_new_backup_participates_in_retention_order(tmp_path):
    source = tmp_path / "synthetic.sqlite"
    destination = tmp_path / "backups"
    _make_database(source)
    destination.mkdir(mode=0o700)

    oldest = _create(source, destination, "2024-01-01T00:00:00")
    newest = _create(source, destination, "2025-01-01T00:00:00")
    inserted = _create(source, destination, "2024-06-01T00:00:00")

    assert not oldest.exists()
    assert newest.exists()
    assert inserted.exists()
    assert set(_managed_files(destination)) == {newest, inserted}


def test_backup_that_would_be_immediately_rotated_is_rejected_without_deletion(tmp_path):
    source = tmp_path / "synthetic.sqlite"
    destination = tmp_path / "backups"
    _make_database(source)
    destination.mkdir(mode=0o700)
    latest = _create(source, destination, "2030-01-01T00:00:00", keep=1)

    with pytest.raises(backup.BackupError, match="immediately rotated"):
        _create(source, destination, "2029-01-01T00:00:00", keep=1)

    assert _managed_files(destination) == [latest]
    assert not list(destination.glob(".cb-backup-*.tmp"))


def test_quota_counts_unknown_files_and_never_removes_them(tmp_path):
    source = tmp_path / "synthetic.sqlite"
    destination = tmp_path / "backups"
    _make_database(source)
    destination.mkdir(mode=0o700)
    unknown = destination / "unmanaged.bin"
    with unknown.open("wb") as handle:
        handle.truncate(600 * 1024 * 1024 + 1)   # ملف فارغ منطقيًا (sparse) أكبر من الحصة الافتراضية

    with pytest.raises(backup.BackupError, match="600 MiB"):
        backup.create_rotating_backup(source, destination, keep=1, max_bytes=_MAX_BYTES,
                                      total_max_bytes=600 * 1024 * 1024)

    assert unknown.stat().st_size == 600 * 1024 * 1024 + 1
    assert _managed_files(destination) == []


def test_concurrent_backup_calls_serialize_rotation_and_leave_no_staging_files(tmp_path):
    source = tmp_path / "synthetic.sqlite"
    destination = tmp_path / "backups"
    _make_database(source)
    destination.mkdir(mode=0o700)

    oldest = _create(source, destination, "2026-01-01T00:00:00", keep=2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outputs = list(pool.map(
            lambda minute: _create(
                source, destination, f"2027-01-01T00:{minute:02d}:00", keep=2),
            (1, 2),
        ))

    retained = _managed_files(destination)
    assert not oldest.exists()
    assert len(retained) == 2
    assert set(retained) == set(outputs)
    assert not list(destination.glob(".cb-backup-*.tmp"))
