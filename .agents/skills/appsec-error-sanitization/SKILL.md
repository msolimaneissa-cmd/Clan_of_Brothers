---
name: appsec-error-sanitization
description: Prevent internal exceptions and sensitive diagnostics from reaching Discord users.
---

# Application-security error sanitization

- Never interpolate an exception (`{ex}`, `{err}`, `{e}`, or `str(exc)`) into user-facing Discord content, embeds, modal responses, or public logs.
- In exception handlers, use `logger.exception(...)` (or `log.exception(...)`) to retain the traceback in operator logs, then return a concise, generic message that does not reveal paths, SQL, tokens, provider responses, or internal object details.
- Avoid echoing helper-generated failure strings to users unless the contract guarantees they are already sanitized; prefer a stable public status and log the internal failure separately.
- Tests should inject an exception containing a distinctive secret marker and assert the marker is absent from every interaction response while a traceback is logged.
