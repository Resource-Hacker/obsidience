"""Adapter for ``wow.waypoint`` — resolve coordinates and set/clear a live WoW Forever waypoint via the Obsidience addon.

Delivery path:
- Formats a tagged ``OBSWAY~...~END`` payload consumed by the Obsidience WoW
  addon's invisible non-chat EditBox (``OBSIDIENCE_BRIDGE_PASTE``, default F12)
  with zero /say leak risk.
- Delegates physical clipboard + ydotool/Hyprland delivery to
  ``obsidience.harness.wow.bridge.deliver_payload``.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
from typing import Any

from ...mcp import MCP_RUNTIME, MCPError
from ...wow.bridge import deliver_payload, wow_config

# Set during Squancher proactive turns so autonomous suggestions can NEVER
# overwrite the player's active waypoint without explicit user selection.
PROACTIVE_BLOCK_WAYPOINT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "wow_proactive_block_waypoint",
    default=False,
)

# Fast built-in Classic / Forever zone lookup (mirrors wowhead_mcp.py).
_ZONE_TO_UIMAP: dict[str, tuple[int, str]] = {
    "dun morogh": (1426, "Dun Morogh"),
    "badlands": (1418, "Badlands"),
    "blasted lands": (1419, "Blasted Lands"),
    "swamp of sorrows": (1435, "Swamp of Sorrows"),
    "duskwood": (1431, "Duskwood"),
    "wetlands": (1437, "Wetlands"),
    "elwynn forest": (1429, "Elwynn Forest"),
    "durotar": (1411, "Durotar"),
    "dustwallow marsh": (1445, "Dustwallow Marsh"),
    "azshara": (1447, "Azshara"),
    "the barrens": (1413, "The Barrens"),
    "barrens": (1413, "The Barrens"),
    "western plaguelands": (1422, "Western Plaguelands"),
    "stranglethorn vale": (1434, "Stranglethorn Vale"),
    "alterac mountains": (1416, "Alterac Mountains"),
    "loch modan": (1432, "Loch Modan"),
    "westfall": (1436, "Westfall"),
    "deadwind pass": (1430, "Deadwind Pass"),
    "redridge mountains": (1433, "Redridge Mountains"),
    "arathi highlands": (1417, "Arathi Highlands"),
    "burning steppes": (1428, "Burning Steppes"),
    "the hinterlands": (1425, "The Hinterlands"),
    "hinterlands": (1425, "The Hinterlands"),
    "searing gorge": (1427, "Searing Gorge"),
    "tirisfal glades": (1420, "Tirisfal Glades"),
    "silverpine forest": (1421, "Silverpine Forest"),
    "eastern plaguelands": (1423, "Eastern Plaguelands"),
    "teldrassil": (1438, "Teldrassil"),
    "darkshore": (1439, "Darkshore"),
    "mulgore": (1412, "Mulgore"),
    "hillsbrad foothills": (1424, "Hillsbrad Foothills"),
    "ashenvale": (1440, "Ashenvale"),
    "feralas": (1444, "Feralas"),
    "felwood": (1448, "Felwood"),
    "thousand needles": (1441, "Thousand Needles"),
    "desolace": (1443, "Desolace"),
    "stonetalon mountains": (1442, "Stonetalon Mountains"),
    "tanaris": (1446, "Tanaris"),
    "un'goro crater": (1449, "Un'Goro Crater"),
    "moonglade": (1450, "Moonglade"),
    "winterspring": (1452, "Winterspring"),
    "silithus": (1451, "Silithus"),
    "undercity": (1458, "Undercity"),
    "stormwind city": (1453, "Stormwind City"),
    "stormwind": (1453, "Stormwind City"),
    "ironforge": (1455, "Ironforge"),
    "orgrimmar": (1454, "Orgrimmar"),
    "thunder bluff": (1456, "Thunder Bluff"),
    "darnassus": (1457, "Darnassus"),
}


def _resolve_zone_name(zone: str) -> tuple[int | None, str]:
    clean = (zone or "").strip()
    if not clean:
        return None, ""
    if hit := _ZONE_TO_UIMAP.get(clean.lower()):
        return hit
    for key, pair in _ZONE_TO_UIMAP.items():
        if clean.lower() in key:
            return pair
    return None, clean


async def _resolve_from_mcp(query: str, zone_hint: str = "") -> dict[str, Any] | None:
    try:
        res = await MCP_RUNTIME.call_tool("wowhead", "wowhead_search", {"query": query, "edition": "forever", "limit": 3})
    except MCPError:
        return None
    if not res.get("ok"):
        return None
    try:
        data = json.loads(res.get("text") or "{}")
    except ValueError:
        return None
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return None

    zone_needle = zone_hint.strip().lower()
    best: dict[str, Any] | None = None
    for row in results:
        if not isinstance(row, dict):
            continue
        coords = row.get("coordinates")
        ui_map = row.get("uiMapId")
        zname = str(row.get("zoneName") or "")
        if not coords and isinstance(row.get("wowhead_map"), dict):
            wmap = row["wowhead_map"]
            wcoords = wmap.get("coords") or []
            if wcoords:
                coords = wcoords[0]
            ui_map = ui_map or wmap.get("ui_map_id")
            zname = zname or str(wmap.get("zone_name") or "")
        if not (isinstance(coords, list) and len(coords) >= 2):
            continue
        obj_target = str(row.get("objective_target") or "").strip()
        base_name = str(row.get("name") or row.get("title") or query)
        display_name = f"{obj_target} ({base_name})" if obj_target and obj_target.lower() not in base_name.lower() else base_name
        candidate = {
            "ui_map_id": int(ui_map) if isinstance(ui_map, int) else None,
            "zone": zname,
            "x": float(coords[0]),
            "y": float(coords[1]),
            "name": display_name,
            "subname": str(row.get("subname") or ""),
            "npc_id": row.get("npcId"),
            "object_id": row.get("objectId"),
            "wowhead_url": row.get("wowhead_url") or "",
        }
        if zone_needle and zone_needle in zname.lower():
            return candidate
        if best is None:
            best = candidate
    return best


async def execute(args: dict, context: dict) -> str:
    del context
    if PROACTIVE_BLOCK_WAYPOINT.get():
        return json.dumps({
            "ok": False,
            "blocked": True,
            "reason": "proactive_turn_no_auto_waypoint",
            "hint": (
                "Proactive turns must never overwrite the player's active waypoint automatically. "
                "Put waypoint destinations inside wow.panel choices (kind:'waypoint') so the player can pick one."
            ),
        }, ensure_ascii=False)
    args = args or {}
    cfg = wow_config()
    default_auto = cfg.get("waypoint_auto_paste", True) is not False
    trigger_key = str(cfg.get("waypoint_trigger_key") or "F12").strip() or "F12"

    action = str(args.get("action") or "set").strip().lower()
    mode_arg = str(args.get("mode") or "").strip().lower()
    auto_paste = default_auto if not mode_arg else (mode_arg == "auto")

    if action == "clear":
        delivery = await asyncio.to_thread(deliver_payload, "OBSWAY~CLEAR~END", auto_paste=auto_paste, trigger_key=trigger_key)
        return json.dumps({"ok": True, "action": "clear", "payload": "OBSWAY~CLEAR~END", **delivery}, ensure_ascii=False)

    ui_map_id = args.get("ui_map_id") if args.get("ui_map_id") is not None else args.get("uiMapId")
    zone = str(args.get("zone") or "").strip()
    x = args.get("x")
    y = args.get("y")
    label = str(args.get("label") or "").strip()
    query = str(args.get("query") or "").strip()
    resolved_meta: dict[str, Any] = {}

    if query:
        hit = await _resolve_from_mcp(query, zone)
        if hit is not None:
            if hit.get("ui_map_id"):
                ui_map_id = hit["ui_map_id"]
            hit_zone = str(hit.get("zone") or "").strip()
            if hit_zone:
                zone = hit_zone
            if hit.get("x") is not None and hit.get("y") is not None:
                x = hit["x"]
                y = hit["y"]
            if not label:
                sub = f" ({hit['subname']})" if hit.get("subname") else ""
                label = f"{hit['name']}{sub}"
            resolved_meta = {k: v for k, v in hit.items() if k in {"npc_id", "wowhead_url"} and v}
        elif x is None or y is None or (ui_map_id is None and not zone):
            return json.dumps({
                "ok": False,
                "error": f"Could not resolve coordinates for {query!r} from wowhead MCP. Provide explicit zone/ui_map_id and x, y coordinates.",
            }, ensure_ascii=False)

    if x is None or y is None:
        return json.dumps({"ok": False, "error": "x and y coordinates (or query) are required"}, ensure_ascii=False)
    try:
        fx, fy = float(x), float(y)
    except (TypeError, ValueError):
        return json.dumps({"ok": False, "error": "x and y must be numbers"}, ensure_ascii=False)
    if 0.0 < fx <= 1.0 and 0.0 < fy <= 1.0:
        fx, fy = fx * 100.0, fy * 100.0
    if not (0.0 <= fx <= 100.0 and 0.0 <= fy <= 100.0):
        return json.dumps({"ok": False, "error": f"Coordinates out of range 0..100: ({fx}, {fy})"}, ensure_ascii=False)

    if isinstance(ui_map_id, bool):
        ui_map_id = None
    elif isinstance(ui_map_id, str) and ui_map_id.strip().isdigit():
        ui_map_id = int(ui_map_id.strip())
    elif isinstance(ui_map_id, float) and ui_map_id.is_integer():
        ui_map_id = int(ui_map_id)
    elif not isinstance(ui_map_id, int):
        ui_map_id = None

    if zone:
        zone_map_id, resolved_zone = _resolve_zone_name(zone)
        if zone_map_id is not None and ui_map_id != zone_map_id:
            ui_map_id = zone_map_id
        zone = resolved_zone or zone

    clean_label = label.replace("~", "-").replace("|", "-").replace("\n", " ").replace("\r", " ").strip()[:80]
    if isinstance(ui_map_id, int) and ui_map_id > 0:
        payload = f"OBSWAY~{ui_map_id}~{fx:.1f}~{fy:.1f}~{clean_label}~END"
    elif zone:
        clean_zone = zone.replace("~", " ").replace("|", " ").strip()
        payload = f"OBSWAY~ZONE~{clean_zone}~{fx:.1f}~{fy:.1f}~{clean_label}~END"
    else:
        return json.dumps({"ok": False, "error": "Either ui_map_id or zone name is required"}, ensure_ascii=False)

    delivery = await asyncio.to_thread(deliver_payload, payload, auto_paste=auto_paste, trigger_key=trigger_key)
    return json.dumps({
        "ok": True,
        "action": "set",
        "ui_map_id": ui_map_id,
        "zone": zone,
        "x": round(fx, 1),
        "y": round(fy, 1),
        "label": clean_label,
        "payload": payload,
        **resolved_meta,
        **delivery,
    }, ensure_ascii=False)
