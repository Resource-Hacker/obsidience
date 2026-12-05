---
type: skill
title: Using mcp.inspect
description: Discover configured MCP servers and inspect their available tool schemas.
obsidience:
  tool: '[[Tools/mcp.inspect]]'
---

## Runtime

Call `mcp.inspect(action:"servers")` to see which domain MCP servers are configured (such as `wowhead`, `azeroth_wiki`, `everloot`, or any newly added server), and `mcp.inspect(action:"tools", server:"<id>")` before calling an unfamiliar tool via `mcp.call`.
