---
type: knowledge
status: stable
title: "World of Warcraft: Forever"
description: "WoW: Forever (1.60.1) client tooling, Squanch-On companion UI, native 3D waypoints, and live MCP data sources."
tags:
- world-of-warcraft
- wow-forever
- squanch-on
- waypoints
obsidience:
  context_role: reference
---

World of Warcraft: Forever (`1.60.1`, `## Interface: 16001`) runs on the modern client engine and natively supports `C_Map.SetUserWaypoint(UiMapPoint.CreateFromCoordinates(uiMapID, x, y))` and `C_SuperTrack.SetSuperTrackedUserWaypoint(true)` for world-map pins, minimap indicators, and 3D in-world distance markers.

## Companion Architecture (`SquanchOn` + Obsidience Bridge)
- **Standalone UI (`SquanchOn`):** Provides reticle-centered action mouselook, the snug 14-icon forged-gold chat header bar, Talking-Head companion speech bubble, right-side slide-out options drawer (`[1]..[N]`), reticle voice state chirps (Blue listening, Gold thinking, White answered), and the in-game Knowledge Reader & Character Knowledge Graph (`/sqreader`).
- **Obsidience Bridge (`Obsidience` addon + `obsidience.harness.wow`):** Streams live character snapshots, zone/target/party context, recent chat, and friend-add prompts over local SavedVariables and the SAPI5 live inbox, while delivering invisible non-chat `OBSCMD~...` commands (`wow.waypoint`, `wow.panel`, `wow.chat`) directly into the running client.
- **Structured World Lookups (`mcp.call`):** Resolves verified Forever NPCs, quest objectives, trainers, items, spells, and `uiMapID` + `[x, y]` coordinates via [Wowhead](/Websites/Wowhead/Wowhead.md) (`wowhead` MCP) and public Forever MCP servers.
- See [World of Warcraft](/Games/WoW/WoW.md) for Squancher's full Character Knowledge Graph dossier.
