"""Adapter for ``wow.panel`` — show or close an interactive WoW Forever companion panel via the Obsidience addon.

Delivery path:
- Formats ``OBSCMD~PANEL~SHOW~<compact_json>~END`` or ``OBSCMD~PANEL~CLOSE~END``
  consumed by the Obsidience WoW addon's invisible non-chat EditBox
  (``OBSIDIENCE_BRIDGE_PASTE``, default F12) with ``press_enter=False``.
- Stores the active normalized panel on ``SQUANCHER_RUNTIME`` so the owner can
  select an option either by clicking in-game or by speaking the option number
  or name during the follow-up voice window.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
import uuid
from typing import Any

from ...mcp import MCP_RUNTIME, MCPError
from ...wow.bridge import deliver_payload, wow_config
from .waypoint import _resolve_from_mcp, _resolve_zone_name

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_CODE_FRAGMENT_RE = re.compile(
    r"(?:<\|[^|>]{0,40}\|?>|"
    r"</?[a-zA-Z][a-zA-Z0-9_-]{0,20}(?:\s+[^>]*)?>|"
    r"\}\s*,?\s*\{|\{\s*['\"]?(?:zone|detail|summary|label|query|waypoint|options|kind|prompt|tag|chat|ui_map_id|uiMapId|item_id|itemId)['\"]?\s*:|"
    r"\}\s*\]\s*,?\s*(?:summary|detail|options)\s*:|"
    r"(?:^|[\s,{}\[\]<>/])(?:detail|summary|waypoint|options|query|zone|kind|label|prompt|tag|chat|ui_map_id|uiMapId|item_id|itemId)\s*:\s*['\"]?|"
    r"[{}]{2,}|\]\s*,)",
    re.I,
)
_LABEL_ACTION_LEAD_RE = re.compile(
    r"^(?:go\s+see|go\s+to|head\s+(?:back\s+)?to|talk\s+to|speak\s+(?:to|with)|see|visit|turn\s+in|find|fly\s+to|return\s+to|hit|dive\s+into|check\s+out)\s+",
    re.I,
)
_ZONE_IN_STR_RE = re.compile(r"zone['\"]?\s*[:=]\s*['\"]([A-Za-z0-9 ':\-]{2,64})['\"]", re.I)
_X_IN_STR_RE = re.compile(r"(?:^|[\s,{])['\"]?x['\"]?\s*[:=]\s*['\"]?(-?\d+(?:\.\d+)?)['\"]?", re.I)
_Y_IN_STR_RE = re.compile(r"(?:^|[\s,{])['\"]?y['\"]?\s*[:=]\s*['\"]?(-?\d+(?:\.\d+)?)['\"]?", re.I)
_MAP_ID_KEYS = ("ui_map_id", "uiMapId", "uiMapID", "mapId", "mapID", "map_id")
_MAP_ID_IN_STR_RE = re.compile(
    r"(?:^|[\s,{])['\"]?(?:ui_map_id|uiMapId|uiMapID|mapId|mapID|map_id)['\"]?\s*[:=]\s*['\"]?(\d+)['\"]?",
    re.I,
)
_COORDS_PAIR_IN_STR_RE = re.compile(
    r"(?:^|[\s,(])(\d{1,3}(?:\.\d+)?)\s*[,\s]\s*(\d{1,3}(?:\.\d+)?)\s*\)?\s*$"
)
_ALLOWED_CHAT_CHANNELS = frozenset({"SAY", "YELL", "EMOTE", "PARTY", "RAID", "GUILD", "WHISPER"})
_MAX_PANEL_JSON_CHARS = 7500


def _clean_text(raw: Any, max_len: int) -> str:
    text = _CTRL_RE.sub(" ", str(raw or ""))
    text = text.replace("~", "-").replace("|", "/")
    text = " ".join(text.split()).strip()
    return text[:max_len]


def _sanitize_display_text(raw: Any, max_len: int) -> str:
    """Clean display text and strip accidental JSON/HTML/delimiter fragments from model args."""
    text = str(raw or "")
    # Match <|"|> token spills before _clean_text replaces "|" with "/".
    m = _CODE_FRAGMENT_RE.search(text)
    if m:
        text = text[:m.start()]
    text = _clean_text(text, max_len * 2)
    if not text:
        return ""
    m = _CODE_FRAGMENT_RE.search(text)
    if m:
        text = text[:m.start()].strip()
    text = text.strip(" \t\r\n{}[]<>\"',;:")
    # If fewer than 2 alphanumeric chars remain, treat as pure garbage and discard
    if len(re.findall(r"[A-Za-z0-9]", text)) < 2:
        return ""
    return text[:max_len]


def _fallback_query_from_label(label: str) -> str:
    """Recover an NPC/place query from a clean option label when a delimiter slip dropped `query`."""
    cleaned = _LABEL_ACTION_LEAD_RE.sub("", label or "").strip(" \t\r\n.,!?:;")
    if len(re.findall(r"[A-Za-z0-9]", cleaned)) >= 2:
        return cleaned[:200]
    return ""


def _parse_ui_map_id(raw_id: Any) -> int | None:
    if isinstance(raw_id, bool):
        return None
    if isinstance(raw_id, int):
        return raw_id if raw_id > 0 else None
    if isinstance(raw_id, str) and raw_id.strip().isdigit():
        val = int(raw_id.strip())
        return val if val > 0 else None
    if isinstance(raw_id, float) and raw_id.is_integer():
        val = int(raw_id)
        return val if val > 0 else None
    return None


def _extract_map_id(data: dict[str, Any]) -> int | None:
    for key in _MAP_ID_KEYS:
        val = _parse_ui_map_id(data.get(key))
        if val is not None:
            return val
    return None


def _parse_coords(raw_x: Any, raw_y: Any) -> tuple[float, float] | None:
    if raw_x is None or raw_y is None or isinstance(raw_x, bool) or isinstance(raw_y, bool):
        return None
    try:
        fx, fy = float(raw_x), float(raw_y)
    except (TypeError, ValueError):
        return None
    if 0.0 < fx <= 1.0 and 0.0 < fy <= 1.0:
        fx, fy = fx * 100.0, fy * 100.0
    if not (0.0 <= fx <= 100.0 and 0.0 <= fy <= 100.0):
        return None
    return fx, fy


def _coerce_waypoint_dict(raw_opt: dict[str, Any]) -> dict[str, Any] | None:
    """Accept nested waypoint dict, malformed stringified dict, or flat zone/x/y/map-id fields."""
    raw_wp = raw_opt.get("waypoint")
    wp: dict[str, Any] = {}
    if isinstance(raw_wp, dict):
        wp.update(raw_wp)
    elif isinstance(raw_wp, str) and raw_wp.strip():
        text = raw_wp.strip()
        parsed: Any = None
        if text.startswith("{") and text.endswith("}"):
            try:
                parsed = json.loads(text)
            except ValueError:
                try:
                    parsed = ast.literal_eval(text)
                except (ValueError, SyntaxError):
                    parsed = None
        if isinstance(parsed, dict):
            wp.update(parsed)
        else:
            zm = _ZONE_IN_STR_RE.search(text)
            if zm:
                wp["zone"] = _sanitize_display_text(zm.group(1), 64)
            xm = _X_IN_STR_RE.search(text)
            if xm:
                wp["x"] = float(xm.group(1))
            ym = _Y_IN_STR_RE.search(text)
            if ym:
                wp["y"] = float(ym.group(1))
            mm = _MAP_ID_IN_STR_RE.search(text)
            if mm:
                wp["ui_map_id"] = int(mm.group(1))
            if "x" not in wp and "y" not in wp:
                cm = _COORDS_PAIR_IN_STR_RE.search(text)
                if cm:
                    wp["x"] = float(cm.group(1))
                    wp["y"] = float(cm.group(2))
                    if "zone" not in wp:
                        prefix = text[:cm.start()].strip()
                        if prefix and not any(ch in prefix for ch in ("{", "}", "=", ":")):
                            cleaned_zone = _sanitize_display_text(re.sub(r"^/way\s+", "", prefix, flags=re.I), 64)
                            if cleaned_zone:
                                wp["zone"] = cleaned_zone
    for key in (*_MAP_ID_KEYS, "zone", "x", "y"):
        if key in _MAP_ID_KEYS and _extract_map_id(wp) is not None:
            continue
        if key in raw_opt and raw_opt.get(key) is not None and key not in wp:
            wp[key] = raw_opt.get(key)
    if "zone" in wp:
        wp["zone"] = _sanitize_display_text(wp.get("zone"), 64)
    return wp or None


def _default_tag(kind: str, chat_out: dict[str, Any] | None) -> str:
    if kind == "waypoint":
        return "Waypoint"
    if kind == "chat":
        chan = str((chat_out or {}).get("channel") or "SAY").strip().title()
        return chan or "Chat"
    return "Research"


async def _resolve_zone_ui_map(zone: str) -> tuple[int | None, str]:
    ui_map_id, resolved_name = _resolve_zone_name(zone)
    if ui_map_id is not None:
        return ui_map_id, resolved_name
    try:
        res = await MCP_RUNTIME.call_tool("wowhead", "wowhead_zone_map", {"zone": zone})
    except (MCPError, Exception):
        return None, zone
    if not isinstance(res, dict) or not res.get("ok"):
        return None, zone
    try:
        data = json.loads(res.get("text") or "{}")
    except ValueError:
        return None, zone
    if not isinstance(data, dict):
        return None, zone
    if isinstance(data.get("ui_map_id"), int):
        return int(data["ui_map_id"]), str(data.get("zone_name") or zone)
    matches = data.get("matches")
    if isinstance(matches, list) and len(matches) == 1 and isinstance(matches[0], dict):
        hit = matches[0]
        if isinstance(hit.get("ui_map_id"), int):
            return int(hit["ui_map_id"]), str(hit.get("zone_name") or zone)
    return None, zone


async def _normalize_waypoint(
    raw_wp: dict[str, Any] | None,
    *,
    opt_query: str = "",
    fallback_label: str = "",
) -> dict[str, Any] | None:
    wp_src = dict(raw_wp or {})
    ui_map_id = _extract_map_id(wp_src)
    zone = _clean_text(wp_src.get("zone"), 120)
    coords = _parse_coords(wp_src.get("x"), wp_src.get("y"))
    wp_label = _clean_text(wp_src.get("label"), 80)
    wp_query = _clean_text(wp_src.get("query") or opt_query, 200)

    if zone:
        if ui_map_id is None:
            zone_map_id, resolved_zone = await _resolve_zone_ui_map(zone)
            if zone_map_id is not None:
                ui_map_id = zone_map_id
        else:
            _, resolved_zone = _resolve_zone_name(zone)
        zone = _clean_text(resolved_zone or zone, 120)

    if wp_query and (coords is None or ui_map_id is None):
        hit = await _resolve_from_mcp(wp_query, zone)
        if hit is not None:
            if ui_map_id is None:
                ui_map_id = _parse_ui_map_id(hit.get("ui_map_id"))
            if not zone:
                hit_zone = _clean_text(hit.get("zone"), 120)
                if hit_zone:
                    zone = hit_zone
            if coords is None:
                coords = _parse_coords(hit.get("x"), hit.get("y"))
            if not wp_label:
                sub = f" ({hit['subname']})" if hit.get("subname") else ""
                wp_label = _clean_text(f"{hit['name']}{sub}", 80)

    if coords is None:
        return None
    fx, fy = coords

    if zone and ui_map_id is None:
        zone_map_id, resolved_zone = await _resolve_zone_ui_map(zone)
        if zone_map_id is not None:
            ui_map_id = zone_map_id
        zone = _clean_text(resolved_zone or zone, 120)

    has_map = isinstance(ui_map_id, int) and ui_map_id > 0
    if not has_map and not zone:
        return None

    wp_out: dict[str, Any] = {}
    if has_map:
        wp_out["uiMapId"] = int(ui_map_id)
    if zone:
        wp_out["zone"] = zone
    wp_out["x"] = round(fx, 1)
    wp_out["y"] = round(fy, 1)
    wp_out["label"] = wp_label or fallback_label
    return wp_out


def _normalize_chat(raw_chat: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw_chat, dict):
        return None
    chan_raw = str(raw_chat.get("channel") or "SAY").strip().upper()
    channel = chan_raw if chan_raw in _ALLOWED_CHAT_CHANNELS else "SAY"
    target = _clean_text(raw_chat.get("target"), 64) or "-"
    if channel == "WHISPER" and target == "-":
        target = "@target"
    text = _clean_text(raw_chat.get("text"), 240)
    if not text:
        return None
    return {"channel": channel, "target": target, "text": text}


async def execute(args: dict, context: dict) -> str:
    del context
    from ...wow.squancher import SQUANCHER_RUNTIME

    args = args or {}
    cfg = wow_config()
    auto_paste = cfg.get("waypoint_auto_paste", True) is not False
    trigger_key = str(cfg.get("waypoint_trigger_key") or "F12").strip() or "F12"
    action = str(args.get("action") or "show").strip().lower()

    if action == "close":
        SQUANCHER_RUNTIME.clear_active_panel()
        payload = "OBSCMD~PANEL~CLOSE~END"
        delivery = await asyncio.to_thread(
            deliver_payload,
            payload,
            auto_paste=auto_paste,
            trigger_key=trigger_key,
            press_enter=False,
        )
        return json.dumps(
            {"ok": True, "action": "close", "payload": payload, **delivery},
            ensure_ascii=False,
        )

    if action != "show":
        return json.dumps({"ok": False, "error": f"Unsupported wow.panel action: {action!r}"}, ensure_ascii=False)

    raw_options = args.get("options")
    if not isinstance(raw_options, list) or not raw_options:
        return json.dumps({"ok": False, "error": "options (1-4 entries) are required for action:'show'"}, ensure_ascii=False)

    title = _sanitize_display_text(args.get("title"), 64) or "Squancher"
    summary = _sanitize_display_text(args.get("summary"), 240)

    normalized_options: list[dict[str, Any]] = []
    seen_labels: set[str] = set()
    warnings: list[str] = []

    for raw_opt in raw_options[:6]:
        if len(normalized_options) >= 4:
            break
        if not isinstance(raw_opt, dict):
            continue
        label = _sanitize_display_text(raw_opt.get("label"), 52)
        if not label:
            continue
        detail = _sanitize_display_text(raw_opt.get("detail"), 120)
        raw_wp = _coerce_waypoint_dict(raw_opt)
        raw_chat = raw_opt.get("chat") if isinstance(raw_opt.get("chat"), dict) else None
        opt_query = _sanitize_display_text(raw_opt.get("query"), 200)

        # Deduplicate repeated options (e.g. garbled duplicate tail option from model JSON slip)
        dedupe_key = label.lower()
        if dedupe_key in seen_labels:
            continue
        seen_labels.add(dedupe_key)

        raw_kind = str(raw_opt.get("kind") or "").strip().lower()
        if raw_kind in {"waypoint", "prompt", "chat"}:
            kind = raw_kind
        elif raw_wp is not None or opt_query:
            kind = "waypoint"
        elif raw_chat is not None:
            kind = "chat"
        else:
            kind = "prompt"

        wp_out: dict[str, Any] | None = None
        if kind == "waypoint" or raw_wp is not None or opt_query:
            effective_query = opt_query
            if kind == "waypoint" and not effective_query and (
                raw_wp is None
                or _parse_coords(raw_wp.get("x"), raw_wp.get("y")) is None
                or (_extract_map_id(raw_wp) is None and not _clean_text(raw_wp.get("zone"), 120))
            ):
                effective_query = _fallback_query_from_label(label)
            wp_out = await _normalize_waypoint(raw_wp, opt_query=effective_query, fallback_label=label)
            if kind == "waypoint" and wp_out is None:
                warnings.append(f"Option {label!r}: waypoint coordinates could not be resolved; downgraded to prompt.")
                kind = "prompt"

        chat_out = _normalize_chat(raw_chat) if (kind == "chat" or raw_chat is not None) else None
        if kind == "chat" and chat_out is None:
            warnings.append(f"Option {label!r}: chat text missing; downgraded to prompt.")
            kind = "prompt"

        prompt_text = _clean_text(raw_opt.get("prompt"), 300)
        if kind == "prompt" and not prompt_text:
            prompt_text = _clean_text(f"{label}: {detail}" if detail else label, 300)

        tag = _clean_text(raw_opt.get("tag"), 24) or _default_tag(kind, chat_out)
        opt_entry: dict[str, Any] = {
            "id": len(normalized_options) + 1,
            "label": label,
            "detail": detail,
            "kind": kind,
            "tag": tag,
        }
        raw_item_id = raw_opt.get("item_id") if raw_opt.get("item_id") is not None else raw_opt.get("itemId")
        if raw_item_id is not None:
            try:
                item_id_int = int(raw_item_id)
                if item_id_int > 0:
                    opt_entry["itemId"] = item_id_int
                    item_name = _sanitize_display_text(
                        raw_opt.get("item_name") or raw_opt.get("itemName") or label, 64
                    )
                    if item_name:
                        opt_entry["itemName"] = item_name
                    raw_q = raw_opt.get("item_quality") if raw_opt.get("item_quality") is not None else raw_opt.get("itemQuality")
                    if raw_q is not None:
                        try:
                            opt_entry["itemQuality"] = max(0, min(5, int(raw_q)))
                        except (TypeError, ValueError):
                            pass
            except (TypeError, ValueError):
                pass
        if wp_out is not None:
            opt_entry["waypoint"] = wp_out
        if prompt_text:
            opt_entry["prompt"] = prompt_text
        if chat_out is not None:
            opt_entry["chat"] = chat_out
        normalized_options.append(opt_entry)

    if not normalized_options:
        return json.dumps({"ok": False, "error": "No valid options with non-empty labels were provided"}, ensure_ascii=False)

    panel_id = f"panel-{uuid.uuid4().hex[:10]}"
    panel_dict: dict[str, Any] = {
        "id": panel_id,
        "title": title,
        "summary": summary,
        "options": normalized_options,
    }
    compact_json = json.dumps(panel_dict, ensure_ascii=False, separators=(",", ":"))
    if any(ch in compact_json for ch in ("~", "|", "\r", "\n")):
        return json.dumps({"ok": False, "error": "Serialized panel JSON contains forbidden bridge delimiter characters"}, ensure_ascii=False)
    if len(compact_json) > _MAX_PANEL_JSON_CHARS:
        return json.dumps(
            {"ok": False, "error": f"Panel payload exceeds {_MAX_PANEL_JSON_CHARS} chars ({len(compact_json)})"},
            ensure_ascii=False,
        )

    SQUANCHER_RUNTIME.set_active_panel(panel_dict)
    payload = f"OBSCMD~PANEL~SHOW~{compact_json}~END"
    delivery = await asyncio.to_thread(
        deliver_payload,
        payload,
        auto_paste=auto_paste,
        trigger_key=trigger_key,
        press_enter=False,
    )

    receipt: dict[str, Any] = {
        "ok": True,
        "action": "show",
        "panel_id": panel_id,
        "title": title,
        "options": [
            {
                "id": opt["id"],
                "label": opt["label"],
                "kind": opt["kind"],
                "tag": opt["tag"],
                **({"waypoint": opt["waypoint"]} if "waypoint" in opt else {}),
            }
            for opt in normalized_options
        ],
        "payload_chars": len(compact_json),
        **delivery,
    }
    if warnings:
        receipt["warnings"] = warnings
    return json.dumps(receipt, ensure_ascii=False)
