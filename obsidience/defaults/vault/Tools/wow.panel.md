---
type: tool
title: wow.panel
description: "Show or close an interactive in-game World of Warcraft Forever companion panel with 1-4 numbered options via the Obsidience addon (action:'show'|'close', title, optional summary, options with label, detail, kind:'waypoint'|'prompt'|'chat', tag, waypoint/query, prompt, or chat). Auto-resolves waypoint queries via wowhead MCP; selections work by clicking in WoW or speaking the option number/name."
obsidience:
  binding: capability:wow.panel
  source: obsidience/harness/capabilities/wow/panel.py
---

## Runtime

Shows or closes an interactive in-game companion option panel in World of Warcraft: Forever (`16001`) through the Obsidience companion WoW addon (`obsidience/wow/addon/Obsidience/CompanionPanel.lua` via `Bridge.lua`).

- **Show (`action:"show"`, default):** Pass `title` (max 64 chars), optional `summary` (max 240 chars), and `options` (1–4 choices). Each option takes `label` (max 52 chars), optional `detail` (max 100 chars), optional `tag` pill (`"Waypoint"`, `"Dungeon"`, `"Quest"`, `"Research"`, `"Say"`), and `kind`:
  - `"waypoint"`: pass `waypoint` (`{ui_map_id?, zone?, x?, y?, label?, query?}`) or option-level `query`; missing coordinates auto-resolve through the `wowhead` MCP when `query` is provided.
  - `"prompt"`: pass `prompt` with the follow-up research or companion question to run when selected.
  - `"chat"`: pass `chat` (`{channel, target?, text}`) for an in-game chat option.
- **Close (`action:"close"`):** Clears active panel state and sends `OBSCMD~PANEL~CLOSE~END`.
- **Delivery & Selection:** Delivers `OBSCMD~PANEL~SHOW~<compact_json>~END` (or `OBSCMD~PANEL~CLOSE~END`) via `deliver_payload(..., press_enter=False)`. The owner can click any option directly in WoW (which sets waypoints immediately or pushes `panel_select` events back over silent SAPI5 telemetry) or pick by voice during the follow-up window.
