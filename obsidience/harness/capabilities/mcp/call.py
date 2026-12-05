"""Adapter for ``mcp.call`` (invoke a tool on any configured MCP server)."""

from __future__ import annotations

import json

from ...mcp import MCP_RUNTIME, MCPError

_INT_ARG_KEYS = frozenset({"limit", "level", "entity_id", "id", "offset", "min_level", "max_level"})


def _unwrap_arguments(server: str, tool: str, raw: object) -> dict:
    """Unwrap accidental nested {server, tool, arguments} wrappers and coerce int strings."""
    cur = raw if isinstance(raw, dict) else {}
    for _ in range(3):
        inner = cur.get("arguments")
        if isinstance(inner, dict) and (
            cur.get("server") == server
            or cur.get("tool") == tool
            or set(cur.keys()) <= {"server", "tool", "arguments"}
        ):
            cur = inner
        else:
            break
    cleaned: dict = {}
    for k, v in cur.items():
        if isinstance(v, str) and k in _INT_ARG_KEYS and v.strip().isdigit():
            cleaned[k] = int(v.strip())
        else:
            cleaned[k] = v
    return cleaned


async def execute(args: dict, context: dict) -> str:
    del context
    args = args or {}
    server = str(args.get("server") or "").strip()
    tool = str(args.get("tool") or "").strip()
    arguments = _unwrap_arguments(server, tool, args.get("arguments"))
    if not server or not tool:
        return json.dumps({"ok": False, "error": "server and tool are required"}, ensure_ascii=False)
    try:
        result = await MCP_RUNTIME.call_tool(server, tool, arguments)
        return json.dumps(result, ensure_ascii=False)
    except MCPError as exc:
        return json.dumps({"ok": False, "server": server, "tool": tool, "error": str(exc)}, ensure_ascii=False)
