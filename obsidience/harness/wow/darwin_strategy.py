"""Proactive Darwin strategy research loop for Squancher in World of Warcraft: Forever.

Builds a deterministic, compact character state brief from SavedVariables
(``savedvars.py``) augmented with live telemetry (``LIVE_INBOX``), ingests it as
an immutable raw Source via ``knowledge.source.ingest_source()`` so it flows
through ``source.added`` -> Darwin (``Tasks/research/learn``) ->
``source.inbox`` -> Alexandria (``Tasks/ingest``) ->
``Games/WoW/Squancher/Squancher-Strategy-Plan.md``, and reads back the latest
authored strategy note for Squancher and the proactive impulse engine.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from ..config import CONFIG
from ..execution import trace as action_trace
from ..knowledge.source import SourceError, ingest_source
from .live_inbox import LIVE_INBOX
from .savedvars import load_obsidience_db, select_character, summarize_character

log = logging.getLogger(__name__)

STRATEGY_VAULT_REL = "Games/WoW/Squancher/Squancher-Strategy-Plan.md"
STRATEGY_VAULT_BRANCH = "Games/WoW/Squancher/"
_STRATEGY_DIR_REL = Path("Games/WoW/Squancher")
_STATE_FILENAME = "wow-darwin-strategy.json"

MIN_QUEUE_COOLDOWN_S = 180.0
UNCHANGED_MAX_AGE_S = 3600.0
ROUTINE_SYNC_INTERVAL_S = 1200.0
_HIGH_PRIORITY_REASONS = frozenset({"level_up", "zone_change", "missing"})

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(?P<meta>.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.DOTALL)
_TABLE_DIVIDER_RE = re.compile(r"^\|\s*:?-{2,}:?(?:\s*\|\s*:?-{2,}:?)*\s*\|?$")
_QUALITY_NAMES: dict[int, str] = {
    0: "Poor",
    1: "Common",
    2: "Uncommon",
    3: "Rare",
    4: "Epic",
    5: "Legendary",
    6: "Artifact",
    7: "Heirloom",
}
_COSMETIC_SLOTS = frozenset({"Shirt", "Tabard", "Ammo"})
_EARLY_CORE_SLOTS: tuple[str, ...] = (
    "Chest",
    "Legs",
    "Waist",
    "Feet",
    "Wrist",
    "Hands",
    "Back",
    "MainHand",
    "Ranged",
)
_MID_CORE_SLOTS: tuple[str, ...] = ("Head", "Shoulder")

_LOCK = threading.Lock()

__all__ = [
    "STRATEGY_VAULT_REL",
    "build_character_research_brief",
    "load_strategy_brief",
    "maybe_schedule_strategy_research",
    "strategy_status",
]


def _state_path() -> Path:
    return CONFIG.runtime_dir / _STATE_FILENAME


def _safe_slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(value or "").strip()).strip("-").lower()
    return slug or "squancher"


def _collapse_ws(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def _load_state_locked() -> dict[str, Any]:
    path = _state_path()
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError):
        pass
    return {}


def _save_state_locked(state: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".wow-darwin-strategy-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def _parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    """Return ``(frontmatter_dict, stripped_body)`` without raising on malformed YAML."""
    match = _FRONTMATTER_RE.match(raw)
    if match is None:
        return {}, raw.strip()
    meta: dict[str, Any] = {}
    try:
        parsed = yaml.safe_load(match.group("meta"))
        if isinstance(parsed, dict):
            meta = parsed
    except yaml.YAMLError:
        meta = {}
    body = raw[match.end() :].strip()
    return meta, body


def _is_deprecated_meta(meta: dict[str, Any]) -> bool:
    if not isinstance(meta, dict):
        return False
    for key in ("status", "article_status"):
        if str(meta.get(key) or "").strip().lower() == "deprecated":
            return True
    if meta.get("deprecated") is True:
        return True
    if meta.get("superseded_by"):
        return True
    nested = meta.get("obsidience")
    if isinstance(nested, dict):
        if str(nested.get("status") or "").strip().lower() == "deprecated":
            return True
        if nested.get("superseded_by"):
            return True
    return False


def _matches_strategy_filename(name: str) -> bool:
    lower = name.lower()
    if lower == Path(STRATEGY_VAULT_REL).name.lower():
        return True
    return fnmatch.fnmatch(lower, "*strategy*plan*.md") or fnmatch.fnmatch(lower, "*strategy*.md")


def _find_latest_strategy_note() -> tuple[Path, str, float] | None:
    """Locate the newest non-deprecated strategy note under ``Games/WoW/Squancher/``."""
    strategy_dir = CONFIG.vault_dir / _STRATEGY_DIR_REL
    if not strategy_dir.is_dir():
        return None

    exact_name = Path(STRATEGY_VAULT_REL).name.lower()
    best: tuple[tuple[float, int, str], Path, str, float] | None = None

    try:
        entries = list(strategy_dir.iterdir())
    except OSError:
        return None

    for path in entries:
        if path.name.startswith((".", "_")) or path.suffix.lower() != ".md":
            continue
        if not _matches_strategy_filename(path.name):
            continue
        try:
            st = path.stat()
            if not path.is_file():
                continue
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        meta, body = _parse_frontmatter(raw)
        if _is_deprecated_meta(meta):
            continue

        lower = path.name.lower()
        tie_rank = 2 if lower == exact_name else (1 if fnmatch.fnmatch(lower, "*strategy*plan*.md") else 0)
        sort_key = (st.st_mtime, tie_rank, path.name)
        if best is None or sort_key > best[0]:
            best = (sort_key, path, body, st.st_mtime)

    if best is None:
        return None
    return best[1], best[2], best[3]


def _extract_summary_lines(body: str, *, max_lines: int = 16) -> list[str]:
    lines: list[str] = []
    in_sources_section = False
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            heading_lower = line.lstrip("#").strip().lower()
            if heading_lower in {"sources", "references", "citations", "evidence & freshness"}:
                in_sources_section = True
                continue
            in_sources_section = False
            lines.append(line)
        elif in_sources_section:
            continue
        elif line in {"---", "***", "___"} or _TABLE_DIVIDER_RE.match(line):
            continue
        elif line.startswith("- **Suggested Vault Branch:**") or line.startswith("- **Target Article:**"):
            continue
        else:
            lines.append(_collapse_ws(line))
        if len(lines) >= max_lines:
            break
    return lines


def load_strategy_brief(*, max_chars: int = 1800) -> dict[str, Any]:
    """Load the latest authored Darwin strategy note from ``Games/WoW/Squancher/``."""
    found = _find_latest_strategy_note()
    if found is None:
        return {
            "found": False,
            "path": "",
            "ref": "",
            "age_seconds": 0.0,
            "text": "",
            "summary_lines": [],
        }

    path, body, mtime = found
    rel_path = path.relative_to(CONFIG.vault_dir).as_posix()
    ref = rel_path[:-3] if rel_path.endswith(".md") else rel_path
    age_seconds = round(max(0.0, time.time() - mtime), 1)
    bound = max(0, int(max_chars))
    text = body[:bound].rstrip() if bound > 0 else ""
    return {
        "found": True,
        "path": rel_path,
        "ref": ref,
        "age_seconds": age_seconds,
        "text": text,
        "summary_lines": _extract_summary_lines(body),
    }


def _fresh_live_context() -> dict[str, Any] | None:
    try:
        ctx = LIVE_INBOX.fresh_context()
        return ctx if isinstance(ctx, dict) else None
    except Exception:
        return None


def _analyze_gear(gear: list[Any], level: int) -> tuple[list[dict[str, Any]], list[str], str]:
    """Classify equipped combat gear and compute a deterministic weak-gear signature."""
    equipped: list[dict[str, Any]] = []
    equipped_slots: set[str] = set()

    for raw in gear:
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        slot = str(raw.get("slot") or "").strip()
        if not slot:
            continue
        equipped_slots.add(slot)
        quality_raw = raw.get("quality")
        quality = int(quality_raw) if isinstance(quality_raw, (int, float)) else 1
        ilvl_raw = raw.get("itemLevel")
        ilvl = int(ilvl_raw) if isinstance(ilvl_raw, (int, float)) else 0
        item_id = raw.get("itemId")
        cosmetic = slot in _COSMETIC_SLOTS

        flags: list[str] = []
        if not cosmetic:
            if quality <= 0:
                flags.append("POOR")
            elif quality == 1 and (level >= 10 or (ilvl > 0 and level - ilvl >= 3)):
                flags.append("COMMON")
            if level > 0 and ilvl > 0 and (level - ilvl) >= 6:
                flags.append(f"LOW iLvl (-{level - ilvl})")
            elif level > 0 and ilvl > 0 and (level - ilvl) >= 3 and quality <= 1:
                flags.append(f"AGING iLvl (-{level - ilvl})")

        equipped.append({
            "slot": slot,
            "name": str(raw["name"]),
            "item_id": item_id,
            "item_level": ilvl,
            "quality": quality,
            "quality_name": _QUALITY_NAMES.get(quality, str(quality)),
            "enchant_id": raw.get("enchantId"),
            "cosmetic": cosmetic,
            "weak": bool(flags),
            "flags": flags,
        })

    expected_slots = list(_EARLY_CORE_SLOTS) + (list(_MID_CORE_SLOTS) if level >= 15 else [])
    missing_core = [slot for slot in expected_slots if slot not in equipped_slots]

    weak_equipped = [item for item in equipped if not item["cosmetic"] and item["weak"]]
    weak_equipped.sort(key=lambda x: (x["quality"], x["item_level"], x["slot"]))
    if not weak_equipped:
        combat_items = [item for item in equipped if not item["cosmetic"]]
        combat_items.sort(key=lambda x: (x["quality"], x["item_level"], x["slot"]))
        weak_equipped = combat_items[:4]

    sig_parts = [
        f"{item['slot']}:{item['item_id'] or item['name']}:q{item['quality']}:i{item['item_level']}"
        for item in weak_equipped[:6]
    ]
    sig_parts.extend(f"{slot}:EMPTY" for slot in missing_core)
    weak_gear_sig = "|".join(sig_parts)
    return equipped, missing_core, weak_gear_sig


def _quest_flags(quest: dict[str, Any], player_level: int) -> list[str]:
    flags: list[str] = []
    if quest.get("isComplete"):
        flags.append("COMPLETE")
    tag = str(quest.get("tag") or quest.get("questTag") or "").strip()
    is_elite = bool(quest.get("isElite")) or ("elite" in tag.lower())
    suggested_group = quest.get("suggestedGroup")
    is_group = (
        (isinstance(suggested_group, (int, float)) and suggested_group > 1)
        or ("group" in tag.lower())
        or ("dungeon" in tag.lower())
        or ("raid" in tag.lower())
    )
    title_lower = str(quest.get("title") or "").lower()
    if is_elite or "(elite)" in title_lower:
        flags.append("ELITE")
    elif tag:
        flags.append(tag.upper())
    if is_group and "GROUP" not in flags:
        grp_suffix = f" ({int(suggested_group)})" if isinstance(suggested_group, (int, float)) and suggested_group > 1 else ""
        flags.append(f"GROUP{grp_suffix}")

    q_level = quest.get("level")
    if isinstance(q_level, (int, float)) and q_level > 0 and player_level > 0:
        delta = int(q_level) - player_level
        if delta >= 3:
            flags.append(f"HARD (+{delta} lvls)")
        elif delta >= 2:
            flags.append(f"+{delta} lvls")
        elif delta <= -6:
            flags.append("LOW")
    return flags


def _quests_signature(quests: list[Any]) -> str:
    canonical: list[str] = []
    for q in quests:
        if not isinstance(q, dict) or not q.get("title"):
            continue
        qid = q.get("questId")
        key = str(qid) if qid is not None else _collapse_ws(q.get("title"))
        lvl = int(q["level"]) if isinstance(q.get("level"), (int, float)) else 0
        done = 1 if q.get("isComplete") else 0
        canonical.append(f"{key}:{lvl}:{done}")
    canonical.sort()
    raw = "|".join(canonical)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16] if raw else "none"


def _professions_signature(profs: dict[str, Any]) -> str:
    parts: list[str] = []
    for cat in ("primary", "secondary"):
        entries = [
            f"{e.get('name')}:{int(e.get('rank') or 0)}/{int(e.get('maxRank') or 0)}"
            for e in (profs.get(cat) or [])
            if isinstance(e, dict) and e.get("name")
        ]
        entries.sort()
        if entries:
            parts.append(f"{cat}:{','.join(entries)}")
    return "|".join(parts) if parts else "none"


def _format_spell_power(val: Any) -> str | None:
    if isinstance(val, (int, float)):
        return str(int(val)) if val > 0 else None
    if isinstance(val, dict):
        sp_max = val.get("max")
        by_school = val.get("bySchool") if isinstance(val.get("bySchool"), dict) else {}
        nonzero = [
            f"{school.title()} {int(amount)}"
            for school, amount in by_school.items()
            if isinstance(amount, (int, float)) and amount > 0
        ]
        if isinstance(sp_max, (int, float)) and sp_max > 0:
            return f"{int(sp_max)} ({', '.join(nonzero)})" if nonzero else str(int(sp_max))
        if nonzero:
            return ", ".join(nonzero)
    return None


def build_character_research_brief(reason: str = "state_change") -> tuple[str, dict[str, Any]]:
    """Build a compact Markdown Darwin research brief and deterministic state fingerprint."""
    clean_reason = _collapse_ws(reason) or "state_change"
    db = load_obsidience_db()
    live_ctx = _fresh_live_context()
    live_player = live_ctx.get("player") if isinstance(live_ctx, dict) and isinstance(live_ctx.get("player"), dict) else {}

    char_key: str | None = None
    snap: dict[str, Any] | None = None
    if db.get("available"):
        live_name = str(live_player.get("name") or "").strip()
        if live_name:
            char_key, snap = select_character(db, live_name)
        if not char_key or not isinstance(snap, dict):
            char_key, snap = select_character(db)

    summary = summarize_character(char_key, snap) if char_key and isinstance(snap, dict) else {}

    if not summary and not live_player:
        empty_fp = {
            "available": False,
            "character": "",
            "level": 0,
            "zone": "",
            "quests_sig": "",
            "weak_gear_sig": "",
            "unspent_talents": 0,
            "professions_sig": "",
            "fingerprint": "",
        }
        return "", empty_fp

    ident = summary.get("identity") if isinstance(summary.get("identity"), dict) else {}
    loc = summary.get("location") if isinstance(summary.get("location"), dict) else {}
    currency = summary.get("currency") if isinstance(summary.get("currency"), dict) else {}
    stats_summary = summary.get("statsSummary") if isinstance(summary.get("statsSummary"), dict) else {}
    talents_summary = summary.get("talentsSummary") if isinstance(summary.get("talentsSummary"), dict) else {}
    pet = summary.get("pet") if isinstance(summary.get("pet"), dict) else {}
    bags_summary = summary.get("bagsSummary") if isinstance(summary.get("bagsSummary"), dict) else {}

    raw_stats = snap.get("stats") if isinstance(snap, dict) and isinstance(snap.get("stats"), dict) else {}
    raw_talents = snap.get("talents") if isinstance(snap, dict) and isinstance(snap.get("talents"), dict) else {}
    raw_profs = snap.get("professions") if isinstance(snap, dict) and isinstance(snap.get("professions"), dict) else {}
    gear = snap.get("gear") if isinstance(snap, dict) and isinstance(snap.get("gear"), list) else []
    quests = snap.get("quests") if isinstance(snap, dict) and isinstance(snap.get("quests"), list) else []
    reps = snap.get("reputations") if isinstance(snap, dict) and isinstance(snap.get("reputations"), list) else []

    name = str(ident.get("name") or live_player.get("name") or char_key or "Squancher")
    live_matches = bool(live_player) and (
        not ident.get("name") or str(live_player.get("name") or "").lower() == name.lower()
    )

    realm = str((live_player.get("realm") if live_matches else None) or ident.get("realm") or "Forever")
    race = str(ident.get("race") or (live_player.get("race") if live_matches else "") or "")
    cls = str(ident.get("class") or (live_player.get("class") if live_matches else "") or "")
    faction = str(ident.get("faction") or (live_player.get("faction") if live_matches else "") or "")
    guild = str(ident.get("guild") or "")

    sv_level = int(ident["level"]) if isinstance(ident.get("level"), (int, float)) else 0
    live_level = int(live_player["level"]) if live_matches and isinstance(live_player.get("level"), (int, float)) else 0
    level = max(sv_level, live_level) if (sv_level or live_level) else 0

    zone = str((live_player.get("zone") if live_matches and live_player.get("zone") else None) or loc.get("zone") or "")
    subzone = str(
        (live_player.get("subzone") if live_matches and live_player.get("subzone") else None)
        or loc.get("subzone")
        or ""
    )
    coords_x = live_player.get("x") if live_matches and live_player.get("x") is not None else loc.get("x")
    coords_y = live_player.get("y") if live_matches and live_player.get("y") is not None else loc.get("y")
    hearth = str(loc.get("bindLocation") or "")

    unspent_raw = talents_summary.get("unspentPoints", raw_talents.get("unspentPoints", 0))
    unspent_talents = int(unspent_raw) if isinstance(unspent_raw, (int, float)) else 0

    equipped, missing_core, weak_gear_sig = _analyze_gear(gear, level)
    quests_sig = _quests_signature(quests)
    professions_sig = _professions_signature(raw_profs)

    fp_core = {
        "character": name,
        "level": level,
        "zone": zone,
        "quests_sig": quests_sig,
        "weak_gear_sig": weak_gear_sig,
        "unspent_talents": unspent_talents,
        "professions_sig": professions_sig,
    }
    fingerprint = hashlib.sha256(
        json.dumps(fp_core, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    fp_dict: dict[str, Any] = {
        "available": True,
        **fp_core,
        "fingerprint": fingerprint,
    }

    now_iso = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    lines: list[str] = [
        f"# WoW: Forever Strategy Research Brief — {name} (Level {level} {race} {cls})".replace("  ", " "),
        "",
        f"- **Suggested Vault Branch:** `{STRATEGY_VAULT_BRANCH}`",
        f"- **Target Article:** `{STRATEGY_VAULT_REL}`",
        f"- **Trigger Reason:** `{clean_reason}`",
        f"- **State Fingerprint:** `{fingerprint[:16]}`",
        f"- **Generated At:** `{now_iso}`",
    ]

    # Character overview
    zone_desc = zone or "Unknown"
    if subzone and subzone != zone_desc:
        zone_desc = f"{zone_desc} — {subzone}"
    if coords_x is not None and coords_y is not None:
        zone_desc += f" ({coords_x}, {coords_y})"

    xp_line = ""
    if ident.get("xp") is not None and ident.get("xpMax"):
        pct = ident.get("xpPct")
        xp_line = f"{ident['xp']} / {ident['xpMax']}" + (f" ({pct:.1f}%)" if isinstance(pct, (int, float)) else "")
        rested = ident.get("restedXp")
        if isinstance(rested, (int, float)) and rested > 0:
            xp_line += f", Rested {int(rested)}"

    group_info = live_ctx.get("group") if isinstance(live_ctx, dict) and isinstance(live_ctx.get("group"), dict) else {}
    group_size = int(group_info.get("size") or 0) if live_matches else 0
    group_str = f"In {'Raid' if group_info.get('inRaid') else 'Party'} ({group_size})" if group_size > 1 else "Solo"

    sv_iso = str(ident.get("exportedIso") or db.get("last_exported_iso") or "")
    freshness = f"SavedVariables: `{sv_iso}` (age {db.get('age_seconds', '?')}s)" if sv_iso else "SavedVariables: unavailable"
    if live_matches and live_ctx and live_ctx.get("iso"):
        freshness += f"; Live SAPI push: `{live_ctx['iso']}`"

    lines.extend([
        "",
        "## Character Snapshot",
        f"- **Character:** {name} ({realm}) — Level **{level}** {race} {cls} ({faction or 'Unknown Faction'})"
        + (f", Guild: {guild}" if guild else ", Solo / No Guild"),
        f"- **Location:** {zone_desc}" + (f" | **Hearth:** {hearth}" if hearth else "") + f" | **Group:** {group_str}",
    ])
    if xp_line:
        lines.append(f"- **XP:** {xp_line}")
    gold_str = str(currency.get("formatted") or "").strip()
    if gold_str or bags_summary.get("totalSlots"):
        bag_str = (
            f"{bags_summary.get('freeSlots', '?')} free / {bags_summary.get('totalSlots', '?')} total"
            if bags_summary.get("totalSlots")
            else "—"
        )
        lines.append(f"- **Gold:** {gold_str or '—'} | **Bags:** {bag_str}")
    lines.append(f"- **Snapshot Freshness:** {freshness}")

    # Combat stats & attributes
    stat_bits: list[str] = []
    if stats_summary.get("healthMax") is not None:
        hp_part = f"HP {stats_summary['healthMax']}"
        if live_matches and live_player.get("healthPct") is not None:
            hp_part += f" (live {live_player['healthPct']}%)"
        stat_bits.append(hp_part)
    if stats_summary.get("powerMax") is not None:
        stat_bits.append(f"{stats_summary.get('powerName') or 'Resource'} {stats_summary['powerMax']}")
    if stats_summary.get("armor") is not None:
        stat_bits.append(f"Armor {stats_summary['armor']}")
    if stats_summary.get("attackPower"):
        stat_bits.append(f"Melee AP {stats_summary['attackPower']}")
    if stats_summary.get("rangedAttackPower"):
        stat_bits.append(f"Ranged AP {stats_summary['rangedAttackPower']}")
    if stats_summary.get("meleeCrit"):
        stat_bits.append(f"Melee Crit {stats_summary['meleeCrit']:.2f}%")
    if stats_summary.get("rangedCrit"):
        stat_bits.append(f"Ranged Crit {stats_summary['rangedCrit']:.2f}%")
    if stats_summary.get("spellCrit"):
        stat_bits.append(f"Spell Crit {stats_summary['spellCrit']:.2f}%")
    sp_fmt = _format_spell_power(stats_summary.get("spellPower"))
    if sp_fmt:
        stat_bits.append(f"Spell Power {sp_fmt}")
    if stats_summary.get("healingBonus"):
        stat_bits.append(f"Healing +{stats_summary['healingBonus']}")
    if stats_summary.get("avgItemLevelEquipped"):
        stat_bits.append(f"Avg Equipped iLvl {stats_summary['avgItemLevelEquipped']:.2f}")

    attrs = stats_summary.get("attributes") if isinstance(stats_summary.get("attributes"), dict) else {}
    attr_bits: list[str] = []
    for key, label in (("strength", "STR"), ("agility", "AGI"), ("stamina", "STA"), ("intellect", "INT"), ("spirit", "SPI")):
        val = attrs.get(key)
        if isinstance(val, dict) and val.get("effective") is not None:
            attr_bits.append(f"{label} {val['effective']}")

    weap_bits: list[str] = []
    rdmg = raw_stats.get("rangedDamage") if isinstance(raw_stats.get("rangedDamage"), dict) else {}
    if rdmg.get("min") is not None and rdmg.get("max") is not None:
        rspeed = raw_stats.get("rangedSpeed")
        weap_bits.append(f"Ranged {rdmg['min']}-{rdmg['max']}" + (f" ({rspeed}s)" if rspeed else ""))
    mdmg = raw_stats.get("mainHandDamage") if isinstance(raw_stats.get("mainHandDamage"), dict) else {}
    if mdmg.get("min") is not None and mdmg.get("max") is not None:
        mspeed = raw_stats.get("mainHandSpeed")
        weap_bits.append(f"Melee {mdmg['min']}-{mdmg['max']}" + (f" ({mspeed}s)" if mspeed else ""))

    if stat_bits or attr_bits or weap_bits:
        lines.append("")
        lines.append("## Combat Stats & Attributes")
        if stat_bits:
            lines.append("- **Core:** " + " | ".join(stat_bits))
        if attr_bits:
            lines.append("- **Attributes:** " + ", ".join(attr_bits))
        if weap_bits:
            lines.append("- **Weapon Output:** " + " | ".join(weap_bits))

    # Active Pet
    lines.append("")
    lines.append("## Active Pet")
    if pet.get("exists"):
        pet_bits = [f"**{pet.get('name') or 'Pet'}**"]
        if pet.get("level"):
            pet_bits.append(f"Lv {pet['level']}")
        if pet.get("family"):
            pet_bits.append(str(pet["family"]))
        if pet.get("healthMax"):
            pet_bits.append(f"{pet['healthMax']} HP")
        if pet.get("happiness"):
            pet_bits.append(f"Happiness: {pet['happiness']}")
        if pet.get("loyalty"):
            pet_bits.append(f"Loyalty: {pet['loyalty']}")
        lines.append("- " + " — ".join(pet_bits))
    else:
        lines.append("- None active.")

    # Talents
    lines.append("")
    lines.append("## Talents")
    tabs = raw_talents.get("tabs") if isinstance(raw_talents.get("tabs"), list) else []
    split_parts = [f"{t.get('name', '?')}: {t.get('pointsSpent', 0)}" for t in tabs if isinstance(t, dict)]
    unspent_flag = f"**{unspent_talents} UNSPENT**" if unspent_talents > 0 else "0"
    if split_parts:
        lines.append(f"- **Split:** {' / '.join(split_parts)} | **Unspent Points:** {unspent_flag}")
    else:
        lines.append(f"- **Unspent Points:** {unspent_flag}")
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        alloc = [x for x in (tab.get("talents") or []) if isinstance(x, dict) and (x.get("rank") or 0) > 0]
        if alloc:
            items = ", ".join(f"{x.get('name')} ({x.get('rank')}/{x.get('maxRank')})" for x in alloc)
            lines.append(f"- **{tab.get('name')}:** {items}")

    # Professions
    lines.append("")
    lines.append("## Professions & Skills")
    primary_profs = [p for p in (raw_profs.get("primary") or []) if isinstance(p, dict) and p.get("name")]
    secondary_profs = [p for p in (raw_profs.get("secondary") or []) if isinstance(p, dict) and p.get("name")]
    weapon_skills = [p for p in (raw_profs.get("weaponSkills") or []) if isinstance(p, dict) and p.get("name")]
    if primary_profs:
        p_str = ", ".join(f"{p['name']} ({p.get('rank', 0)}/{p.get('maxRank', 0)})" for p in primary_profs)
        if len(primary_profs) < 2:
            p_str += f" — **OPEN PRIMARY SLOT ({2 - len(primary_profs)} free)**"
        lines.append(f"- **Primary:** {p_str}")
    else:
        lines.append("- **Primary:** None learned yet (**2 open primary slots**)")
    if secondary_profs:
        s_str = ", ".join(f"{p['name']} ({p.get('rank', 0)}/{p.get('maxRank', 0)})" for p in secondary_profs)
        lines.append(f"- **Secondary:** {s_str}")
    if weapon_skills:
        w_str = ", ".join(f"{p['name']} ({p.get('rank', 0)}/{p.get('maxRank', 0)})" for p in weapon_skills[:8])
        lines.append(f"- **Weapon Skills:** {w_str}")

    # Equipped Gear
    lines.append("")
    lines.append("## Equipped Gear (Weakest Slots Flagged)")
    weak_list = [item for item in equipped if not item["cosmetic"] and item["weak"]]
    weak_list.sort(key=lambda x: (x["quality"], x["item_level"], x["slot"]))
    if weak_list or missing_core:
        priority_bits = [
            f"`{item['slot']}` ({item['name']}, iLvl {item['item_level']}, {item['quality_name']})"
            for item in weak_list[:6]
        ]
        priority_bits.extend(f"`{slot}` (EMPTY)" for slot in missing_core)
        lines.append("- **Priority Upgrade Targets:** " + "; ".join(priority_bits))
    if equipped:
        lines.append("")
        lines.append("| Slot | Item | iLvl | Quality | Notes |")
        lines.append("| --- | --- | --- | --- | --- |")
        for item in equipped:
            note_bits = list(item["flags"])
            if item["cosmetic"]:
                note_bits.append("Cosmetic")
            if item.get("enchant_id"):
                note_bits.append(f"Enchant {item['enchant_id']}")
            flag_str = ", ".join(note_bits) if note_bits else "—"
            lines.append(
                f"| {item['slot']} | {item['name'].replace('|', '/')} | {item['item_level'] or '—'} | {item['quality_name']} | {flag_str} |"
            )
    else:
        lines.append("- No equipped gear recorded in snapshot.")

    # Active Quests
    lines.append("")
    lines.append("## Active Quests")
    if quests:
        for q in quests[:35]:
            if not isinstance(q, dict) or not q.get("title"):
                continue
            hdr = f"[{q['header']}] " if q.get("header") else ""
            lvl = f" (Lv {q['level']})" if q.get("level") else ""
            flags = _quest_flags(q, level)
            flag_str = f" [{' | '.join(flags)}]" if flags else ""
            objs = [
                _collapse_ws(o.get("text"))
                for o in (q.get("objectives") or [])
                if isinstance(o, dict) and _collapse_ws(o.get("text"))
            ]
            obj_str = (": " + "; ".join(objs[:3])) if objs else ""
            lines.append(f"- {hdr}**{q['title']}**{lvl}{flag_str}{obj_str}")
    else:
        lines.append("- No active quests in quest log.")

    # Reputations
    if reps:
        rep_items = [
            f"{r['name']}: {r.get('standing', '?')} ({r.get('value', '?')}/{r.get('max', '?')})"
            for r in reps[:20]
            if isinstance(r, dict) and r.get("name")
        ]
        if rep_items:
            lines.append("")
            lines.append("## Reputations")
            lines.append("- " + "; ".join(rep_items))

    # Explicit Darwin Research Mandate
    cls_arg = (cls or "hunter").lower()
    faction_arg = (faction or "horde").lower()
    lines.extend([
        "",
        "## Research Mandate for Darwin",
        "",
        f"Research and synthesize a concrete, up-to-date **WoW: Forever Leveling & Gear Strategy Plan** for **{name}** "
        f"(Level {level} {race} {cls}, {faction or 'Horde'}, currently in **{zone or 'Azeroth'}**).",
        "",
        "### Verification Tools to Use",
        f"- Use `mcp.call` against `server:\"wowhead\"` (`wowhead_gear_upgrades` with flat args like "
        f"`{{\"slot\":\"chest\",\"level\":{level or 12},\"class_name\":\"{cls_arg}\",\"faction\":\"{faction_arg}\",\"limit\":4}}`, "
        "`wowhead_loot_table`, `wowhead_search`), `server:\"azeroth_wiki\"`, and `server:\"everloot\"` to verify exact "
        "WoW: Forever / Classic item stats, drop/quest sources, quest difficulty/elite tags, trainer spells, and dungeon drops.",
        "- Use `web.search` where helpful for WoW: Forever custom changes, quests, or leveling route guidance, and check "
        "existing vault Articles (`Games/WoW/wow-forever.md`, `Games/WoW/Squancher/Squancher-Strategy-Plan.md` if present).",
        "",
        "### Required Strategy Plan Sections",
        "1. **Immediate Tactical Priorities (Next 1–3 Levels)** — optimal quest order, turn-ins, and an explicit solo vs. "
        "group assessment for any Elite, dungeon, or hard quests in the log at current level, gear, and pet HP (verify "
        "whether quests like Fizzle Darkstorm / elite camps are soloable or group-recommended).",
        "2. **Top Gear Upgrades & Exact Sources** — concrete upgrades for the weakest/empty combat slots right now and "
        "over the next 3 levels (exact item names, key stats, and quest/boss/vendor/craft/AH source).",
        "3. **Dungeon, Trainer & Profession Milestones** — next dungeon worth running with key class drops, key trainer "
        "abilities and talent choices to pick next, and concrete profession steps (including any open primary profession slot).",
        "4. **Fresh Proactive Hooks (3–4 Short Pitches)** — 3 to 4 crisp, varied, grounded ideas Squancher can pitch on "
        "proactive activations so he never repeats stale defaults.",
        "",
        "### Output & Handoff Requirements",
        "- Keep the final strategy article concise (**~450–700 words**), clean, and scannable with tight headings and bullets.",
        f"- Preserve ``- **Suggested Vault Branch:** `{STRATEGY_VAULT_BRANCH}` `` and "
        f"``- **Target Article:** `{STRATEGY_VAULT_REL}` `` near the top of your synthesis.",
        f"- Hand off once via `source.handoff` with exact `source://` citations targeting `{STRATEGY_VAULT_REL}`.",
    ])

    brief_md = "\n".join(lines).strip() + "\n"
    return brief_md, fp_dict


def maybe_schedule_strategy_research(*, reason: str = "state_change", force: bool = False) -> dict[str, Any]:
    """Schedule a Darwin WoW strategy research pass via ``source.ingest_source`` if due."""
    clean_reason = _collapse_ws(reason) or "state_change"

    with _LOCK:
        brief_md, fp_info = build_character_research_brief(reason=clean_reason)
        strategy = load_strategy_brief()
        state = _load_state_locked()

        if not fp_info.get("available") or not brief_md:
            return {
                "scheduled": False,
                "skipped": True,
                "skip_reason": "no_character_data",
                "trigger_reason": clean_reason,
                "forced": bool(force),
                "strategy_found": strategy["found"],
                "strategy_ref": strategy["ref"],
                "fingerprint": fp_info,
            }

        now = time.time()
        last_triggered_at = float(state.get("last_triggered_at") or 0.0)
        since_last = (now - last_triggered_at) if last_triggered_at > 0 else float("inf")
        last_fp = str(state.get("last_fingerprint") or "")
        cur_fp = str(fp_info.get("fingerprint") or "")

        if not force:
            if since_last < MIN_QUEUE_COOLDOWN_S:
                return {
                    "scheduled": False,
                    "skipped": True,
                    "skip_reason": "recent_queue_cooldown",
                    "retry_after_seconds": round(MIN_QUEUE_COOLDOWN_S - since_last, 1),
                    "trigger_reason": clean_reason,
                    "forced": False,
                    "strategy_found": strategy["found"],
                    "strategy_ref": strategy["ref"],
                    "fingerprint": fp_info,
                    "last_source_id": state.get("last_source_id"),
                }

            if strategy["found"]:
                if last_fp and cur_fp == last_fp and strategy["age_seconds"] < UNCHANGED_MAX_AGE_S:
                    return {
                        "scheduled": False,
                        "skipped": True,
                        "skip_reason": "fingerprint_unchanged",
                        "retry_after_seconds": round(UNCHANGED_MAX_AGE_S - strategy["age_seconds"], 1),
                        "trigger_reason": clean_reason,
                        "forced": False,
                        "strategy_found": True,
                        "strategy_ref": strategy["ref"],
                        "fingerprint": fp_info,
                        "last_source_id": state.get("last_source_id"),
                    }

                if clean_reason == "savedvars_sync" and clean_reason not in _HIGH_PRIORITY_REASONS:
                    effective_age = min(since_last, strategy["age_seconds"])
                    if effective_age < ROUTINE_SYNC_INTERVAL_S:
                        return {
                            "scheduled": False,
                            "skipped": True,
                            "skip_reason": "routine_sync_cooldown",
                            "retry_after_seconds": round(ROUTINE_SYNC_INTERVAL_S - effective_age, 1),
                            "trigger_reason": clean_reason,
                            "forced": False,
                            "strategy_found": True,
                            "strategy_ref": strategy["ref"],
                            "fingerprint": fp_info,
                            "last_source_id": state.get("last_source_id"),
                        }

        char_slug = _safe_slug(str(fp_info.get("character") or "squancher"))
        source_ref = f"wow://strategy/{char_slug}"
        try:
            rec = ingest_source(
                source_type="import",
                source_ref=source_ref,
                media_type="text/markdown",
                captured_at=None,
                content=brief_md,
            )
        except SourceError as exc:
            log.warning("Darwin WoW strategy source ingest failed: %s", exc)
            action_trace.emit("error", "Darwin WoW strategy source ingest failed", [str(exc)[:300]])
            return {
                "scheduled": False,
                "skipped": False,
                "error": str(exc),
                "trigger_reason": clean_reason,
                "forced": bool(force),
                "strategy_found": strategy["found"],
                "strategy_ref": strategy["ref"],
                "fingerprint": fp_info,
            }

        triggered_iso = datetime.fromtimestamp(now, UTC).isoformat()
        new_state = {
            "schema_version": 1,
            "last_triggered_at": now,
            "last_triggered_iso": triggered_iso,
            "last_reason": clean_reason,
            "last_force": bool(force),
            "last_fingerprint": cur_fp,
            "last_character": fp_info.get("character"),
            "last_level": fp_info.get("level"),
            "last_zone": fp_info.get("zone"),
            "last_source_id": rec.get("id"),
            "last_source_citation": rec.get("citation"),
            "last_source_path": rec.get("source_path"),
            "trigger_count": int(state.get("trigger_count") or 0) + 1,
        }
        try:
            _save_state_locked(new_state)
        except OSError as exc:
            log.warning("Failed to persist Darwin WoW strategy state: %s", exc)

    from ..execution.scheduler import wake_scheduler

    wake_scheduler()
    occurrences = len(((rec.get("source_event") or {}).get("occurrences") or []))
    action_trace.emit(
        "event",
        f"Darwin WoW strategy research scheduled ({fp_info.get('character')} Lv {fp_info.get('level')})",
        [f"reason={clean_reason}", f"citation={rec.get('citation')}", f"occurrences={occurrences}"],
    )
    return {
        "scheduled": True,
        "skipped": False,
        "trigger_reason": clean_reason,
        "forced": bool(force),
        "source_id": rec.get("id"),
        "citation": rec.get("citation"),
        "source_path": rec.get("source_path"),
        "created": bool(rec.get("created")),
        "occurrences": occurrences,
        "triggered_at": now,
        "triggered_iso": triggered_iso,
        "strategy_found": strategy["found"],
        "strategy_ref": strategy["ref"],
        "fingerprint": fp_info,
    }


def strategy_status() -> dict[str, Any]:
    """Return current strategy note status combined with last trigger metadata."""
    with _LOCK:
        state = _load_state_locked()
    brief = load_strategy_brief(max_chars=600)
    now = time.time()
    last_triggered_at = float(state.get("last_triggered_at") or 0.0)
    since_last = round(max(0.0, now - last_triggered_at), 1) if last_triggered_at > 0 else None
    return {
        "target_path": STRATEGY_VAULT_REL,
        "state_path": str(_state_path()),
        "strategy": {
            "found": brief["found"],
            "path": brief["path"],
            "ref": brief["ref"],
            "age_seconds": brief["age_seconds"],
            "summary_lines": brief["summary_lines"],
            "preview": brief["text"],
        },
        "last_trigger": {
            "triggered_at": last_triggered_at or None,
            "triggered_iso": state.get("last_triggered_iso"),
            "seconds_since_trigger": since_last,
            "reason": state.get("last_reason"),
            "forced": bool(state.get("last_force", False)),
            "fingerprint": state.get("last_fingerprint"),
            "character": state.get("last_character"),
            "level": state.get("last_level"),
            "zone": state.get("last_zone"),
            "source_id": state.get("last_source_id"),
            "citation": state.get("last_source_citation"),
            "source_path": state.get("last_source_path"),
            "trigger_count": int(state.get("trigger_count") or 0),
        },
        "cooldowns": {
            "min_queue_seconds": MIN_QUEUE_COOLDOWN_S,
            "routine_sync_seconds": ROUTINE_SYNC_INTERVAL_S,
            "unchanged_max_age_seconds": UNCHANGED_MAX_AGE_S,
        },
    }
