"""Deterministic WoW: Forever character Knowledge publisher & SavedVariables watcher.

Modeled on ``knowledge/system.py``: reads ``Obsidience.lua`` SavedVariables via
``savedvars.py``, attests each character's structured snapshot in immutable
Source (``lane="wow"``, zero Darwin LLM churn), and renders compact OKF v0.3
reference Articles under ``Games/WoW/Characters/<Name>-<Realm>.md`` with hash
conflict preservation in ``obsidience/state/wow-knowledge.json``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from watchdog.events import FileSystemEventHandler
from watchdog.observers.inotify import InotifyObserver

from ..config import CONFIG
from ..knowledge import format as article_format
from ..knowledge.source import capture_wow_evidence
from ..knowledge.vault import NOTE_WRITE_LOCK, _atomic_write, canonical_body, load_note, write_note
from .bridge import wow_addon_name, wow_config
from .chat_memory import ingest_chat_entries
from .savedvars import load_obsidience_db, savedvars_dir

log = logging.getLogger(__name__)
_SYNC_LOCK = threading.Lock()
_QUALITY_NAMES = {
    0: "Poor",
    1: "Common",
    2: "Uncommon",
    3: "Rare",
    4: "Epic",
    5: "Legendary",
    6: "Artifact",
    7: "Heirloom",
}


def _state_path() -> Path:
    return CONFIG.runtime_dir / "wow-knowledge.json"


def _hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _safe_slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(value or "").strip()).strip("-").lower()
    return slug or "character"


def _cell(value: Any) -> str:
    if value is None:
        return "—"
    return str(value).replace("|", "\\|").replace("\n", " ").strip() or "—"


def _read_state() -> dict[str, Any]:
    path = _state_path()
    if not path.exists():
        return {"schema_version": 1, "updated_at": None, "characters": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("characters"), dict):
        return {"schema_version": 1, "updated_at": None, "characters": {}}
    return data


def _save_state(state: dict[str, Any]) -> None:
    _atomic_write(_state_path(), json.dumps(state, indent=2, sort_keys=True) + "\n")


def _durable_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """Strip ephemeral per-second noise so we only republish on meaningful changes."""
    ident = dict(snap.get("identity") or {})
    ident.pop("exportedAt", None)
    ident.pop("exportedIso", None)
    ident.pop("reason", None)

    loc = dict(snap.get("location") or {})
    # Keep zone/subzone/hearthstone; omit micro-coordinate jitter from durable diff.
    loc.pop("x", None)
    loc.pop("y", None)
    loc.pop("activeWaypoint", None)

    bags = snap.get("bags") if isinstance(snap.get("bags"), dict) else {}
    return {
        "identity": ident,
        "location": loc,
        "stats": snap.get("stats") or {},
        "currency": snap.get("currency") or {},
        "gear": snap.get("gear") or [],
        "talents": snap.get("talents") or {},
        "professions": snap.get("professions") or {},
        "pet": snap.get("pet") or {},
        "quests": snap.get("quests") or [],
        "reputations": snap.get("reputations") or [],
        "bagsSummary": {
            "totalSlots": bags.get("totalSlots"),
            "freeSlots": bags.get("freeSlots"),
            "containerCount": len(bags.get("containers") or []),
            "distinctItems": len(bags.get("items") or []),
        },
        "spellCount": len(snap.get("spells") or []),
    }


def _render_character_article(
    char_key: str,
    snap: dict[str, Any],
    source: dict[str, Any],
    rel_path: str,
) -> tuple[dict[str, Any], str]:
    ident = snap.get("identity") if isinstance(snap.get("identity"), dict) else {}
    loc = snap.get("location") if isinstance(snap.get("location"), dict) else {}
    stats = snap.get("stats") if isinstance(snap.get("stats"), dict) else {}
    attrs = stats.get("attributes") if isinstance(stats.get("attributes"), dict) else {}
    resists = stats.get("resistances") if isinstance(stats.get("resistances"), dict) else {}
    currency = snap.get("currency") if isinstance(snap.get("currency"), dict) else {}
    gear = snap.get("gear") if isinstance(snap.get("gear"), list) else []
    talents = snap.get("talents") if isinstance(snap.get("talents"), dict) else {}
    profs = snap.get("professions") if isinstance(snap.get("professions"), dict) else {}
    quests = snap.get("quests") if isinstance(snap.get("quests"), list) else []
    pet = snap.get("pet") if isinstance(snap.get("pet"), dict) else {}
    reps = snap.get("reputations") if isinstance(snap.get("reputations"), list) else []
    bags = snap.get("bags") if isinstance(snap.get("bags"), dict) else {}

    name = str(ident.get("name") or char_key)
    realm = str(ident.get("realm") or "Forever")
    level = ident.get("level")
    race = str(ident.get("race") or "")
    cls = str(ident.get("class") or "")
    faction = str(ident.get("faction") or "")
    guild = str(ident.get("guild") or "")
    exported_iso = str(ident.get("exportedIso") or source.get("captured_at") or "")

    title = f"{name} ({realm})"
    desc_parts = [f"Level {level}" if level else "", race, cls, f"on {realm} (WoW: Forever)"]
    description = " ".join(p for p in desc_parts if p).strip() + " — synced from Obsidience WoW addon SavedVariables."

    meta = {
        "kind": "knowledge",
        "title": title,
        "description": description,
        "context_role": "reference",
        "tags": ["world-of-warcraft", "wow-forever", "character", _safe_slug(cls) if cls else "wow"],
        "generated": {"by": "process:obsidience-wow-sync", "at": source["captured_at"]},
        "sources": [{"resource": source["citation"]}],
    }

    lines: list[str] = []
    lead = f"Synced [World of Warcraft: Forever](/Games/WoW/wow-forever.md) character sheet for **{name}**"
    if level and race and cls:
        lead += f" (Level {level} {race} {cls}"
        if faction:
            lead += f", {faction}"
        lead += f" on {realm})"
    lead += "."
    if load_note("Games/WoW/Characters/Characters.md") is not None:
        lead += " See [Characters](/Games/WoW/Characters/Characters.md) and [World of Warcraft](/Games/WoW/WoW.md)."
    else:
        lead += " See [World of Warcraft](/Games/WoW/WoW.md)."
    lines.append(lead)

    # Overview table
    xp_str = "—"
    if ident.get("xp") is not None and ident.get("xpMax"):
        pct = ident.get("xpPct")
        xp_str = f"{ident['xp']} / {ident['xpMax']}" + (f" ({pct:.1f}%)" if isinstance(pct, (int, float)) else "")
    zone_str = str(loc.get("zone") or "—")
    if loc.get("subzone") and loc.get("subzone") != zone_str:
        zone_str = f"{zone_str} — {loc['subzone']}"
    if loc.get("x") is not None and loc.get("y") is not None:
        zone_str += f" ({loc['x']}, {loc['y']})"

    overview_rows = [
        ("Character", f"{name} ({realm})"),
        ("Class / Race", f"{cls or '—'} / {race or '—'}"),
        ("Level / XP", f"{level or '—'} ({xp_str})"),
        ("Faction / Guild", f"{faction or '—'} / {guild or 'None'}"),
        ("Location", zone_str),
        ("Hearthstone", _cell(loc.get("bindLocation"))),
        ("Gold", _cell(currency.get("formatted"))),
        ("Bag Space", f"{bags.get('freeSlots', '—')} free / {bags.get('totalSlots', '—')} total" if bags else "—"),
        ("Snapshot Time", exported_iso or "—"),
    ]
    lines.append("## Character Overview\n\n| Field | Value |\n| --- | --- |\n" + "\n".join(
        f"| {k} | {_cell(v)} |" for k, v in overview_rows
    ))

    # Stats
    stat_rows: list[tuple[str, str]] = []
    if stats.get("healthMax") is not None:
        stat_rows.append(("Max Health", str(stats["healthMax"])))
    if stats.get("powerMax") is not None:
        stat_rows.append((str(stats.get("powerName") or "Resource"), str(stats["powerMax"])))
    for attr_key, label in (
        ("strength", "Strength"),
        ("agility", "Agility"),
        ("stamina", "Stamina"),
        ("intellect", "Intellect"),
        ("spirit", "Spirit"),
    ):
        val = attrs.get(attr_key)
        if isinstance(val, dict) and val.get("effective") is not None:
            base = val.get("base")
            eff = val.get("effective")
            stat_rows.append((label, f"{eff} (base {base})" if base is not None and base != eff else str(eff)))
    for key, label, suffix in (
        ("armor", "Armor", ""),
        ("attackPower", "Melee Attack Power", ""),
        ("rangedAttackPower", "Ranged Attack Power", ""),
        ("meleeCrit", "Melee Crit", "%"),
        ("rangedCrit", "Ranged Crit", "%"),
        ("spellCrit", "Spell Crit", "%"),
        ("spellPower", "Spell Power", ""),
        ("healingBonus", "Healing Power", ""),
        ("hitChance", "Hit", "%"),
        ("defense", "Defense", ""),
        ("dodge", "Dodge", "%"),
        ("parry", "Parry", "%"),
        ("block", "Block", "%"),
        ("avgItemLevelEquipped", "Equipped Item Level", ""),
    ):
        v = stats.get(key)
        if v is not None and v != 0:
            fmt = f"{v:.2f}{suffix}" if isinstance(v, float) else f"{v}{suffix}"
            stat_rows.append((label, fmt))
    if resists:
        r_parts = [f"{k.title()}: {v}" for k, v in resists.items() if isinstance(v, (int, float)) and v > 0]
        if r_parts:
            stat_rows.append(("Resistances", ", ".join(r_parts)))
    if stat_rows:
        lines.append("## Attributes & Combat Stats\n\n| Stat | Value |\n| --- | --- |\n" + "\n".join(
            f"| {k} | {_cell(v)} |" for k, v in stat_rows
        ))

    # Talents
    tabs = talents.get("tabs") if isinstance(talents.get("tabs"), list) else []
    unspent = talents.get("unspentPoints")
    if tabs or unspent is not None:
        t_lines = ["## Talents"]
        summary_parts = [f"{t.get('name', '?')}: {t.get('pointsSpent', 0)}" for t in tabs if isinstance(t, dict)]
        if summary_parts:
            t_lines.append("Split: **" + " / ".join(summary_parts) + "**" + (f" (Unspent: **{unspent}**)" if unspent else ""))
        elif unspent is not None:
            t_lines.append(f"Unspent talent points: **{unspent}**")
        for tab in tabs:
            if not isinstance(tab, dict):
                continue
            alloc = [x for x in (tab.get("talents") or []) if isinstance(x, dict) and (x.get("rank") or 0) > 0]
            if alloc:
                items = ", ".join(f"{x.get('name')} ({x.get('rank')}/{x.get('maxRank')})" for x in alloc)
                t_lines.append(f"- **{tab.get('name')}:** {items}")
        lines.append("\n\n".join(t_lines))

    # Professions
    prof_rows: list[tuple[str, str, str]] = []
    for cat, label in (("primary", "Primary"), ("secondary", "Secondary"), ("weaponSkills", "Weapon")):
        for entry in (profs.get(cat) or []):
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            rank = entry.get("rank", 0)
            max_rank = entry.get("maxRank", 0)
            prof_rows.append((label, str(entry["name"]), f"{rank} / {max_rank}"))
    if prof_rows:
        lines.append("## Professions & Skills\n\n| Category | Skill | Rank |\n| --- | --- | --- |\n" + "\n".join(
            f"| {c} | {_cell(n)} | {_cell(r)} |" for c, n, r in prof_rows
        ))

    # Pet
    if pet.get("exists"):
        pet_bits = [f"**{pet.get('name') or 'Pet'}**"]
        if pet.get("level"):
            pet_bits.append(f"Level {pet['level']}")
        if pet.get("family"):
            pet_bits.append(str(pet["family"]))
        if pet.get("healthMax"):
            pet_bits.append(f"{pet['healthMax']} HP")
        if pet.get("loyalty"):
            pet_bits.append(str(pet["loyalty"]))
        lines.append("## Active Pet\n\n" + " — ".join(pet_bits) + ".")

    # Gear
    if gear:
        g_rows = []
        for item in gear:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            q = _QUALITY_NAMES.get(item.get("quality"), str(item.get("quality") or "—"))
            ilvl = item.get("itemLevel") or "—"
            ench = f" (enchant {item['enchantId']})" if item.get("enchantId") else ""
            g_rows.append(f"| {_cell(item.get('slot'))} | {_cell(item.get('name'))}{ench} | {ilvl} | {q} |")
        if g_rows:
            lines.append("## Equipped Gear\n\n| Slot | Item | iLvl | Quality |\n| --- | --- | --- | --- |\n" + "\n".join(g_rows))

    # Active Quests
    if quests:
        q_lines = ["## Active Quests"]
        for q in quests[:40]:
            if not isinstance(q, dict) or not q.get("title"):
                continue
            hdr = f"[{q['header']}] " if q.get("header") else ""
            lvl = f" (Lv {q['level']})" if q.get("level") else ""
            done = " — Complete" if q.get("isComplete") else ""
            objs = [o.get("text") for o in (q.get("objectives") or []) if isinstance(o, dict) and o.get("text")]
            obj_str = (": " + "; ".join(str(o) for o in objs[:3])) if objs else ""
            q_lines.append(f"- {hdr}**{q['title']}**{lvl}{done}{obj_str}")
        lines.append("\n".join(q_lines))

    # Reputations
    if reps:
        r_rows = []
        for rep in reps[:40]:
            if not isinstance(rep, dict) or not rep.get("name"):
                continue
            r_rows.append(
                f"| {_cell(rep.get('name'))} | {_cell(rep.get('standing'))} | {rep.get('value', '—')} / {rep.get('max', '—')} |"
            )
        if r_rows:
            lines.append("## Reputations\n\n| Faction | Standing | Progress |\n| --- | --- | --- |\n" + "\n".join(r_rows))

    lines.append(
        "## Evidence & Freshness\n\n"
        f"- Exported from `Obsidience` WoW addon (`Obsidience.lua` SavedVariables) at `{exported_iso or source['captured_at']}`.\n"
        f"- [Complete immutable JSON snapshot]({source['citation']}) (`{source['content_sha256']}`).\n"
        "- For live session queries (including bags and spellbook), use the `wow.state` Tool."
    )

    body = "\n\n".join(lines) + "\n"
    return meta, canonical_body(body, rel_path)


def sync_wow_knowledge(*, sync_index: bool = True, path: Path | None = None) -> dict[str, Any]:
    """Attest current ``Obsidience.lua`` character snapshots and refresh Knowledge Articles."""
    with _SYNC_LOCK:
        db = load_obsidience_db(path=path)
        if not db.get("available"):
            return {"ok": False, "synced": 0, "skipped": 0, "reason": db.get("reason"), "detail": db.get("detail") or db.get("hint")}

        chars = db.get("characters") or {}
        if not chars:
            return {"ok": True, "synced": 0, "skipped": 0, "detail": "No characters recorded yet in ObsidienceDB."}

        synced = 0
        skipped = 0
        conflicts: list[str] = []
        updated_refs: list[str] = []

        with NOTE_WRITE_LOCK:
            state = _read_state()
            state["updated_at"] = datetime.now(UTC).isoformat()

        for char_key, snap in sorted(chars.items()):
            if not isinstance(snap, dict):
                continue
            stats = snap.get("stats") if isinstance(snap.get("stats"), dict) else {}
            stats_summary = snap.get("statsSummary") if isinstance(snap.get("statsSummary"), dict) else {}
            raw_health = stats.get("healthMax") if "healthMax" in stats else stats_summary.get("healthMax")
            if not (isinstance(raw_health, (int, float)) and not isinstance(raw_health, bool) and raw_health > 0):
                log.info(
                    "Skipping WoW Knowledge sync for %s: incomplete/logout teardown snapshot (healthMax=%r)",
                    char_key,
                    raw_health,
                )
                skipped += 1
                continue
            ident = snap.get("identity") if isinstance(snap.get("identity"), dict) else {}
            name = str(ident.get("name") or char_key)
            realm = str(ident.get("realm") or "Forever")
            rel_path = f"Games/WoW/Characters/{_safe_slug(name)}-{_safe_slug(realm)}.md"

            durable = _durable_snapshot(snap)
            durable_sha = _hash(json.dumps(durable, sort_keys=True, ensure_ascii=False).encode("utf-8"))

            with NOTE_WRITE_LOCK:
                row = state["characters"].get(char_key, {})
                existing_file = CONFIG.vault_dir / rel_path
                if row.get("durable_sha256") == durable_sha and existing_file.is_file():
                    skipped += 1
                    continue

            captured_at = ident.get("exportedIso") if isinstance(ident.get("exportedIso"), str) else None
            source = capture_wow_evidence(char_key, snap, captured_at=captured_at)
            meta, body = _render_character_article(char_key, snap, source, rel_path)
            material = article_format.dumps(meta, body).encode("utf-8")
            intended_sha = _hash(material)

            with NOTE_WRITE_LOCK:
                row = state["characters"].setdefault(char_key, {})
                vault_path = CONFIG.vault_dir / rel_path
                actual_sha = _hash(vault_path.read_bytes()) if vault_path.is_file() else None
                prev_sha = row.get("article_sha256")
                if actual_sha is not None and prev_sha is not None and actual_sha != prev_sha:
                    row.update(status="conflict", detail="Character Article was edited manually; preserved owner content")
                    conflicts.append(rel_path)
                    _save_state(state)
                    continue
                if actual_sha != intended_sha:
                    write_note(rel_path, meta, body)
                    synced += 1
                    updated_refs.append(rel_path.removesuffix(".md"))
                else:
                    skipped += 1
                row.update(
                    ref=rel_path.removesuffix(".md"),
                    status="current",
                    detail="",
                    durable_sha256=durable_sha,
                    article_sha256=intended_sha,
                    source_id=source["id"],
                    source_citation=source["citation"],
                    captured_at=source["captured_at"],
                )
                _save_state(state)

        if sync_index and synced > 0:
            from ..knowledge.index import INDEX
            try:
                INDEX.sync()
            except Exception as exc:
                log.warning("WoW Knowledge INDEX.sync failed: %s", exc)

        chat_sync = {"ingested": 0, "windows": 0}
        chat_log = db.get("chat_log") or []
        if chat_log:
            last_char = db.get("last_character")
            snap = chars.get(last_char) if isinstance(last_char, str) else None
            ident = snap.get("identity") if isinstance(snap, dict) and isinstance(snap.get("identity"), dict) else {}
            loc = snap.get("location") if isinstance(snap, dict) and isinstance(snap.get("location"), dict) else {}
            chat_sync = ingest_chat_entries(
                chat_log,
                realm=str(ident.get("realm") or "forever"),
                default_zone=str(loc.get("zone") or ""),
            )

        reader_feed: dict[str, Any] | None = None
        try:
            from .reader_feed import sync_reader_feed
            reader_feed = sync_reader_feed(deploy_live=True)
        except Exception as exc:
            log.warning("WoW Knowledge Reader feed sync failed: %s", exc)

        darwin_strategy: dict[str, Any] | None = None
        if synced > 0:
            try:
                from .darwin_strategy import maybe_schedule_strategy_research
                darwin_strategy = maybe_schedule_strategy_research(reason="savedvars_sync")
            except Exception as exc:
                log.debug("WoW Darwin strategy check skipped: %s", exc)

        return {
            "ok": True,
            "synced": synced,
            "skipped": skipped,
            "conflicts": conflicts,
            "updated_refs": updated_refs,
            **({"darwin_strategy": darwin_strategy} if darwin_strategy is not None else {}),
            "character_count": len(chars),
            "chat_memory": chat_sync,
            "reader_feed": reader_feed,
            "source_path": db.get("path"),
        }


def sync_status() -> dict[str, Any]:
    with NOTE_WRITE_LOCK:
        state = _read_state()
    sv_dir = savedvars_dir()
    return {
        "enabled": wow_config().get("knowledge_sync", True) is not False,
        "watched_dir": str(sv_dir) if sv_dir else None,
        "addon_name": wow_addon_name(),
        "updated_at": state.get("updated_at"),
        "characters": state.get("characters", {}),
    }


class _SavedVarsHandler(FileSystemEventHandler):
    def __init__(self, runtime: WowSyncRuntime) -> None:
        self._runtime = runtime

    def _matches(self, raw_path: str) -> bool:
        name = Path(raw_path).name
        addon = wow_addon_name()
        return name == f"{addon}.lua"

    def on_closed(self, event) -> None:
        if not event.is_directory and self._matches(event.src_path):
            self._runtime.schedule_sync()

    def on_moved(self, event) -> None:
        if not event.is_directory and (self._matches(event.src_path) or (event.dest_path and self._matches(event.dest_path))):
            self._runtime.schedule_sync()

    def on_modified(self, event) -> None:
        if not event.is_directory and self._matches(event.src_path):
            self._runtime.schedule_sync()


class WowSyncRuntime:
    """Cordis lifecycle owner watching ``Obsidience.lua`` SavedVariables flushes."""

    def __init__(self) -> None:
        self._observer: InotifyObserver | None = None
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._running = False

    def schedule_sync(self, delay_s: float = 2.5) -> None:
        with self._lock:
            if not self._running:
                return
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(delay_s, self._run_sync)
            self._timer.daemon = True
            self._timer.start()

    def _run_sync(self) -> None:
        res: dict[str, Any] = {}
        try:
            res = sync_wow_knowledge(sync_index=True)
            if res.get("synced"):
                log.info("Synced %d WoW character sheet(s) into Knowledge Engine: %s", res["synced"], res.get("updated_refs"))
        except Exception as exc:
            log.warning("WoW Knowledge sync failed: %s", exc)
        if not res.get("reader_feed"):
            try:
                from .reader_feed import sync_reader_feed
                sync_reader_feed(deploy_live=True)
            except Exception as exc:
                log.warning("WoW Knowledge Reader feed sync failed: %s", exc)

    async def open_lifecycle(self) -> None:
        if wow_config().get("knowledge_sync", True) is False:
            return
        sv_dir = savedvars_dir()
        if sv_dir is None or not sv_dir.is_dir():
            log.info("WoW SavedVariables directory not found; skipping WoW sync watcher")
            return
        self._running = True
        observer = InotifyObserver(generate_full_events=True)
        observer.schedule(_SavedVarsHandler(self), str(sv_dir), recursive=False)
        observer.start()
        self._observer = observer
        # Reconcile once at startup if Obsidience.lua already exists.
        await asyncio.to_thread(self._run_sync)

    async def close_lifecycle(self) -> None:
        with self._lock:
            self._running = False
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            observer, self._observer = self._observer, None
        if observer is not None:
            observer.stop()
            await asyncio.to_thread(observer.join, 5)


WOW_SYNC_RUNTIME = WowSyncRuntime()


async def open_lifecycle() -> None:
    await WOW_SYNC_RUNTIME.open_lifecycle()


async def close_lifecycle() -> None:
    await WOW_SYNC_RUNTIME.close_lifecycle()
