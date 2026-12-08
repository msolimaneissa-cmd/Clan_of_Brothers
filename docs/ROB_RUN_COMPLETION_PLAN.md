# ROB RUN Completion Plan

## Purpose

Close the ROB RUN source-sync workflow from the current tested code to a verified staging release, then a separately approved production rollout. Do not combine testing with an unreviewed production migration or live source polling.

## Current facts

- The code and synthetic end-to-end workflow tests are in place. The latest full suite on Python 3.11.2 reported **1,091 passed and 129 subtests passed**, with one existing `audioop` deprecation warning; `ruff check .`, `compileall`, `pip check`, and `git diff --check` passed.
- Source sync is disabled by default. No live source request, Discord operation, or database migration was performed.
- The normalized feed contract is an internal adapter contract, not a verified MetaForge API specification. No exact endpoint or source schema has been supplied.
- The repository now contains **17 SQL migration files**, numbered phases 1–9 and 11–18. There is no phase-10 migration in the inventory. The checksum-ledger startup runner is explicitly opt-in (`AUTO_MIGRATIONS_ENABLED=0` by default), creates a verified backup before startup schema changes to an existing DB, and fails closed on untracked migration objects or checksum/schema drift. No production database was inspected or migrated.
- The first complete ROB RUN feed is now staged as three private baseline candidates; each requires a level-4 human approval before any source data is rendered. Rejection discards an unapproved baseline. The endpoint, source fields, and permission gates remain blank/closed because no official API/JSON contract or permission evidence is present.

## Required inputs before implementation can be closed

1. **Source specification:** exact authorized HTTPS endpoint or official documentation; response example/schema; authentication method if any; expected status/validator behavior; rate limits; canonical page-link host. Supply secrets only through the approved secret store, never in chat or this document.
2. **Permission scope:** no official permission record or exact scope is present in the session/repository. Obtain written confirmation that the source owner permits the endpoint, 12-hour cadence, requested fields, local storage/retention, and publication of reviewer-approved excerpts/links in Discord before configuring or enabling sync.
3. **Staging target:** a disposable database and a non-production Discord guild where channel creation, permissions, tracked cards, and reviewer workflow can be tested. Keep production credentials and databases out of synthetic tests.
4. **Baseline policy:** implemented. The first feed is a private pending baseline candidate; publication requires explicit reviewer approval, and rejection removes the unapproved snapshot.

## Execution sequence and exit criteria

### 1. Freeze the source and permission contract

- Record the endpoint host/path, exact link host, cadence, fields, retention, and display scope in the operational configuration record.
- Compare the real response to the strict normalized feed contract. Do not scrape HTML, infer an endpoint from a sitemap, add query-token authentication, or relax host/DNS/size/time bounds without a separate review.
- If the source schema differs, implement a narrow adapter and synthetic fixtures for its documented response.

**Exit:** the endpoint and permission scope are evidenced, and positive/negative fixtures cover the actual source format.

### 2. Close first-run review behavior

- The initial baseline is implemented as a private pending candidate; no source-derived card content appears before an explicit level-4 reviewer decision.
- An unapproved baseline is hidden by panel factories. A rejection removes the unapproved snapshot; an uncertain edit requires restoration of the tracked card before final rejection.
- Synthetic pytest coverage checks baseline staging, approval attribution, rejection, and unchanged/rejected feed behavior. Staging should still verify the tracked cards and reviewer roles on the disposable guild.

**Exit:** code-level gating is covered locally; staging evidence is still required before any real source configuration.

### 3. Rehearse the migration runner offline, then in staging

- Startup migration is opt-in and remains off by default. When deliberately enabled, it backs up an existing DB first, applies every checked-in phase file (including phase 17 and phase 18) in numeric order with one transaction and checksum receipt per file, and verifies exact applied-object ownership. It does not infer/adopt pre-existing migration objects without a ledger.
- Exercise `AUTO_MIGRATIONS_ENABLED=1` only against a disposable synthetic DB or separately approved Staging copy. Verify the backup predates both application bootstrap and SQL migrations, `schema_migrations` is complete and idempotent, and any backup failure/untracked object/checksum drift aborts before Discord login.
- There is no phase-10 file; inventory validation explicitly accepts the checked-in non-contiguous phases and does not fabricate a missing migration.
- Do not infer production migration state from the repository migration list or from a readiness result on a different database. Production needs a separate backup, inventory review, and explicit maintenance authorization.

**Exit:** synthetic backup/migration/restart tests pass; Staging can be considered only with separate authorization; no production database is read or migrated in this work.

### 4. Exercise the full workflow in staging

- Run one bounded read against the authorized endpoint and verify response size, timeout, DNS, HTTPS, host allowlist, Unicode, hashes, timestamps, and canonical links.
- Test initial baseline handling, a changed feed, an unchanged feed, a stale/malformed/oversized response, a source-host change, and a pending review that becomes stale.
- Test reviewer authorization, approve, reject, stale approval blocking, Discord edit failure after one card succeeds, restore, and explicit retry. Confirm no path sends a duplicate message or edits an untracked/ambiguous message.
- Confirm last-approved content survives source and Discord failures and only the exact tracked cards change after review.

**Exit:** captured staging evidence meets every check above; no production endpoint or guild was used.

### 5. Production readiness and controlled rollout

- Review staging evidence, migration diff, source permission, Discord permissions, retention, backups, and rollback/disable steps with the operator.
- Obtain separate explicit approval for the production migration, channel setup/update, and sync activation. These approvals are independent; staging approval is not production approval.
- During the separately approved maintenance window: back up production, inspect its migration state read-only, resolve all drift, and use the reviewed startup runner only if the operator explicitly sets `AUTO_MIGRATIONS_ENABLED=1` for that maintenance. Otherwise keep it off and follow the separately reviewed migration procedure. Verify readiness before any ROB RUN channel/card action.
- Keep sync disabled during schema/channel checks. Enable the feature and permission gates only after the operator confirms the exact source configuration in the secret store. Verify status and the first review lifecycle, then document how to pause it.

**Exit:** production readiness is verified, the agreed first-run workflow completes, and rollback/disable instructions are documented. Without the separate production authorization, stop after staging.

## Schedule estimate

After the source specification, permission scope, and staging target are available:

- Official source contract/permission review and any required adapter work: **0.5–1.5 working days**, depending on the actual API shape.
- Migration rehearsal and staging workflow: **0.5–1 working day**.
- Production review and rollout window: **about 0.5 working day**, scheduled separately and only with explicit approval.

A reasonable estimate is **2–3 working days of engineering/operator time after prerequisites are supplied**, excluding vendor/permission response time and any unexpected API or database drift. Before the endpoint and staging target are known, a calendar completion date would be guesswork.

## Stop conditions

Stop and leave sync disabled if the endpoint is undocumented, permission scope does not cover the proposed cadence/data/retention/display, DNS returns a non-public destination, the schema or migration differs from the rehearsed proposal, a tracked panel is ambiguous, or any partial Discord edit cannot be confidently restored.
