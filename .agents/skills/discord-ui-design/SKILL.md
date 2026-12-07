---
name: discord-ui-design
description: Plan clear, accessible Arabic and English Discord bot interactions and visual layouts while preserving existing component identity. Use for embeds, panels, buttons, modals, or bot UI.
---

# Discord UI design

- Inspect existing flows and platform/library limits before proposing components. Do not switch to Components V2 or change persistent `custom_id` values without a compatibility and migration plan.
- Use short Egyptian Arabic and English copy, readable hierarchy, and meaningful button labels; do not alter the bidi formatter. Avoid implying a destructive action is safe merely because a button is hidden.
- Make destructive and irreversible actions explicit, permission-checked, and separately confirmed; previews must accurately distinguish incomplete, ambiguous, and failed results.
- Verify text and component limits, image accessibility, contrast, and narrow-screen layout where relevant. Never claim a desktop/mobile or live Discord preview that did not happen.
- Use original or properly licensed assets; do not run third-party installers or scripts without review. Mock local interactions before requesting explicit permission for live testing.
