---
name: discord-python-safety
description: Design and review safe discord.py changes, persistent interactions, SQLite concurrency, and uncertain network outcomes. Use for Discord bot implementation or maintenance.
---

# Discord Python safety

- Inspect the existing implementation and installed library API before editing; preserve channel and role names, existing custom IDs, and role hierarchy.
- Check authorization at execution time, not just in UI; use existing safe View/Modal bases. Default to `AllowedMentions.none()` unless mentions are intentionally required.
- Acknowledge or defer interactions promptly. Do not perform blocking I/O on the event loop; use an appropriate async API or `asyncio.to_thread` for blocking work.
- Discord and SQLite are not one transaction. Never hold a database write transaction over network I/O. Treat an ambiguous send or create as unresolved and do not blindly retry.
- Before recovery or new publication, revalidate references, permissions, candidate identity, and scan completeness. Bounded or visibility-limited scans cannot prove global absence.
- Never automatically delete or move occupied rooms, enable destructive cleanup, deploy, or modify live Discord without explicit authorization. Use synthetic isolated fixtures; do not open frozen evidence.
- Write targeted tests for new behavior. Before merge, run the agreed full suite, compile check, diff check, and compare lint against baseline. Document untested live behavior and rollback risks.
