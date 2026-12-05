"""Adapter for ``wow.chat`` — send one in-character chat line or emote into WoW Forever via the Obsidience addon.

Uses ``OBSCMD~CHAT~...~END`` / ``OBSCMD~EMOTE~...~END`` delivered into the
Obsidience addon's hidden EditBox followed by a real hardware Enter keypress
(``press_enter=True``), satisfying Blizzard's hardware-event requirement for
SAY/YELL/EMOTE/WHISPER/PARTY/RAID/GUILD/CHANNEL with zero chat-box leak risk.
"""

from __future__ import annotations

import asyncio
import json
import re

from ...wow.bridge import deliver_payload, wow_config

_ALLOWED_CHANNELS = {
    "say": "SAY",
    "yell": "YELL",
    "emote": "EMOTE",
    "party": "PARTY",
    "raid": "RAID",
    "guild": "GUILD",
    "whisper": "WHISPER",
    "channel": "CHANNEL",
    "general": "CHANNEL",
}
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _clean_chat_text(raw: str) -> str:
    text = _CTRL_RE.sub(" ", str(raw or ""))
    text = text.replace("~", "-").replace("|", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:250]


def _clean_target(raw: str) -> str:
    t = _CTRL_RE.sub("", str(raw or "")).replace("~", "").replace("|", "").strip()
    return t[:64] if t else "-"


async def execute(args: dict, context: dict) -> str:
    del context
    args = args or {}
    action = str(args.get("action") or "say").strip().lower()
    raw_text = str(args.get("text") or "").strip()
    target = _clean_target(str(args.get("target") or ""))

    cfg = wow_config()
    trigger_key = str(cfg.get("waypoint_trigger_key") or "F12").strip() or "F12"

    if action == "do_emote":
        token = re.sub(r"[^A-Za-z0-9_]", "", raw_text).upper()[:32]
        if not token:
            return json.dumps({"ok": False, "error": "do_emote requires an emote token like WAVE, TAUNT, LAUGH, RUDE, SALUTE"})
        payload = f"OBSCMD~EMOTE~{token}~{target}~END"
        delivery = await asyncio.to_thread(deliver_payload, payload, auto_paste=True, trigger_key=trigger_key, press_enter=True)
        return json.dumps({
            "ok": delivery.get("delivery") == "in_game_paste",
            "action": "do_emote",
            "token": token,
            "target": None if target == "-" else target,
            "payload": payload,
            **delivery,
        }, ensure_ascii=False)

    channel = _ALLOWED_CHANNELS.get(action)
    if not channel:
        return json.dumps({"ok": False, "error": f"Unsupported wow.chat action: {action!r}"})

    text = _clean_chat_text(raw_text)
    if not text:
        return json.dumps({"ok": False, "error": "text is required and cannot be empty"})

    if channel == "WHISPER" and target == "-":
        target = "@target"
    elif channel == "CHANNEL":
        if target == "-":
            target = "1"
        elif target.startswith("/") and target[1:].isdigit():
            target = target[1:]

    payload = f"OBSCMD~CHAT~{channel}~{target}~{text}~END"
    delivery = await asyncio.to_thread(deliver_payload, payload, auto_paste=True, trigger_key=trigger_key, press_enter=True)
    return json.dumps({
        "ok": delivery.get("delivery") == "in_game_paste",
        "action": action,
        "channel": channel,
        "target": None if target == "-" else target,
        "text": text,
        "payload": payload,
        **delivery,
    }, ensure_ascii=False)
