---
type: skill
title: Using wow.waypoint
description: Drop or clear an in-game World of Warcraft Forever waypoint through the Obsidience WoW addon.
obsidience:
  tool: '[[Tools/wow.waypoint]]'
---

## Runtime

Use whenever the owner asks where to find an NPC, trainer, vendor, quest giver, or location in World of Warcraft, or asks to set/clear an in-game waypoint.

- Prefer verified coordinates from `mcp.call(server:"wowhead", tool:"wowhead_search", ...)` or pass `query` + optional `zone` directly to `wow.waypoint` so coordinates are resolved deterministically rather than guessed from memory.
- Report the exact NPC/destination, zone, coordinates, and actual delivery status from the receipt (`in_game_paste` = dropped live in WoW; `clipboard` = copied to clipboard, press `F12` then `Ctrl+V` in WoW).
- Never guess coordinates when lookup fails; report what could not be found.
