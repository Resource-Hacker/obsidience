"""Local HTTP endpoints for inspecting and calling configured MCP servers."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ....mcp import MCP_RUNTIME, MCPError

router = APIRouter(prefix="/api/mcp", tags=["mcp"])


class MCPCallRequest(BaseModel):
    server: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)


@router.get("/servers")
async def get_servers():
    return {"servers": MCP_RUNTIME.list_servers()}


@router.get("/servers/{server_id}/tools")
async def get_server_tools(server_id: str, refresh: bool = False):
    try:
        tools = await MCP_RUNTIME.list_tools(server_id, refresh=refresh)
        return {"server": server_id, "tools": tools}
    except MCPError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/call")
async def post_call(body: MCPCallRequest):
    try:
        return await MCP_RUNTIME.call_tool(body.server, body.tool, body.arguments)
    except MCPError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
