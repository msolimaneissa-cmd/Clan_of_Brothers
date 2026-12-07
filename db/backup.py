"""Legacy SQLite snapshot helper; not a production backup solution."""
import gzip
import logging
import os
import sqlite3
from contextlib import closing


def snapshot(source, dest):
    """Copy a SQLite snapshot, closing both connections even on failure."""
    with closing(sqlite3.connect(source, timeout=10)) as src, closing(sqlite3.connect(dest)) as out:
        src.backup(out)


def legacy_snapshot_and_compress(dest, compress_gz, directory, keep, snapshot_fn, *, enabled=False):
    """Legacy plaintext helper; refuse writes or retention unless explicitly enabled."""
    if not enabled:
        raise RuntimeError("Plaintext backup and retention cleanup are disabled")
    os.makedirs(directory, exist_ok=True)
    snapshot_fn(dest)
    files = sorted(f for f in os.listdir(directory) if f.endswith(".db"))
    for name in files[:-keep]:
        try:
            os.remove(os.path.join(directory, name))
        except Exception:  # noqa: BLE001 — preserve legacy failure boundary
            logging.getLogger(__name__).warning("Legacy backup retention could not remove a file")
    if not compress_gz:
        return None
    try:
        with open(dest, "rb") as fh:
            raw = fh.read()
        compressed = gzip.compress(raw, compresslevel=6)
        return compressed if len(compressed) <= 7_500_000 else None
    except Exception:  # noqa: BLE001 — preserve legacy fallback
        logging.getLogger(__name__).warning("Legacy backup compression failed")
        return None
