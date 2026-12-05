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
                "edition": {"type": "string", "enum": list(VALID_EDITIONS), "description": "WoW edition (default 'forever')."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 15, "description": "Max results (default 6)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "wowhead_tooltip",
        "description": "Fetch live Wowhead JSON tooltip and map spawn coordinates for a known NPC, item, spell, quest, object, or zone ID from nether.wowhead.com.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entity_type": {"type": "string", "enum": list(VALID_ENTITY_TYPES)},
                "entity_id": {"type": "integer", "minimum": 1},
                "edition": {"type": "string", "enum": list(VALID_EDITIONS), "description": "WoW edition (default 'forever')."},
            },
            "required": ["entity_type", "entity_id"],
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


async def _everloot_search_knowledge(
    client: httpx.AsyncClient,
    query: str,
    *,
    record_type: str | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    cache_key = (query.strip().lower(), record_type, int(limit))
    if cache_key in _EVERLOOT_CACHE:
        return _EVERLOOT_CACHE[cache_key]
    args: dict[str, Any] = {"query": query, "limit": limit}
    if record_type:
        args["recordType"] = record_type
    raw = _extract_mcp_json(
        await _http_mcp_call(client, "https://everloot.app/mcp/public", "search_knowledge", args)
    )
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
        _everloot_search_knowledge(client, q, limit=5) for q in clean_queries[:3]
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


async def _search_entities(client: httpx.AsyncClient, query: str, category: str = "all", edition: str = "forever", limit: int = 6) -> dict[str, Any]:
    limit = max(1, min(15, int(limit)))
    edition = edition if edition in VALID_EDITIONS else "forever"
    cat_map = {"npcs": "giver", "quests": "quest", "items": "item", "spells": "spell"}
    search_args: dict[str, Any] = {"query": query, "limit": limit}
    if kind := cat_map.get(category):
        search_args["kind"] = kind

    raw_search = _extract_mcp_json(await _http_mcp_call(client, "https://azeroth.wiki/api/mcp", "search", search_args))
    candidates = raw_search.get("entries") if isinstance(raw_search, dict) and isinstance(raw_search.get("entries"), list) else []

    selected = [item for item in candidates[:limit] if isinstance(item, dict)]
    hydrated = await asyncio.gather(*(_hydrate_azeroth_entry(client, item, edition) for item in selected[:3]))
    hits = [*hydrated, *(dict(item) for item in selected[3:])]

    # When azeroth.wiki has no hits (enemy NPCs like "Fizzle Darkstorm", world objects like "Gnomish Toolbox")
    # or none of the hits have map coordinates, resolve real NPC/object spawns via Everloot + Wowhead tooltips.
    has_coords = any(isinstance(h.get("coordinates"), list) or isinstance(h.get("wowhead_map"), dict) for h in hits)
    if (not hits or not has_coords or category in {"npcs", "objects"}) and query.strip():
        spawn_hits = await _resolve_everloot_spawn_hits(client, [query], edition, max_spawns=min(3, limit))
        if spawn_hits:
            seen_keys = {(h.get("kind"), h.get("id")) for h in hits}
            extra = [s for s in spawn_hits if (s.get("kind"), s.get("id")) not in seen_keys]
            if not has_coords:
                hits = [*extra, *hits][:limit]
            else:
                hits = [*hits, *extra][:limit]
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


async def handle_call(client: httpx.AsyncClient, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "wowhead_search":
        return await _search_entities(
            client,
            str(args.get("query") or ""),
            str(args.get("category") or "all"),
            str(args.get("edition") or "forever"),
            int(args.get("limit") or 6),
        )
    if name == "wowhead_tooltip":
        return await _fetch_tooltip(
            client,
            str(args.get("entity_type") or ""),
            int(args.get("entity_id") or 0),
            str(args.get("edition") or "forever"),
        )
    if name == "wowhead_news":
        return await _fetch_news(client, str(args.get("edition") or "forever"), int(args.get("limit") or 8))
    if name == "wowhead_zone_map":
        return _resolve_zone(str(args.get("zone") or args.get("query") or ""))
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
