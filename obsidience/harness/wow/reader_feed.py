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

_SKILL_ALIASES: dict[str, tuple[str, ...]] = {
    "wow.chat": ("wow.chat", "In-World Chat", "In-Game Chat"),
    "wow.state": (
        "wow.state",
        "Character State",
        "Character Sheet",
        "Quest Log",
        "Equipped Gear",
        "Professions",
        "Inventory",
        "Talents",
    ),
    "wow.waypoint": ("wow.waypoint", "3D Waypoint", "Waypoint", "Pin Waypoint", "Clear Waypoint"),
    "wow.panel": ("wow.panel", "Option Panel", "Choices", "Stage Choices", "Close Choices"),
    "mcp.inspect": ("mcp.inspect", "MCP Inspect", "Inspect Tools"),
    "mcp.call": (
        "mcp.call",
        "World Lookup (MCP)",
        "MCP",
        "Gear Upgrades",
        "Loot Table",
        "Wowhead",
        "Wowhead Search",
        "Wowhead Lookup",
        "Item Lookup",
        "Zone Map",
        "Everloot",
        "Everloot Lookup",
        "Azeroth Wiki",
    ),
    "observations.recall": ("observations.recall", "Memory Recall", "Recall Memory", "Memory", "Hindsight Recall"),
    "observations.retain": ("observations.retain", "Memory Retain", "Save Memory"),
    "vault.read": ("vault.read", "Read Dossier", "Lore Vault"),
    "vault.search": ("vault.search", "Search Knowledge", "Search Lore", "Browse Lore"),
}

_GRAPH_ROOT_ARTICLE_ID = "Agents/Squancher/Squancher"
_GRAPH_SKILLS_BRANCH: dict[str, Any] = {
    "id": "skills",
    "label": "Skills & Tools",
    "color": [0.75, 0.52, 0.99],
}
_GRAPH_CORE_COLOR: tuple[float, float, float] = (0.98, 0.40, 0.20)
_GRAPH_MAX_PEOPLE = 10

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


def _vec_norm(v: tuple[float, float, float]) -> tuple[float, float, float]:
    length = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if length < 1e-9:
        return (0.0, 1.0, 0.0)
    inv = 1.0 / length
    return (v[0] * inv, v[1] * inv, v[2] * inv)


def _vec_cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _tangent_basis(u: tuple[float, float, float]) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    ref = (0.0, 1.0, 0.0) if abs(u[1]) < 0.85 else (1.0, 0.0, 0.0)
    t1 = _vec_norm(_vec_cross(ref, u))
    t2 = _vec_norm(_vec_cross(u, t1))
    return t1, t2


def _unique_aliases(candidates: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for cand in candidates:
        s = str(cand or "").strip()
        if not s:
            continue
        k = s.casefold()
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def _compute_3d_graph_layout(
    branches: list[dict[str, Any]],
    articles: list[dict[str, Any]],
    links: list[dict[str, str]],
    people: list[dict[str, Any]],
    skills: list[dict[str, str]],
) -> dict[str, Any]:
    """Compute a deterministic Desktop-parity 3D forced spherical constellation layout."""
    golden_angle = math.pi * (3.0 - math.sqrt(5.0))
    all_branches: list[dict[str, Any]] = [dict(b) for b in branches]
    if not any(str(b.get("id") or "") == "skills" for b in all_branches):
        all_branches.append(dict(_GRAPH_SKILLS_BRANCH))

    branch_color: dict[str, tuple[float, float, float]] = {}
    branch_ids: list[str] = []
    for b in all_branches:
        bid = str(b["id"])
        col = b.get("color") or [0.75, 0.78, 0.85]
        branch_color[bid] = (float(col[0]), float(col[1]), float(col[2]))
        branch_ids.append(bid)

    # Prepare leaf node specs (excluding root article Agents/Squancher/Squancher which IS __core__).
    leaf_specs: list[dict[str, Any]] = []
    article_ids_in_graph: set[str] = set()
    link_degree: dict[str, int] = {}
    for lk in links:
        src = str(lk.get("source") or "")
        dst = str(lk.get("target") or "")
        if src == _GRAPH_ROOT_ARTICLE_ID or dst == _GRAPH_ROOT_ARTICLE_ID:
            continue
        if src and dst and src != dst:
            link_degree[src] = link_degree.get(src, 0) + 1
            link_degree[dst] = link_degree.get(dst, 0) + 1

    for art in sorted(articles, key=lambda a: str(a.get("id") or "").casefold()):
        aid = str(art.get("id") or "").strip()
        if not aid or aid == _GRAPH_ROOT_ARTICLE_ID:
            continue
        bid = str(art.get("branch") or "world")
        if bid not in branch_color:
            bid = "world"
        title = str(art.get("title") or Path(aid).name)
        base = Path(aid).name
        deg = link_degree.get(aid, 0)
        radius = min(0.52, 0.41 + 0.015 * min(deg, 7))
        shell_r = 0.88 + 0.035 * min(1.0, deg / 8.0)
        article_ids_in_graph.add(aid)
        leaf_specs.append({
            "id": aid,
            "label": title,
            "kind": "article",
            "branch": bid,
            "parent": f"branch:{bid}",
            "color": branch_color[bid],
            "radius": radius,
            "shell_r": shell_r,
            "aliases": _unique_aliases([aid, base, title]),
        })

    for sk in skills:
        sid = str(sk.get("id") or "").strip()
        if not sid:
            continue
        label = str(sk.get("label") or sid)
        alias_list = list(_SKILL_ALIASES.get(sid, ())) + [sid, label, f"skill:{sid}"]
        leaf_specs.append({
            "id": f"skill:{sid}",
            "label": label,
            "kind": "skill",
            "branch": "skills",
            "parent": "branch:skills",
            "color": branch_color["skills"],
            "radius": 0.43,
            "shell_r": 0.935,
            "aliases": _unique_aliases(alias_list),
        })

    seen_people: set[str] = set()
    for p in people:
        if len(seen_people) >= _GRAPH_MAX_PEOPLE:
            break
        pname = str(p.get("name") or "").strip()
        if not pname:
            continue
        pkey = pname.casefold()
        if pkey in seen_people:
            continue
        seen_people.add(pkey)
        stance = str(p.get("stance") or "").lower()
        p_col = branch_color.get("people", (0.44, 0.70, 0.98))
        if stance == "rival":
            p_col = (0.96, 0.44, 0.48)
        elif stance == "ally":
            p_col = (0.40, 0.88, 0.72)
        leaf_specs.append({
            "id": f"person:{pkey}",
            "label": pname,
            "kind": "person",
            "branch": "people",
            "parent": "branch:people",
            "color": p_col,
            "radius": 0.39,
            "shell_r": 0.965,
            "aliases": _unique_aliases([pname, f"person:{pkey}"]),
        })

    # Group leaf indices by branch.
    children_by_branch: dict[str, list[int]] = {bid: [] for bid in branch_ids}
    for idx, spec in enumerate(leaf_specs):
        children_by_branch.setdefault(spec["branch"], []).append(idx)

    # Seed branch hubs on an even Fibonacci sphere (r = 0.48), interleaved by load.
    n_branches = max(1, len(all_branches))
    sorted_by_load = sorted(
        branch_ids,
        key=lambda bid: (-len(children_by_branch.get(bid, [])), bid),
    )
    interleaved: list[str] = []
    lo, hi = 0, len(sorted_by_load) - 1
    while lo <= hi:
        interleaved.append(sorted_by_load[lo])
        if hi != lo:
            interleaved.append(sorted_by_load[hi])
        lo += 1
        hi -= 1

    branch_shell_r = 0.48
    branch_dirs: dict[str, tuple[float, float, float]] = {}
    for rank, bid in enumerate(interleaved):
        y = 1.0 - (2.0 * (rank + 0.5)) / n_branches
        y = max(-0.82, min(0.82, y))
        ring_r = math.sqrt(max(0.0, 1.0 - y * y))
        theta = golden_angle * rank + 0.35
        branch_dirs[bid] = _vec_norm((math.cos(theta) * ring_r, y, math.sin(theta) * ring_r))

    # Weighted branch-branch repulsion on the unit sphere so heavy branches claim wider sectors.
    branch_weight = {bid: 1.0 + 0.16 * len(children_by_branch.get(bid, [])) for bid in branch_ids}
    for it in range(36):
        step = 0.12 * (1.0 - 0.65 * (it / 36.0))
        forces: dict[str, list[float]] = {bid: [0.0, 0.0, 0.0] for bid in branch_ids}
        for i in range(len(branch_ids)):
            bi = branch_ids[i]
            pi = branch_dirs[bi]
            for j in range(i + 1, len(branch_ids)):
                bj = branch_ids[j]
                pj = branch_dirs[bj]
                dx, dy, dz = pi[0] - pj[0], pi[1] - pj[1], pi[2] - pj[2]
                d2 = max(0.04, dx * dx + dy * dy + dz * dz)
                d = math.sqrt(d2)
                w = branch_weight[bi] * branch_weight[bj]
                mag = min(2.0, (0.38 * w) / (d2 * d))
                fx, fy, fz = dx * mag, dy * mag, dz * mag
                forces[bi][0] += fx
                forces[bi][1] += fy
                forces[bi][2] += fz
                forces[bj][0] -= fx
                forces[bj][1] -= fy
                forces[bj][2] -= fz
        for bid in branch_ids:
            u = branch_dirs[bid]
            f = forces[bid]
            # Project force onto sphere tangent plane so branches glide cleanly.
            dot = f[0] * u[0] + f[1] * u[1] + f[2] * u[2]
            tx, ty, tz = f[0] - dot * u[0], f[1] - dot * u[1], f[2] - dot * u[2]
            tlen = math.sqrt(tx * tx + ty * ty + tz * tz)
            if tlen > 1e-6:
                scale = min(step, step * tlen) / tlen
                branch_dirs[bid] = _vec_norm((u[0] + tx * scale, u[1] + ty * scale, u[2] + tz * scale))

    # Seed each leaf in a spherical Fibonacci cone around its parent branch direction.
    leaf_pos: list[tuple[float, float, float]] = [(0.0, 1.0, 0.0)] * len(leaf_specs)
    for bid, idxs in children_by_branch.items():
        if not idxs:
            continue
        u = branch_dirs[bid]
        t1, t2 = _tangent_basis(u)
        count = len(idxs)
        cone_max = min(0.68, 0.22 + 0.046 * count)
        for local_i, leaf_idx in enumerate(idxs):
            sr = float(leaf_specs[leaf_idx]["shell_r"])
            if count == 1:
                ang = 0.20
                phi = golden_angle * (branch_ids.index(bid) + 1)
            else:
                frac = math.sqrt((local_i + 0.5) / count)
                ang = 0.14 + (cone_max - 0.14) * frac
                phi = golden_angle * local_i + 0.4 * branch_ids.index(bid)
            ca, sa = math.cos(ang), math.sin(ang)
            cp, sp = math.cos(phi), math.sin(phi)
            dx = u[0] * ca + (t1[0] * cp + t2[0] * sp) * sa
            dy = u[1] * ca + (t1[1] * cp + t2[1] * sp) * sa
            dz = u[2] * ca + (t1[2] * cp + t2[2] * sp) * sa
            nx, ny, nz = _vec_norm((dx, dy, dz))
            leaf_pos[leaf_idx] = (nx * sr, ny * sr, nz * sr)

    # Index cross-link pairs among graph article nodes for gentle 3D spring affinity.
    leaf_index_by_id = {spec["id"]: idx for idx, spec in enumerate(leaf_specs)}
    cross_pairs: list[tuple[int, int]] = []
    cross_edges_out: list[dict[str, str]] = []
    seen_cross: set[tuple[str, str]] = set()
    for lk in links:
        src = str(lk.get("source") or "")
        dst = str(lk.get("target") or "")
        if src == _GRAPH_ROOT_ARTICLE_ID or dst == _GRAPH_ROOT_ARTICLE_ID:
            continue
        if src not in article_ids_in_graph or dst not in article_ids_in_graph or src == dst:
            continue
        ek = (src, dst) if src < dst else (dst, src)
        if ek in seen_cross:
            continue
        seen_cross.add(ek)
        cross_edges_out.append({"a": ek[0], "b": ek[1], "kind": "cross"})
        cross_pairs.append((leaf_index_by_id[ek[0]], leaf_index_by_id[ek[1]]))

    # Run deterministic 3D Fruchterman-Reingold spherical relaxation.
    n_leaves = len(leaf_specs)
    total_iters = 60
    for it in range(total_iters):
        step = 0.13 * (1.0 - 0.72 * (it / float(total_iters)))
        fx = [0.0] * n_leaves
        fy = [0.0] * n_leaves
        fz = [0.0] * n_leaves

        # Global leaf-leaf Coulomb repulsion.
        for i in range(n_leaves):
            pix, piy, piz = leaf_pos[i]
            bi = leaf_specs[i]["branch"]
            for j in range(i + 1, n_leaves):
                dx = pix - leaf_pos[j][0]
                dy = piy - leaf_pos[j][1]
                dz = piz - leaf_pos[j][2]
                d2 = max(0.008, dx * dx + dy * dy + dz * dz)
                d = math.sqrt(d2)
                k_rep = 0.022 if bi == leaf_specs[j]["branch"] else 0.015
                mag = min(1.8, k_rep / (d2 * d))
                rx, ry, rz = dx * mag, dy * mag, dz * mag
                fx[i] += rx
                fy[i] += ry
                fz[i] += rz
                fx[j] -= rx
                fy[j] -= ry
                fz[j] -= rz

        # Parent-branch cone spring attraction.
        for i, spec in enumerate(leaf_specs):
            u = branch_dirs[spec["branch"]]
            sr = float(spec["shell_r"])
            k_par = 0.44 if spec["kind"] == "article" else 0.62
            fx[i] += k_par * (u[0] * sr - leaf_pos[i][0])
            fy[i] += k_par * (u[1] * sr - leaf_pos[i][1])
            fz[i] += k_par * (u[2] * sr - leaf_pos[i][2])

        # Gentle cross-link spring so wikilinked articles orient toward one another.
        for ia, ib in cross_pairs:
            dx = leaf_pos[ib][0] - leaf_pos[ia][0]
            dy = leaf_pos[ib][1] - leaf_pos[ia][1]
            dz = leaf_pos[ib][2] - leaf_pos[ia][2]
            fx[ia] += 0.05 * dx
            fy[ia] += 0.05 * dy
            fz[ia] += 0.05 * dz
            fx[ib] -= 0.05 * dx
            fy[ib] -= 0.05 * dy
            fz[ib] -= 0.05 * dz

        # Integrate tangentially onto each leaf's spherical shell.
        for i, spec in enumerate(leaf_specs):
            px, py, pz = leaf_pos[i]
            sr = float(spec["shell_r"])
            ux, uy, uz = _vec_norm((px, py, pz))
            dot = fx[i] * ux + fy[i] * uy + fz[i] * uz
            tx = fx[i] - dot * ux
            ty = fy[i] - dot * uy
            tz = fz[i] - dot * uz
            tlen = math.sqrt(tx * tx + ty * ty + tz * tz)
            if tlen > 1e-6:
                move = min(step, step * tlen) / tlen
                nx, ny, nz = _vec_norm((px + tx * move, py + ty * move, pz + tz * move))
                leaf_pos[i] = (nx * sr, ny * sr, nz * sr)

        # Every 6 iterations, nudge branch hubs toward the 3D centroid of their own leaves.
        if it < 42 and (it + 1) % 6 == 0:
            for bid, idxs in children_by_branch.items():
                if not idxs:
                    continue
                cx = sum(leaf_pos[idx][0] for idx in idxs) / len(idxs)
                cy = sum(leaf_pos[idx][1] for idx in idxs) / len(idxs)
                cz = sum(leaf_pos[idx][2] for idx in idxs) / len(idxs)
                cd = _vec_norm((cx, cy, cz))
                u = branch_dirs[bid]
                branch_dirs[bid] = _vec_norm((u[0] * 0.80 + cd[0] * 0.20, u[1] * 0.80 + cd[1] * 0.20, u[2] * 0.80 + cd[2] * 0.20))

    # Assemble locked v2 3D graph contract.
    nodes: list[dict[str, Any]] = [
        {
            "id": "__core__",
            "label": "Squancher",
            "kind": "core",
            "branch": "agent",
            "depth": 0,
            "x": 0.0,
            "y": 0.0,
            "z": 0.0,
            "r": round(_GRAPH_CORE_COLOR[0], 3),
            "g": round(_GRAPH_CORE_COLOR[1], 3),
            "b": round(_GRAPH_CORE_COLOR[2], 3),
            "radius": 1.0,
            "parent": "",
            "aliases": [_GRAPH_ROOT_ARTICLE_ID, "Squancher", f"agent:{_GRAPH_ROOT_ARTICLE_ID}"],
        }
    ]
    edges: list[dict[str, str]] = []

    for b in all_branches:
        bid = str(b["id"])
        u = branch_dirs[bid]
        col = branch_color[bid]
        bx, by, bz = u[0] * branch_shell_r, u[1] * branch_shell_r, u[2] * branch_shell_r
        b_node_id = f"branch:{bid}"
        nodes.append({
            "id": b_node_id,
            "label": str(b.get("label") or bid.title()),
            "kind": "branch",
            "branch": bid,
            "depth": 1,
            "x": round(bx, 4),
            "y": round(by, 4),
            "z": round(bz, 4),
            "r": round(col[0], 3),
            "g": round(col[1], 3),
            "b": round(col[2], 3),
            "radius": 0.68,
            "parent": "__core__",
            "aliases": _unique_aliases([bid, str(b.get("label") or ""), b_node_id]),
        })
        edges.append({"a": "__core__", "b": b_node_id, "kind": "taxonomy"})

    for idx, spec in enumerate(leaf_specs):
        px, py, pz = leaf_pos[idx]
        col = spec["color"]
        nodes.append({
            "id": spec["id"],
            "label": spec["label"],
            "kind": spec["kind"],
            "branch": spec["branch"],
            "depth": 2,
            "x": round(px, 4),
            "y": round(py, 4),
            "z": round(pz, 4),
            "r": round(col[0], 3),
            "g": round(col[1], 3),
            "b": round(col[2], 3),
            "radius": round(float(spec["radius"]), 2),
            "parent": spec["parent"],
            "aliases": spec["aliases"],
        })
        edges.append({"a": spec["parent"], "b": spec["id"], "kind": "taxonomy"})

    edges.extend(cross_edges_out)
    return {
        "version": 2,
        "layout": "spherical-force-3d",
        "nodes": nodes,
        "edges": edges,
    }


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
    branches_out = [dict(b) for b in _BRANCHES]
    graph_3d = _compute_3d_graph_layout(branches_out, articles, links, people, skills)

    return {
        "schema": 1,
        "companion": "Squancher",
        "generatedAt": now_ts,
        "generatedIso": now_iso,
        "branches": branches_out,
        "articles": articles,
        "links": links,
        "people": people,
        "skills": skills,
        "recentTurns": recent_turns,
        "graph": graph_3d,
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
            "graph_nodes": len(feed["graph"]["nodes"]),
            "graph_edges": len(feed["graph"]["edges"]),
        }
