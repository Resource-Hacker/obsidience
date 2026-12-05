"""Adapter for ``mcp.inspect`` (read-only discovery of configured MCP servers and tools)."""

from __future__ import annotations

import json

from ...mcp import MCP_RUNTIME, MCPError


async def execute(args: dict, context: dict) -> str:
    del context
    args = args or {}
    action = str(args.get("action") or "servers").strip().lower()
    server = str(args.get("server") or "").strip()
    refresh = bool(args.get("refresh", False))
    try:
        if action == "servers":
            return json.dumps({"servers": MCP_RUNTIME.list_servers()}, ensure_ascii=False)
        if action == "tools":
            if not server:
                return json.dumps({
                    "error": "server is required for action='tools'",
                    "servers": MCP_RUNTIME.list_servers(),
                }, ensure_ascii=False)
            tools = await MCP_RUNTIME.list_tools(server, refresh=refresh)
            return json.dumps({"server": server, "tools": tools}, ensure_ascii=False)
        return json.dumps({"error": f"Unknown mcp.inspect action: {action!r}"}, ensure_ascii=False)
    except MCPError as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
