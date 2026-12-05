"""Generic Cordis single-owner MCP client runtime (Streamable HTTP & stdio)."""

from .runtime import MCP_RUNTIME, MCPError, close_lifecycle, open_lifecycle

__all__ = ["MCP_RUNTIME", "MCPError", "open_lifecycle", "close_lifecycle"]
