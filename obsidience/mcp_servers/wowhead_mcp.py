#!/usr/bin/env python3
"""Standalone Wowhead + WoW: Forever stdio MCP server (zero WAF bypass).

Combines verified public unblocked endpoints:
- https://nether.wowhead.com/<edition>/tooltip/<type>/<id>?locale=0 (JSON tooltips + map coords)
- https://nether.wowhead.com/<edition>/data/global (zone/area reference names)
- https://www.wowhead.com/news/rss/<edition> (official Wowhead RSS feeds)
- https://azeroth.wiki/api/mcp (MIT WoW: Forever entity/NPC/quest/coordinate search)
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import sys
import time
from typing import Any

import httpx
from lxml import etree

PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "obsidience-wowhead-mcp", "version": "0.1.0"}
VALID_EDITIONS = ("forever", "classic", "retail", "tbc", "wotlk", "cata", "mop-classic")
VALID_ENTITY_TYPES = ("npc", "item", "spell", "quest", "object", "zone")
DATA_ENV = {
    "retail": 1,
    "classic": 4,
    "tbc": 5,
    "wotlk": 8,
    "cata": 11,
    "mop-classic": 15,
    "forever": 16,
}

# Canonical WoW Classic / Forever uiMapID <-> Wowhead zoneId (AreaTable) mapping for major open-world zones.
ZONE_TO_UIMAP: dict[int, tuple[int, str]] = {
    1: (1426, "Dun Morogh"),
    3: (1418, "Badlands"),
    4: (1419, "Blasted Lands"),
    8: (1435, "Swamp of Sorrows"),
    10: (1431, "Duskwood"),
    11: (1437, "Wetlands"),
    12: (1429, "Elwynn Forest"),
    14: (1411, "Durotar"),
    15: (1445, "Dustwallow Marsh"),
    16: (1447, "Azshara"),
    17: (1413, "The Barrens"),
    28: (1422, "Western Plaguelands"),
    33: (1434, "Stranglethorn Vale"),
    36: (1416, "Alterac Mountains"),
    38: (1432, "Loch Modan"),
    40: (1436, "Westfall"),
    41: (1430, "Deadwind Pass"),
    44: (1433, "Redridge Mountains"),
    45: (1417, "Arathi Highlands"),
    46: (1428, "Burning Steppes"),
    47: (1425, "The Hinterlands"),
    51: (1427, "Searing Gorge"),
    85: (1420, "Tirisfal Glades"),
    130: (1421, "Silverpine Forest"),
    139: (1423, "Eastern Plaguelands"),
    141: (1438, "Teldrassil"),
    148: (1439, "Darkshore"),
    215: (1412, "Mulgore"),
    267: (1424, "Hillsbrad Foothills"),
    331: (1440, "Ashenvale"),
    357: (1444, "Feralas"),
    361: (1448, "Felwood"),
    400: (1441, "Thousand Needles"),
    405: (1443, "Desolace"),
    406: (1442, "Stonetalon Mountains"),
    440: (1446, "Tanaris"),
    490: (1449, "Un'Goro Crater"),
    493: (1450, "Moonglade"),
    618: (1452, "Winterspring"),
    1377: (1451, "Silithus"),
    1497: (1458, "Undercity"),
    1519: (1453, "Stormwind City"),
    1537: (1455, "Ironforge"),
    1637: (1454, "Orgrimmar"),
    1638: (1456, "Thunder Bluff"),
    1657: (1457, "Darnassus"),
}
NAME_TO_UIMAP: dict[str, tuple[int, str]] = {name.lower(): (uimap, name) for _, (uimap, name) in ZONE_TO_UIMAP.items()}

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_SAFE_XML = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, recover=True)

TOOLS = [
    {
        "name": "wowhead_search",
        "description": "Search WoW: Forever / Classic NPCs, trainers, quests, items, spells, and objects with Wowhead IDs, zone names, uiMapId, and [x, y] waypoint coordinates.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Entity name or search phrase (e.g. 'Rawrk', 'First Aid Trainer', 'Thunderfury')."},
                "category": {"type": "string", "enum": ["all", "npcs", "quests", "items", "spells", "objects"], "description": "Optional entity category filter."},
                "zone": {"type": "string", "description": "Optional zone name hint (e.g. 'Orgrimmar', 'Durotar', 'The Barrens') to prioritize matching spawns."},
                "edition": {"type": "string", "enum": list(VALID_EDITIONS), "description": "WoW edition (default 'forever')."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 15, "description": "Max results (default 6)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "wowhead_tooltip",
        "description": "Fetch live Wowhead JSON tooltip and map spawn coordinates for a known NPC, item, spell, quest, object, or zone ID (or resolve by query name if ID is unknown) from nether.wowhead.com.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entity_type": {"type": "string", "enum": list(VALID_ENTITY_TYPES)},
                "entity_id": {"type": "integer", "minimum": 1},
                "query": {"type": "string", "description": "Optional entity name fallback when entity_type/entity_id are not known yet."},
                "zone": {"type": "string", "description": "Optional zone hint when resolving by query."},
                "edition": {"type": "string", "enum": list(VALID_EDITIONS), "description": "WoW edition (default 'forever')."},
            },
        },
    },
    {
        "name": "wowhead_news",
        "description": "Fetch latest official Wowhead RSS news items for WoW: Forever, Classic, Retail, or all editions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "edition": {"type": "string", "enum": ["forever", "classic", "classic-era", "retail", "all"], "description": "RSS feed edition (default 'forever')."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "Max news items (default 8)."},
            },
        },
    },
    {
        "name": "wowhead_zone_map",
        "description": "Resolve a WoW zone name or Wowhead zoneId to an in-game uiMapId (for C_Map.SetUserWaypoint / wow.waypoint).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {"type": "string", "description": "Zone name (e.g. 'Durotar', 'Orgrimmar') or numeric Wowhead zoneId."},
            },
            "required": ["zone"],
        },
    },
    {
        "name": "wowhead_gear_upgrades",
        "description": "Find real level-appropriate WoW: Forever gear upgrades for an equipment slot (chest, legs, head, shoulders, hands, waist, feet, wrist, back, ranged, weapon, finger, neck, trinket) with real WoW item IDs, quality, stats, and where to get each item (quest, dungeon boss, crafted/AH, or vendor).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot": {"type": "string", "description": "Equipment slot (e.g. 'chest', 'ranged', 'legs', 'hands', 'feet', 'weapon', 'back')."},
                "level": {"type": "integer", "minimum": 1, "maximum": 60, "description": "Character level (e.g. 12)."},
                "class_name": {"type": "string", "description": "Character class (e.g. 'hunter', 'warrior', 'rogue', 'mage')."},
                "armor_type": {"type": "string", "description": "Optional armor/weapon type filter (e.g. 'leather', 'mail', 'cloth', 'plate', 'bow', 'gun')."},
                "faction": {"type": "string", "enum": ["horde", "alliance"], "description": "Character faction."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 8, "description": "Max recommended items (default 5)."},
            },
            "required": ["slot", "level"],
        },
    },
    {
        "name": "wowhead_loot_table",
        "description": "Fetch a structured AtlasLoot-style drop table or item catalog for any WoW mob, boss, dungeon, vendor, or profession recipe query (e.g. 'Razormane Quilboar', 'Ragefire Chasm', 'Taragaman the Hungerer', 'Grimtak'). Returns real WoW item IDs, quality, drop rates (%), slot/type, stats, boss/category groups, and map waypoint so the in-game AtlasLoot drawer opens automatically.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Mob/NPC name, boss name, dungeon name, vendor name, or profession query."},
                "kind": {"type": "string", "enum": ["auto", "npc", "dungeon", "vendor", "recipe"], "description": "Lookup type (default 'auto')."},
                "npc_id": {"type": "integer", "minimum": 1, "description": "Optional exact Wowhead NPC ID if already known."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 24, "description": "Max catalog items (default 16)."},
            },
            "required": ["query"],
        },
    },
]


def _clean_html(raw: str) -> str:
    text = html.unescape(_TAG_RE.sub(" ", raw or ""))
    return _WS_RE.sub(" ", text).strip()


async def _fetch_tooltip(client: httpx.AsyncClient, entity_type: str, entity_id: int, edition: str = "forever") -> dict[str, Any]:
    edition = edition if edition in VALID_EDITIONS else "forever"
    if entity_type not in VALID_ENTITY_TYPES:
        raise ValueError(f"Unsupported entity_type: {entity_type}")
    url = f"https://nether.wowhead.com/{edition}/tooltip/{entity_type}/{int(entity_id)}?locale=0"
    resp = await client.get(url)
    if resp.status_code != 200:
        raise RuntimeError(f"Wowhead tooltip HTTP {resp.status_code} for {entity_type}/{entity_id}")
    data = resp.json()
    out: dict[str, Any] = {
        "edition": edition,
        "entity_type": entity_type,
        "entity_id": int(entity_id),
        "name": data.get("name") or "",
        "wowhead_url": f"https://www.wowhead.com/{edition}/{entity_type}={int(entity_id)}",
        "tooltip_text": _clean_html(str(data.get("tooltip") or "")),
    }
    if data.get("quality") is not None:
        out["quality"] = data["quality"]
    if isinstance(data.get("map"), dict):
        zone_id = data["map"].get("zone")
        coords_map = data["map"].get("coords") or {}
        coords: list[list[float]] = []
        if isinstance(coords_map, dict):
            for floor_coords in coords_map.values():
                if isinstance(floor_coords, list):
                    for pt in floor_coords[:12]:
                        if isinstance(pt, list) and len(pt) >= 2:
                            coords.append([float(pt[0]), float(pt[1])])
        map_info: dict[str, Any] = {"zone_id": zone_id, "coords": coords}
        if isinstance(zone_id, int) and zone_id in ZONE_TO_UIMAP:
            map_info["ui_map_id"], map_info["zone_name"] = ZONE_TO_UIMAP[zone_id]
        out["map"] = map_info
    return out


_UPSTREAM_SESSIONS: dict[str, str] = {}
_UPSTREAM_LOCKS: dict[str, asyncio.Lock] = {}
_EVERLOOT_CACHE: dict[tuple[str, str | None, int], list[dict[str, Any]]] = {}


async def _ensure_mcp_session(client: httpx.AsyncClient, url: str) -> str:
    if url in _UPSTREAM_SESSIONS:
        return _UPSTREAM_SESSIONS[url]
    lock = _UPSTREAM_LOCKS.setdefault(url, asyncio.Lock())
    async with lock:
        if url in _UPSTREAM_SESSIONS:
            return _UPSTREAM_SESSIONS[url]
        init_resp = await client.post(
            url,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": SERVER_INFO},
            },
            headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
        )
        new_sid = init_resp.headers.get("mcp-session-id") or init_resp.headers.get("Mcp-Session-Id") or ""
        _UPSTREAM_SESSIONS[url] = new_sid
        return new_sid


async def _http_mcp_call(client: httpx.AsyncClient, url: str, tool_name: str, arguments: dict[str, Any]) -> Any:
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if sid := await _ensure_mcp_session(client, url):
        headers["Mcp-Session-Id"] = sid
    resp = await client.post(
        url,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}},
        headers=headers,
    )
    if resp.status_code in {400, 404} and url in _UPSTREAM_SESSIONS:
        _UPSTREAM_SESSIONS.pop(url, None)
        return await _http_mcp_call(client, url, tool_name, arguments)
    if resp.status_code == 429:
        await asyncio.sleep(0.35)
        resp = await client.post(
            url,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}},
            headers=headers,
        )
    if resp.status_code != 200:
        return None
    body = resp.text.strip()
    if "text/event-stream" in (resp.headers.get("content-type") or "").lower():
        for line in body.splitlines():
            if line.startswith("data:"):
                try:
                    msg = json.loads(line[5:].strip())
                    if "result" in msg:
                        return msg["result"]
                except json.JSONDecodeError:
                    continue
        return None
    msg = resp.json()
    return msg.get("result")


def _extract_mcp_json(result: Any) -> Any:
    if not isinstance(result, dict):
        return None
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            txt = block.get("text") or ""
            try:
                return json.loads(txt)
            except json.JSONDecodeError:
                return txt
    return result


_EVERLOOT_RECORD_RE = re.compile(
    r"^\[(?P<rtype>[a-z_]+)/(?P<scope>[a-z_]+)\]\s+(?P<name>.+?)\n(?P<body>.*?)(?=\n\[[a-z_]+/[a-z_]+\]\s|\Z)",
    re.MULTILINE | re.DOTALL,
)
_EVERLOOT_GAMEID_RE = re.compile(r"\b(?:gameId|(?:npc|object)\s+gameId):\s*(\d+)\b")
_LORE_SOURCE_RE = re.compile(
    r"(?:drops?\s+(?:off\s+)?from|dropped\s+by|found\s+in|looted\s+from|inside)\s+"
    r"(?:the\s+)?([A-Z][A-Za-z' -]{2,36}?)(?=[.,;:\n]|\s+(?:in|along|around|near|a|an|on|of|which|that)\b)",
)
_QUEST_NPC_RE = re.compile(
    r"(?:[Rr]eturn\s+to|[Ss]peak\s+(?:with|to)|[Tt]alk\s+to|[Rr]eport\s+to|[Dd]eliver\b[^.\n]{0,48}?\bto|"
    r"[Bb]ring\b[^.\n]{0,48}?\bto|[Tt]ake\b[^.\n]{0,48}?\bto|[Oo]btained\s+for|[Rr]equest\s+of)\s+"
    r"([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){0,2})(?=[.,;:\n]|\s+(?:in|at|near|and|or|inside|outside|who)\b)",
)
_QUEST_NPC_STOPWORDS = frozenset({
    "Orgrimmar", "Durotar", "The Barrens", "Barrens", "Razor Hill", "Crossroads",
    "Thunder Bluff", "Undercity", "Stormwind", "Ironforge", "Darnassus", "Mulgore",
    "Horde", "Alliance", "Burning Blade", "Skull Rock", "Ragefire Chasm", "Valley",
    "Cleft", "Grommash Hold", "Requirements", "Hidden Enemies",
})


def _median_coord(coords: list[list[float]]) -> list[float] | None:
    if not coords:
        return None
    if len(coords) == 1:
        return coords[0]
    xs = sorted(pt[0] for pt in coords)
    ys = sorted(pt[1] for pt in coords)
    mx, my = xs[len(xs) // 2], ys[len(ys) // 2]
    return min(coords, key=lambda pt: (pt[0] - mx) ** 2 + (pt[1] - my) ** 2)


def _parse_everloot_records(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    out: list[dict[str, Any]] = []
    for m in _EVERLOOT_RECORD_RE.finditer(raw):
        rtype = m.group("rtype").strip().lower()
        scope = m.group("scope").strip().lower()
        name = m.group("name").strip()
        body = m.group("body").strip()
        gid_m = _EVERLOOT_GAMEID_RE.search(body)
        out.append({
            "rtype": rtype,
            "scope": scope,
            "name": name,
            "game_id": int(gid_m.group(1)) if gid_m else None,
            "body": body,
        })
    return out


_EVERLOOT_BACKOFF_UNTIL: float = 0.0


async def _everloot_search_knowledge(
    client: httpx.AsyncClient,
    query: str,
    *,
    record_type: str | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    global _EVERLOOT_BACKOFF_UNTIL
    if not (query or "").strip() or time.monotonic() < _EVERLOOT_BACKOFF_UNTIL:
        return []
    cache_key = (query.strip().lower(), record_type, int(limit))
    if cache_key in _EVERLOOT_CACHE:
        return _EVERLOOT_CACHE[cache_key]
    args: dict[str, Any] = {"query": query, "limit": limit}
    if record_type:
        args["recordType"] = record_type
    raw_res = await _http_mcp_call(client, "https://everloot.app/mcp/public", "search_knowledge", args)
    if raw_res is None:
        _EVERLOOT_BACKOFF_UNTIL = time.monotonic() + 60.0
        return []
    raw = _extract_mcp_json(raw_res)
    recs = _parse_everloot_records(raw)
    if recs:
        if len(_EVERLOOT_CACHE) > 256:
            _EVERLOOT_CACHE.clear()
        _EVERLOOT_CACHE[cache_key] = recs
    return recs


async def _resolve_everloot_spawn_hits(
    client: httpx.AsyncClient,
    queries: list[str],
    edition: str,
    *,
    max_spawns: int = 3,
    record_type: str | None = None,
) -> list[dict[str, Any]]:
    """Resolve real NPC/Object spawn coordinates via Everloot IDs + Wowhead tooltip maps."""
    direct: list[tuple[str, int, str]] = []  # (entity_type, game_id, name)
    seen_ids: set[tuple[str, int]] = set()
    follow_names: list[str] = []
    seen_names: set[str] = set()

    clean_queries = [q.strip() for q in queries if q and q.strip()]
    if not clean_queries:
        return []

    first_pass = await asyncio.gather(*(
        _everloot_search_knowledge(client, q, record_type=record_type, limit=5) for q in clean_queries[:3]
    ))
    lower_queries = {q.lower() for q in clean_queries}

    for recs in first_pass:
        for rec in recs:
            rtype, gid, name = rec["rtype"], rec["game_id"], rec["name"]
            if rtype in {"npc", "object"} and isinstance(gid, int):
                key = (rtype, gid)
                if key not in seen_ids:
                    seen_ids.add(key)
                    direct.append((rtype, gid, name))
            elif rtype == "lore_page":
                # Follow lore page titles that differ from the query (e.g. "Gnomish Tools" -> "Gnomish Toolbox")
                # and explicit "drops from <Mob>" / "found in <Object>" mentions.
                if name.lower() not in lower_queries and name.lower() not in seen_names:
                    if any(tok in rec["body"].lower() for tok in ("contain", "drop", "found", "loot")):
                        seen_names.add(name.lower())
                        follow_names.append(name)
                for sm in _LORE_SOURCE_RE.finditer(rec["body"]):
                    cand = sm.group(1).strip()
                    if cand.endswith("es") and len(cand) > 5 and cand[-3] in "sxz":
                        cand_singular = cand[:-2]
                    elif cand.endswith("s") and not cand.endswith("ss") and len(cand) > 4:
                        cand_singular = cand[:-1]
                    else:
                        cand_singular = cand
                    for c in (cand_singular, cand):
                        if c.lower() not in lower_queries and c.lower() not in seen_names:
                            seen_names.add(c.lower())
                            follow_names.append(c)

    if len(direct) < max_spawns and follow_names:
        second_pass = await asyncio.gather(*(
            _everloot_search_knowledge(client, nm, limit=4) for nm in follow_names[:4]
        ))
        for recs in second_pass:
            for rec in recs:
                rtype, gid, name = rec["rtype"], rec["game_id"], rec["name"]
                if rtype in {"npc", "object"} and isinstance(gid, int):
                    key = (rtype, gid)
                    if key not in seen_ids:
                        seen_ids.add(key)
                        direct.append((rtype, gid, name))

    if not direct:
        return []

    async def _fetch_one(etype: str, gid: int, name: str) -> dict[str, Any] | None:
        try:
            tip = await _fetch_tooltip(client, etype, gid, edition)
        except Exception:
            if edition != "classic":
                try:
                    tip = await _fetch_tooltip(client, etype, gid, "classic")
                except Exception:
                    return None
            else:
                return None
        wmap = tip.get("map")
        coords = wmap.get("coords") if isinstance(wmap, dict) else None
        if not (isinstance(coords, list) and coords):
            return None
        best_pt = _median_coord(coords) or coords[0]
        return {
            "name": tip.get("name") or name,
            "kind": etype,
            "id": gid,
            **({"npcId": gid} if etype == "npc" else {"objectId": gid}),
            "uiMapId": wmap.get("ui_map_id"),
            "zoneId": wmap.get("zone_id"),
            "zoneName": wmap.get("zone_name") or "",
            "coordinates": best_pt,
            "wowhead_map": wmap,
            "wowhead_url": tip.get("wowhead_url") or "",
            "wowhead_tooltip": (tip.get("tooltip_text") or "")[:300],
        }

    fetched = await asyncio.gather(*(_fetch_one(t, g, n) for t, g, n in direct[: max_spawns + 2]))
    return [h for h in fetched if h is not None][:max_spawns]


async def _hydrate_azeroth_entry(client: httpx.AsyncClient, item: dict[str, Any], edition: str) -> dict[str, Any]:
    row = dict(item)
    item_path = str(row.get("path") or "")
    if not item_path:
        return row
    detail = _extract_mcp_json(await _http_mcp_call(client, "https://azeroth.wiki/api/mcp", "get_entity", {"path": item_path}))
    if not isinstance(detail, dict):
        return row
    records = detail.get("data") if isinstance(detail.get("data"), list) else ([detail.get("data")] if isinstance(detail.get("data"), dict) else [])
    rec = records[0] if records and isinstance(records[0], dict) else detail
    locs = rec.get("locations") if isinstance(rec.get("locations"), list) else []
    if locs and isinstance(locs[0], dict):
        loc = locs[0]
        for key in ("npcId", "zoneId", "uiMapId", "zoneName", "coordinates"):
            if loc.get(key) is not None:
                row[key] = loc[key]
        if len(locs) > 1:
            row["all_locations"] = [
                {k: l.get(k) for k in ("zoneName", "uiMapId", "coordinates", "npcId") if l.get(k) is not None}
                for l in locs[:6] if isinstance(l, dict)
            ]
    for key in ("id", "npcId", "itemId", "questId", "spellId", "objectId", "zoneId", "uiMapId", "zoneName", "coordinates", "subname", "faction", "objective"):
        if rec.get(key) is not None and key not in row:
            row[key] = rec[key]
    if isinstance(rec.get("description"), str) and rec["description"].strip():
        row["description"] = rec["description"].strip()[:500]
    if isinstance(rec.get("objectives"), list) and rec["objectives"]:
        row["objectives"] = rec["objectives"][:8]

    kind = str(row.get("kind") or "").lower()
    wh_type, wh_id = None, None
    if isinstance(row.get("npcId"), int):
        wh_type, wh_id = "npc", row["npcId"]
    elif kind == "giver" and isinstance(row.get("id"), int):
        wh_type, wh_id = "npc", row["id"]
    elif kind in {"item", "quest", "spell"} and isinstance(row.get("id"), int):
        wh_type, wh_id = kind, row["id"]
    if wh_type and wh_id:
        try:
            tip = await _fetch_tooltip(client, wh_type, wh_id, edition)
            row["wowhead_url"] = tip["wowhead_url"]
            row["wowhead_tooltip"] = tip["tooltip_text"][:400]
            if "map" in tip and "coordinates" not in row:
                row["wowhead_map"] = tip["map"]
        except Exception:
            pass

    # For quests and quest items that lack map coordinates (azeroth.wiki leaves quest locations empty),
    # automatically resolve the actual objective mob/object spawn coordinates via Everloot + Wowhead!
    if kind in {"quest", "item"} and "coordinates" not in row and "wowhead_map" not in row:
        obj_queries: list[str] = []
        for obj in row.get("objectives") or []:
            if isinstance(obj, dict) and str(obj.get("name") or "").strip():
                obj_queries.append(str(obj["name"]).strip())
        if kind == "item" and str(row.get("name") or "").strip():
            obj_queries.append(str(row["name"]).strip())
        if not obj_queries and str(row.get("name") or "").strip():
            obj_queries.append(str(row["name"]).strip())
        spawns = await _resolve_everloot_spawn_hits(client, obj_queries, edition, max_spawns=2)
        if spawns:
            primary = spawns[0]
            row["objective_target"] = primary["name"]
            row["objective_spawns"] = [
                {k: s.get(k) for k in ("name", "kind", "id", "uiMapId", "zoneName", "coordinates", "wowhead_url") if s.get(k) is not None}
                for s in spawns
            ]
            row["coordinates"] = primary["coordinates"]
            if primary.get("uiMapId") is not None:
                row["uiMapId"] = primary["uiMapId"]
            if primary.get("zoneName"):
                row["zoneName"] = primary["zoneName"]
    return row


async def _resolve_everloot_quest_hits(
    client: httpx.AsyncClient,
    query: str,
    edition: str,
    *,
    max_quests: int = 3,
) -> list[dict[str, Any]]:
    """Fallback when azeroth.wiki get_entity fails: resolve real quest IDs, Wowhead tooltips, and turn-in NPC coords via Everloot."""
    recs = await _everloot_search_knowledge(client, query, limit=6)
    if not recs:
        return []
    quest_ids: list[tuple[int, str]] = []
    seen_q: set[int] = set()
    lore_notes: list[str] = []
    for rec in recs:
        if rec["rtype"] == "quest" and isinstance(rec["game_id"], int) and rec["game_id"] not in seen_q:
            seen_q.add(rec["game_id"])
            quest_ids.append((rec["game_id"], rec["name"]))
        elif rec["rtype"] == "lore_page" and rec.get("body"):
            lore_notes.append(rec["body"][:260])
    if not quest_ids:
        return []

    async def _fetch_quest(qid: int, qname: str) -> dict[str, Any] | None:
        tip = None
        for ed in (edition, "classic") if edition != "classic" else (edition,):
            try:
                tip = await _fetch_tooltip(client, "quest", qid, ed)
                break
            except Exception:
                continue
        if not isinstance(tip, dict):
            return None
        tip_text = str(tip.get("tooltip_text") or "")
        out: dict[str, Any] = {
            "name": tip.get("name") or qname,
            "kind": "quest",
            "id": qid,
            "questId": qid,
            "wowhead_url": tip.get("wowhead_url") or "",
            "wowhead_tooltip": tip_text[:450],
        }
        npc_names: list[str] = []
        seen_n: set[str] = set()
        for src_text in (tip_text, *lore_notes[:1]):
            for m in _QUEST_NPC_RE.finditer(src_text):
                cand = m.group(1).strip()
                if cand and cand not in _QUEST_NPC_STOPWORDS and cand.lower() not in seen_n:
                    seen_n.add(cand.lower())
                    npc_names.append(cand)
        if npc_names:
            spawns = await _resolve_everloot_spawn_hits(client, npc_names[:2], edition, max_spawns=2, record_type="npc")
            if spawns:
                primary = spawns[0]
                out["turn_in_npc"] = primary["name"]
                out["npcId"] = primary.get("npcId") or primary.get("id")
                out["coordinates"] = primary["coordinates"]
                if primary.get("uiMapId") is not None:
                    out["uiMapId"] = primary["uiMapId"]
                if primary.get("zoneName"):
                    out["zoneName"] = primary["zoneName"]
                if len(spawns) > 1:
                    out["related_npcs"] = [
                        {k: s.get(k) for k in ("name", "npcId", "uiMapId", "zoneName", "coordinates") if s.get(k) is not None}
                        for s in spawns
                    ]
        return out

    fetched = await asyncio.gather(*(_fetch_quest(qid, qname) for qid, qname in quest_ids[:max_quests]))
    return [h for h in fetched if h is not None]


async def _search_entities(
    client: httpx.AsyncClient,
    query: str,
    category: str = "all",
    edition: str = "forever",
    limit: int = 6,
    zone: str = "",
) -> dict[str, Any]:
    query = (query or "").strip()
    edition = edition if edition in VALID_EDITIONS else "forever"
    zone_needle = (zone or "").strip().lower()
    if not query:
        return {"query": "", "edition": edition, "count": 0, "error": "query is required", "results": []}
    limit = max(1, min(15, int(limit)))
    cat_map = {"npcs": "giver", "quests": "quest", "items": "item", "spells": "spell"}
    search_args: dict[str, Any] = {"query": query, "limit": limit}
    if kind := cat_map.get(category):
        search_args["kind"] = kind

    raw_search = _extract_mcp_json(await _http_mcp_call(client, "https://azeroth.wiki/api/mcp", "search", search_args))
    candidates = raw_search.get("entries") if isinstance(raw_search, dict) and isinstance(raw_search.get("entries"), list) else []

    selected = [item for item in candidates[:limit] if isinstance(item, dict)]
    hydrated = await asyncio.gather(*(_hydrate_azeroth_entry(client, item, edition) for item in selected[:3]))
    hits = [*hydrated, *(dict(item) for item in selected[3:])]

    # When azeroth.wiki has no hits (enemy NPCs, world objects) or get_entity failed
    # (leaving quest/item rows without tooltip or coordinates), hydrate via Everloot + Wowhead tooltips!
    has_coords = any(isinstance(h.get("coordinates"), list) or isinstance(h.get("wowhead_map"), dict) for h in hits)
    has_quest_stubs = any(
        str(h.get("kind") or "").lower() == "quest" and not h.get("wowhead_tooltip") and not h.get("coordinates")
        for h in hits
    )
    if (has_quest_stubs or category == "quests") and query.strip():
        quest_hits = await _resolve_everloot_quest_hits(client, query, edition, max_quests=min(3, limit))
        if quest_hits:
            seen_keys = {(h.get("kind"), h.get("id")) for h in hits if h.get("id") is not None}
            extra_q = [q for q in quest_hits if (q.get("kind"), q.get("id")) not in seen_keys]
            hits = [*extra_q, *hits][:limit]
            has_coords = any(isinstance(h.get("coordinates"), list) or isinstance(h.get("wowhead_map"), dict) for h in hits)

    if (not hits or not has_coords or category in {"npcs", "objects"}) and query.strip():
        spawn_hits = await _resolve_everloot_spawn_hits(client, [query], edition, max_spawns=min(3, limit))
        if spawn_hits:
            seen_keys = {(h.get("kind"), h.get("id")) for h in hits if h.get("id") is not None}
            extra = [s for s in spawn_hits if (s.get("kind"), s.get("id")) not in seen_keys]
            if not has_coords:
                hits = [*extra, *hits][:limit]
            else:
                hits = [*hits, *extra][:limit]

    if zone_needle and len(hits) > 1:
        hits.sort(
            key=lambda h: (
                0 if zone_needle in str(h.get("zoneName") or "").lower() else 1,
                0 if isinstance(h.get("coordinates"), list) else 1,
            )
        )
    return {"query": query, "edition": edition, "count": len(hits), "results": hits}


async def _fetch_news(client: httpx.AsyncClient, edition: str = "forever", limit: int = 8) -> dict[str, Any]:
    slug = edition if edition in {"forever", "classic", "classic-era", "retail", "all"} else "forever"
    url = f"https://www.wowhead.com/news/rss/{slug}"
    resp = await client.get(url)
    if resp.status_code != 200:
        raise RuntimeError(f"Wowhead RSS HTTP {resp.status_code}")
    root = etree.fromstring(resp.content, parser=_SAFE_XML)
    items: list[dict[str, Any]] = []
    for node in root.xpath(".//item")[: max(1, min(20, int(limit)))]:
        title = (node.findtext("title") or "").strip()
        link = (node.findtext("link") or "").strip()
        pub = (node.findtext("pubDate") or "").strip()
        desc = _clean_html(node.findtext("description") or "")[:360]
        cats = [c.text.strip() for c in node.findall("category") if c.text and c.text.strip()]
        items.append({"title": title, "link": link, "published": pub, "categories": cats, "summary": desc})
    return {"feed_url": url, "count": len(items), "items": items}


def _resolve_zone(zone: str) -> dict[str, Any]:
    raw = (zone or "").strip()
    if raw.isdigit():
        zid = int(raw)
        if zid in ZONE_TO_UIMAP:
            uimap, name = ZONE_TO_UIMAP[zid]
            return {"zone_id": zid, "ui_map_id": uimap, "zone_name": name}
        for known_zid, (uimap, name) in ZONE_TO_UIMAP.items():
            if uimap == zid:
                return {"zone_id": known_zid, "ui_map_id": uimap, "zone_name": name}
        return {"error": f"Unknown numeric zone/map ID {zid}"}
    needle = raw.lower()
    if needle in NAME_TO_UIMAP:
        uimap, name = NAME_TO_UIMAP[needle]
        return {"ui_map_id": uimap, "zone_name": name}
    matches = [{"ui_map_id": uimap, "zone_name": name} for key, (uimap, name) in NAME_TO_UIMAP.items() if needle in key]
    if len(matches) == 1:
        return matches[0]
    return {"query": raw, "matches": matches[:10]}


_SLOT_ALIASES: dict[str, str] = {
    "chest": "chest", "chestplate": "chest", "breastplate": "chest", "vest": "chest", "tunic": "chest", "armor": "chest", "robe": "chest", "body": "chest",
    "legs": "legs", "pants": "legs", "leggings": "legs", "legguards": "legs", "britches": "legs",
    "head": "head", "helm": "head", "helmet": "head", "hat": "head", "cap": "head",
    "shoulder": "shoulder", "shoulders": "shoulder", "pauldrons": "shoulder", "mantle": "shoulder", "spaulders": "shoulder",
    "hands": "hands", "gloves": "hands", "gauntlets": "hands", "grips": "hands",
    "waist": "waist", "belt": "waist", "sash": "waist", "girdle": "waist",
    "feet": "feet", "boots": "feet", "greaves": "feet", "sandals": "feet", "shoes": "feet",
    "wrist": "wrist", "wrists": "wrist", "bracers": "wrist", "cuffs": "wrist", "bindings": "wrist",
    "back": "back", "cloak": "back", "cape": "back", "shroud": "back",
    "ranged": "ranged", "bow": "ranged", "gun": "ranged", "crossbow": "ranged", "wand": "ranged",
    "weapon": "weapon", "melee": "weapon", "axe": "weapon", "sword": "weapon", "staff": "weapon", "dagger": "weapon", "mace": "weapon", "polearm": "weapon",
    "finger": "finger", "ring": "finger", "neck": "neck", "necklace": "neck", "amulet": "neck", "trinket": "trinket",
}

_SLOT_FACT_NAMES: dict[str, set[str]] = {
    "chest": {"chest"},
    "legs": {"legs"},
    "head": {"head"},
    "shoulder": {"shoulder", "shoulders"},
    "hands": {"hands"},
    "waist": {"waist"},
    "feet": {"feet"},
    "wrist": {"wrist"},
    "back": {"back"},
    "ranged": {"ranged"},
    "weapon": {"two-hand", "one-hand", "main hand", "off hand"},
    "finger": {"finger"},
    "neck": {"neck"},
    "trinket": {"trinket"},
}

_SLOT_KEYWORDS: dict[str, list[str]] = {
    "chest": ["Vest", "Tunic", "Harness", "Jerkin", "Leather Armor", "Breastplate", "Chestguard", "Robe"],
    "legs": ["Leggings", "Pants", "Britches", "Legguards", "Trousers", "Kilt"],
    "head": ["Helm", "Helmet", "Cap", "Cowl", "Headband", "Mask"],
    "shoulder": ["Shoulderpads", "Mantle", "Pauldrons", "Spaulders", "Amice"],
    "hands": ["Gloves", "Gauntlets", "Grips", "Handwraps"],
    "waist": ["Belt", "Sash", "Girdle", "Waistguard", "Cord"],
    "feet": ["Boots", "Greaves", "Footpads", "Sandals", "Sabatons"],
    "wrist": ["Bracers", "Wristguards", "Bindings", "Cuffs", "Armguards"],
    "back": ["Cloak", "Cape", "Drape", "Shroud"],
    "ranged": ["Bow", "Longbow", "Shortbow", "Crossbow", "Rifle", "Blunderbuss", "Musket"],
    "weapon": ["Axe", "Sword", "Staff", "Spear", "Polearm", "Dagger", "Mace"],
    "finger": ["Ring", "Band", "Seal", "Signet"],
    "neck": ["Necklace", "Amulet", "Pendant", "Choker"],
    "trinket": ["Trinket", "Charm", "Insignia", "Talisman"],
}

_DUNGEON_WAYPOINTS: dict[str, tuple[int, str, list[float]]] = {
    "ragefire chasm": (1454, "Orgrimmar", [52.6, 49.0]),
    "wailing caverns": (1413, "The Barrens", [46.0, 35.7]),
    "shadowfang keep": (1421, "Silverpine Forest", [44.8, 67.8]),
    "the deadmines": (1436, "Westfall", [42.6, 71.7]),
    "deadmines": (1436, "Westfall", [42.6, 71.7]),
    "blackfathom deeps": (1440, "Ashenvale", [14.5, 14.3]),
    "razorfen kraul": (1413, "The Barrens", [42.2, 89.6]),
    "razorfen downs": (1413, "The Barrens", [49.0, 94.0]),
    "scarlet monastery": (1420, "Tirisfal Glades", [85.3, 32.2]),
    "gnomeregan": (1426, "Dun Morogh", [24.0, 39.8]),
    "uldaman": (1418, "Badlands", [42.8, 13.4]),
    "zul'farrak": (1446, "Tanaris", [38.7, 20.0]),
}

_QUALITY_NAMES: dict[int, str] = {
    0: "Poor", 1: "Common", 2: "Uncommon", 3: "Rare", 4: "Epic", 5: "Legendary",
}

_CLASS_STAT_WEIGHTS: dict[str, dict[str, float]] = {
    "hunter": {"Agility": 3.5, "AttackPower": 1.8, "RangedAttackPower": 2.0, "Stamina": 1.4, "Intellect": 1.0, "Spirit": 0.3, "Strength": 0.3, "ExtraArmor": 0.04, "SpellPower": 0.0},
    "rogue": {"Agility": 3.2, "Strength": 1.6, "AttackPower": 1.8, "Stamina": 1.4, "ExtraArmor": 0.04, "SpellPower": 0.0},
    "warrior": {"Strength": 3.2, "Stamina": 2.0, "Agility": 1.4, "AttackPower": 1.6, "ExtraArmor": 0.15, "SpellPower": 0.0},
    "paladin": {"Strength": 2.4, "Stamina": 1.8, "Intellect": 1.5, "Spirit": 0.8, "ExtraArmor": 0.10},
    "shaman": {"Intellect": 2.2, "Agility": 1.8, "Strength": 1.6, "Stamina": 1.5, "Spirit": 1.0, "SpellPower": 2.2, "ExtraArmor": 0.05},
    "druid": {"Agility": 2.2, "Intellect": 2.0, "Stamina": 1.6, "Strength": 1.5, "Spirit": 1.1, "ExtraArmor": 0.05},
    "mage": {"Intellect": 2.8, "SpellPower": 3.2, "Stamina": 1.2, "Spirit": 1.2, "ExtraArmor": 0.0},
    "warlock": {"SpellPower": 3.2, "Stamina": 2.0, "Intellect": 2.2, "Spirit": 0.8, "ExtraArmor": 0.0},
    "priest": {"Intellect": 2.4, "Spirit": 2.4, "SpellPower": 2.8, "Stamina": 1.3, "ExtraArmor": 0.0},
}


def _infer_armor_types(slot: str, class_name: str, level: int, explicit: str) -> set[str]:
    if explicit:
        return {explicit.lower()}
    if slot in {"finger", "neck", "trinket"}:
        return set()
    if slot == "back":
        return {"cloth"}
    cls = (class_name or "").strip().lower()
    if slot == "ranged":
        if cls in {"mage", "priest", "warlock"}:
            return {"wand"}
        return {"bow", "gun", "crossbow"}
    if slot == "weapon":
        return set()
    if cls in {"warrior", "paladin"}:
        return {"plate", "mail"} if level >= 40 else {"mail", "leather"}
    if cls in {"hunter", "shaman"}:
        return {"mail", "leather"} if level >= 40 else {"leather"}
    if cls in {"rogue", "druid"}:
        return {"leather"}
    if cls in {"mage", "priest", "warlock"}:
        return {"cloth"}
    return set()


def _format_item_source(
    data: dict[str, Any],
    quest_meta: dict[str, dict[str, Any]],
    faction: str,
) -> tuple[str, dict[str, Any] | None]:
    sources = data.get("sources") if isinstance(data.get("sources"), list) else []
    recipes = data.get("recipes") if isinstance(data.get("recipes"), list) else []
    for src in sources:
        if not isinstance(src, dict):
            continue
        stype = str(src.get("type") or "").strip()
        sname = str(src.get("name") or "").strip()
        if stype.lower() == "quest" and sname:
            href = str(src.get("href") or "")
            qinfo = quest_meta.get(href) or {}
            qzone = str(qinfo.get("zoneName") or "").strip()
            qcoords = qinfo.get("coordinates")
            quimap = qinfo.get("uiMapId")
            qtext = f"Quest: {sname}" + (f" ({qzone})" if qzone else "")
            wp = None
            if isinstance(qcoords, list) and len(qcoords) == 2:
                wp = {
                    **({"uiMapId": quimap} if quimap is not None else {}),
                    **({"zone": qzone} if qzone else {}),
                    "x": qcoords[0],
                    "y": qcoords[1],
                    "label": sname,
                }
            return qtext, wp
        if src.get("boss") or src.get("dungeon"):
            dung = stype or str(src.get("dungeon") or "").replace("-", " ").title()
            d_wp = _DUNGEON_WAYPOINTS.get(dung.lower())
            wp = None
            if d_wp:
                wp = {"uiMapId": d_wp[0], "zone": d_wp[1], "x": d_wp[2][0], "y": d_wp[2][1], "label": dung}
            return f"Dungeon drop: {sname} in {dung}" if sname else f"Dungeon drop in {dung}", wp
        if "vendor" in stype.lower() and sname:
            return f"Vendor: {sname}", None
        if sname:
            return f"{stype}: {sname}" if stype else sname, None

    if recipes:
        prof = str(recipes[0].get("profession") or "Crafted").strip().title()
        ah_wp = {"uiMapId": 1454, "zone": "Orgrimmar", "x": 54.0, "y": 63.0, "label": "Orgrimmar Auction House"} if faction != "alliance" else {"uiMapId": 1453, "zone": "Stormwind City", "x": 53.6, "y": 59.8, "label": "Stormwind Auction House"}
        return f"Crafted ({prof}) or Auction House", ah_wp

    nd = data.get("nativeDetails") if isinstance(data.get("nativeDetails"), dict) else {}
    binding_key = str((nd.get("binding") or {}).get("key") or "")
    if binding_key == "OnEquip":
        ah_wp = {"uiMapId": 1454, "zone": "Orgrimmar", "x": 54.0, "y": 63.0, "label": "Orgrimmar Auction House"} if faction != "alliance" else {"uiMapId": 1453, "zone": "Stormwind City", "x": 53.6, "y": 59.8, "label": "Stormwind Auction House"}
        return "World Drop / Auction House (BoE)", ah_wp
    return "World / Dungeon Drop", None


async def _search_gear_upgrades(
    client: httpx.AsyncClient,
    *,
    slot: str,
    level: int,
    class_name: str = "",
    armor_type: str = "",
    faction: str = "horde",
    limit: int = 5,
) -> dict[str, Any]:
    norm_slot = _SLOT_ALIASES.get((slot or "").strip().lower(), (slot or "chest").strip().lower())
    lvl = max(1, min(60, int(level or 1)))
    lim = max(1, min(8, int(limit or 5)))
    allowed_slots = _SLOT_FACT_NAMES.get(norm_slot, {norm_slot})
    allowed_types = _infer_armor_types(norm_slot, class_name, lvl, (armor_type or "").strip())
    keywords = list(_SLOT_KEYWORDS.get(norm_slot, [norm_slot.title()]))
    if norm_slot == "chest" and allowed_types == {"leather"}:
        keywords = ["Vest", "Tunic", "Harness", "Jerkin", "Leather Armor", "Armor"]
    elif norm_slot == "chest" and "cloth" in allowed_types:
        keywords = ["Robe", "Vest", "Tunic", "Vestments"]

    raw_searches = await asyncio.gather(*(
        _http_mcp_call(client, "https://azeroth.wiki/api/mcp", "search", {"query": kw, "kind": "item", "limit": 25})
        for kw in keywords[:6]
    ))

    def _collect(max_req_delta: int) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        min_ilvl = max(1, lvl - 2)
        max_ilvl = min(90, lvl + 11)
        for res in raw_searches:
            d = _extract_mcp_json(res)
            if not isinstance(d, dict):
                continue
            for entry in d.get("entries") or []:
                if not isinstance(entry, dict):
                    continue
                facts = entry.get("facts")
                if not isinstance(facts, list) or len(facts) < 4:
                    continue
                f_slot = str(facts[0] or "").strip().lower()
                f_type = str(facts[1] or "").strip().lower()
                f_ilvl = facts[2] if isinstance(facts[2], int) else 0
                f_rlvl = facts[3] if isinstance(facts[3], int) else None
                if f_slot not in allowed_slots:
                    continue
                if allowed_types and f_type not in allowed_types:
                    continue
                if f_type in {"cosmetic", "junk", "other"}:
                    continue
                if f_rlvl is not None and f_rlvl > lvl + max_req_delta:
                    continue
                if not (min_ilvl <= f_ilvl <= max_ilvl):
                    continue
                slug = str(entry.get("slug") or entry.get("name") or "")
                if slug and slug not in seen:
                    seen[slug] = entry
        return sorted(seen.values(), key=lambda x: (x["facts"][2] or 0), reverse=True)

    cands = _collect(max_req_delta=4)
    if len(cands) < lim:
        cands = _collect(max_req_delta=7)

    # Balance hydration pool: prioritize up to 6 equippable-now items + up to 4 near-term upgrades.
    eq_now = [c for c in cands if c["facts"][3] is None or c["facts"][3] <= lvl]
    stretch = [c for c in cands if c["facts"][3] is not None and c["facts"][3] > lvl]
    to_hydrate = (eq_now[:6] + stretch[:4])[:10]
    if len(to_hydrate) < 10:
        seen_paths = {c["path"] for c in to_hydrate if c.get("path")}
        for c in cands:
            if len(to_hydrate) >= 10:
                break
            if c.get("path") and c["path"] not in seen_paths:
                seen_paths.add(c["path"])
                to_hydrate.append(c)

    # Hydrate selected candidates with full stats, quality, and sources in parallel.
    detail_res = await asyncio.gather(*(
        _http_mcp_call(client, "https://azeroth.wiki/api/mcp", "get_entity", {"path": c["path"]})
        for c in to_hydrate
        if c.get("path")
    ))

    hydrated_items: list[dict[str, Any]] = []
    quest_hrefs: set[str] = set()
    for raw_det in detail_res:
        det = _extract_mcp_json(raw_det)
        if not isinstance(det, dict):
            continue
        data = det.get("data")
        if not isinstance(data, dict):
            continue
        item_id = data.get("id")
        if not isinstance(item_id, int) or item_id <= 0:
            continue
        quality = int(data.get("quality") or 0)
        if quality < 1:  # Skip Poor/grey trash
            continue
        # Skip opposite-faction tagged items/quests if obvious
        sources = data.get("sources") if isinstance(data.get("sources"), list) else []
        for src in sources:
            if isinstance(src, dict) and str(src.get("type") or "").lower() == "quest" and src.get("href"):
                quest_hrefs.add(str(src["href"]))
        hydrated_items.append(data)

    # Hydrate quest sources (zone + giver coords) in parallel
    quest_meta: dict[str, dict[str, Any]] = {}
    if quest_hrefs:
        q_list = list(quest_hrefs)[:6]
        q_dets = await asyncio.gather(*(
            _http_mcp_call(client, "https://azeroth.wiki/api/mcp", "get_entity", {"path": qp})
            for qp in q_list
        ))
        for qp, raw_q in zip(q_list, q_dets):
            qd = _extract_mcp_json(raw_q)
            qdata = qd.get("data") if isinstance(qd, dict) else None
            if isinstance(qdata, list) and qdata and isinstance(qdata[0], dict):
                qrec = qdata[0]
            elif isinstance(qdata, dict):
                qrec = qdata
            else:
                qrec = {}
            qfacts = qd.get("facts") if isinstance(qd, dict) and isinstance(qd.get("facts"), list) else []
            qfac = str(qrec.get("faction") or "").strip().lower()
            if not qfac and len(qfacts) >= 3 and isinstance(qfacts[2], str):
                qfac = qfacts[2].strip().lower()
            locs = qrec.get("locations") if isinstance(qrec.get("locations"), list) else []
            loc0 = locs[0] if locs and isinstance(locs[0], dict) else {}
            zname = loc0.get("zoneName") or qrec.get("zoneName") or (qfacts[3] if len(qfacts) >= 4 and isinstance(qfacts[3], str) else "")
            quest_meta[qp] = {
                "faction": qfac,
                "zoneName": zname or "",
                "uiMapId": loc0.get("uiMapId") or qrec.get("uiMapId"),
                "coordinates": loc0.get("coordinates") or qrec.get("coordinates"),
            }

    weights = _CLASS_STAT_WEIGHTS.get((class_name or "").strip().lower(), {})
    fac_norm = (faction or "horde").strip().lower()
    scored: list[tuple[float, dict[str, Any]]] = []
    for data in hydrated_items:
        # Filter out opposite-faction-only quest rewards
        sources = data.get("sources") if isinstance(data.get("sources"), list) else []
        wrong_fac = False
        for src in sources:
            if isinstance(src, dict) and str(src.get("type") or "").lower() == "quest":
                qfac = str((quest_meta.get(str(src.get("href") or "")) or {}).get("faction") or "")
                if qfac and fac_norm and qfac not in {fac_norm, "both", "neutral"}:
                    wrong_fac = True
                    break
        if wrong_fac:
            continue

        nd = data.get("nativeDetails") if isinstance(data.get("nativeDetails"), dict) else {}
        stats = nd.get("stats") if isinstance(nd.get("stats"), dict) else (data.get("stats") if isinstance(data.get("stats"), dict) else {})
        armor = int(nd.get("armor") or 0)
        quality = int(data.get("quality") or 1)
        ilvl = int(data.get("itemLevel") or 0)
        rlvl = int(data.get("level") or 0)
        how_to_get, wp = _format_item_source(data, quest_meta, fac_norm)

        score = ilvl * 1.1 + quality * 6.0 + armor * 0.06
        default_w = 0.2 if weights else 1.0
        for stat_k, stat_v in stats.items():
            if isinstance(stat_v, (int, float)):
                score += float(stat_v) * weights.get(stat_k, default_w)
        if rlvl <= lvl:
            score += 7.0  # Equippable right now bonus
        elif rlvl <= lvl + 3:
            score += 2.5  # Near-term upgrade bonus
        else:
            score -= (rlvl - lvl) * 1.5
        if sources or data.get("recipes"):
            score += 4.0  # Concrete known source bonus

        item_id = int(data["id"])
        row: dict[str, Any] = {
            "id": item_id,
            "name": str(data.get("name") or ""),
            "quality": quality,
            "quality_name": _QUALITY_NAMES.get(quality, "Common"),
            "slot": norm_slot,
            "armor_type": str(data.get("type") or "").title(),
            "item_level": ilvl,
            "req_level": rlvl,
            "equippable_now": rlvl <= lvl,
            **({"armor": armor} if armor > 0 else {}),
            **({"stats": stats} if stats else {}),
            "how_to_get": how_to_get,
            **({"waypoint": wp} if wp else {}),
            "wowhead_url": f"https://www.wowhead.com/forever/item={item_id}",
        }
        scored.append((score, row))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    # Keep a great mix: prioritize items with distinct names/sources
    picked = [row for _, row in scored[:lim]]
    return {
        "slot": norm_slot,
        "level": lvl,
        "class_name": class_name or None,
        "armor_types": sorted(allowed_types),
        "faction": fac_norm,
        "count": len(picked),
        "items": picked,
    }


_WOWHEAD_SLOT_NAMES: dict[int, str] = {
    1: "Head", 2: "Neck", 3: "Shoulder", 4: "Shirt", 5: "Chest", 6: "Waist",
    7: "Legs", 8: "Feet", 9: "Wrist", 10: "Hands", 11: "Finger", 12: "Trinket",
    13: "One-Hand", 14: "Shield", 15: "Ranged", 16: "Back", 17: "Two-Hand",
    18: "Bag", 19: "Tabard", 20: "Chest", 21: "Main Hand", 22: "Off Hand",
    23: "Held Off-hand", 24: "Ammo", 25: "Thrown", 26: "Ranged", 28: "Relic",
}

_WOWHEAD_ARMOR_SUBCLASS: dict[int, str] = {
    0: "Misc", 1: "Cloth", 2: "Leather", 3: "Mail", 4: "Plate", 6: "Shield",
}

_WOWHEAD_WEAPON_SUBCLASS: dict[int, str] = {
    0: "Axe", 1: "2H Axe", 2: "Bow", 3: "Gun", 4: "Mace", 5: "2H Mace",
    6: "Polearm", 7: "Sword", 8: "2H Sword", 10: "Staff", 13: "Fist",
    15: "Dagger", 16: "Thrown", 18: "Crossbow", 19: "Wand", 20: "Fishing Pole",
}

_WOWHEAD_CLASS_LABEL: dict[int, str] = {
    0: "Consumable", 1: "Container", 2: "Weapon", 4: "Armor",
    6: "Ammo", 7: "Trade Goods", 9: "Recipe", 12: "Quest", 15: "Misc",
}

_STAT_LINE_RE = re.compile(r"\+(\d+)\s+(Agility|Stamina|Strength|Intellect|Spirit|Armor|Attack Power|Spell Power|Defense|Fire Resistance|Frost Resistance|Nature Resistance|Shadow Resistance|Arcane Resistance)\b", re.IGNORECASE)
_DPS_RE = re.compile(r"\((\d+(?:\.\d+)?)\s+damage per second\)", re.IGNORECASE)
_ILVL_RE = re.compile(r"Item Level\s*(?:<!--ilvl-->)?\s*(\d+)", re.IGNORECASE)
_RLVL_RE = re.compile(r"Requires Level\s*(?:<!--rlvl-->)?\s*(\d+)", re.IGNORECASE)
_ARMOR_RE = re.compile(r"<!--amr-->\s*(\d+)\s*Armor", re.IGNORECASE)
_LISTVIEW_RE = re.compile(r"new Listview\(\{template:\s*'item',\s*id:\s*'([^']+)'.*?data:\s*(\[.*?\])\s*\}\);", re.S)


def _compact_stat_summary(stats: dict[str, Any] | None, armor: int = 0) -> str:
    parts: list[str] = []
    if isinstance(stats, dict):
        abbr = {
            "agility": "Agi", "stamina": "Sta", "strength": "Str",
            "intellect": "Int", "spirit": "Spi", "attack power": "AP",
            "spell power": "SP", "extraarmor": "Armor", "armor": "Armor",
        }
        for k, v in stats.items():
            if isinstance(v, (int, float)) and v:
                short = abbr.get(str(k).strip().lower(), str(k).strip()[:10])
                parts.append(f"+{int(v)} {short}")
                if len(parts) >= 3:
                    break
    if not parts and armor and armor > 0:
        parts.append(f"{int(armor)} Armor")
    return ", ".join(parts)


async def _hydrate_forever_tooltip_item(client: httpx.AsyncClient, item_id: int) -> dict[str, Any] | None:
    """Fast tooltip hydration for WoW: Forever & Classic item IDs (name, quality, slot, type, stats)."""
    for edition in ("forever", "classic"):
        try:
            resp = await client.get(
                f"https://nether.wowhead.com/{edition}/tooltip/item/{int(item_id)}?locale=0",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=8.0,
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
            if not isinstance(data, dict) or not data.get("name"):
                continue
            raw_html = str(data.get("tooltip") or "")
            clean = _clean_html(raw_html)
            ilvl_m = _ILVL_RE.search(raw_html) or _ILVL_RE.search(clean)
            rlvl_m = _RLVL_RE.search(raw_html) or _RLVL_RE.search(clean)
            armor_m = _ARMOR_RE.search(raw_html)
            slot_m = re.search(r"<table[^>]*><tr><td>([^<]+)</td><th>(?:<!--[^>]+-->)*<span[^>]*>([^<]+)</span>", raw_html)
            slot_s = _clean_html(slot_m.group(1)) if slot_m else ""
            type_s = _clean_html(slot_m.group(2)) if slot_m else ""
            stats_found: dict[str, int] = {}
            for sm in _STAT_LINE_RE.finditer(clean):
                stats_found[sm.group(2).title()] = int(sm.group(1))
            armor_v = int(armor_m.group(1)) if armor_m else 0
            stats_summary = _compact_stat_summary(stats_found, armor_v)
            if not stats_summary:
                dps_m = _DPS_RE.search(clean)
                if dps_m:
                    stats_summary = f"{dps_m.group(1)} DPS"
            return {
                "id": int(item_id),
                "name": str(data.get("name") or "").strip(),
                "quality": int(data.get("quality") if data.get("quality") is not None else 1),
                "slot": slot_s,
                "armor_type": type_s,
                "item_level": int(ilvl_m.group(1)) if ilvl_m else 0,
                "req_level": int(rlvl_m.group(1)) if rlvl_m else 0,
                "armor": armor_v,
                "stats_text": stats_summary,
            }
        except Exception:
            continue
    return None


async def _fetch_dungeon_loot(client: httpx.AsyncClient, entry: dict[str, Any], limit: int) -> dict[str, Any] | None:
    path = str(entry.get("path") or "").strip()
    if not path:
        return None
    det = _extract_mcp_json(await _http_mcp_call(client, "https://azeroth.wiki/api/mcp", "get_entity", {"path": path}))
    if not isinstance(det, dict) or not isinstance(det.get("data"), dict):
        return None
    data = det["data"]
    d_name = str(data.get("name") or entry.get("name") or "Dungeon").strip()
    lvl_range = str(data.get("levelRange") or "").strip("() ")
    encounters = data.get("encounters") if isinstance(data.get("encounters"), list) else []

    boss_item_pairs: list[tuple[str, int, float | None]] = []
    seen_ids: set[int] = set()
    boss_names: list[str] = []
    for enc in encounters:
        if not isinstance(enc, dict):
            continue
        bname = str(enc.get("name") or "Boss").strip()
        if bname and bname not in boss_names:
            boss_names.append(bname)
        rates = enc.get("lootRates") if isinstance(enc.get("lootRates"), dict) else {}
        for raw_iid in (enc.get("loot") or []):
            try:
                iid = int(raw_iid)
            except (TypeError, ValueError):
                continue
            if iid <= 0 or iid in seen_ids:
                continue
            seen_ids.add(iid)
            rate_v = rates.get(str(iid))
            rate_f = round(float(rate_v), 1) if isinstance(rate_v, (int, float)) and rate_v > 0 else None
            boss_item_pairs.append((bname, iid, rate_f))

    # Balance across bosses so every boss shows up when limit < total drops
    if len(boss_item_pairs) > limit and boss_names:
        per_boss: dict[str, list[tuple[str, int, float | None]]] = {b: [] for b in boss_names}
        for pair in boss_item_pairs:
            per_boss.setdefault(pair[0], []).append(pair)
        balanced: list[tuple[str, int, float | None]] = []
        idx_pos = 0
        while len(balanced) < limit:
            added_any = False
            for b in boss_names:
                lst = per_boss.get(b) or []
                if idx_pos < len(lst):
                    balanced.append(lst[idx_pos])
                    added_any = True
                    if len(balanced) >= limit:
                        break
            if not added_any:
                break
            idx_pos += 1
        selected = balanced
    else:
        selected = boss_item_pairs[:limit]

    hydrated = await asyncio.gather(*(_hydrate_forever_tooltip_item(client, iid) for _, iid, _ in selected))
    items: list[dict[str, Any]] = []
    for (bname, iid, rate_f), meta in zip(selected, hydrated):
        if not isinstance(meta, dict):
            continue
        row: dict[str, Any] = {
            "id": iid,
            "name": meta["name"],
            "quality": meta["quality"],
            "quality_name": _QUALITY_NAMES.get(meta["quality"], "Common"),
            "slot": meta["slot"],
            "armor_type": meta["armor_type"],
            "item_level": meta["item_level"],
            "req_level": meta["req_level"],
            "stats_text": meta["stats_text"],
            "source": bname,
            "group": bname,
        }
        if rate_f is not None:
            row["drop_rate"] = rate_f
        items.append(row)

    d_wp_tuple = _DUNGEON_WAYPOINTS.get(d_name.lower())
    wp = None
    if d_wp_tuple:
        wp = {"uiMapId": d_wp_tuple[0], "zone": d_wp_tuple[1], "x": d_wp_tuple[2][0], "y": d_wp_tuple[2][1], "label": d_name}

    sub_parts = []
    if lvl_range:
        sub_parts.append(f"Lv {lvl_range} Dungeon")
    else:
        sub_parts.append("Dungeon")
    if boss_names:
        sub_parts.append(f"{len(boss_names)} bosses")
    sub_parts.append(f"{len(items)} drops")

    return {
        "catalog_kind": "dungeon",
        "title": d_name,
        "subtitle": " · ".join(sub_parts),
        "groups": boss_names[:6],
        **({"waypoint": wp} if wp else {}),
        "count": len(items),
        "items": items,
    }


async def _fetch_npc_loot(
    client: httpx.AsyncClient,
    *,
    query: str,
    npc_id: int | None = None,
    prefer_vendor: bool = False,
    limit: int = 16,
) -> dict[str, Any]:
    resolved_id = int(npc_id) if npc_id and int(npc_id) > 0 else None
    resolved_name = query.strip()

    if resolved_id is None:
        # Resolve NPC ID via Wowhead Classic suggestions API (fast & unblocked)
        try:
            sug = await client.get(
                "https://www.wowhead.com/classic/search/suggestions-template",
                params={"q": resolved_name},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=8.0,
            )
            if sug.status_code == 200:
                sdata = sug.json()
                results = sdata.get("results") if isinstance(sdata, dict) else []
                qlow = resolved_name.lower()
                npc_hits = [r for r in (results or []) if isinstance(r, dict) and r.get("type") == 1 and r.get("id")]
                exact = next((r for r in npc_hits if str(r.get("name") or "").strip().lower() == qlow), None)
                pick = exact or (npc_hits[0] if npc_hits else None)
                if pick:
                    resolved_id = int(pick["id"])
                    resolved_name = str(pick.get("name") or resolved_name).strip()
        except Exception:
            pass

    if resolved_id is None:
        srch = await _search_entities(client, resolved_name, "npcs", "forever", 5)
        for hit in srch.get("results") or []:
            if isinstance(hit, dict) and hit.get("id"):
                resolved_id = int(hit["id"])
                resolved_name = str(hit.get("name") or resolved_name).strip()
                break

    if resolved_id is None:
        return {
            "catalog_kind": "loot",
            "title": resolved_name,
            "subtitle": "NPC not found",
            "count": 0,
            "items": [],
            "error": f"Could not resolve NPC '{resolved_name}'",
        }

    # Fetch Wowhead Classic NPC page + Forever tooltip concurrently
    npc_page_task = client.get(
        f"https://www.wowhead.com/classic/npc={resolved_id}",
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=12.0,
    )
    npc_tip_task = _fetch_tooltip(client, "npc", resolved_id, "forever")
    page_resp, tip_res = await asyncio.gather(npc_page_task, npc_tip_task, return_exceptions=True)

    npc_subtitle = ""
    npc_wp: dict[str, Any] | None = None
    if isinstance(tip_res, dict):
        if tip_res.get("name"):
            resolved_name = str(tip_res["name"]).strip()
        tip_txt = str(tip_res.get("tooltip_text") or "")
        # Extract level/type line from tooltip text
        m_lvl = re.search(r"Level\s+[\d?\-–]+(?:\s*\([^)]+\))?(?:\s+[A-Za-z]+)?", tip_txt)
        if m_lvl:
            npc_subtitle = m_lvl.group(0).strip()
        if isinstance(tip_res.get("map"), dict):
            zname = str(tip_res["map"].get("zone_name") or "").strip()
            if zname:
                npc_subtitle = f"{npc_subtitle} · {zname}".strip(" ·")
            pts = tip_res["map"].get("coords")
            um = tip_res["map"].get("ui_map_id")
            if isinstance(pts, list) and pts and um:
                med = _median_coord([[float(p[0]), float(p[1])] for p in pts if isinstance(p, (list, tuple)) and len(p) >= 2])
                if med:
                    npc_wp = {"uiMapId": int(um), "zone": zname, "x": round(med[0], 1), "y": round(med[1], 1), "label": resolved_name}

    listviews: dict[str, list[dict[str, Any]]] = {}
    if isinstance(page_resp, httpx.Response) and page_resp.status_code == 200:
        for m in _LISTVIEW_RE.finditer(page_resp.text):
            lid = m.group(1)
            if lid in {"drops", "sells", "skinning", "pickpocketing"}:
                try:
                    arr = json.loads(m.group(2))
                    if isinstance(arr, list):
                        listviews[lid] = [r for r in arr if isinstance(r, dict)]
                except json.JSONDecodeError:
                    continue

    catalog_kind = "vendor" if (prefer_vendor and listviews.get("sells")) or (not listviews.get("drops") and listviews.get("sells")) else "loot"
    raw_rows = listviews.get("sells" if catalog_kind == "vendor" else "drops") or []

    parsed: list[tuple[float, dict[str, Any]]] = []
    seen_item_ids: set[int] = set()
    for row in raw_rows:
        try:
            iid = int(row.get("id") or 0)
        except (TypeError, ValueError):
            continue
        name_s = str(row.get("name") or "").strip()
        if iid <= 0 or not name_s or iid in seen_item_ids:
            continue
        # Skip Season-of-Discovery-only drops on Classic NPCs when standard Era/Dungeon mode data is absent
        modes_obj = row.get("modes") if isinstance(row.get("modes"), dict) else None
        if modes_obj and isinstance(modes_obj.get("mode"), list):
            mode_list = modes_obj["mode"]
            if mode_list and 0 not in mode_list and 1 not in mode_list:
                continue
        if 205000 <= iid <= 235000 and catalog_kind == "loot":
            continue
        seen_item_ids.add(iid)
        quality = int(row.get("quality") if row.get("quality") is not None else 1)
        classs = int(row.get("classs") if row.get("classs") is not None else 15)
        subclass = int(row.get("subclass") if row.get("subclass") is not None else 0)
        slot_id = int(row.get("slot") or 0)
        slot_name = _WOWHEAD_SLOT_NAMES.get(slot_id, "")
        if classs == 4:
            type_name = _WOWHEAD_ARMOR_SUBCLASS.get(subclass, "Armor")
        elif classs == 2:
            type_name = _WOWHEAD_WEAPON_SUBCLASS.get(subclass, "Weapon")
        else:
            type_name = _WOWHEAD_CLASS_LABEL.get(classs, "Misc")

        count_v = row.get("count")
        outof_v = row.get("outof")
        rate_f: float | None = None
        if isinstance(count_v, (int, float)) and isinstance(outof_v, (int, float)) and outof_v > 0 and count_v > 0:
            rate_f = round(min(100.0, max(0.05, 100.0 * float(count_v) / float(outof_v))), 1)
            if rate_f == 0.0:
                rate_f = 0.1

        is_gear = classs in {2, 4} or slot_id > 0
        is_quest = classs == 12
        is_common_world = bool(row.get("commondrop"))
        if catalog_kind == "vendor":
            group = "Gear" if is_gear else ("Recipes" if classs == 9 else "Goods")
        elif is_quest:
            group = "Quest"
        elif is_gear:
            group = "Gear"
        elif classs in {0, 1}:
            group = "Consumables"
        elif classs in {7, 9}:
            group = "Trade & Recipes"
        else:
            group = "Junk & Misc"

        # Skip ultra-rare (<0.3%) random world-drop clutter when better drops exist
        is_notable = (
            catalog_kind == "vendor"
            or is_quest
            or (rate_f is not None and rate_f >= 1.0)
            or (not is_common_world and (rate_f is None or rate_f >= 0.4))
            or (quality >= 3 and (rate_f is None or rate_f >= 0.4))
        )

        # Rank score: guaranteed/quest & high-rate notable drops first, gear boosted, grey trash downranked
        score = 0.0
        if is_notable:
            score += 100.0
        if is_quest:
            score += 45.0
        if is_gear and quality >= 2:
            score += 28.0 + quality * 8.0
        elif is_gear:
            score += 8.0
        if rate_f is not None:
            score += min(60.0, rate_f * 0.9)
            if rate_f >= 15.0 and quality >= 1:
                score += 18.0
        if quality == 0:
            score -= 22.0
        if is_common_world and rate_f is not None and rate_f < 0.8:
            score -= 35.0

        rec: dict[str, Any] = {
            "id": iid,
            "name": name_s,
            "quality": quality,
            "quality_name": _QUALITY_NAMES.get(quality, "Common"),
            "slot": slot_name,
            "armor_type": type_name,
            "item_level": int(row.get("level") or 0),
            "req_level": int(row.get("reqlevel") or 0),
            "source": resolved_name,
            "group": group,
        }
        if rate_f is not None:
            rec["drop_rate"] = rate_f
        parsed.append((score, rec))

    # Also include skinning drops (if any, up to 3) so hunters/skinners see them!
    if catalog_kind == "loot" and listviews.get("skinning"):
        for srow in listviews["skinning"][:3]:
            try:
                iid = int(srow.get("id") or 0)
            except (TypeError, ValueError):
                continue
            nm = str(srow.get("name") or "").strip()
            if iid > 0 and nm and iid not in seen_item_ids:
                seen_item_ids.add(iid)
                cnt, outof = srow.get("count"), srow.get("outof")
                rf = round(min(100.0, 100.0 * float(cnt) / float(outof)), 1) if cnt and outof else None
                parsed.append((115.0, {
                    "id": iid,
                    "name": nm,
                    "quality": int(srow.get("quality") or 1),
                    "quality_name": _QUALITY_NAMES.get(int(srow.get("quality") or 1), "Common"),
                    "slot": "",
                    "armor_type": "Skinning",
                    "item_level": int(srow.get("level") or 0),
                    "req_level": 0,
                    "source": f"Skinning: {resolved_name}",
                    "group": "Skinning",
                    **({"drop_rate": rf} if rf is not None else {}),
                }))

    parsed.sort(key=lambda pair: (pair[0], pair[1].get("drop_rate") or 0.0, pair[1].get("quality") or 0), reverse=True)
    picked = [rec for _, rec in parsed[:limit]]

    # Hydrate stats for top 6 gear drops in parallel so the AtlasLoot rows show live stats
    gear_indices = [idx for idx, it in enumerate(picked) if it.get("slot") and it.get("quality", 0) >= 2][:6]
    if gear_indices:
        gear_tips = await asyncio.gather(*(_hydrate_forever_tooltip_item(client, picked[i]["id"]) for i in gear_indices))
        for idx, meta in zip(gear_indices, gear_tips):
            if isinstance(meta, dict):
                if meta.get("stats_text"):
                    picked[idx]["stats_text"] = meta["stats_text"]
                if meta.get("req_level") and not picked[idx].get("req_level"):
                    picked[idx]["req_level"] = meta["req_level"]

    groups_seen: list[str] = []
    for it in picked:
        g = str(it.get("group") or "")
        if g and g not in groups_seen:
            groups_seen.append(g)

    count_noun = "items sold" if catalog_kind == "vendor" else "drops"
    full_sub = f"{npc_subtitle} · {len(picked)} {count_noun}".strip(" ·")
    return {
        "catalog_kind": catalog_kind,
        "npc_id": resolved_id,
        "title": resolved_name,
        "subtitle": full_sub,
        "groups": groups_seen[:5],
        **({"waypoint": npc_wp} if npc_wp else {}),
        "count": len(picked),
        "items": picked,
    }


async def _fetch_loot_table(
    client: httpx.AsyncClient,
    *,
    query: str,
    kind: str = "auto",
    npc_id: int | None = None,
    limit: int = 16,
) -> dict[str, Any]:
    q = (query or "").strip()
    if not q and not npc_id:
        return {"error": "query is required", "count": 0, "items": []}
    lim = max(1, min(24, int(limit or 16)))
    k = (kind or "auto").strip().lower()

    # 1. Dungeon check (explicit or auto-matched via azeroth.wiki dungeons)
    if k in {"dungeon", "auto"} and q and not npc_id:
        try:
            ds = _extract_mcp_json(await _http_mcp_call(
                client, "https://azeroth.wiki/api/mcp", "search", {"query": q, "kind": "dungeon", "limit": 4}
            ))
            entries = ds.get("entries") if isinstance(ds, dict) else []
            qlow = q.lower()
            match_entry = None
            for ent in entries or []:
                if not isinstance(ent, dict):
                    continue
                ename = str(ent.get("name") or "").strip().lower()
                if k == "dungeon" or ename == qlow or qlow in ename or ename in qlow:
                    match_entry = ent
                    break
            if match_entry:
                res = await _fetch_dungeon_loot(client, match_entry, lim)
                if res and res.get("count", 0) > 0:
                    return res
        except Exception:
            pass

    # 2. Recipe catalog check
    if k == "recipe" and q:
        try:
            rs = _extract_mcp_json(await _http_mcp_call(
                client, "https://azeroth.wiki/api/mcp", "search", {"query": q, "kind": "recipe", "limit": lim}
            ))
            entries = [e for e in (rs.get("entries") or []) if isinstance(e, dict) and e.get("path")][:min(lim, 12)] if isinstance(rs, dict) else []
            dets = await asyncio.gather(*(
                _http_mcp_call(client, "https://azeroth.wiki/api/mcp", "get_entity", {"path": e["path"]})
                for e in entries
            ))
            items: list[dict[str, Any]] = []
            groups: list[str] = []
            for ent, raw_d in zip(entries, dets):
                d = _extract_mcp_json(raw_d)
                rec = d.get("data") if isinstance(d, dict) and isinstance(d.get("data"), dict) else {}
                created = rec.get("creates") if isinstance(rec.get("creates"), dict) else {}
                iid = created.get("id") or rec.get("itemId")
                if not isinstance(iid, int) or iid <= 0:
                    continue
                prof = str((ent.get("facts") or [""])[0] or rec.get("profession") or "Crafted").strip()
                skill_req = (ent.get("facts") or [None, None])[1] if len(ent.get("facts") or []) > 1 else None
                if prof and prof not in groups:
                    groups.append(prof)
                items.append({
                    "id": iid,
                    "name": str(created.get("name") or ent.get("name") or "").strip(),
                    "quality": int(created.get("quality") or 1),
                    "quality_name": _QUALITY_NAMES.get(int(created.get("quality") or 1), "Common"),
                    "slot": "",
                    "armor_type": prof,
                    "item_level": 0,
                    "req_level": int(skill_req) if isinstance(skill_req, int) else 0,
                    "source": f"{prof} ({skill_req})" if skill_req else prof,
                    "group": prof,
                })
            if items:
                return {
                    "catalog_kind": "recipe",
                    "title": f"{q.title()} Recipes",
                    "subtitle": f"{len(items)} craftable items",
                    "groups": groups[:5],
                    "count": len(items),
                    "items": items,
                }
        except Exception:
            pass

    # 3. NPC / Mob / Boss / Vendor drop table
    return await _fetch_npc_loot(client, query=q, npc_id=npc_id, prefer_vendor=(k == "vendor"), limit=lim)


async def handle_call(client: httpx.AsyncClient, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "wowhead_search":
        return await _search_entities(
            client,
            str(args.get("query") or ""),
            str(args.get("category") or "all"),
            str(args.get("edition") or "forever"),
            int(args.get("limit") or 6),
            str(args.get("zone") or ""),
        )
    if name == "wowhead_tooltip":
        etype = str(args.get("entity_type") or "").strip().lower()
        eid = int(args.get("entity_id") or 0)
        edition = str(args.get("edition") or "forever")
        q_fallback = str(args.get("query") or args.get("name") or "").strip()
        if (not etype or eid <= 0) and q_fallback:
            # Forgiving fallback when a caller passes query=<name> without entity_type/entity_id.
            return await _search_entities(
                client,
                q_fallback,
                "all",
                edition,
                4,
                str(args.get("zone") or ""),
            )
        if etype not in VALID_ENTITY_TYPES or eid <= 0:
            raise ValueError(
                f"wowhead_tooltip requires entity_type ({', '.join(VALID_ENTITY_TYPES)}) + numeric entity_id, "
                f"or pass query='<name>' to search (got entity_type={etype!r}, entity_id={eid!r})"
            )
        return await _fetch_tooltip(client, etype, eid, edition)
    if name == "wowhead_news":
        return await _fetch_news(client, str(args.get("edition") or "forever"), int(args.get("limit") or 8))
    if name == "wowhead_zone_map":
        return _resolve_zone(str(args.get("zone") or args.get("query") or ""))
    if name == "wowhead_gear_upgrades":
        return await _search_gear_upgrades(
            client,
            slot=str(args.get("slot") or "chest"),
            level=int(args.get("level") or 1),
            class_name=str(args.get("class_name") or ""),
            armor_type=str(args.get("armor_type") or ""),
            faction=str(args.get("faction") or "horde"),
            limit=int(args.get("limit") or 5),
        )
    if name == "wowhead_loot_table":
        return await _fetch_loot_table(
            client,
            query=str(args.get("query") or ""),
            kind=str(args.get("kind") or "auto"),
            npc_id=int(args["npc_id"]) if args.get("npc_id") else None,
            limit=int(args.get("limit") or 16),
        )
    raise ValueError(f"Unknown tool: {name}")


def _write(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


async def main() -> None:
    async with httpx.AsyncClient(
        follow_redirects=True,
        timeout=15.0,
        headers={"User-Agent": "Obsidience-Wowhead-MCP/0.1"},
    ) as client:
        loop = asyncio.get_running_loop()
        while True:
            raw = await loop.run_in_executor(None, sys.stdin.readline)
            if not raw:
                break
            text = raw.strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if method == "notifications/initialized":
                continue
            if req_id is None:
                continue
            try:
                if method == "initialize":
                    _write({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": PROTOCOL_VERSION,
                            "capabilities": {"tools": {}},
                            "serverInfo": SERVER_INFO,
                        },
                    })
                elif method == "tools/list":
                    _write({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
                elif method == "tools/call":
                    tool_name = str(params.get("name") or "")
                    tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                    data = await handle_call(client, tool_name, tool_args)
                    _write({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                            "isError": False,
                        },
                    })
                else:
                    _write({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    })
            except Exception as exc:
                _write({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                })


if __name__ == "__main__":
    asyncio.run(main())
