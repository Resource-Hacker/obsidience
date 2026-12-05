---
type: skill
title: Using wow.panel
description: Show or close an interactive 1-4 option in-game companion panel in World of Warcraft Forever.
obsidience:
  tool: '[[Tools/wow.panel]]'
---

## Runtime

Use whenever offering 2–4 concrete World of Warcraft choices—such as next leveling zones, dungeons, quest hubs, trainers/vendors, gear targets, or follow-up research paths—so the owner can pick by clicking in-game or speaking the number/name.

- Attach real verified `waypoint` coordinates (or a `query` for deterministic `wowhead` MCP lookup) on location/NPC options; never invent coordinates from memory.
- Attach a clear self-contained `prompt` on `"prompt"` options so clicking or speaking that option immediately triggers the deeper follow-up lookup.
- Keep `title`, `summary`, `label`, and `detail` short, plain text (no markdown, URLs, `~`, or `|`).
- After calling `wow.panel(action:"show")`, end with a brief 1–2 sentence spoken Orc-character summary inviting the owner to pick by voice or click on screen.
- Call `wow.panel(action:"close")` if the owner asks to dismiss the panel.
