"""Codex, Claude Code, and Antigravity as cloud session models, through their unmodified CLIs.

The model catalog (``runtime``) owns model identity; this module discovers what
each installed CLI offers and runs one structured, tool-less session. Each CLI
keeps its own sign-in: the shared ChatGPT login for Codex, the owner's Claude
account for Claude Code, and the owner's Google AI Ultra login for Antigravity.
Nothing here reads, copies or forwards credentials.

A session answers one whole request with JSON matching a schema. The CLIs return
no client-side function calls, so they cannot drive Obsidience's native Tool
loop; they serve whole-request sessions such as Harness2 proposals.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ..config import CONFIG

CODEX, CLAUDE, ANTIGRAVITY = "codex", "claude", "antigravity"
PROVIDERS = (CODEX, CLAUDE, ANTIGRAVITY)
PROVIDER_LABELS = {CODEX: "Codex", CLAUDE: "Claude Code", ANTIGRAVITY: "Antigravity"}
CLI = {
    CODEX: Path.home() / ".local/bin/codex",
    CLAUDE: Path.home() / ".local/bin/claude",
    ANTIGRAVITY: Path.home() / ".local/bin/agy",
}
CODEX_CONFIG = Path.home() / ".codex/config.toml"
# Codex reads global instructions from CODEX_HOME/AGENTS.md, so sessions run in a
# dedicated home and the owner's ~/.codex/AGENTS.md never reaches them. Its auth.json
# is a link to the owner's login file, which Codex itself opens, refreshes and saves
# in place (file store); this module never reads or copies it.
CODEX_HOME = CONFIG.runtime_dir / "codex-home"
OWNER_CODEX_AUTH = Path.home() / ".codex/auth.json"
# `codex:default` follows the model the owner set for Codex itself.
# `antigravity:default` resolves to the effort-adjusted default Gemini family.
DEFAULT = "default"
ANTIGRAVITY_DEFAULT_FAMILY = "gemini-4-neon"
ANTIGRAVITY_EFFORT = {"none": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh"}
ANTIGRAVITY_EFFORT_SUFFIXES = ("-low", "-medium", "-high", "-xhigh")
_ANTIGRAVITY_EFFORT_LABELS = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh"}
ANTIGRAVITY_SETTINGS = {
    "permissions": {"deny": ["*"]},
    "disableSlashCommands": True,
    "allowNonWorkspaceAccess": False,
}
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
MODEL_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# Claude Code resolves these aliases to the newest model of each family at run time.
CLAUDE_ALIASES = {
    "fable": ("Claude Fable (latest)", "Anthropic's most capable model family"),
    "opus": ("Claude Opus (latest)", "Frontier Opus family"),
    "sonnet": ("Claude Sonnet (latest)", "Balanced Sonnet family"),
    "haiku": ("Claude Haiku (latest)", "Fast Haiku family"),
}
# Obsidience reasoning levels -> CLI levels. The top Obsidience level asks for each
# provider's deepest reasoning without delegation: Codex `ultra` adds automatic
# sub-agent delegation, which a tool-less session cannot use.
EFFORT = {"none": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "max"}
# Context the session's own ModelSpec records (identity only; never a wire cap).
CONTEXT_TOKENS = {CODEX: 272_000, CLAUDE: 1_000_000, ANTIGRAVITY: 1_000_000}
# A cloud session at the deepest reasoning can take minutes; the caller's job budget
# still bounds the whole optimization.
SESSION_SECONDS = 600
# Claude Code enforces this client-side estimate per session (subscription or not).
CLAUDE_SESSION_BUDGET_USD = 5.0
SYSTEM_ARG_MAX = 100_000
DISCOVERY_TTL_SECONDS = 15 * 60
# Codex features that would give a session tools, extra context or a faster tier.
CODEX_DISABLED = ("shell_tool", "unified_exec", "multi_agent", "memories", "apps", "plugins",
                  "hooks", "browser_use", "computer_use", "image_generation", "view_image",
                  "fast_mode", "ultrafast_mode")
# Keep the plain-login route: API keys, gateways or another provider never redirect it.
DROP_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
            "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
            "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "OPENAI_API_KEY", "OPENAI_BASE_URL",
            "CODEX_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")
# JSONL items that would mean the session acted instead of answering.
EFFECT_ITEMS = {"command_execution", "file_change", "mcp_tool_call", "web_search"}


class CloudSessionError(ValueError):
    """The CLI ran but returned no complete structured answer."""


@dataclass(frozen=True)
class CloudReply:
    content: str
    finish_reason: str
    completion_tokens: int | None
    prompt_tokens: int | None
    provider_metrics: dict


def split_id(model_id: str) -> tuple[str, str] | None:
    """``codex:<model>``, ``claude:<alias>`` or ``antigravity:<model>``; None for anything else."""
    provider, _, name = str(model_id).partition(":")
    if provider in PROVIDERS and MODEL_NAME.match(name):
        if provider == CLAUDE and name not in CLAUDE_ALIASES and not name.startswith("claude-"):
            return None
        return provider, name
    return None


def codex_default_model() -> str:
    """The `model` the owner set in Codex's own config, or "" when unset."""
    try:
        value = tomllib.loads(CODEX_CONFIG.read_text()).get("model")
    except (OSError, ValueError):
        return ""
    return value if isinstance(value, str) and MODEL_NAME.match(value) else ""


def _antigravity_model(cli_model: str, effort: str) -> str:
    """Resolve `default` or a family alias like `gemini-4-neon` to an effort-suffixed `agy` slug."""
    target = ANTIGRAVITY_EFFORT[effort]
    name = (cli_model or DEFAULT).strip()
    if name == DEFAULT:
        return f"{ANTIGRAVITY_DEFAULT_FAMILY}-{target}"
    if name.endswith(ANTIGRAVITY_EFFORT_SUFFIXES):
        return name
    return f"{name}-{target}"


def _label(provider: str, name: str) -> str:
    if provider == CLAUDE:
        return CLAUDE_ALIASES.get(name, (name, ""))[0]
    if provider == ANTIGRAVITY:
        parts = name.split("-")
        if len(parts) >= 2 and parts[-1] in _ANTIGRAVITY_EFFORT_LABELS:
            base = " ".join(p.upper() if p in {"gpt", "oss"} else p.capitalize() for p in parts[:-1])
            return f"{base} ({_ANTIGRAVITY_EFFORT_LABELS[parts[-1]]})"
        return " ".join(p.upper() if p in {"gpt", "oss"} else p.capitalize() for p in parts)
    return "-".join(part.upper() if index == 0 else part.capitalize()
                    for index, part in enumerate(name.split("-")))


def describe(model_id: str) -> dict:
    """Deterministic identity for a cloud model id (no CLI call)."""
    parsed = split_id(model_id)
    if parsed is None:
        raise ValueError(f"unknown cloud model: {model_id}")
    provider, name = parsed
    if provider == CODEX and name == DEFAULT:
        cli_model = codex_default_model()
    elif provider == ANTIGRAVITY and name == DEFAULT:
        cli_model = ANTIGRAVITY_DEFAULT_FAMILY
    else:
        cli_model = name
    label = _label(provider, cli_model) if cli_model else "Codex default"
    return {"provider": provider, "cli_model": cli_model,
            "label": f"{label} · {PROVIDER_LABELS[provider]}",
            "context_tokens": CONTEXT_TOKENS[provider]}


_DISCOVERY: dict[str, tuple[float, dict]] = {}
_DISCOVERY_LOCK = threading.Lock()


def _codex_home() -> Path:
    """The dedicated Codex home, linked to the existing login; fails closed if it drifted."""
    CODEX_HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    link = CODEX_HOME / "auth.json"
    if link.is_symlink():
        if os.readlink(link) != str(OWNER_CODEX_AUTH):
            raise CloudSessionError(f"{link} links somewhere other than {OWNER_CODEX_AUTH}")
    elif os.path.lexists(link):
        # Never read, move or delete a credential file; the owner decides what it is.
        raise CloudSessionError(f"{link} is a separate credential file, not the link to the Codex login")
    else:
        link.symlink_to(OWNER_CODEX_AUTH)
    return CODEX_HOME


def _run(argv: list[str], timeout: float, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False,
                          stdin=subprocess.DEVNULL, env=env, cwd=tempfile.gettempdir())


def _parse_antigravity_models(stdout: str) -> list[dict]:
    """Parse `agy models` output, stripping ANSI escapes and spinner carriage returns."""
    raw_entries: list[dict] = []
    seen: set[str] = set()
    families: dict[str, list[str]] = {}
    for raw_line in stdout.splitlines():
        line = _ANSI_ESCAPE.sub("", raw_line.split("\r")[-1]).strip()
        if not line:
            continue
        parts = line.split(None, 1)
        slug = parts[0]
        if "-" not in slug or not MODEL_NAME.match(slug) or slug in seen:
            continue
        seen.add(slug)
        label = parts[1].strip() if len(parts) > 1 and parts[1].strip() else _label(ANTIGRAVITY, slug)
        effort_level = slug.rsplit("-", 1)[-1] if slug.endswith(ANTIGRAVITY_EFFORT_SUFFIXES) else ""
        if effort_level:
            family = slug[:-(len(effort_level) + 1)]
            families.setdefault(family, []).append(effort_level)
        raw_entries.append({
            "name": slug,
            "label": label,
            "description": "",
            "context_tokens": CONTEXT_TOKENS[ANTIGRAVITY],
            **({"reasoning_levels": [effort_level]} if effort_level else {}),
        })
    effort_order = ("low", "medium", "high", "xhigh")
    family_entries = []
    for family, levels in families.items():
        if family.startswith("gemini-") and len(levels) >= 2 and family not in seen:
            family_entries.append({
                "name": family,
                "label": _label(ANTIGRAVITY, family),
                "description": "Google AI Ultra family (follows Task reasoning effort)",
                "context_tokens": CONTEXT_TOKENS[ANTIGRAVITY],
                "reasoning_levels": [lvl for lvl in effort_order if lvl in levels],
            })
    gemini_entries = [entry for entry in raw_entries if entry["name"].startswith("gemini-")]
    other_entries = [entry for entry in raw_entries if not entry["name"].startswith("gemini-")]
    return family_entries + gemini_entries + other_entries


def _discover(provider: str) -> dict:
    cli = CLI[provider]
    if not cli.exists():
        return {"available": False, "error": f"{cli} is not installed", "version": "", "models": []}
    env = _env(provider)
    version = _run([str(cli), "--version"], 15, env).stdout.strip()
    if provider == CLAUDE:
        models = [{"name": name, "label": label, "description": description,
                   "context_tokens": CONTEXT_TOKENS[CLAUDE]}
                  for name, (label, description) in CLAUDE_ALIASES.items()]
        return {"available": True, "error": "", "version": version, "models": models}
    if provider == ANTIGRAVITY:
        result = _run([str(cli), "models"], 30, env)
        if result.returncode != 0:
            detail = result.stderr.strip()[-500:]
            return {"available": False, "error": f"agy models failed (exit {result.returncode}): {detail}",
                    "version": version, "models": []}
        models = _parse_antigravity_models(result.stdout)
        return {"available": bool(models), "error": "" if models else "no listed Antigravity models",
                "version": version, "models": models, "default": ANTIGRAVITY_DEFAULT_FAMILY}
    # The account's refreshed catalog (the CLI falls back to its cached copy).
    result = _run([str(cli), "debug", "models", "-c", 'cli_auth_credentials_store="file"'], 30, env)
    try:
        rows = json.loads(result.stdout)["models"]
    except (ValueError, KeyError, TypeError):
        return {"available": False, "error": "codex debug models returned no catalog",
                "version": version, "models": []}
    models = []
    for row in sorted((r for r in rows if isinstance(r, dict) and r.get("visibility") == "list"),
                      key=lambda r: r.get("priority", 999)):
        name = str(row.get("slug", ""))
        if MODEL_NAME.match(name):
            models.append({"name": name, "label": str(row.get("display_name") or _label(CODEX, name)),
                           "description": str(row.get("description") or ""),
                           "context_tokens": int(row.get("context_window") or CONTEXT_TOKENS[CODEX]),
                           "reasoning_levels": [level.get("effort") for level in
                                                row.get("supported_reasoning_levels", [])
                                                if isinstance(level, dict)]})
    return {"available": bool(models), "error": "" if models else "no listed Codex models",
            "version": version, "models": models, "default": codex_default_model()}


def discover(provider: str) -> dict:
    """What one CLI offers now; cached so catalog reads stay cheap."""
    with _DISCOVERY_LOCK:
        cached = _DISCOVERY.get(provider)
        if cached and time.monotonic() - cached[0] < DISCOVERY_TTL_SECONDS:
            return cached[1]
        try:
            found = _discover(provider)
        except (OSError, subprocess.TimeoutExpired, CloudSessionError) as exc:
            found = {"available": False, "error": f"{type(exc).__name__}: {exc}", "version": "", "models": []}
        _DISCOVERY[provider] = (time.monotonic(), found)
        return found


def _env(provider: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in DROP_ENV}
    if provider == CODEX:
        env["CODEX_HOME"] = str(_codex_home())
    elif provider == ANTIGRAVITY:
        # Keep HOME intact so `agy` reads its signed-in Google AI Ultra session under
        # ~/.gemini/antigravity-cli/, while suppressing the completed-turn Hindsight bridge.
        env["OBSIDIENCE_SKIP_TURN_BRIDGE"] = "1"
    return env


def _resolved_effort(provider: str, cli_model: str, effort: str) -> str:
    """Map Obsidience effort to the provider CLI's highest supported level."""
    if provider == ANTIGRAVITY:
        name = (cli_model or DEFAULT).strip()
        if name.endswith(ANTIGRAVITY_EFFORT_SUFFIXES):
            return name.rsplit("-", 1)[-1]
        return ANTIGRAVITY_EFFORT[effort]
    target = EFFORT[effort]
    if provider != CODEX:
        return target
    found = discover(CODEX)
    name = cli_model or found.get("default") or ""
    entry = next((m for m in found.get("models", []) if m.get("name") == name), None)
    levels = entry.get("reasoning_levels") if isinstance(entry, dict) else None
    if not levels or target in levels:
        return target
    order = ("max", "xhigh", "high", "medium", "low")
    start = order.index(target) if target in order else 0
    for candidate in order[start:]:
        if candidate in levels:
            return candidate
    return levels[-1]


def _codex_argv(cli_model: str, effort: str, system: str, workdir: Path) -> list[str]:
    resolved_effort = _resolved_effort(CODEX, cli_model, effort)
    argv = [str(CLI[CODEX]), "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
            "--skip-git-repo-check", "--sandbox", "read-only", "--cd", str(workdir),
            "--json", "--color", "never",
            "--output-schema", str(workdir / "schema.json"),
            "--output-last-message", str(workdir / "last-message.json"),
            "-c", f'model_reasoning_effort="{resolved_effort}"',
            # auth.json in CODEX_HOME (the link), never a keyring entry keyed by this home.
            "-c", 'cli_auth_credentials_store="file"',
            # Standard tier only: never fast, priority or ultrafast.
            "-c", 'service_tier="default"', "-c", 'web_search="disabled"',
            # A JSON string literal is a valid TOML basic string.
            "-c", "developer_instructions=" + json.dumps(system)]
    if cli_model:
        argv += ["--model", cli_model]
    for feature in CODEX_DISABLED:
        argv += ["--disable", feature]
    return argv + ["-"]


def _claude_argv(cli_model: str, effort: str, system: str, schema: dict) -> list[str]:
    return [str(CLI[CLAUDE]), "-p", f"--model={cli_model}", f"--effort={EFFORT[effort]}",
            "--output-format=json", "--json-schema=" + json.dumps(schema),
            # No tools, hooks, MCP servers, CLAUDE.md or saved session; the login still works.
            "--tools=", "--safe-mode", "--no-session-persistence",
            f"--max-budget-usd={CLAUDE_SESSION_BUDGET_USD}", "--system-prompt=" + system]


def _antigravity_argv(cli_model: str, effort: str, workdir: Path) -> list[str]:
    resolved_model = _antigravity_model(cli_model, effort)
    return [
        str(CLI[ANTIGRAVITY]),
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--model", resolved_model,
        "--json-schema", str(workdir / "schema.json"),
        "--disable-slash-commands",
        "--settings", str(workdir / "settings.json"),
    ]


async def _communicate(argv: list[str], stdin: bytes, workdir: Path,
                       env: dict[str, str]) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, cwd=workdir, env=env, start_new_session=True)
    try:
        stdout, stderr = await process.communicate(stdin)
    except BaseException:
        # Cancellation or the caller's deadline: stop and join the whole CLI process group.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            await asyncio.shield(asyncio.wait_for(process.wait(), 5))
        except (TimeoutError, asyncio.CancelledError):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await asyncio.shield(process.wait())
        raise
    return process.returncode, stdout, stderr


def _tail(data: bytes) -> str:
    return data.decode(errors="replace").strip()[-500:]


def _codex_reply(code: int, stdout: bytes, stderr: bytes, workdir: Path) -> CloudReply:
    usage, errors, tools = {}, [], []
    for line in stdout.decode(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = event["usage"]
        elif kind in {"turn.failed", "error"}:
            detail = event.get("error") if isinstance(event.get("error"), dict) else event
            errors.append(str(detail.get("message") or detail)[:500])
        elif kind == "item.completed" and isinstance(event.get("item"), dict):
            if event["item"].get("type") in EFFECT_ITEMS:
                tools.append(str(event["item"].get("type")))
    try:
        content = (workdir / "last-message.json").read_text()
    except OSError:
        content = ""
    if errors or tools or code != 0 or not content.strip():
        raise CloudSessionError("Codex session failed: " + ("; ".join(errors) or
            (f"unexpected items {tools}" if tools else f"exit {code}: {_tail(stderr)}")))
    return CloudReply(content=content.strip(), finish_reason="stop",
                      completion_tokens=usage.get("output_tokens"), prompt_tokens=usage.get("input_tokens"),
                      provider_metrics={"cached_input_tokens": usage.get("cached_input_tokens", 0),
                                        "reasoning_tokens": usage.get("reasoning_output_tokens", 0)})


def _claude_reply(code: int, stdout: bytes, stderr: bytes) -> CloudReply:
    text = stdout.decode(errors="replace")
    try:
        payload = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        raise CloudSessionError(f"Claude Code returned no JSON result (exit {code}): {_tail(stderr)}") from None
    if payload.get("is_error") or payload.get("subtype") not in (None, "success"):
        raise CloudSessionError(f"Claude Code session failed: {payload.get('subtype')} "
                                f"{str(payload.get('result') or '')[:300]}")
    structured = payload.get("structured_output")
    if not isinstance(structured, dict):
        raise CloudSessionError("Claude Code returned no structured output")
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    models = payload.get("modelUsage") if isinstance(payload.get("modelUsage"), dict) else {}
    return CloudReply(content=json.dumps(structured), finish_reason="stop",
                      completion_tokens=usage.get("output_tokens"),
                      prompt_tokens=sum(int(usage.get(key) or 0) for key in (
                          "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
                      provider_metrics={"cached_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
                                        "cost_usd": float(payload.get("total_cost_usd") or 0.0),
                                        "resolved_models": sorted(models)})


def _antigravity_reply(code: int, stdout: bytes, stderr: bytes) -> CloudReply:
    result_payload: dict | None = None
    errors: list[str] = []
    tools: list[str] = []
    for line in stdout.decode(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("event")
        if kind == "step_update":
            step = (event.get("step_update") if isinstance(event.get("step_update"), dict)
                    else event.get("step") if isinstance(event.get("step"), dict) else {})
            step_type = event.get("step_type") or step.get("step_type")
            tool_name = event.get("tool") or event.get("name") or step.get("tool") or step.get("tool_name")
            if step_type in {"tool", "tool_call", "tool_use", "function_call"} or tool_name:
                tools.append(str(tool_name or step_type or "tool"))
            if step.get("state") == "ERROR":
                detail = step.get("error") or step.get("message") or "step_update error"
                errors.append(str(detail)[:500])
        elif kind == "error":
            detail = event.get("error") if isinstance(event.get("error"), dict) else event
            errors.append(str(detail.get("message") or detail)[:500])
        elif kind == "result" and isinstance(event.get("result"), dict):
            result_payload = event["result"]
    if tools:
        raise CloudSessionError(f"Antigravity session failed: unexpected tool steps {tools}")
    if errors:
        raise CloudSessionError("Antigravity session failed: " + "; ".join(errors))
    if result_payload is None:
        raise CloudSessionError(f"Antigravity returned no result event (exit {code}): {_tail(stderr)}")
    if code != 0 or result_payload.get("status") != "SUCCESS":
        detail = (result_payload.get("error") or result_payload.get("message")
                  or result_payload.get("status") or f"exit {code}")
        raise CloudSessionError(f"Antigravity session failed: {str(detail)[:300]}")
    structured = result_payload.get("structured_output")
    if not isinstance(structured, dict):
        raise CloudSessionError("Antigravity returned no structured output")
    usage = result_payload.get("usage") if isinstance(result_payload.get("usage"), dict) else {}
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    thinking_tokens = int(usage.get("thinking_tokens") or 0)
    cache_read_tokens = int(usage.get("cache_read_tokens") or 0)
    total_tokens = usage.get("total_tokens")
    metrics: dict = {
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "thinking_tokens": thinking_tokens,
        "reasoning_tokens": thinking_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cached_input_tokens": cache_read_tokens,
    }
    if total_tokens is not None:
        metrics["total_tokens"] = int(total_tokens)
    if result_payload.get("conversation_id"):
        metrics["conversation_id"] = str(result_payload["conversation_id"])
    return CloudReply(
        content=json.dumps(structured),
        finish_reason="stop",
        completion_tokens=int(output_tokens) if output_tokens is not None else None,
        prompt_tokens=int(input_tokens) if input_tokens is not None else None,
        provider_metrics=metrics,
    )


async def complete(provider: str, cli_model: str, system: str, prompt: str, schema: dict,
                   effort: str) -> CloudReply:
    """One structured session; the caller owns the deadline and cancellation."""
    if effort not in EFFORT:
        raise ValueError(f"reasoning effort must be one of: {', '.join(EFFORT)}")
    if provider == CLAUDE and not cli_model:
        raise ValueError("a Claude session needs a model alias")
    if provider not in PROVIDERS:
        raise ValueError(f"unknown cloud provider: {provider}")
    if provider != ANTIGRAVITY and len(system.encode()) > SYSTEM_ARG_MAX:
        prompt = f"# SYSTEM INSTRUCTIONS\n\n{system}\n\n# END\n\n{prompt}"
        system = "Follow the SYSTEM INSTRUCTIONS block at the top of the message."
    started = time.monotonic()
    # An empty private working directory: no project instructions or files to read.
    with tempfile.TemporaryDirectory(prefix="obsidience-cloud-") as directory:
        workdir = Path(directory)
        if provider == CODEX:
            (workdir / "schema.json").write_text(json.dumps(schema))
            argv = _codex_argv(cli_model, effort, system, workdir)
            stdin_bytes = prompt.encode()
        elif provider == ANTIGRAVITY:
            (workdir / "schema.json").write_text(json.dumps(schema))
            (workdir / "settings.json").write_text(json.dumps(ANTIGRAVITY_SETTINGS))
            argv = _antigravity_argv(cli_model, effort, workdir)
            full_prompt = f"# SYSTEM INSTRUCTIONS\n\n{system}\n\n# REQUEST\n\n{prompt}" if system else prompt
            stdin_bytes = (json.dumps({"event": "user", "message": {"content": full_prompt}}) + "\n").encode()
        else:
            argv = _claude_argv(cli_model, effort, system, schema)
            stdin_bytes = prompt.encode()
        code, stdout, stderr = await _communicate(argv, stdin_bytes, workdir, _env(provider))
        if provider == CODEX:
            reply = _codex_reply(code, stdout, stderr, workdir)
        elif provider == ANTIGRAVITY:
            reply = _antigravity_reply(code, stdout, stderr)
        else:
            reply = _claude_reply(code, stdout, stderr)
    resolved_model = (_antigravity_model(cli_model, effort) if provider == ANTIGRAVITY
                      else (cli_model or DEFAULT))
    reply.provider_metrics.update(provider=provider, cli_model=resolved_model,
                                  effort=_resolved_effort(provider, cli_model, effort),
                                  generation_ms=round((time.monotonic() - started) * 1000))
    return reply


async def session(model, system: str, prompt: str, schema: dict, effort: str = "medium", *,
                  timeout_seconds: float | None = None) -> CloudReply:
    """Run one bounded structured cloud session from a ModelSpec or `provider:model` id."""
    if isinstance(model, str):
        info = describe(model)
        provider, cli_model = info["provider"], info["cli_model"]
    else:
        provider = getattr(model, "provider", "")
        cli_model = getattr(model, "cli_model", "")
        if provider not in PROVIDERS:
            raise ValueError(f"not a cloud session model: {getattr(model, 'id', model)}")
    deadline = SESSION_SECONDS if timeout_seconds is None else timeout_seconds
    async with asyncio.timeout(deadline):
        return await complete(provider, cli_model, system, prompt, schema, effort)
