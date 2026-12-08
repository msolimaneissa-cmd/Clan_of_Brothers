---
name: discord-persistent-view-registry
description: Keep persistent discord.py component IDs unique and every restart-safe view registered.
---

# Discord persistent-view registry

- Persistent views must use `timeout=None`, have a stable and unique set of non-empty `custom_id` values, and be registered during `setup_hook`.
- No `custom_id` may be registered by more than one persistent view in the same bot registry. When multiple legacy messages need the same handler IDs, register one universal recovery view that contains each ID once; message-specific views may retain their existing layouts.
- Keep one explicit registration manifest used by `setup_hook`. Tests must compare its instantiated views with the actual `setup_hook` registrations and fail on missing or duplicate IDs.
- Recheck authorization in every callback. Server-only actions must guard `interaction.guild is None` before guild-dependent reads or writes.
- Do not use `channel.topic` as the sole source of critical ticket identity or lifecycle state. Prefer durable channel-keyed state; for legacy channels, use another independent signal such as one unique private-member overwrite, and accept a topic only when it agrees. Use validated topic parsing alone only for limited compatibility cases with no other metadata; fail closed on ambiguity.
- Preserve existing IDs needed by old messages and test routing after restart with offline Discord doubles. Never connect to a live server for these tests.
