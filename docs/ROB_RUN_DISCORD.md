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
- `/rob api endpoint:<choice> [search]` — on-demand raw JSON from documented ROB RUN API endpoints, with a private pager and visible source attribution.
- `/rob collections` — browse the local collection snapshot in a private response; optionally pass `search` to find a collection or required item. Select a result for its complete requirements and listed values, then use Previous/Next to browse pages.
- `/rob sync` — status for the separate, disabled-by-default normalized-feed checker and pending-review queue.
- `/rob review` — level-4 trusted staff review an individual candidate using ephemeral approve/reject actions.

The offline catalog currently contains **31 of the 34** collections in the text extract. The missing rows are Field Ration, SUGI Earrings and MAFFI Earrings; their exact requirements and values are intentionally not guessed. The extract had no confirmed capture date, and MetaForge notes values can change with game updates, so the bot labels the snapshot as non-live and links to the source. Per-item image/page URLs are not mapped to catalog rows, and image reuse permission was not verified; no images are copied or hotlinked. The other source links include MetaForge's item database, maps, heists, shipments, loot spots, workbenches, cargo, weapons, jail-time calculator and roulette.

## Documented MetaForge API and on-demand access

The supplied [API Access page](https://metaforge.app/api-access) documents the Free tier for bots and community projects: no sign-up or API key, a limit of **20 requests per minute per IP**, and required visible attribution linking to MetaForge or the game page wherever data appears. The client identifies itself with `User-Agent: Clan of Brothers Discord Bot`, sends no `X-API-Key`, and includes a visible MetaForge link in every API response.

Use `/rob api endpoint:<choice>` for the documented ROB RUN routes. Available choices are `players`, `servers`, `server-history` (requires `region` and `server_id` copied from `/servers`), `items`, `weapons`, `heists`, `shipments` and `realm`. An optional `search` filters matching JSON lines; without it, the raw JSON is split into private, paginated Discord responses. This intentionally does not assume a response envelope, field names or image property because the API page does not define a schema. The base is `https://metaforge.app`; the client maps only these documented paths:

```text
GET /api/rob-run/players
GET /api/rob-run/servers
GET /api/rob-run/servers/{region}/{id}/history
GET /api/rob-run/items
GET /api/rob-run/weapons
GET /api/rob-run/heists
GET /api/rob-run/shipments
GET /api/rob-run/realm
```

Requests happen only when a member invokes the command; there is no API polling task or database write. The client caches player/server status for **5 minutes**, server history for **15 minutes**, and game reference endpoints for **12 hours**. Its in-process limit is **15 requests per rolling minute**, below the documented Free ceiling; this bound is for the single bot process and would need a shared limiter if multiple replicas share one public IP. On HTTP 429 it honors `Retry-After` and does not retry. It may show a clearly marked stale cache for up to **30 minutes** for live status/history or **48 hours** for reference data after a fetch failure.

Requests use HTTPS to the fixed `metaforge.app` host, validate public DNS answers, reject redirects and proxy settings, request identity encoding, require JSON, enforce a **20-second** total timeout and **512 KiB** response cap. No API key or user-controlled URL is accepted. The response is displayed as escaped JSON; URLs inside the payload are not automatically fetched or hotlinked as images.

**The documented ROB RUN API has no collections endpoint and the page provides no item/image schema.** `/rob collections` therefore continues to use the explicitly partial 31/34 offline snapshot; API responses do not silently replace collection values. Structured item cards or image rendering must wait until the actual JSON shape and image URLs can be verified. The API documentation lists map endpoints generally, but does not list a ROB RUN map route, so the existing reviewed map page links remain in use rather than guessing a path.

## Separate normalized review-feed pipeline

`/rob sync` and `/rob review` are a different, background reviewed-feed system. They remain **disabled by default**; the documented raw API endpoints do not promise the repository's normalized three-section feed or include a collections route. No normalized response contract is inferred from the raw API. If a separately authorized feed is later configured, its adapter must expose this strict internal JSON shape (example only; not a MetaForge schema):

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

These gates apply only to the separate normalized feed, not the documented on-demand MetaForge API. For that external feed, the permission flag and allowlists are independent safeguards, not proof of permission: confirm its exact endpoint, cadence, fields, retention and Discord display scope before setting them. If authentication, query tokens, another cadence or additional hosts are required, stop and review the design instead of bypassing the bounds.

## Baseline, review, edits and retention

1. The first complete, validated feed creates three private pending baseline candidates. Each shows its bounded content, canonical link, and an explicit initial-baseline warning in `/rob review`; no source-derived text is rendered in a public card before approval.
2. A trusted level-4 reviewer may approve the baseline per section. Its source field is added only to the uniquely tracked bot-owned section card; no update-history card is fabricated for a baseline. Rejecting a baseline clears its unapproved snapshot. Later differences are staged separately, and only reviewer-approved snapshots can appear in cards.
3. A new source version observed while a review is pending marks that candidate stale and blocks approval until a matching scheduled check; no candidate is silently overwritten.
4. A trusted level-4 reviewer can approve or reject through `/rob review`. Approval requires a fresh successful check and edits only the bot-owned, uniquely marked cards already tracked for Collections/Database/Maps and Updates. It never calls `channel.send`, adopts ambiguous messages, or creates duplicate cards.
5. If Discord edits may have partially succeeded, the candidate remains unresolved. An explicit reviewer action can retry the same tracked edits or restore the last approved card before rejecting; the database snapshot commits only after successful edits.
6. Pending reviews are not automatically discarded. Their 24-hour review-due time is an escalation indicator, not an automatic approval/rejection. Resolved candidate bodies are cleared immediately; the current approved section snapshot remains available; audit summaries are retained for at most 90 days and 20 changes per section.

Phase 17 (`migrations/phase17_rob_run_sync.sql`) is included in the checksum-ledger startup runner, but `AUTO_MIGRATIONS_ENABLED=0` by default. When deliberately opted in, an existing database is backed up first and every reviewed phase file is applied atomically in numeric order; missing/untracked legacy objects, drift, or checksum mismatch fail closed. The ROB RUN sync itself never installs schema. No migration, Discord API call, channel creation, publication, or live source request was performed while implementing this workflow.

## Remaining source-specific limits

The API routes and Free-use terms are now documented and implemented as on-demand, cached raw-JSON access. Remaining gaps are the response schema (the page says JSON but supplies no examples), a collections endpoint (none is listed for ROB RUN), and verified image fields/reuse mapping. These gaps do not block `/rob api`, but they prevent replacing the partial collections snapshot or safely rendering item images/cards. No live MetaForge request, channel setup, Discord publication, or database migration was performed during implementation; verify the command against a staging guild and a real API response before relying on particular fields.
