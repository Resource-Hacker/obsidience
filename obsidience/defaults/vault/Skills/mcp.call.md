---
type: skill
title: Using mcp.call
description: Invoke tools on configured MCP servers for structured live domain lookups and actions.
obsidience:
  tool: '[[Tools/mcp.call]]'
---

## Runtime

Use `mcp.call` to query structured external or local MCP servers instead of guessing facts or scraping blocked web pages.

- If unsure of exact tool names or arguments, inspect the server first with `mcp.inspect(action:"tools", server:"<id>")`.
- Pass flat tool parameter keys directly inside `arguments` (NEVER wrap `{server, tool, arguments}` inside `arguments`), and never repeat the same failing call in a loop.
- For WoW: Forever / Classic NPCs, trainers, quests, items, loot/drop tables, gear upgrades, spells, coordinates, and news, `server:"wowhead"` provides `wowhead_loot_table` (mob/boss/dungeon/vendor/recipe AtlasLoot drop tables with drop rates, stats & waypoints), `wowhead_gear_upgrades` (slot + level + class_name + faction -> ranked upgrades with stats & exact drop/quest/craft sources), `wowhead_search`, `wowhead_tooltip`, `wowhead_news`, and `wowhead_zone_map`; `server:"azeroth_wiki"` and `server:"everloot"` provide complementary Forever entity and map-pin lookups.
- Report exact tool errors honestly without inventing fields.
