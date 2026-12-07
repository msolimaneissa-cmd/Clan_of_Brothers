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
- Existing shared-game room references now fail closed if matching records are duplicated or not visible in cache; no record is automatically erased or replacement sent in those cases. Existing room creation remains vulnerable to cross-process races and Discord/SQLite interruptions.
- `game_room_identity.py` proposes conservative exact IDs; PUBG Mobile and PUBG: Battlegrounds are separate, while bare PUBG is unresolved. Existing automatic matching in the bot is unchanged. `game_room_reservations.py` and manual migration propose one intent per guild/game with reviewed backfill; they are not integrated into creation or a production database. Existing duplicates must be reviewed first.
- `content_outbox.py`, `content_validation.py` and manual migration propose safe reservation primitives and conservative offline record validation, but are not a publisher or SSRF-safe fetcher. They cannot prove store price, availability, or prevent every duplicate. Source fetching, redirects, size/timeout controls and review flow remain to implement.
- `guild_content_settings.py`, manual migration and `/content_settings` support a draft per-guild destination for one source, forced disabled. They do not implement full source/game/preferences administration, validate channel send permissions, or enable publication.
- Encrypted backup/restore suitable for production, safe updater, full repair preview/approval, live Discord integration, per-guild settings and safe production rollout remain open. No production migration has run.

## Local verification of this branch

- Baseline full unittest: 290 passed. Current branch: 330 passed, inside a chroot and isolated network namespace, with synthetic temporary databases. Sample expected failure logs in test output are mocked scenarios, not production errors.
- Ruff: 816 existing diagnostics before and after, no new diagnostics by relative path/code/message. Further checks and exact commands are in the PR/report. This does not imply complete correctness or live Discord verification.
- Do not run tests against default or frozen production databases. No actual Discord, Bothosting, or live database changes were made.
