---
type: skill
title: Using wow.state
description: Inspect World of Warcraft Forever character stats, gear, talents, professions, quests, pet, bags, and reputations exported by the Obsidience addon.
obsidience:
  tool: '[[Tools/wow.state]]'
---

## Runtime

Use whenever the owner asks about their World of Warcraft: Forever character's level, stats, equipped gear, talent build, unspent talent points, professions, active quests, pet, gold, bags, reputations, known spells, or current zone/alts, or when you need their class/level/professions to give accurate WoW advice or pick the right trainer/quest waypoint.

- Start with `section:"summary"` (or the exact narrow section needed: `stats`, `gear`, `talents`, `professions`, `quests`, `pet`, `bags`, `reputations`, `spells`, `alts`).
- WoW flushes SavedVariables on `/reload` or logout: note the snapshot age if `stale: true`, and if `available: false`, explain that WoW needs to load the `Obsidience` addon and flush once via `/reload` or logout.
- Pair `wow.state` with `mcp.call(server:"wowhead", ...)` and `wow.waypoint` when guiding the owner to a class trainer, profession trainer, or quest objective matching their current level and zone.
