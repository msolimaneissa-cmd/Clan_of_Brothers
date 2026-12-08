# ROB RUN Completion Plan

## Purpose

Close the ROB RUN source-sync workflow from the current tested code to a verified staging release, then a separately approved production rollout. Do not combine testing with an unreviewed production migration or live source polling.

## Current facts

- The code and synthetic end-to-end workflow tests are in place. The latest full suite reported **1,079 passed and 129 subtests passed**; Ruff, `compileall`, `pip check`, and `git diff --check` passed.
- Source sync is disabled by default. No live source request, Discord operation, or database migration was performed.
- The normalized feed contract is an internal adapter contract, not a verified MetaForge API specification. No exact endpoint or source schema has been supplied.
- The repository contains **16 SQL migration files**, numbered phases 1–9 and 11–17. There is no phase-10 migration in the inventory. The new phase-17 ROB RUN migration is a manual proposal. Repository tests do not establish which migrations are installed in any production database.
- Initial source baselines are stored privately and are not rendered in cards. Only a snapshot with an explicit reviewer approval is rendered. Decide whether this is the desired first-run behavior or whether the initial baseline needs its own review/publish flow.

## Required inputs before implementation can be closed

1. **Source specification:** exact authorized HTTPS endpoint or official documentation; response example/schema; authentication method if any; expected status/validator behavior; rate limits; canonical page-link host. Supply secrets only through the approved secret store, never in chat or this document.
2. **Permission scope:** written confirmation that the source owner permits the endpoint, 12-hour cadence, requested fields, local storage/retention, and publication of reviewer-approved excerpts/links in Discord. Existing confirmation of permission is recorded, but these specific limits still need to be matched to the actual authorization.
3. **Staging target:** a disposable database and a non-production Discord guild where channel creation, permissions, tracked cards, and reviewer workflow can be tested. Keep production credentials and databases out of synthetic tests.
4. **First-run publishing decision:** keep the current private-baseline behavior and wait for a later source change to create the first review candidate, or add an explicit human approval step for publishing the initial baseline. Recommended: add an initial-baseline review so the first validated feed can be reviewed and published without waiting for upstream data to change.

## Execution sequence and exit criteria

### 1. Freeze the source and permission contract

- Record the endpoint host/path, exact link host, cadence, fields, retention, and display scope in the operational configuration record.
- Compare the real response to the strict normalized feed contract. Do not scrape HTML, infer an endpoint from a sitemap, add query-token authentication, or relax host/DNS/size/time bounds without a separate review.
- If the source schema differs, implement a narrow adapter and synthetic fixtures for its documented response.

**Exit:** the endpoint and permission scope are evidenced, and positive/negative fixtures cover the actual source format.

### 2. Close first-run review behavior

- Implement the agreed baseline policy. If the recommended approval path is selected, stage an initial baseline candidate and require the same authorized human decision before any card receives source data.
- Verify that an unapproved baseline stays out of all panel factories, previews, setup/update paths, and recovery paths.
- Verify that rejection leaves the static or last-approved card unchanged.

**Exit:** every route that can publish source-derived content is gated by an explicit reviewer decision.

### 3. Rehearse the migration offline, then in staging

- Take a backup of the staging database and record its migration inventory.
- Rehearse the full repository migration sequence on a disposable copy, not only phase 17. Compare observed schema to the proposal; stop on any mismatch or unknown object.
- Apply phase 17 manually to staging only after a separate approval. Confirm `schema_status` reports ready and verify wipe preflight/rollback behavior against synthetic and staging data.
- Do not infer production migration state from the repository migration list or from a readiness result on a different database.

**Exit:** backup/restore is proven, phase 17 is installed only in staging, readiness matches exactly, and no existing data was changed unexpectedly.

### 4. Exercise the full workflow in staging

- Run one bounded read against the authorized endpoint and verify response size, timeout, DNS, HTTPS, host allowlist, Unicode, hashes, timestamps, and canonical links.
- Test initial baseline handling, a changed feed, an unchanged feed, a stale/malformed/oversized response, a source-host change, and a pending review that becomes stale.
- Test reviewer authorization, approve, reject, stale approval blocking, Discord edit failure after one card succeeds, restore, and explicit retry. Confirm no path sends a duplicate message or edits an untracked/ambiguous message.
- Confirm last-approved content survives source and Discord failures and only the exact tracked cards change after review.

**Exit:** captured staging evidence meets every check above; no production endpoint or guild was used.

### 5. Production readiness and controlled rollout

- Review staging evidence, migration diff, source permission, Discord permissions, retention, backups, and rollback/disable steps with the operator.
- Obtain separate explicit approval for the production migration, channel setup/update, and sync activation. These approvals are independent; staging approval is not production approval.
- During the approved maintenance window: back up production, inspect its migration state read-only, resolve any drift, manually apply the approved migration, verify readiness, and provision/update the ROB RUN channels/cards only as authorized.
- Keep sync disabled during schema/channel checks. Enable the feature and permission gates only after the operator confirms the exact source configuration in the secret store. Verify status and the first review lifecycle, then document how to pause it.

**Exit:** production readiness is verified, the agreed first-run workflow completes, and rollback/disable instructions are documented. Without the separate production authorization, stop after staging.

## Schedule estimate

After the source specification, permission scope, and staging target are available:

- Contract/adapter and baseline-review adjustment: **0.5–1.5 working days**, depending on the actual API shape.
- Migration rehearsal and staging workflow: **0.5–1 working day**.
- Production review and rollout window: **about 0.5 working day**, scheduled separately and only with explicit approval.

A reasonable estimate is **2–3 working days of engineering/operator time after prerequisites are supplied**, excluding vendor/permission response time and any unexpected API or database drift. Before the endpoint and staging target are known, a calendar completion date would be guesswork.

## Stop conditions

Stop and leave sync disabled if the endpoint is undocumented, permission scope does not cover the proposed cadence/data/retention/display, DNS returns a non-public destination, the schema or migration differs from the rehearsed proposal, a tracked panel is ambiguous, or any partial Discord edit cannot be confidently restored.
