"""Shared legacy database connection and SQLite exception types."""
import sqlite3

DatabaseError = sqlite3.Error
IntegrityError = sqlite3.IntegrityError


def open_shared(path):
    """Open the legacy shared connection; schema setup remains a caller decision."""
    return sqlite3.connect(path, timeout=15.0, check_same_thread=False)
