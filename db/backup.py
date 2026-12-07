"""Legacy SQLite snapshot helper; not a production backup solution."""
import sqlite3
from contextlib import closing


def snapshot(source, dest):
    """Copy a SQLite snapshot, closing both connections even on failure."""
    with closing(sqlite3.connect(source, timeout=10)) as src, closing(sqlite3.connect(dest)) as out:
        src.backup(out)
