"""Generic Cordis single-owner MCP client runtime for Obsidience.

Supports configured Streamable HTTP (JSON or SSE) and local stdio JSON-RPC 2.0
MCP servers defined under ``[mcp.servers.<id>]`` in ``obsidience.toml``.
Keeps Gemma's cached prompt prefix stable by exposing MCP through two compact
native Capabilities (``mcp.inspect`` and ``mcp.call``) instead of injecting
variable third-party schemas into the base prompt.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from ..config import CONFIG

PROTOCOL_VERSION = "2025-03-26"
CLIENT_INFO = {"name": "obsidience", "version": "0.2.0"}
DEFAULT_TIMEOUT_S = 18.0
MAX_RESULT_CHARS = 12_000
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class MCPError(RuntimeError):
    """Raised when an MCP server request cannot be completed."""


@dataclass
class MCPServerSpec:
    server_id: str
    transport: str  # "http" | "stdio"
    description: str = ""
    url: str = ""
    command: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    timeout_s: float = DEFAULT_TIMEOUT_S
    enabled: bool = True


def _validate_http_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise MCPError(f"Invalid MCP server URL: {url!r}")
    if parsed.hostname.lower() in _LOCAL_HOSTS:
        return url
    from ..web.runtime import WebError, _public_url

    try:
        return _public_url(url)
    except WebError as exc:
        raise MCPError(f"Unsafe MCP server URL: {exc}") from exc


def _resolve_command(raw_command: Any, raw_args: Any) -> list[str]:
    if isinstance(raw_command, str):
        parts = shlex.split(raw_command)
    elif isinstance(raw_command, list):
        parts = [str(item) for item in raw_command if str(item).strip()]
    else:
        parts = []
    if isinstance(raw_args, list):
        parts.extend(str(item) for item in raw_args)
    if parts and parts[0] in {"python", "python3", "$PYTHON"}:
        parts[0] = sys.executable
    repo_root = str(CONFIG.vault_dir.parent.parent)
    return [part.replace("$REPO_ROOT", repo_root) for part in parts]


def load_server_specs() -> dict[str, MCPServerSpec]:
    mcp_cfg = CONFIG.extras.get("mcp")
    servers_cfg = mcp_cfg.get("servers") if isinstance(mcp_cfg, dict) else None
    if not isinstance(servers_cfg, dict):
        return {}
    specs: dict[str, MCPServerSpec] = {}
    for server_id, raw in servers_cfg.items():
        if not isinstance(server_id, str) or not isinstance(raw, dict):
            continue
        enabled = raw.get("enabled", True) is not False
        transport = str(raw.get("transport") or ("http" if raw.get("url") else "stdio")).strip().lower()
        if transport not in {"http", "stdio"}:
            continue
        url = str(raw.get("url") or "").strip()
        command = _resolve_command(raw.get("command"), raw.get("args"))
        if transport == "http" and not url:
            continue
        if transport == "stdio" and not command:
            continue
        env = {str(k): str(v) for k, v in (raw.get("env") or {}).items()} if isinstance(raw.get("env"), dict) else {}
        headers = {str(k): str(v) for k, v in (raw.get("headers") or {}).items()} if isinstance(raw.get("headers"), dict) else {}
        try:
            timeout_s = max(2.0, min(60.0, float(raw.get("timeout_s", DEFAULT_TIMEOUT_S))))
        except (TypeError, ValueError):
            timeout_s = DEFAULT_TIMEOUT_S
        specs[server_id] = MCPServerSpec(
            server_id=server_id,
            transport=transport,
            description=str(raw.get("description") or "").strip(),
            url=url,
            command=command,
            env=env,
            headers=headers,
            timeout_s=timeout_s,
            enabled=enabled,
        )
    return specs


def _parse_sse_json(body: str) -> dict[str, Any]:
    last_obj: dict[str, Any] | None = None
    data_lines: list[str] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            if data_lines:
                chunk = "\n".join(data_lines)
                data_lines.clear()
                try:
                    parsed = json.loads(chunk)
                    if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                        last_obj = parsed
                except json.JSONDecodeError:
                    pass
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].strip())
    if data_lines:
        try:
            parsed = json.loads("\n".join(data_lines))
            if isinstance(parsed, dict):
                last_obj = parsed
        except json.JSONDecodeError:
            pass
    if last_obj is None:
        raise MCPError("MCP SSE response contained no JSON-RPC payload")
    return last_obj


class _HttpSession:
    def __init__(self, spec: MCPServerSpec, client: httpx.AsyncClient) -> None:
        self.spec = spec
        self._client = client
        self._session_id: str | None = None
        self._initialized = False
        self._next_id = 1
        self._lock = asyncio.Lock()

    async def _post(self, payload: dict[str, Any], *, expect_response: bool = True, timeout_s: float | None = None) -> dict[str, Any] | None:
        url = _validate_http_url(self.spec.url)
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "User-Agent": "Obsidience-MCP/0.2",
            **self.spec.headers,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        try:
            resp = await self._client.post(url, json=payload, headers=headers, timeout=timeout_s or self.spec.timeout_s)
        except httpx.HTTPError as exc:
            raise MCPError(f"HTTP MCP request to {self.spec.server_id} failed: {exc}") from exc
        if session_id := resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id"):
            self._session_id = session_id
        if not expect_response and resp.status_code in {200, 202, 204}:
            return None
        if resp.status_code >= 400:
            raise MCPError(f"MCP server {self.spec.server_id} returned HTTP {resp.status_code}: {resp.text[:240]}")
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype:
            return _parse_sse_json(resp.text)
        if not resp.text.strip():
            return {}
        try:
            data = resp.json()
        except ValueError as exc:
            raise MCPError(f"MCP server {self.spec.server_id} returned non-JSON payload") from exc
        if not isinstance(data, dict):
            raise MCPError(f"MCP server {self.spec.server_id} returned unexpected payload type")
        return data

    async def ensure_initialized(self) -> None:
        if self._initialized:
            return
        req_id = self._next_id
        self._next_id += 1
        reply = await self._post({
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        })
        if reply and "error" in reply:
            raise MCPError(f"MCP initialize failed on {self.spec.server_id}: {reply['error']}")
        try:
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_response=False)
        except MCPError:
            pass  # Some stateless Streamable HTTP servers ignore notifications.
        self._initialized = True

    async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout_s: float | None = None) -> dict[str, Any]:
        async with self._lock:
            await self.ensure_initialized()
            req_id = self._next_id
            self._next_id += 1
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
            try:
                reply = await self._post(payload, timeout_s=timeout_s)
            except MCPError:
                # Re-initialize once if a stateless/restarted server expired the session.
                self._initialized = False
                self._session_id = None
                await self.ensure_initialized()
                reply = await self._post(payload, timeout_s=timeout_s)
            if not isinstance(reply, dict):
                raise MCPError(f"Empty JSON-RPC reply from {self.spec.server_id}")
            if "error" in reply:
                err = reply["error"]
                msg = err.get("message") if isinstance(err, dict) else str(err)
                raise MCPError(f"MCP error from {self.spec.server_id}: {msg}")
            return reply.get("result") if isinstance(reply.get("result"), dict) else {"value": reply.get("result")}

    async def close(self) -> None:
        self._initialized = False
        self._session_id = None


class _StdioSession:
    def __init__(self, spec: MCPServerSpec) -> None:
        self.spec = spec
        self._proc: asyncio.subprocess.Process | None = None
        self._initialized = False
        self._next_id = 1
        self._lock = asyncio.Lock()

    async def _ensure_started(self) -> asyncio.subprocess.Process:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        self._initialized = False
        env = {**os.environ, **self.spec.env}
        env.setdefault("PYTHONUNBUFFERED", "1")
        cwd = str(CONFIG.vault_dir.parent.parent)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.spec.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                cwd=cwd,
                env=env,
            )
        except OSError as exc:
            raise MCPError(f"Failed to start stdio MCP server {self.spec.server_id}: {exc}") from exc
        return self._proc

    async def _rpc_unlocked(self, method: str, params: dict[str, Any] | None, *, expect_reply: bool = True, timeout_s: float | None = None) -> dict[str, Any] | None:
        proc = await self._ensure_started()
        assert proc.stdin is not None and proc.stdout is not None
        req_id: int | None = None
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if expect_reply:
            req_id = self._next_id
            self._next_id += 1
            payload["id"] = req_id
        if params is not None:
            payload["params"] = params
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            proc.stdin.write(line)
            await proc.stdin.drain()
        except OSError as exc:
            await self._terminate_unlocked()
            raise MCPError(f"Write to stdio MCP server {self.spec.server_id} failed: {exc}") from exc
        if not expect_reply:
            return None
        deadline = time.monotonic() + (timeout_s or self.spec.timeout_s)
        while True:
            remaining = max(0.2, deadline - time.monotonic())
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                await self._terminate_unlocked()
                raise MCPError(f"Timed out waiting for stdio MCP server {self.spec.server_id} ({method})") from exc
            if not raw:
                await self._terminate_unlocked()
                raise MCPError(f"Stdio MCP server {self.spec.server_id} exited unexpectedly")
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == req_id:
                if "error" in msg:
                    err = msg["error"]
                    detail = err.get("message") if isinstance(err, dict) else str(err)
                    raise MCPError(f"MCP error from {self.spec.server_id}: {detail}")
                return msg.get("result") if isinstance(msg.get("result"), dict) else {"value": msg.get("result")}

    async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout_s: float | None = None) -> dict[str, Any]:
        async with self._lock:
            if not self._initialized or self._proc is None or self._proc.returncode is not None:
                await self._rpc_unlocked(
                    "initialize",
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": CLIENT_INFO,
                    },
                    expect_reply=True,
                    timeout_s=timeout_s,
                )
                await self._rpc_unlocked("notifications/initialized", None, expect_reply=False)
                self._initialized = True
            result = await self._rpc_unlocked(method, params, expect_reply=True, timeout_s=timeout_s)
            return result or {}

    async def _terminate_unlocked(self) -> None:
        proc, self._proc = self._proc, None
        self._initialized = False
        if proc is None:
            return
        if proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except Exception:
                    pass

    async def close(self) -> None:
        async with self._lock:
            await self._terminate_unlocked()


def _format_tool_result(raw: dict[str, Any]) -> dict[str, Any]:
    is_error = bool(raw.get("isError"))
    structured = raw.get("structuredContent")
    content = raw.get("content")
    texts: list[str] = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    texts.append(block["text"])
                elif block.get("type") == "resource" and isinstance(block.get("resource"), dict):
                    res = block["resource"]
                    texts.append(str(res.get("text") or res.get("uri") or ""))
                else:
                    texts.append(json.dumps(block, ensure_ascii=False))
            elif isinstance(block, str):
                texts.append(block)
    combined = "\n".join(part for part in texts if part).strip()
    if not combined and structured is not None:
        combined = json.dumps(structured, ensure_ascii=False)
    truncated = False
    if len(combined) > MAX_RESULT_CHARS:
        combined = combined[:MAX_RESULT_CHARS] + "\n...[truncated]"
        truncated = True
    out: dict[str, Any] = {"ok": not is_error, "text": combined, "truncated": truncated}
    if structured is not None and not truncated:
        out["structured"] = structured
    return out


class MCPRuntime:
    """Single lifecycle owner for configured Obsidience MCP connections."""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._specs: dict[str, MCPServerSpec] = {}
        self._sessions: dict[str, _HttpSession | _StdioSession] = {}
        self._tool_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._started = False

    async def open_lifecycle(self) -> None:
        if self._started:
            return
        self._specs = load_server_specs()
        self._client = httpx.AsyncClient(follow_redirects=True, timeout=DEFAULT_TIMEOUT_S)
        self._started = True

    async def close_lifecycle(self) -> None:
        sessions = list(self._sessions.values())
        self._sessions.clear()
        self._tool_cache.clear()
        for session in sessions:
            try:
                await session.close()
            except Exception:
                pass
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:
                pass
            self._client = None
        self._started = False

    def _ensure_loaded(self) -> None:
        if not self._specs:
            self._specs = load_server_specs()
        if self._client is None:
            self._client = httpx.AsyncClient(follow_redirects=True, timeout=DEFAULT_TIMEOUT_S)

    def _session_for(self, server_id: str) -> _HttpSession | _StdioSession:
        self._ensure_loaded()
        spec = self._specs.get(server_id)
        if spec is None or not spec.enabled:
            available = sorted(sid for sid, item in self._specs.items() if item.enabled)
            raise MCPError(f"Unknown or disabled MCP server {server_id!r}. Available: {available}")
        session = self._sessions.get(server_id)
        if session is None:
            assert self._client is not None
            session = _HttpSession(spec, self._client) if spec.transport == "http" else _StdioSession(spec)
            self._sessions[server_id] = session
        return session

    def list_servers(self) -> list[dict[str, Any]]:
        self._ensure_loaded()
        rows: list[dict[str, Any]] = []
        for server_id in sorted(self._specs):
            spec = self._specs[server_id]
            cached = self._tool_cache.get(server_id)
            rows.append({
                "id": spec.server_id,
                "transport": spec.transport,
                "enabled": spec.enabled,
                "description": spec.description,
                "cached_tool_count": len(cached[1]) if cached else None,
            })
        return rows

    async def list_tools(self, server_id: str, *, refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        cached = self._tool_cache.get(server_id)
        if not refresh and cached and (now - cached[0]) < 600.0:
            return cached[1]
        session = self._session_for(server_id)
        result = await session.request("tools/list", {})
        raw_tools = result.get("tools") if isinstance(result.get("tools"), list) else []
        compact: list[dict[str, Any]] = []
        for tool in raw_tools:
            if not isinstance(tool, dict) or not tool.get("name"):
                continue
            schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
            props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
            compact.append({
                "name": str(tool["name"]),
                "description": str(tool.get("description") or "")[:240],
                "required": list(schema.get("required") or []),
                "parameters": {
                    str(k): {
                        "type": v.get("type", "any"),
                        **({"enum": v["enum"]} if isinstance(v.get("enum"), list) else {}),
                        **({"description": str(v["description"])[:120]} if v.get("description") else {}),
                    }
                    for k, v in props.items()
                    if isinstance(v, dict)
                },
            })
        self._tool_cache[server_id] = (now, compact)
        return compact

    async def call_tool(self, server_id: str, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise MCPError("MCP tool name must be a non-empty string")
        args = arguments if isinstance(arguments, dict) else {}
        session = self._session_for(server_id)
        started = time.monotonic()
        raw = await session.request("tools/call", {"name": tool_name.strip(), "arguments": args})
        formatted = _format_tool_result(raw)
        formatted["server"] = server_id
        formatted["tool"] = tool_name.strip()
        formatted["duration_ms"] = round((time.monotonic() - started) * 1000.0, 1)
        return formatted


MCP_RUNTIME = MCPRuntime()


async def open_lifecycle() -> None:
    await MCP_RUNTIME.open_lifecycle()


async def close_lifecycle() -> None:
    await MCP_RUNTIME.close_lifecycle()
