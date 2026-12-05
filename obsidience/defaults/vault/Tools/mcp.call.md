---
type: tool
title: mcp.call
description: Call a tool on a configured MCP server with server, tool, and arguments
  object (e.g. server:'wowhead' for WoW Forever NPCs/coords/tooltips/news, or any
  server from mcp.inspect).
obsidience:
  binding: capability:mcp.call
  source: obsidience/harness/capabilities/mcp/call.py
---

## Runtime

Executes one JSON-RPC 2.0 `tools/call` against a configured MCP server managed by Obsidience's Cordis MCP runtime (`obsidience/harness/mcp/runtime.py`).

- Pass `server` (exact server ID from `mcp.inspect`), `tool` (exact tool name), and `arguments` (JSON object matching that tool's input schema).
- Responses are bounded to 12,000 characters and returned as structured JSON (`ok`, `text`, `truncated`, `duration_ms`).

## Owner API

`POST /api/mcp/call` executes the same bounded invocation locally.
