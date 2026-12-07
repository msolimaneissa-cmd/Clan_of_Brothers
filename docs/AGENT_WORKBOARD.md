# Project workboard and handoff

This is a concise handoff, not a complete memory. Verify claims against the current code and user instructions. Never include secrets, personal identifiers, production database contents, or forensic data.

## Safety

- No production Discord/hosting changes, production migrations, destructive cleanup, or PR merge without explicit authorization. Do not inspect or modify frozen database incident evidence.
- Preserve role/channel names, custom IDs, role hierarchy, existing features, and the bidi formatter. Check authorization at execution time.
- Discord and SQLite are not one transaction. An unknown send/create outcome requires human review; never blindly repeat it.
- Run the full suite in isolation with synthetic databases, compare lint to baseline, compile, and check diffs before a merge. Do not treat mocks as live verification.

## Verified context

- PR #55 was merged to main; its panel search remains bounded by visibility/history and has not been tested against real Discord. Panel publication was disabled by default.
- The repository's earlier production state and version are unknown. `/wipe` is destructive; `/setup` and `/update pending/full_repair` mutate resources and are not previews. See `docs/SERVER_UPGRADE_PLAN.md` and `docs/SERVER_EXPECTED_INVENTORY.md`.
- The legacy free-game task and automatic dynamic-room cleanup **may still be running in the deployed version**. The draft changes in this branch do not alter production.

## Branch work and limitations

- `/update preview_structure` and `preview_gateway` compare limited cached roles/channels/permissions read-only. They do not prove Discord state, compare every permission or cover all dynamic resources. `/game_room_audit` and `/streamer_audit` provide bounded read-only database/cache summaries, not complete inventories or authorization for repairs.
- Automatic temp-voice/smart/game room cleanup and legacy free-game publishing are disabled in this branch. Manual deletion and unrelated cleanup paths remain; uncollected empty rooms may accumulate. Not verified on Discord or deployed.
- Existing shared-game room references now fail closed if matching records are duplicated or not visible in cache; no record is automatically erased or replacement sent in those cases. The default legacy room-creation path remains vulnerable to cross-process races and Discord/SQLite interruptions; a reservation-backed path is present but disabled for staging.
- `game_room_identity.py` proposes conservative exact IDs; PUBG Mobile and PUBG: Battlegrounds are separate, while bare PUBG is unresolved. Existing automatic matching in the bot is unchanged. `game_room_reservations.py` and manual migration propose one intent per guild/game with reviewed backfill; a guarded creation path is integrated but hard-disabled and has not been tested against Discord or a production database. Existing duplicates must be reviewed first.
- `content_outbox.py`, `content_validation.py` and manual migration propose reservation primitives and conservative offline record validation. `safe_source_fetch.py` is a fixed-endpoint read-only fetcher with public-address-only DNS, no redirects/proxies/compression, body/item limits and timeouts; `/content_preview` reports candidate counts without publishing. `content_sync.py` is an unwired tracked-message edit primitive. None proves store price or availability or guarantees no duplicates. No real network or Discord integration has been verified; publishing and reconciliation remain unfinished.
- `guild_content_settings.py`, manual migration and `/content_settings` support draft per-guild destinations for GamerPower and Steam CS2, forced disabled. Draft per-guild game selections are also available; only the opt-in selected-only CS2 news preview uses them, and neither component drives a publisher. They do not implement full source/game/preferences administration or enable publication; the later branch follow-up adds cached channel permission checks.
- Encrypted backup/restore suitable for production, safe updater, full repair preview/approval, live Discord integration, per-guild settings and safe production rollout remain open. No production migration has run.

## Local verification of this branch

- Baseline full unittest: 290 passed. Current branch: 465 passed, inside a chroot and isolated network namespace, with synthetic temporary databases. Sample expected failure logs in test output are mocked scenarios, not production errors.
- Ruff for this increment: 803 → 803 diagnostics, no new diagnostics by relative path/code/message. Further checks and exact commands are in the PR/report. This does not imply complete correctness or live Discord verification.
- Do not run tests against default or frozen production databases. No actual Discord, Bothosting, or live database changes were made.

## Latest source-preview increment

The fixed GamerPower endpoint has no arbitrary URL input and rejects non-public DNS answers, redirect responses, compressed/oversized bodies and unexpected content. Tests mock DNS and HTTP; no actual source call or live Discord test was performed. The exact-host store URL policy does not prove that a destination is safe after browser redirects or that an offer is actually free. Existing legacy publication remains disabled in this branch; no changes to the hosted bot.

## Room-ledger review increment

`/game_room_prepare` previews up to 12 known, unique historical room records from SQLite and cached voice channels. Unknown/duplicate records, an absent schema or an existing reservation block review. A separate `_SafeView` rechecks the requesting administrator, cache and snapshot before an atomic transaction, but `_GAME_ROOM_BACKFILL_ENABLED` is hard-disabled until separately authorized integration/staging. It changes only a ledger, never channels; it does not resolve duplicate groups or prove room occupancy. A later reservation-backed creation path is wired but disabled by default; the legacy path does not enforce cross-process uniqueness. No production migration has run. Tests include changed snapshots, unauthorized clicks, concurrent commits and injected SQLite rollback.

## Shared channel conflict checks

The room audit now reports channel references repeated across records, including unknown game names, within its bounded snapshot. Historical backfill refuses repeated channel IDs; the reservation record transition checks conflicts inside `BEGIN IMMEDIATE`, even without the proposed index. The manual migration now proposes a unique partial `(guild_id, channel_id)` index for defense in depth. Creating it against conflicting existing data fails and requires review; no migration was applied. A cached snapshot is not proof of real Discord state and the reservation-backed creation path remains disabled by default.

## Content outbox shared-message conflict checks

The DB-only outbox refuses to mark two distinct intents as sent with the same message within a guild, checking within `BEGIN IMMEDIATE` even on an older schema without the proposed index. The tracked-message editing primitive uses a snapshot check that refuses already-conflicting references, including before the edit. A proposed partial unique index provides additional DB protection but fails on existing conflicts, which need manual review. Neither mechanism is wired to a live publisher; SQLite and Discord still cannot be made atomic, and concurrent changes after the final check remain possible. No migration or live source/Discord call was performed.

## Streamer sync fail-closed guards

Streamer synchronization rejects malformed, duplicate-key, unknown-platform or invalid-handle metadata rather than interpreting it as an empty platform list. Missing cached recorded categories or channels now block the sync before a replacement is created. Automatic retirement/archive of old creator channels and deletion of the old category in this particular sync are disabled; when deferred, old summary references are retained and reported for review. Ordinary sync can still create/edit channels and permissions, and other paths may have independent behavior: this is not a comprehensive repair plan or a guarantee of complete cache visibility. Tested with mocks and synthetic DB only; the deployed bot is unchanged.

## Streamer channel identity collision guards

Creator sync refuses duplicate target category names and categories recorded to a different creator. It no longer adopts an unmarked channel merely by name, and refuses duplicate or partial marker matches, conflicting recorded markers and channel references belonging to another creator (including legacy summary references). A unique exact marker may still be adopted: topic text is not cryptographic proof, cache visibility is incomplete, and existing recorded channels remain trusted subject to conflict checks. Different parts of one sync may already have changed when a later platform conflict is found; SQLite and Discord are not atomic and races are still possible. No real Discord testing or deployment was done.

## Streamer read-only drift summary

`/streamer_audit` additionally counts shared category references, visible active channels outside their recorded creator category, expected active platform/kind mappings absent from the sample, and active mappings unexpected from valid platform metadata. Invalid creator metadata is excluded from expected/unexpected classification; orphans remain counted separately. A truncated DB snapshot can distort missing and orphan counts; channel/category comparisons use cache only and do not verify permissions, ownership, membership, or Discord history. The command reports counts only, without handles, and performs no repair.

## Read-only content outbox audit

`/content_audit` provides ephemeral staff-only aggregate counts of valid reserved, unknown and sent intents, invalid records and repeated message references within a bounded read-only SQLite snapshot. It never returns identifiers, source item text, nonce or channel references, and never contacts Discord, retries, reconciles or modifies data. Missing database/schema produces an unavailable response. A truncated snapshot may omit conflicts and counts cannot prove message existence, ownership, absence of duplicates, or safe retry. The proposed outbox is not wired to publication and no production migration ran.

## Offline encrypted backup prototype

`encrypted_backup.py` is a standalone, unwired, optional AES-256-GCM SQLite snapshot prototype, with `requirements-backup.txt`; the bot never invokes it. The caller must provide an externally managed 32-byte key and explicit paths. It uses SQLite backup to memory, changes WAL-format header bytes on a completed memory snapshot into rollback-journal format when needed, verifies `integrity_check`, encrypts with a random nonce, writes exclusively to a new mode-0600 file and authenticates/checks the file after writing. Restore authenticates and checks before creating a new **plaintext** file; no overwrites. It refuses existing SQLite sidecars, but that check can race, so a private quiescent destination is required. Tests ran only on synthetic WAL/non-WAL databases, wrong keys, corruption, symlinks/FIFOs, and existing destinations. Failed writes may leave new partial artifacts; read-only SQLite can have filesystem side effects depending on WAL and SQLite runtime; sensitive material exists in memory and may reach swap/caches. This is not production-ready: safe key custody/recovery, directory durability, bounded backup time/memory under concurrent writers, portability, operational restore drills and external security review remain unresolved. Never point it at frozen incident evidence or a real DB without explicit authorization and a verified plan. The old unencrypted scheduled backup remains disabled.

## Backup prototype: separate key file and restore read-back

The unwired prototype can now create an exclusive random binary key file and load it only when POSIX checks show an owner-readable, owner-only, single-link regular file owned by the current user; symlinks, FIFOs, extra hardlinks, invalid lengths and insecure modes are refused. The key file is **not encrypted** and this is not a key vault: callers must keep it in separately protected storage, control its parent directory and provision an independent recovery strategy. Key path separation from backups, ACLs, snapshots, same-user access, key rotation and storage durability are not guaranteed. Restore now reads back and verifies the new plaintext output after writing; failures leave new artifacts for manual review. A private quiescent destination remains necessary, and the prototype remains unapproved for production or frozen evidence.

## Consolidated room safety and backup follow-through

The opt-in `_GAME_ROOM_RESERVATIONS_ENABLED` path checks known identity, requires historical room records and recorded reservations to agree in a SQLite write transaction, reserves before calling Discord and atomically inserts the room record plus the recorded reservation after a successful response. It is **disabled by default**; synthetic end-to-end tests and mock Discord simulate success, missing schema, contention, rollback and uncertain create/retry. A reserved result is never auto-released. Old bot processes, untracked Discord rooms, manual deletion, game-name changes and Discord/SQLite races still require a migration/reconciliation plan; this is not a live uniqueness guarantee.

Manual smart-room deletion now refuses mismatched, unavailable or extra channels, never deletes an untracked extra, and deletes the DB record only after all tracked Discord deletes succeed; failure or partial effects require review. Game-room deletion likewise retains the record on missing cache or Discord deletion failure and reports uncertain DB outcomes. Neither guarantees atomicity; SQLite failure after Discord success can leave the outcome uncertain, and cached channel membership can race. Auto cleanup remains disabled in this branch and other deletion paths are not covered.

The encrypted backup prototype checks progress against a deadline and snapshot size while copying pages, but SQLite open/locks, memory growth, OS behavior and filesystem durability are not comprehensively bounded; no production readiness is claimed. See `docs/DELIVERY_STATUS.md` for the numbered inventory, remaining work and approval-gated rollout.

## Read-only news preview and draft game settings

`/news_preview` fetches one fixed public Steam Web API endpoint for CS2 when explicitly invoked, using a host-pinned public-only resolver, no redirect/proxy/decompression, timeouts and bounded JSON, including duplicate-key rejection. It returns candidate counts only and skips external links, unknown or future dates, old news and invalid game IDs. Steam aggregates third-party feeds, so this does **not** establish publisher authorship or truth, nor final redirect safety; no live Steam source or Discord was contacted during testing. Public endpoint shape and parameters are documented by Valve at https://partner.steamgames.com/doc/webapi/ISteamNews and the response example at https://partner.steamgames.com/doc/webapi_overview/responses. The preview does not publish or persist articles.

`/content_settings` supports separate disabled destinations for the two fixed sources and clearing one destination. `/content_game` stores a draft per-guild selection by exact stable ID via manual `phase5_content_game_preferences.sql`; it does not enable publishing, and can optionally gate only the manual CS2 news preview; missing schema fails safely. These are not complete source/game/member-preference management. All commands remain staff-restricted and all new tests used mocks and synthetic databases; no migration ran on production.

## Game-preference listing and optional CS2 preview gate

`/content_games` lists selected stable IDs for the guild, in an ephemeral read-only response; malformed or unexpected records cause a safe error instead of being hidden. `/news_preview selected_only:true` reads the CS2 preference before calling the source and skips the network if it is unselected or the preference cannot be read. This is an optional manual preview gate, not publication or a guarantee against a preference changing during the request. Other games and offer previews are not filtered. All tests use synthetic DBs and mocked network.

## Guard room game identity while reservation mode is enabled

Automatic presence updates and the manual detect-game action now refuse to alter the game identity when the optional reservation-backed mode is enabled, unless the old and new names resolve to the same known ID and the recorded ledger still points to that room. Missing or mismatched schema/ledger fails closed, and the default-disabled mode retains prior behavior. This reduces a specific drift path but does not make SQLite and Discord atomic, update older processes, or implement moving a reservation between different games. Tests are synthetic and Discord is mocked.

## Room reservation ledger read-only audit

`/game_room_intents` compares bounded room and reservation records within one SQLite read snapshot, returning counts for pending, unknown, recorded, invalid, unresolved, duplicate, untracked and stale candidates. It neither reads Discord nor changes/releases reservations or rooms. A truncated sample can produce misleading comparison counts; unknown game names are counted as unresolved and not reconciled. A missing DB/schema fails closed; the report does not prove channel ownership, absence or a safe retry. Tests use synthetic data and mocked interactions.

## Optional game-room owner and capacity reservation

The disabled reservation-backed creation path now atomically reserves a per-owner lock alongside the per-game intent, checks existing per-owner room count and guild capacity including pending intents, and validates both records before recording a new room. The owner lock is released only in the same SQLite transaction that records the created room; unknown outcomes remain locked for manual review. Orphan/missing/invalid locks block creation and backfill, and `/game_room_intents` reports bounded aggregate owner-lock discrepancies. The separate owner table is a manual migration proposal; earlier deployments lacking it fail closed. An older bot process, legacy mode, human Discord actions, in-flight requests and DB/Discord separation are not protected by this mechanism. No live Discord, migration or production verification occurred.

## One-command overview

`/update review_all` independently aggregates bounded structure, gateway permissions, tracked panel, room and streamer checks, identifies unavailable sections and truncated samples, and links to detailed previews. It makes no repairs. `/update panels_diff` remains the separate tracked-only mutation; unmanaged panel candidates require manual audit/recovery. These checks do not discover every historic message, prove Discord state, or enable disabled publishing, migrations, updater or cleanup. User plans to test on their own server, but no real server was contacted. Automatic deletion remains disabled without explicitly approved integration testing.

## Follow-up: overview of unresolved intents

`/update review_all` also aggregates optional game-room reservation and content outbox audits, reporting unavailable schemas and bounded/truncated snapshots independently. Counts are overlapping indicators, not unique resources or a Discord reconciliation; no retry, migration or publication is performed. Synthetic isolated tests only; no server or database from production was accessed.

## Synthetic migration and security follow-up

Five proposed SQL migrations were exercised together against a temporary synthetic database using explicit transactions, with separately encrypted pre/post backups and independent restores. Duplicate room/channel and outbox/message indexes fail on conflicting fixtures without deleting existing rows. This is not an automated production runner; `IF NOT EXISTS` does not validate an existing schema. Backups remain an offline prototype with previously documented operational limitations.

The GitHub Dependabot repository alerts endpoint returned HTTP 403, so individual repository alerts remain unverified. GitHub's public advisory API returned six advisories for optional cryptography 46.0.5 and none for 50.0.2 under the same query. The optional pin was updated and the synthetic suite rerun; the deployed environment and actual alert closure are unknown.

## Proposed migration schema preview

`/update preview_schema` and `review_all` now report absent, text-matching, and differing proposed table/index definitions. The reference is constructed in memory from the five SQL proposals; the target is opened SQLite read-only and never altered. Comparison is intentionally conservative, not a semantic compatibility check; matching definitions do not check existing rows or authorize migration. Case-variant names are reported for review rather than missing. SQLite read-only access may still interact with WAL/SHM; never run on frozen evidence. Tests use synthetic fixtures only.

## Offline migration rehearsal and settings guards

`migration_rehearsal.rehearse` takes a bounded read-only SQLite snapshot into memory and tries all proposals in one transaction only on that snapshot, checks integrity and exact reference schema, and accepts existing proposed objects only if their exact schema matches. It never emits a migrated database or applies changes to the source. Limits are best-effort; SQLite may touch WAL/SHM, and sensitive data may reach RAM/swap/temp; never use on frozen evidence and use only approved isolated copies. No production, Discord, or network tests. Corrupt or duplicate content setting/game preference rows now fail closed even on older unconstrained schemas. Content publication and cleanup are still disabled.

## Offline backup interface and content input hardening

`backup_cli.py` exposes key generation, encrypted snapshot, authenticated verification without restoration, and restore to a new plaintext file. The CLI does not connect to Discord or run automatically. Tested using subprocesses and synthetic data only; no operational/key-management approval or production readiness claim. See `docs/OFFLINE_BACKUP_GUIDE.md` for hazards. Offer titles containing control or invisible format characters are rejected before normalization; this does not validate prices or final URLs and publishing stays disabled.

## Partial-schema migration rehearsal and panel counts

The offline in-memory rehearsal can now handle previously installed matching proposal objects, while rejecting different definitions and duplicate rows that prevent a missing unique index. Nothing is applied to the source. `/update panels_diff` no longer counts untracked role panels as unchanged. Tests use only synthetic SQLite and mocks; no claim of production verification.

## Local end-to-end operational drill

`tests/test_operational_drill.py` runs standalone CLI subprocesses against an isolated synthetic SQLite WAL writer, captures and restores a point-in-time encrypted backup, rehearses migrations in memory, then creates an outbox only on the disposable restored fixture. A subprocess writes a simulated-send receipt and exits before recording the result; a fresh process is refused a duplicate reservation. Wrong-key and tampering cases fail before a restore is created. Two operational drill scenarios passed and the complete suite passed 497 tests in the chroot/network namespace, SQLite 3.40.1, discord.py 2.7.1, cryptography 50.0.2. The receipt is a local simulation, not Discord; this does not validate host persistence, key custody, production data, real sends, power-loss durability, or approve production use.

## Auto-updater diagnosis and status

The merged code explicitly disables `_AUTO_UPDATER_ENABLED`; if deployed, that explains why its periodic updates and restart notification do not run. The actual hosted version remains unknown. The legacy updater whitelist omits newer root Python modules and cannot safely install the current project; a conservative tree guard now aborts when unhandled root Python blobs are present. It does not repair an old updater on the host, check all required assets/migrations/dependencies, or make updater activation safe. `/update updater_status` reports runtime flags and a validated saved SHA as an unverified hint, without network, writes or credential output; it requires deployment to become available. The updater remains disabled and the first installation must not rely on an older updater.

## Isolated critical-bug follow-up (earlier snapshot; superseded by next section)

- Checked the claimed `game_room_ledger_reviews` mismatch against the current tree: that name is absent from the Python module and repository migrations. `_ensure_reviewed` compares historical rooms with `game_room_reservations`, rather than querying a review table. No unused speculative table was added. A new synthetic test applies every `migrations/*.sql`, constructs the legacy `game_rooms` table (the proposals do not create it), and exercises preview, backfill, reservation, record and audit. This does not establish compatibility with an existing production schema.
- `content_outbox.audit` counts duplicate positive integer message references for the whole guild in the same SQLite snapshot, while state/validity counts remain a bounded sample and the truncation flag still applies. This full aggregation can cost more on large databases; no large-production performance measurement was performed.
- Added an unwired `release_known_unsent` primitive for a matching nonce and `reserved` intent only, under `BEGIN IMMEDIATE`. Caller must establish authorization, prove that no send happened and no request remains in flight. Unknown sends/timeouts/crashes are deliberately not released or retried, because Discord outcome may be ambiguous. This is not an automated retry mechanism, and no publisher uses it.
- Offer validation strips LRM, RLM, LRI, RLI and PDI (produced by the existing formatter); dangerous overrides, other format characters and control characters remain rejected. The formatter itself was not changed.
- Existing `content_game_preferences` calls in `bot.py` were checked: configure, read and list calls occur through `asyncio.to_thread`. No claim is made about other synchronous database calls.
- Remaining critical work: `/gift` is still non-atomic and lacks idempotency; do not treat it as safe under concurrent/failing operations. The new outbox primitive is not wired and uncertain intents still require review. A channel created before a failed `record_created` remains unresolved and owner lock persists: never auto-release or delete without separately verifying Discord and authorization. Channel permission validation and schema comparison normalization remain undone.
- Remaining architecture/configuration: extract commands into Cogs and dependency-injected DB services, replace silent exception handling, configure owner/guild IDs safely, explicitly pin aiohttp, validate manual migration documentation, and plan/test end-to-end feature-flag rollout. Existing README is present but not fully updated for these proposed steps. No runtime flags were enabled: automatic updater, room cleanup, new panel publication, legacy free-game publisher and legacy plaintext backup remain disabled; reservation-backed creation remains disabled. New modules and test coverage do not prove production readiness. Avoid unreviewed live use of `/gift`.
- Verification: isolated network namespace and chroot, Python 3.11, disposable databases and all migrations on synthetic fixtures; `python -m pytest -q -p no:cacheprovider`: 516 passed, 115 subtests passed, one Python 3.11 audioop deprecation warning. `ruff check` and compile/diff checks run on changed Python files. No Discord, production database, hosting, staging, deployment or PR merge.

## PR #61 critical fixes follow-up (not merged)

- `/gift` uses `db/gifts.py` on a separate SQLite connection inside `asyncio.to_thread` and `BEGIN IMMEDIATE`; balance, daily limit, sender deduction, recipient total/month/week credit, daily aggregate and interaction receipt commit together. Same interaction replay does not credit twice; another interaction is a new transfer. No network is held under the transaction. A lost response/commit outcome requires review rather than a blind new request. Level-role updates and DMs are after commit and can fail independently. Legacy XP update paths still use a separate read/modify/write pattern and have not been made safe against concurrent operations from another thread/process; do not claim universal XP isolation.
- `migrations/phase6_gift_transfers.sql` is a manual proposal and is included in schema readiness/rehearsal. It is NOT automatically applied: `/gift` fails closed if the receipt table is missing, including on a fresh boot with no manual migration. No production migration or backup was executed. SQLite `IF NOT EXISTS` is not schema validation. Check proposed schema and data and independently verify a restorable backup before any approved real migration.
- Room recovery: `record_created` accepts the same nonce in reserved/unknown after the caller externally verifies the created channel and room identity. `release_after_verified_absence` atomically releases owner and intent only after an authorized operator independently verifies no channel and no creation in flight. It performs no Discord deletion or presence check and is not wired to a command. A failed database, inaccessible Discord, stale cache, ambiguous outcome, crash or missing authorization can still leave the lock for manual review; no guarantee of automatic unlock or atomic Discord/SQLite. Automatic deletion and reservation mode remain disabled.
- `/content_settings set_channel` fails closed unless cached bot permissions include view, send and embeds for the local channel. This is a point-in-time check, not proof of future permissions or successful delivery; DB primitive itself does not contact Discord. Schema preview compares normalized unquoted ASCII SQL tokens while preserving quoted literals/identifiers; this is not semantic equivalence. Offline rehearsal intentionally remains stricter about exact SQL.
- Dotenv loader and outgoing UI formatting now log known property/file errors instead of swallowing broad exceptions in those helpers; other legacy catches remain. `aiohttp==3.14.5` was added explicitly; Python 3.12 installation and live hosting are unverified. README and changelog updated; no large Cog extraction on this PR.
- Final local test command: `python -m pytest -q -p no:cacheprovider` in network-isolated chroot with copied source and disposable DB paths, Python 3.11: 528 passed, 115 subtests passed, one dependency deprecation warning. No live Discord, production DB or Bothosting operations. Tests import bot and initialize a synthetic DB during collection: import-time DB initialization remains an architectural limitation, not a production-safe test procedure.
- Ruff: zero for new `db/gifts.py`, `tests/test_critical_fixes.py`, and modified isolated small modules; full repository 798 baseline to 777, no new normalized diagnostics. `ruff check` on all modified Python files still reports 770 existing diagnostics, predominantly legacy `bot.py`, `features.py`, and `config.py`. Zero warnings in every modified file is NOT achieved; broad suppression or unreviewed rewrites were avoided. Syntax and diff checked. Automatic updater, room cleanup, reservation mode, new panel publication, old free-game publisher and plaintext backup remain disabled.
- Before merge: review SQLite interaction with all legacy XP writers, deploy/schema migration and rollback plan, unknown-outcome and room recovery procedures, role-side-effect failures, permissions race, historical Ruff debt, and test on Python 3.12. Never enable automatic destructive cleanup without separately approved integration testing. No PR merge authorized in this request.
