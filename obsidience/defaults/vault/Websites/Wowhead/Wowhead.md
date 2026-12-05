---
type: knowledge
description: 'Wowhead RSS feeds, public nether.wowhead.com JSON tooltip API, CloudFront
  boundaries, and Obsidience MCP integration for WoW: Forever and Classic.'
tags:
- wowhead
- world-of-warcraft
- rss
- mcp
title: Wowhead
obsidience:
  context_role: reference
---

Wowhead is the primary reference site for World of Warcraft: Forever (`1.60.1`) and Classic Era entity tooltips, news, and hotfix tracking.

## Unblocked Public Endpoints
- **Official RSS feeds (direct `nginx`, HTTP 200):**
  - WoW: Forever news & hotfixes: `https://www.wowhead.com/news/rss/forever` (configured as Obsidience feed `wowhead_forever` targeting [World of Warcraft](/Games/WoW/WoW.md)).
  - Classic Era news: `https://www.wowhead.com/news/rss/classic` and `https://www.wowhead.com/news/rss/classic-era`.
  - Retail / All news: `https://www.wowhead.com/news/rss/retail`, `https://www.wowhead.com/news/rss/all`.
- **Public Tooltip & Map JSON API (`nether.wowhead.com`, HTTP 200):**
  - `https://nether.wowhead.com/<edition>/tooltip/<type>/<id>?locale=0` (`edition`: `forever`, `classic`, `retail`; `type`: `npc`, `item`, `spell`, `quest`, `object`, `zone`) returns structured JSON with `name`, tooltip text, and `map.zone` + `map.coords` for NPCs and objects.
  - `https://nether.wowhead.com/forever/data/global` exposes area/zone tables (`wow.area.names`) and category metadata.
- **Blocked Surfaces (Do Not Scrape or Bypass):**
  - Interactive database HTML/XML/search paths on `www.wowhead.com` (such as `/classic/search`, `/classic/npc=<id>&xml`, and `/blue-tracker/rss`) return HTTP `403` from CloudFront WAF. Never bypass anti-bot challenges; use `nether.wowhead.com` plus configured MCP servers instead.

## Obsidience MCP & Companion Sources
- Obsidience exposes the local `wowhead` MCP server (`obsidience/mcp_servers/wowhead_mcp.py`, via `mcp.inspect` / `mcp.call`) with `wowhead_search`, `wowhead_tooltip`, `wowhead_news`, and `wowhead_zone_map`.
- For entity discovery and verified WoW: Forever `uiMapID` + `[x, y]` waypoint coordinates, `wowhead_search` pairs clean public MCP sources (`azeroth_wiki` at `https://azeroth.wiki/api/mcp` and `everloot` at `https://everloot.app/mcp/public`) with live `nether.wowhead.com/forever/tooltip/` enrichment.
- See [World of Warcraft](/Games/WoW/WoW.md) and [World of Warcraft: Forever](/Games/WoW/wow-forever.md) for in-game guidance and waypoint delivery.
