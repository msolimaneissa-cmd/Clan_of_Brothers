---
name: sqlite-concurrency-and-locks
description: Review shared SQLite access, transaction boundaries, and writer concurrency in the bot.
---

# SQLite concurrency and locks

- Treat the bot's shared `runtime._db` connection as concurrent state. Production binds `db.connection.SharedConnection`, whose execute/cursor/commit methods acquire its internal lock and retain it while a transaction is open. Never assume an ordinary `sqlite3.Connection` has that protection.
- A direct `execute()` protects only its connection operation; it does not make a read/modify/write sequence atomic. Wrap each complete synchronous multi-statement DB callback that reads or writes shared state in `runtime.connection.run_serialized(runtime._db, callback)`. The callback must commit or roll back before returning and must never perform Discord/network I/O or await while holding the DB lock.
- Where a non-`SharedConnection` is intentionally used, hold the matching `runtime._db_lock` across the full synchronous operation. Do not substitute an unrelated lock or assume a test's ordinary `sqlite3.Connection` is serialized.
- Keep transactions short, use conditional updates/unique constraints for state transitions, and recheck row counts. Do not hold a DB lock across interaction responses, file I/O, or Discord calls.
- Audit every `execute`, `executemany`, `executescript`, `commit`, and `rollback` in modified paths. Add synthetic concurrency, rollback, and lock-boundary tests; never use production databases for tests.
