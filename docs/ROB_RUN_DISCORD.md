# Run (ROB RUN) on Discord

## Channel layout

`/setup` defines a dedicated top-level **Run** category immediately after Gaming (Discord categories cannot be nested). It contains:

- `#📌・Start-ابدأ-هنا` — bilingual overview and source links.
- `#📦・Collections-المجموعات` — collections, required quantities and crate-value reference.
- `#🔎・Database-العناصر` — item database reference; no copied item images.
- `#🗺️・Maps-الخرائط` — interactive maps and gameplay-tool links.
- `#🔄・Updates-التحديثات` — sync status, reviewed change summaries and source links.
- `#💬・Squad-الشات` — member discussion.
- `🔊・Squad-سكواد` — a shared voice room.

Reference channels are read-only for verified members; chat and voice inherit the category's member permissions. No channel is created during development or testing. A server administrator must separately invoke `/setup` to create the resources.

## Commands and local collection catalog

- `/rob sources`, `/rob database`, `/rob maps` — ephemeral source navigation.
- `/rob collections` — browse the local collection snapshot in a private response; optionally pass `search` to find a collection or required item. Select a result for its complete requirements and listed values, then use Previous/Next to browse pages.
- `/rob sync` — checker/schema freshness, last result, failures and pending-review count.
- `/rob review` — level-4 trusted staff review an individual candidate using ephemeral approve/reject actions.

The offline catalog currently contains **31 of the 34** collections in the text extract. The missing rows are Field Ration, SUGI Earrings and MAFFI Earrings; their exact requirements and values are intentionally not guessed. The extract had no confirmed capture date, and MetaForge notes values can change with game updates, so the bot labels the snapshot as non-live and links to the source. Per-item image/page URLs are not mapped to catalog rows, and image reuse permission was not verified; no images are copied or hotlinked. The other source links include MetaForge's item database, maps, heists, shipments, loot spots, workbenches, cargo, weapons, jail-time calculator and roulette.

## Secure checker and source contract

The checker is **disabled by default**. The prior sitemap is only a page index, not evidence of an API/feed or permission to poll; no endpoint is guessed and no MetaForge request is made by the implementation. The code accepts only an explicitly configured HTTPS JSON endpoint on an exact operator-provided hostname. It does not scrape HTML, follow redirects, use environment proxies, accept private DNS answers, or support secrets in URLs.

After a source owner supplies a permitted API/feed and its scope is confirmed, an adapter must expose this strict normalized JSON shape:

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-03T12:00:00Z",
  "sections": [
    {"id": "collections", "title": "Collections", "content": "...", "source_url": "https://approved.example/rob-run/collections"},
    {"id": "database", "title": "Items", "content": "...", "source_url": "https://approved.example/rob-run/database"},
    {"id": "maps", "title": "Maps", "content": "...", "source_url": "https://approved.example/rob-run/maps"}
  ]
}
```

All three section IDs are required exactly once. Timestamps need a timezone and must be no more than 24 hours old. Titles, text, source links, JSON keys and total response size are strictly bounded; source links must use the separately allowed exact HTTPS hostname. A real source with a different schema needs a reviewed adapter change; the sample above is a contract, not a claim that MetaForge currently serves it.

When deliberately provisioned, the checker runs every **12 hours**. Each HTTP request is bounded to **20 seconds** (5-second connect timeout) and **512 KiB**, with JSON/identity encoding only. The **24-hour threshold is a stale-feed and reviewer-escalation limit, not a 24-hour blocking HTTP timeout**. A stale/malformed response records only a bounded error code and leaves every approved snapshot unchanged.

The runtime gates are all required:

```text
ROB_RUN_SYNC_ENABLED=1
ROB_RUN_SOURCE_AUTHORIZED=1
ROB_RUN_SOURCE_URL=https://<authorized-host>/<approved-json-path>
ROB_RUN_SOURCE_HOST=<exact-authorized-host>
ROB_RUN_SOURCE_LINK_HOST=<exact-canonical-page-host>  # optional; defaults to source host
```

The permission flag and allowlists are independent safeguards, not proof of permission. Confirm that the source owner permits the exact endpoint, 12-hour cadence, fields, retention and Discord display before setting them. If authentication, query tokens, another cadence or additional hosts are required, stop and review the design instead of bypassing the bounds.

## Baseline, review, edits and retention

1. The first complete, validated feed creates three private pending baseline candidates. Each shows its bounded content, canonical link, and an explicit initial-baseline warning in `/rob review`; no source-derived text is rendered in a public card before approval.
2. A trusted level-4 reviewer may approve the baseline per section. Its source field is added only to the uniquely tracked bot-owned section card; no update-history card is fabricated for a baseline. Rejecting a baseline clears its unapproved snapshot. Later differences are staged separately, and only reviewer-approved snapshots can appear in cards.
3. A new source version observed while a review is pending marks that candidate stale and blocks approval until a matching scheduled check; no candidate is silently overwritten.
4. A trusted level-4 reviewer can approve or reject through `/rob review`. Approval requires a fresh successful check and edits only the bot-owned, uniquely marked cards already tracked for Collections/Database/Maps and Updates. It never calls `channel.send`, adopts ambiguous messages, or creates duplicate cards.
5. If Discord edits may have partially succeeded, the candidate remains unresolved. An explicit reviewer action can retry the same tracked edits or restore the last approved card before rejecting; the database snapshot commits only after successful edits.
6. Pending reviews are not automatically discarded. Their 24-hour review-due time is an escalation indicator, not an automatic approval/rejection. Resolved candidate bodies are cleared immediately; the current approved section snapshot remains available; audit summaries are retained for at most 90 days and 20 changes per section.

Phase 17 (`migrations/phase17_rob_run_sync.sql`) is included in the checksum-ledger startup runner, but `AUTO_MIGRATIONS_ENABLED=0` by default. When deliberately opted in, an existing database is backed up first and every reviewed phase file is applied atomically in numeric order; missing/untracked legacy objects, drift, or checksum mismatch fail closed. The ROB RUN sync itself never installs schema. No migration, Discord API call, channel creation, publication, or live source request was performed while implementing this workflow.

## Current activation blocker

The implementation has no source URL or API schema yet. Before activation, provide the exact authorized JSON/API link or documentation and confirm the permission scope includes the 12-hour fetch, the requested data fields, 24-hour freshness handling, retention, and displaying reviewed summaries in Discord. Until then, the feature remains off and the existing static MetaForge links continue to work.
