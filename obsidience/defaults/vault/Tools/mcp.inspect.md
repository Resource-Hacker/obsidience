---
type: tool
title: mcp.inspect
description: Read-only discovery of configured external/local MCP servers and their
  tool schemas (action:'servers'|'tools', optional server).
obsidience:
  binding: capability:mcp.inspect
  source: obsidience/harness/capabilities/mcp/inspect.py
---

## Runtime

Read-only discovery of configured MCP servers under `[mcp.servers.*]` in `obsidience.toml`.

- `{"action":"servers"}` lists all enabled/configured server IDs, transports (`http` or `stdio`), and concise descriptions.
- `{"action":"tools","server":"<id>"}` lists the compact tool names, descriptions, required fields, and parameter schemas exposed by that server (cached for 10 minutes; pass `"refresh":true` to force reload).

## Owner API

`GET /api/mcp/servers` and `GET /api/mcp/servers/{server_id}/tools` expose the same read-only metadata locally.
