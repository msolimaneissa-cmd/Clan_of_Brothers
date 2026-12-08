"""Shared legacy database connection and SQLite exception types."""
import sqlite3

DatabaseError = sqlite3.Error
IntegrityError = sqlite3.IntegrityError


def open_shared(path):
    """Open the legacy shared connection; schema setup remains a caller decision."""
    return sqlite3.connect(path, timeout=15.0, check_same_thread=False)


def open_runtime(path, platform_meta):
    """Open the shared runtime handle and apply the application bootstrap schema."""
    from db import schema

    db = open_shared(path)
    try:
        schema.initialize_schema(db, platform_meta)
    except BaseException:
        db.close()
        raise
    return db


def checkpoint_and_close(db):
    """Preserve shutdown ordering; checkpoint must not run inside a write transaction."""
    db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    db.commit()
    db.close()
