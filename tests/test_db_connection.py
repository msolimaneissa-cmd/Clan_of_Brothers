"""Shared SQLite connection bounds and thread-safe transaction tests."""
import asyncio
import time

import pytest

from db.connection import open_runtime, open_shared, run_serialized_async


def test_runtime_connection_caps_sqlite_page_cache_at_two_mib():
    db = open_runtime(":memory:", {})
    try:
        assert db.execute("PRAGMA cache_size").fetchone() == (-2000,)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_asyncio_to_thread_writes_serialize_complete_shared_transactions():
    db = open_shared(":memory:")
    db.execute("CREATE TABLE writes (value INTEGER PRIMARY KEY)")

    def insert_one(value):
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO writes(value) VALUES (?)", (value,))
        # Keep the transaction open long enough for other workers to contend.
        time.sleep(0.005)
        db.commit()
        return value

    try:
        await asyncio.gather(*(asyncio.to_thread(insert_one, value) for value in range(12)))
        assert db.execute("SELECT value FROM writes ORDER BY value").fetchall() == [
            (value,) for value in range(12)
        ]
        assert not db.in_transaction
    finally:
        db.close()


@pytest.mark.asyncio
async def test_serialized_async_callback_rolls_back_on_failure_and_releases_lock():
    db = open_shared(":memory:")
    db.execute("CREATE TABLE writes (value INTEGER PRIMARY KEY)")

    def fail_after_insert(connection):
        connection.execute("INSERT INTO writes(value) VALUES (1)")
        raise RuntimeError("synthetic transaction failure")

    try:
        with pytest.raises(RuntimeError, match="synthetic transaction failure"):
            await run_serialized_async(db, fail_after_insert)
        assert not db.in_transaction
        assert db.execute("SELECT COUNT(*) FROM writes").fetchone() == (0,)

        def succeed_after_rollback(connection):
            cursor = connection.execute("INSERT INTO writes(value) VALUES (2)")
            connection.commit()
            return cursor.rowcount

        assert await run_serialized_async(db, succeed_after_rollback) == 1
        assert db.execute("SELECT value FROM writes").fetchall() == [(2,)]
    finally:
        db.close()
