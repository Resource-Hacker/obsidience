---
type: tool
title: wow.waypoint
description: Set or clear an in-game World of Warcraft Forever waypoint via the Obsidience
  addon (action:'set'|'clear', query or zone/ui_map_id + x,y 0-100, optional label,
  mode:'auto'|'clipboard'). Auto-resolves NPC/trainer coords via wowhead MCP when query
  is given and delivers seamlessly when WoW is running (or copies to clipboard).
obsidience:
  binding: capability:wow.waypoint
  source: obsidience/harness/capabilities/wow/waypoint.py
---

## Runtime

Sets or clears an in-game World of Warcraft: Forever (`16001`) waypoint through the Obsidience companion WoW addon (`obsidience/wow/addon/Obsidience/Bridge.lua`), which coordinates with `SquanchOn` when present or falls back directly to Blizzard's native `C_Map.SetUserWaypoint` / `C_SuperTrack` APIs.

- **Auto-resolve by name/query:** Pass `{"query":"Rawrk","zone":"Durotar"}` (or `{"query":"First Aid Trainer","zone":"Durotar"}`) to look up exact WoW: Forever coordinates through the configured `wowhead` MCP automatically.
- **Explicit coordinates:** Pass `{"ui_map_id":1411,"x":54.2,"y":41.9,"label":"Rawrk (First Aid)"}` or `{"zone":"Durotar","x":54.2,"y":41.9,"label":"Rawrk (First Aid)"}`.
- **Clear:** Pass `{"action":"clear"}`.
- **Delivery:** When WoW Forever is running and `mode` is `"auto"` (default via `obsidience.toml [wow] waypoint_auto_paste`), copies the `OBSWAY~...~END` payload, verifies physical modifiers are idle, briefly focuses WoW if needed, dispatches a window-pinned `F12` → `Ctrl+V` burst into the Obsidience addon's invisible non-chat EditBox (zero `/say` leak risk), and restores focus and clipboard. When WoW is not running or `mode:"clipboard"`, loads the clipboard cleanly without injecting keys.
