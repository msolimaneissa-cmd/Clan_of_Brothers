---
name: sqlite-schema-and-state-machines
description: Review SQLite schemas, migrations, concurrency, and durable state-machine recovery. Use when adding or changing persistent state.
---

# SQLite schema and state machines

1. **Schema agreement is mandatory.** Every table and column referenced by Python must match `migrations/*.sql` and `migration_readiness.py`. Test the entire applicable migration chain against an empty, disposable SQLite database from scratch, then exercise the actual Python queries. Verify constraints, defaults and indexes as well as names. Existing legacy runtime-created tables are a known gap: identify and resolve or explicitly report discrepancies; do not claim full coverage or run a production migration implicitly.
2. **Recovery is mandatory.** Every reservation or outbox state machine must define explicit failure and release/TTL recovery paths, including crash, timeout, concurrent workers, stale snapshots and ambiguous external outcomes. A lease expiry or cache miss alone never proves that an external operation did not complete or is not still in flight. Unsafe or ambiguous cases must remain locked for a documented, authorized reconciliation procedure; never blindly expire and resend/create.
3. Acquire an appropriate write transaction before checking state, use conditional transitions and idempotency keys, and test concurrency, rollback, missing/mismatched schema and process interruption. Keep Discord/network calls outside SQLite write transactions. Do not infer distributed atomicity.
4. Migrations are proposals until explicitly authorized. Use synthetic fixtures, a verified restorable backup and rehearsal; never open or alter frozen incident evidence or a production database during tests.
