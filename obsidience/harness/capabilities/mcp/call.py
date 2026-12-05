"""Adapter for ``mcp.call`` (invoke a tool on any configured MCP server)."""

from __future__ import annotations

import json

from ...mcp import MCP_RUNTIME, MCPError


async def execute(args: dict, context: dict) -> str:
    del context
    args = args or {}
    server = str(args.get("server") or "").strip()
    tool = str(args.get("tool") or "").strip()
    arguments = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}
    if not server or not tool:
        return json.dumps({"ok": False, "error": "server and tool are required"}, ensure_ascii=False)
    try:
        result = await MCP_RUNTIME.call_tool(server, tool, arguments)
        return json.dumps(result, ensure_ascii=False)
    except MCPError as exc:
        return json.dumps({"ok": False, "server": server, "tool": tool, "error": str(exc)}, ensure_ascii=False)
