"""Deterministic in-game Knowledge Reader feed generator for Squancher.

Scans Squancher's relevant Obsidience Vault Articles, internal wikilinks and
Markdown links, Allies & Rivals entries, SavedVariables talked-to players,
equipped Agent Skills, and recent SQLite RP turns — serializing them into a
self-bootstrapping Lua module (``obsidience/wow/addon/Obsidience/KnowledgeFeed.lua``)
that calls ``SquanchOn:LoadCompanionKnowledge(FEED)`` on load.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import CONFIG, PROJECT_ROOT
from ..knowledge.vault import WIKILINK_RE, load_note
from .bridge import wow_addon_dir
from .savedvars import load_obsidience_db, select_character

log = logging.getLogger(__name__)
_FEED_LOCK = threading.Lock()

REPO_FEED_PATH = PROJECT_ROOT / "obsidience" / "wow" / "addon" / "Obsidience" / "KnowledgeFeed.lua"
_MAX_ARTICLE_BODY_CHARS = 6000
_MAX_RECENT_TURNS = 10

_BRANCHES: list[dict[str, Any]] = [
    {"id": "agent", "label": "Agent & Identity", "color": [0.94, 0.74, 0.34]},
    {"id": "lore", "label": "Lore & Backstory", "color": [0.95, 0.45, 0.36]},
    {"id": "engineering", "label": "Racing & Engineering", "color": [0.28, 0.84, 0.92]},
    {"id": "journal", "label": "Campaign Journal", "color": [0.34, 0.86, 0.56]},
    {"id": "people", "label": "People & Allies", "color": [0.44, 0.70, 0.98]},
    {"id": "world", "label": "World & Guides", "color": [0.72, 0.52, 0.96]},
]

_SKILL_CATALOG: dict[str, tuple[str, str]] = {
    "wow.chat": ("In-World Chat", "world"),
    "wow.state": ("Character State", "world"),
    "wow.waypoint": ("3D Waypoint", "world"),
    "wow.panel": ("Option Panel", "world"),
    "mcp.inspect": ("MCP Inspect", "research"),
    "mcp.call": ("World Lookup (MCP)", "research"),
    "observations.recall": ("Memory Recall", "memory"),
    "observations.retain": ("Memory Retain", "memory"),
    "vault.read": ("Read Dossier", "knowledge"),
    "vault.search": ("Search Knowledge", "knowledge"),
}

_LUA_KEYWORDS = frozenset({
    "and", "break", "do", "else", "elseif", "end", "false", "for", "function",
    "goto", "if", "in", "local", "nil", "not", "or", "repeat", "return",
    "then", "true", "until", "while",
})
_LUA_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MD_LINK_HREF_RE = re.compile(r"\[[^\]]*\]\((/[^)\s#]+?\.md)(?:#[^)]*)?\)")
_BULLET_BOLD_RE = re.compile(r"^\s*[-*]\s+\*\*([^*]+?)\*\*\s*(?:[—–:\-]+)?\s*(.*)$")
_CLASS_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bwarlock\b", "WARLOCK"),
    (r"\bhunter\b", "HUNTER"),
    (r"\bwarrior\b", "WARRIOR"),
    (r"\bshaman\b", "SHAMAN"),
    (r"\bpriest\b", "PRIEST"),
    (r"\bmage\b", "MAGE"),
    (r"\brogue\b", "ROGUE"),
    (r"\bdruid\b", "DRUID"),
    (r"\bpaladin\b", "PALADIN"),
)
_RACE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bboar\b", "Boar"),
    (r"\bgoblins?\b", "Goblin"),
    (r"\bgnomes?\b", "Gnome"),
    (r"\borcs?\b", "Orc"),
    (r"\btrolls?\b", "Troll"),
    (r"\btauren\b", "Tauren"),
    (r"\bundead\b|\bforsaken\b", "Undead"),
    (r"\bdwar(?:f|ves)\b", "Dwarf"),
    (r"\bhumans?\b", "Human"),
    (r"\bnight\s+el(?:f|ves)\b", "Night Elf"),
    (r"\bblood\s+el(?:f|ves)\b", "Blood Elf"),
)
_ZONE_HINTS: tuple[str, ...] = (
    "Shimmering Flats",
    "Gadgetzan, Tanaris",
    "Thunder Ridge",
    "Razor Hill",
    "Sen'jin Village",
    "Orgrimmar",
    "Thunder Bluff",
    "Ratchet",
    "Booty Bay",
    "Swamp of Sorrows",
    "Stonard",
    "The Barrens",
    "Durotar",
)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _classify_branch(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/")
    if norm.startswith("Agents/Squancher/"):
        return "agent"
    if norm.startswith("Games/WoW/Characters/"):
        return "agent"
    if norm in {
        "Games/WoW/Squancher/Squancher-Lore.md",
        "Games/WoW/Squancher/Voice-and-Affectations.md",
    }:
        return "lore"
    if norm == "Games/WoW/Squancher/Mirage-Raceway-and-Engineering.md":
        return "engineering"
    if norm == "Games/WoW/Squancher/Campaign-Journal.md":
        return "journal"
    if norm == "Games/WoW/Squancher/Allies-and-Rivals.md":
        return "people"
    if norm.startswith("Games/WoW/Squancher/"):
        return "lore"
    return "world"


def _discover_vault_files() -> list[str]:
    vault = CONFIG.vault_dir
    rel_paths: list[str] = []
    seen: set[str] = set()

    def _add_glob(directory: Path, rel_prefix: str) -> None:
        if not directory.is_dir():
            return
        for child in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_file() or child.suffix != ".md" or child.name.startswith("."):
                continue
            rel = f"{rel_prefix}/{child.name}"
            if rel not in seen:
                seen.add(rel)
                rel_paths.append(rel)

    _add_glob(vault / "Agents" / "Squancher", "Agents/Squancher")
    _add_glob(vault / "Games" / "WoW" / "Squancher", "Games/WoW/Squancher")
    _add_glob(vault / "Games" / "WoW" / "Characters", "Games/WoW/Characters")
    _add_glob(vault / "Games" / "WoW", "Games/WoW")
    _add_glob(vault / "Websites" / "Wowhead", "Websites/Wowhead")
    return rel_paths


def _truncate_body(body: str, max_chars: int = _MAX_ARTICLE_BODY_CHARS) -> str:
    cleaned = (body or "").replace("\r\n", "\n").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    lines = cleaned.split("\n")
    out: list[str] = []
    total = 0
    for line in lines:
        add = len(line) + (1 if out else 0)
        if total + add > max_chars - 24:
            break
        out.append(line)
        total += add
    if not out:
        return cleaned[: max_chars - 3].rstrip() + "..."
    return "\n".join(out).rstrip() + "\n\n... (truncated)"


def _normalize_ref_candidate(raw: str) -> str:
    s = str(raw or "").strip()
    if s.startswith("[[") and s.endswith("]]"):
        s = s[2:-2].strip()
    s = s.split("|", 1)[0].split("#", 1)[0].strip().lstrip("/")
    if s.lower().endswith(".md"):
        s = s[:-3]
    return s


def _collect_raw_links(note: Any) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def _push(raw: str) -> None:
        cand = _normalize_ref_candidate(raw)
        if not cand or cand.startswith("source://") or cand.startswith("@"):
            return
        key = cand.casefold()
        if key not in seen:
            seen.add(key)
            found.append(cand)

    for link in getattr(note, "links", None) or []:
        _push(link)

    meta = getattr(note, "meta", None) or {}
    for field in ("knowledge", "required_context", "skills", "links", "related_refs"):
        val = meta.get(field)
        items = val if isinstance(val, list) else ([val] if isinstance(val, str) else [])
        for item in items:
            if isinstance(item, str):
                wiki_hits = WIKILINK_RE.findall(item)
                if wiki_hits:
                    for h in wiki_hits:
                        _push(h)
                else:
                    _push(item)

    body = str(getattr(note, "body", "") or "")
    for m in WIKILINK_RE.finditer(body):
        _push(m.group(1))
    for m in _MD_LINK_HREF_RE.finditer(body):
        _push(m.group(1))
    return found


def _extract_skills(agent_meta: dict[str, Any]) -> list[dict[str, str]]:
    raw_skills = agent_meta.get("skills")
    if not isinstance(raw_skills, list):
        obs = agent_meta.get("obsidience")
        raw_skills = obs.get("skills") if isinstance(obs, dict) else []
    skills: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_skills or []:
        if not isinstance(item, str):
            continue
        ref = _normalize_ref_candidate(item)
        skill_id = ref.split("/", 1)[-1] if ref.lower().startswith("skills/") else ref
        skill_id = skill_id.strip()
        if not skill_id or skill_id in seen:
            continue
        seen.add(skill_id)
        if skill_id in _SKILL_CATALOG:
            label, group = _SKILL_CATALOG[skill_id]
        else:
            prefix = skill_id.split(".", 1)[0]
            group = {"wow": "world", "mcp": "research", "observations": "memory", "vault": "knowledge"}.get(
                prefix, "other"
            )
            label = skill_id.replace(".", " ").replace("_", " ").title()
        skills.append({"id": skill_id, "label": label, "group": group})
    return skills


def _strip_inline_markdown(text: str) -> str:
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", str(text or ""))
    s = s.replace("**", "").replace("__", "").replace("`", "").replace("*", "")
    return " ".join(s.split()).strip()


def _infer_pattern(text: str, patterns: tuple[tuple[str, str], ...]) -> str:
    for pat, value in patterns:
        if re.search(pat, text, re.IGNORECASE):
            return value
    return ""


def _infer_zone(text: str) -> str:
    for zone in _ZONE_HINTS:
        if re.search(r"\b" + re.escape(zone) + r"\b", text, re.IGNORECASE):
            return zone
    return ""


def _parse_allies_and_rivals(note: Any) -> list[dict[str, Any]]:
    if note is None:
        return []
    people: list[dict[str, Any]] = []
    seen: set[str] = set()
    section = ""
    stance_default = "neutral"

    for raw_line in str(note.body or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("##"):
            section = line.lstrip("#").strip()
            low = section.lower()
            if "companion" in low or "allies" in low or "friend" in low:
                stance_default = "ally"
            elif "rival" in low or "grudge" in low or "enem" in low:
                stance_default = "rival"
            elif "horde" in low or "mirage" in low or "tinker" in low or "contact" in low:
                stance_default = "friendly"
            else:
                stance_default = "neutral"
            continue

        if re.match(r"^[-*]\s+\*[^*]", line):
            # Italicized placeholder hint line (not an actual entry).
            continue
        m = _BULLET_BOLD_RE.match(line)
        if not m:
            continue
        raw_head = _strip_inline_markdown(m.group(1)).rstrip(":").strip()
        raw_summary = _strip_inline_markdown(m.group(2)).strip()
        if not raw_head:
            continue

        paren_meta = ""
        pm = re.match(r"^(.+?)\s*\(([^)]+)\)\s*$", raw_head)
        if pm:
            display_name = pm.group(1).strip()
            paren_meta = pm.group(2).strip()
        else:
            display_name = raw_head

        if not display_name or len(display_name) > 80:
            continue
        key = display_name.casefold()
        if key in seen:
            continue
        seen.add(key)

        combined = f"{raw_head} {raw_summary}"
        stance = stance_default
        if re.search(r"\bneutral\b", paren_meta, re.IGNORECASE):
            stance = "neutral"
        elif re.search(r"\bfriendly\b", paren_meta, re.IGNORECASE):
            stance = "friendly"
        elif re.search(r"\bhostile\b|\brival\b|\bbounty\b", combined, re.IGNORECASE) and stance_default != "ally":
            stance = "rival"

        summary = raw_summary
        if paren_meta and paren_meta.lower() not in summary.lower():
            summary = f"({paren_meta}) {summary}".strip()

        people.append({
            "name": display_name,
            "kind": "npc",
            "race": _infer_pattern(combined, _RACE_PATTERNS),
            "classFile": _infer_pattern(combined, _CLASS_PATTERNS),
            "guild": "",
            "zone": _infer_zone(combined),
            "stance": stance,
            "summary": summary[:320],
            "source": "memory",
            "articleRef": note.ref,
        })
    return people


def _merge_savedvars_people(base_people: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_key: dict[str, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    for entry in base_people:
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        key = name.casefold()
        if key not in by_key:
            item = dict(entry)
            by_key[key] = item
            ordered.append(item)

    try:
        db = load_obsidience_db()
    except Exception as exc:
        log.debug("reader_feed: load_obsidience_db skipped: %s", exc)
        return ordered
    if not isinstance(db, dict) or not db.get("available"):
        return ordered

    chars = db.get("characters")
    if not isinstance(chars, dict) or not chars:
        return ordered

    snaps: list[dict[str, Any]] = []
    primary_key, primary_snap = select_character(db)
    if isinstance(primary_snap, dict):
        snaps.append(primary_snap)
    for k, snap in chars.items():
        if k != primary_key and isinstance(snap, dict):
            snaps.append(snap)

    for snap in snaps:
        raw_people = snap.get("people")
        if not isinstance(raw_people, list):
            continue
        for p in raw_people:
            if not isinstance(p, dict):
                continue
            name = str(p.get("name") or "").strip()
            if not name:
                continue
            key = name.casefold()
            existing = by_key.get(key)
            if existing is not None:
                for field in ("realm", "race", "classFile", "className", "guild", "faction", "zone", "note"):
                    val = p.get(field)
                    if val and not existing.get(field):
                        existing[field] = str(val).strip()
                if p.get("level") and not existing.get("level"):
                    existing["level"] = p["level"]
                guid_val = str(p.get("guid") or "").strip()
                if guid_val.startswith("Player-") or (
                    isinstance(p.get("interactions"), (int, float))
                    and p["interactions"] > 0
                    and " " not in name
                ):
                    existing["kind"] = "player"
                if p.get("interactions"):
                    existing["interactions"] = max(int(existing.get("interactions") or 0), int(p["interactions"]))
                if p.get("lastSeen"):
                    existing["lastSeen"] = max(int(existing.get("lastSeen") or 0), int(p["lastSeen"]))
                if p.get("firstSeen") and not existing.get("firstSeen"):
                    existing["firstSeen"] = int(p["firstSeen"])
                if p.get("addedFriend"):
                    existing["addedFriend"] = True
                    existing["friendTag"] = str(p.get("friendTag") or "Squancher Added").strip() or "Squancher Added"
                if isinstance(p.get("recentLines"), list) and p["recentLines"] and not existing.get("recentLines"):
                    existing["recentLines"] = [str(line)[:160] for line in p["recentLines"][:5] if line]
            else:
                stance = str(p.get("stance") or "unknown").strip().lower()
                if stance not in {"ally", "friendly", "neutral", "rival", "unknown"}:
                    stance = "unknown"
                summary = str(p.get("summary") or p.get("note") or "").strip()[:320]
                guid_val = str(p.get("guid") or "").strip()
                p_kind = str(p.get("kind") or "").strip().lower()
                if p_kind not in {"player", "npc"}:
                    if guid_val.startswith("Player-"):
                        p_kind = "player"
                    elif (guid_val and not guid_val.startswith("Player-")) or (" " in name):
                        p_kind = "npc"
                    else:
                        p_kind = "player"
                item: dict[str, Any] = {
                    "name": name,
                    "kind": p_kind,
                    "race": str(p.get("race") or "").strip(),
                    "classFile": str(p.get("classFile") or "").strip(),
                    "guild": str(p.get("guild") or "").strip(),
                    "zone": str(p.get("zone") or "").strip(),
                    "stance": stance,
                    "summary": summary,
                    "source": str(p.get("source") or "chat").strip() or "chat",
                }
                if p.get("realm"):
                    item["realm"] = str(p["realm"]).strip()
                if p.get("className"):
                    item["className"] = str(p["className"]).strip()
                if isinstance(p.get("level"), (int, float)) and p["level"] > 0:
                    item["level"] = int(p["level"])
                if p.get("faction"):
                    item["faction"] = str(p["faction"]).strip()
                if isinstance(p.get("interactions"), (int, float)) and p["interactions"] > 0:
                    item["interactions"] = int(p["interactions"])
                if isinstance(p.get("firstSeen"), (int, float)) and p["firstSeen"] > 0:
                    item["firstSeen"] = int(p["firstSeen"])
                if isinstance(p.get("lastSeen"), (int, float)) and p["lastSeen"] > 0:
                    item["lastSeen"] = int(p["lastSeen"])
                if p.get("note"):
                    item["note"] = str(p["note"]).strip()[:240]
                if p.get("addedFriend"):
                    item["addedFriend"] = True
                    item["friendTag"] = str(p.get("friendTag") or "Squancher Added").strip() or "Squancher Added"
                if isinstance(p.get("recentLines"), list) and p["recentLines"]:
                    item["recentLines"] = [str(line)[:160] for line in p["recentLines"][:5] if line]
                by_key[key] = item
                ordered.append(item)

    return ordered


def _load_recent_turns(limit: int = _MAX_RECENT_TURNS) -> list[dict[str, Any]]:
    db_path = CONFIG.runtime_dir / "squancher-chat.sqlite3"
    if not db_path.is_file():
        return []
    turns: list[dict[str, Any]] = []
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """
            SELECT
                u.id AS id,
                u.created_at AS ts,
                u.source AS source,
                u.text AS prompt,
                a.text AS reply,
                a.actions_json AS actions_json
            FROM turns u
            LEFT JOIN turns a
                ON a.reply_to_turn_id = u.id AND a.role = 'assistant'
            WHERE u.role = 'user' AND u.state = 'completed'
            ORDER BY u.created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        for row in rows:
            actions: list[Any] = []
            raw_acts = row["actions_json"]
            if isinstance(raw_acts, str) and raw_acts.strip():
                try:
                    parsed = json.loads(raw_acts)
                    if isinstance(parsed, list):
                        for act in parsed[:6]:
                            if isinstance(act, dict):
                                actions.append({
                                    "action": str(act.get("action") or ""),
                                    "target": str(act.get("target") or ""),
                                    "text": str(act.get("text") or "")[:180],
                                    "ok": bool(act.get("ok", True)),
                                })
                            elif isinstance(act, str) and act.strip():
                                actions.append(act.strip()[:180])
                except ValueError:
                    pass
            prompt_text = " ".join(str(row["prompt"] or "").split())[:260]
            reply_text = " ".join(str(row["reply"] or "").split())[:360]
            turns.append({
                "id": str(row["id"] or ""),
                "ts": int(round(float(row["ts"] or 0.0))),
                "source": str(row["source"] or "voice"),
                "prompt": prompt_text,
                "reply": reply_text,
                "actions": actions,
            })
    except Exception as exc:
        log.debug("reader_feed: recentTurns sqlite read skipped: %s", exc)
    finally:
        if con is not None:
            con.close()
    return turns


def build_reader_feed() -> dict[str, Any]:
    """Build the complete schema-1 Knowledge Reader feed dictionary (zero LLM)."""
    now_ts = int(time.time())
    now_iso = datetime.fromtimestamp(now_ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    notes: list[tuple[str, Any]] = []
    for rel_path in _discover_vault_files():
        if rel_path.endswith("-placeholder.md"):
            continue
        note = load_note(rel_path)
        if note is None:
            continue
        if str(note.meta.get("status") or "").lower() == "deprecated":
            continue
        notes.append((rel_path, note))

    # Build lookup indexes across included articles so links resolve cleanly.
    by_ref: dict[str, str] = {}
    by_base: dict[str, str] = {}
    by_title: dict[str, str] = {}
    for _, note in notes:
        ref = note.ref
        by_ref[ref.casefold()] = ref
        by_base.setdefault(Path(ref).name.casefold(), ref)
        by_title.setdefault(note.title.casefold(), ref)

    def _resolve_target(cand: str) -> str | None:
        key = cand.casefold()
        if key in by_ref:
            return by_ref[key]
        if "/" not in cand:
            if key in by_base:
                return by_base[key]
            if key in by_title:
                return by_title[key]
        return None

    articles: list[dict[str, Any]] = []
    links: list[dict[str, str]] = []
    seen_edges: set[tuple[str, str]] = set()
    agent_meta: dict[str, Any] = {}
    allies_note: Any = None

    for rel_path, note in notes:
        if note.ref == "Agents/Squancher/Squancher":
            agent_meta = note.meta
        if note.ref == "Games/WoW/Squancher/Allies-and-Rivals":
            allies_note = note

        resolved_links: list[str] = []
        seen_out: set[str] = set()
        for raw_link in _collect_raw_links(note):
            target = _resolve_target(raw_link)
            if not target or target == note.ref:
                continue
            if target not in seen_out:
                seen_out.add(target)
                resolved_links.append(target)
            edge_key = (note.ref, target) if note.ref < target else (target, note.ref)
            if edge_key not in seen_edges:
                seen_edges.add(edge_key)
                links.append({"source": note.ref, "target": target})

        folder = str(Path(note.ref).parent).replace("\\", "/")
        if folder == ".":
            folder = ""
        raw_tags = note.meta.get("tags")
        tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
        kind = str(note.meta.get("kind") or note.meta.get("type") or note.kind or "knowledge").strip()

        articles.append({
            "id": note.ref,
            "title": str(note.title or Path(note.ref).name),
            "branch": _classify_branch(rel_path),
            "folder": folder,
            "kind": kind,
            "description": str(note.meta.get("description") or "").strip()[:320],
            "tags": tags,
            "body": _truncate_body(note.body, _MAX_ARTICLE_BODY_CHARS),
            "links": resolved_links,
        })

    base_people = _parse_allies_and_rivals(allies_note)
    people = _merge_savedvars_people(base_people)
    skills = _extract_skills(agent_meta)
    recent_turns = _load_recent_turns(_MAX_RECENT_TURNS)

    return {
        "schema": 1,
        "companion": "Squancher",
        "generatedAt": now_ts,
        "generatedIso": now_iso,
        "branches": [dict(b) for b in _BRANCHES],
        "articles": articles,
        "links": links,
        "people": people,
        "skills": skills,
        "recentTurns": recent_turns,
    }


def _lua_escape_string(s: str) -> str:
    out: list[str] = ['"']
    for ch in s:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 32 or code == 127:
            out.append(f"\\{code:03d}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _to_lua(value: Any, indent: int = 0) -> str:
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return "0"
        return f"{value:.6g}"
    if isinstance(value, str):
        return _lua_escape_string(value)
    if isinstance(value, (list, tuple)):
        if not value:
            return "{}"
        if all(isinstance(v, (int, float, bool)) for v in value) and len(value) <= 6:
            return "{ " + ", ".join(_to_lua(v, indent) for v in value) + " }"
        pad = "  " * (indent + 1)
        close_pad = "  " * indent
        items = [f"{pad}{_to_lua(v, indent + 1)}," for v in value]
        return "{\n" + "\n".join(items) + f"\n{close_pad}}}"
    if isinstance(value, dict):
        if not value:
            return "{}"
        pad = "  " * (indent + 1)
        close_pad = "  " * indent
        entries: list[str] = []
        for k, v in value.items():
            if v is None:
                continue
            ks = str(k)
            if _LUA_IDENT_RE.match(ks) and ks not in _LUA_KEYWORDS:
                lhs = ks
            else:
                lhs = f"[{_lua_escape_string(ks)}]"
            entries.append(f"{pad}{lhs} = {_to_lua(v, indent + 1)},")
        if not entries:
            return "{}"
        return "{\n" + "\n".join(entries) + f"\n{close_pad}}}"
    return _lua_escape_string(str(value))


def render_knowledge_feed_lua(feed: dict[str, Any]) -> str:
    """Serialize a Knowledge Reader feed dictionary into a valid self-bootstrapping Lua module."""
    table_src = _to_lua(feed, indent=0)
    return (
        "-- Auto-generated by obsidience.harness.wow.reader_feed — do not edit by hand.\n"
        "local addonName, addon = ...\n"
        "addon = addon or _G.ObsidienceBridge or {}\n"
        "_G.ObsidienceBridge = addon\n"
        f"local FEED = {table_src}\n"
        "addon.knowledgeFeed = FEED\n"
        "local function pushFeed()\n"
        "  local sq = _G.SquanchOn\n"
        "  if sq and type(sq.LoadCompanionKnowledge) == \"function\" then\n"
        "    pcall(sq.LoadCompanionKnowledge, sq, FEED)\n"
        "    return true\n"
        "  end\n"
        "  return false\n"
        "end\n"
        "addon.PushKnowledgeFeed = pushFeed\n"
        "if not pushFeed() then\n"
        "  local f = CreateFrame(\"Frame\")\n"
        "  f:RegisterEvent(\"PLAYER_LOGIN\")\n"
        "  f:RegisterEvent(\"PLAYER_ENTERING_WORLD\")\n"
        "  f:SetScript(\"OnEvent\", function(self)\n"
        "    if pushFeed() then self:UnregisterAllEvents() end\n"
        "  end)\n"
        "end\n"
    )


def sync_reader_feed(*, deploy_live: bool = True) -> dict[str, Any]:
    """Generate and atomically write ``KnowledgeFeed.lua`` to the repo (and live AddOns if enabled)."""
    with _FEED_LOCK:
        feed = build_reader_feed()
        lua_src = render_knowledge_feed_lua(feed)
        _atomic_write_text(REPO_FEED_PATH, lua_src)

        live_written = False
        live_path: str | None = None
        if deploy_live:
            try:
                addon_dir = wow_addon_dir()
                if addon_dir.is_dir():
                    target = addon_dir / "KnowledgeFeed.lua"
                    _atomic_write_text(target, lua_src)
                    live_written = True
                    live_path = str(target)
            except Exception as exc:
                log.warning("Failed to deploy live KnowledgeFeed.lua: %s", exc)

        return {
            "ok": True,
            "repo_path": str(REPO_FEED_PATH),
            "live_deployed": live_written,
            "live_path": live_path,
            "bytes": len(lua_src.encode("utf-8")),
            "generated_at": feed["generatedAt"],
            "articles": len(feed["articles"]),
            "links": len(feed["links"]),
            "people": len(feed["people"]),
            "skills": len(feed["skills"]),
            "recent_turns": len(feed["recentTurns"]),
        }
