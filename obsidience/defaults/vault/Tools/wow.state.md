---
type: tool
title: wow.state
description: Read World of Warcraft Forever character data exported by the Obsidience
  WoW addon (section:'summary'|'character'|'stats'|'gear'|'talents'|'professions'|'quests'|'pet'|'bags'|'reputations'|'spells'|'alts'|'all',
  optional character). Strictly read-only disk read with explicit snapshot freshness
  metadata.
obsidience:
  binding: capability:wow.state
  source: obsidience/harness/capabilities/wow/state.py
---

## Runtime

Reads structured World of Warcraft: Forever (`16001`) character stats and game data exported by the `Obsidience` WoW addon into `WTF/Account/<account>/SavedVariables/Obsidience.lua`.

- **Strictly read-only:** Reads SavedVariables from disk without touching, focusing, or reloading the running WoW window.
- **Sections:**
  - `summary` (default): character identity, location, gold, core combat stats, talent split, professions, pet, equipped count, active quest count, bag space.
  - `character`, `stats`, `gear`, `talents`, `professions`, `quests`, `pet`, `bags`, `reputations`, `spells`, `alts`, or `all` (compact full view excluding full spellbook/bag item rows).
- **Freshness:** WoW flushes SavedVariables on `/reload` or logout. Always report `age_seconds` / `last_exported_iso` honestly if a snapshot is stale (`stale: true`) or if `available: false`.
